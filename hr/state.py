"""The app's data: library + cache, the sync with Steam/Wikidata/IGDB, per-game views."""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import config as cfg
from . import heroic as heroic_ctl
from . import igdb as igdb_api
from . import library
from . import matching
from . import steam_apps
from . import steam_cm
from . import ops
from . import steam as steam_api
from . import updates
from . import util
from . import wikidata
from .config import APP_VERSION, DESKTOP_LAYOUT, GENRE_SET, IGDB_GENRES, IGDB_MIN_CRITICS, IGDB_MIN_USERS, IGDB_MISS_RETRY_SECS, IGDB_REFRESH_SECS, NOMATCH_RETRY_SECS, STEAM_DECK, STEAM_REFRESH_SECS, TAGLIST_REFRESH_SECS
from .logs import log, log_error
from .matching import EXTRA_RE

SEARCH_WORKERS = 3           # Steam store searches at once (they share one back-off on "slow down")
REVIEW_BLOCK = 40            # while searching, fetch ratings after every this many matches
EXACT_RECHECK_SECS = 30 * 86400
STEAM_ITEMS_BATCH = 250      # apps per GetItems request (Steam refuses ~480: the address gets too long)
STEAM_INFO_REFRESH_SECS = 30 * 86400   # sizes, Deck compatibility… from Steam's product info
STEAM_INFO_RETRY_SECS = 86400          # after Steam's servers couldn't be reached


# ------------------------------------------------------------------- app state

class State:
    def __init__(self, heroic_dir: str | None):
        self.heroic_arg = heroic_dir
        self.lock = threading.RLock()
        self.steam = steam_api.Steam(min_interval=0.15)   # searches run 3 at a time; a "slow down" pauses them all
        self.wikidata = wikidata.Wikidata()
        self.cache = util.read_json(cfg.CACHE_FILE, {}) or {}
        self.cache.setdefault("matches", {})
        self.cache.setdefault("steam", {})
        self.cache.setdefault("tags", {})
        self.cache.setdefault("steam_info", {})
        self.games: list[dict] = []
        self.heroic: Path | None = None
        self.progress = {"phase": "starting", "done": 0, "total": 0, "message": ""}
        self.wake = threading.Event()
        self.version = 0  # bumps when data changes so the UI can refresh
        self.busy_until = 0.0  # Heroic downloading/uninstalling: the health log samples more often
        self.ops = ops.OpQueue(run=self._run_op, status=lambda: heroic_ctl.heroic_downloads(self.heroic), is_installed=self._installed_now,
                                  path=cfg.DATA_DIR / "queue.json")
        self.updates = updates.Updates()

    def _run_op(self, job: dict) -> dict:
        p = job["params"]
        if job["kind"] == "install":
            return heroic_ctl.install_with_options(job["runner"], job["app_name"], p, self.heroic)
        return heroic_ctl.start_uninstall(job["runner"], job["app_name"], p.get("removePrefix") is True,
                               p.get("removeSettings") is True, self.heroic)

    def _installed_now(self, gid: str) -> bool:
        self.maybe_reload_library(force=True)
        g = next((g for g in self.games if g["id"] == gid), None)
        return bool(g and g["installed"])

    def mark_busy(self, secs: float = 120):
        self.busy_until = max(self.busy_until, time.time() + secs)

    # -- persistence
    def save(self):
        with self.lock:
            util.write_json_atomic(cfg.CACHE_FILE, self.cache)

    def overrides(self) -> dict:
        return util.read_json(cfg.OVERRIDES_FILE, {}) or {}

    def set_override(self, gid: str, appid):
        with self.lock:
            ov = self.overrides()
            ov[gid] = appid
            util.write_json_atomic(cfg.OVERRIDES_FILE, ov)
            self.cache["matches"].pop(gid, None)
            self.version += 1
        self.wake.set()

    # -- library
    def reload_library(self):
        heroic = library.find_heroic_dir(self.heroic_arg)
        games = library.load_library(heroic) if heroic else []
        with self.lock:
            self.heroic, self.games = heroic, games
            self.version += 1
        log(f"library: {len(games)} games from {heroic}")
        self.ops.ready.set()

    def _library_signature(self):
        if not self.heroic:
            return None
        files = heroic_ctl.adapter().watched_files()
        sig = []
        for rel in files:
            try:
                sig.append((rel, (self.heroic / rel).stat().st_mtime_ns))
            except OSError:
                pass
        return tuple(sig)

    def maybe_reload_library(self, force: bool = False):
        """Pick up installs/uninstalls/new games made in Heroic (checked at most every 5 s,
        or right away with force, e.g. when Heroic has just finished an install)."""
        now = time.monotonic()
        if not force and now - getattr(self, "_lib_checked", 0) < 5:
            return
        self._lib_checked = now
        sig = self._library_signature()
        prev = getattr(self, "_lib_sig", None)
        if prev is None:
            self._lib_sig = sig
            return
        # While a sync runs, leave the old signature so the change is picked up afterwards.
        if sig == prev or self.progress.get("phase") in ("starting", "matching", "wikidata", "igdb", "ratings"):
            return
        self._lib_sig = sig
        log("Heroic library changed on disk, reloading")
        self.reload_library()
        if any(g["id"] not in self.cache["matches"] for g in self.games):
            self.wake.set()  # new games: fetch their ratings

    # -- background sync
    def set_progress(self, phase, done=0, total=0, message=""):
        with self.lock:
            self.progress = {"phase": phase, "done": done, "total": total, "message": message}
            self.version += 1

    def sync(self):
        self.reload_library()
        if not self.heroic:
            self.set_progress("error", message="Heroic config folder not found. Use --heroic-dir.")
            return
        now = time.time()
        ov = self.overrides()
        matches = self.cache["matches"]

        # 1. title -> Steam appid. Installed games first, so they get ratings soonest.
        todo = []
        for g in self.games:
            m = matches.get(g["id"])
            if g.get("steam_appid") and g["id"] not in ov:     # it *is* a Steam game: nothing to search for
                if not m or m.get("appid") != g["steam_appid"]:
                    matches[g["id"]] = {"title": g["title"], "appid": g["steam_appid"], "name": g["title"],
                                        "score": 1.0, "metascore": None, "via": "heroic", "t": now}
                continue
            if g["id"] in ov:
                if not m or m.get("appid") != ov[g["id"]] or not m.get("override"):
                    matches[g["id"]] = {"title": g["title"], "appid": ov[g["id"]], "name": "",
                                        "score": 1.0, "metascore": None, "override": True, "t": now}
                continue
            if (not m or m.get("title") != g["title"]
                    or (m.get("appid") is None and now - m.get("t", 0) > NOMATCH_RETRY_SECS)):
                todo.append(g)
        todo.sort(key=lambda g: not g["installed"])

        # 1a. exact: the game's store ID (Epic store page, GOG product ID) looked up in bulk on
        # Wikidata and IGDB. Also re-checks earlier title matches monthly (fixes wrong editions).
        self.set_progress("matching", 0, len(todo), "Looking up store IDs")
        recheck = now - self.cache.get("exact_t", 0) > EXACT_RECHECK_SECS
        exact = self.exact_matches(todo if not recheck else
                                   [g for g in self.games if g["id"] not in ov and not g.get("steam_appid")])
        for g in [g for g in self.games if g["id"] in exact]:
            appid, via = exact[g["id"]]
            m = matches.get(g["id"]) or {}
            if m.get("appid") == appid:
                continue
            if m.get("appid") and m.get("via") not in (None, "applist"):
                continue                  # matched another way on purpose (Wikidata/IGDB by name)
            if m.get("appid"):
                log(f"corrected match: {g['title']} {m['appid']} -> {appid} (by {via})")
            matches[g["id"]] = {"title": g["title"], "appid": appid, "name": "", "score": 1.0,
                                "metascore": None, "via": via, "t": now}
        if recheck:
            self.cache["exact_t"] = now
        todo = [g for g in todo if g["id"] not in exact]

        # 1b. with a Steam Web API key: Steam's full app list, matched locally by name
        apps = steam_apps.app_list(self.steam, now) if todo else None
        if apps:
            index = steam_apps.AppIndex(apps)
            left = []
            for g in todo:
                hit = index.match(g["title"])
                if hit:
                    matches[g["id"]] = {"title": g["title"], "appid": hit[0], "name": hit[1], "score": round(hit[2], 3),
                                        "metascore": None, "via": "applist", "t": now}
                else:
                    left.append(g)
            log(f"Steam app list matched {len(todo) - len(left)} of {len(todo)} titles")
            todo = left
        self.save()
        if not self.fetch_reviews(now):          # ratings for everything matched so far
            return

        # 1c. the rest: Steam's store search, a few at a time; ratings appear as they're found
        if not self.search_matches(todo, now):
            return

        # 1d. not found by Steam search: try Wikidata (delisted Steam games, critic scores)
        wd_todo = [g for g in self.games
                   if (m := matches.get(g["id"])) and not m.get("appid") and not m.get("override")
                   and not EXTRA_RE.search(g["title"])
                   and (now - m.get("wd_t", 0) > NOMATCH_RETRY_SECS
                        or (m.get("critic") and "n" not in m["critic"]))]
        # (critic scores saved before review counts were kept are re-checked once, however the
        # game was matched)
        wd_todo += [g for g in self.games if (m := matches.get(g["id"])) and not m.get("override")
                    and m.get("critic") and "n" not in m["critic"] and g not in wd_todo]
        if wd_todo:
            try:
                found = self.wikidata.lookup_many(
                    [g["title"] for g in wd_todo],
                    progress=lambda i, n, t: self.set_progress("wikidata", i, n, t))
            except Exception as e:  # optional source: skip it for now, retry next sync
                log("Wikidata lookup failed:", e)
                found = None
            for g in wd_todo if found is not None else []:
                r = found.get(g["title"])
                m = matches[g["id"]]
                m["wd_t"] = now
                if r:
                    m.update({"wd": r["qid"], "wd_name": r["name"], "critic": r["critic"]})
                    if r["steam"] and not m.get("appid"):
                        m.update({"appid": r["steam"], "name": r["name"], "score": r["sim"], "via": "wikidata"})
                    if r["metacritic"] and not m.get("metascore"):
                        m["metascore"] = r["metacritic"]
            self.save()

        # 1e. IGDB (with a Twitch key): find each game there; a game Steam search missed
        # gets its Steam page from IGDB when IGDB knows it (also via alternative names).
        self.sync_igdb_map(now)

        # 2. tag names
        if not self.cache["tags"] or now - self.cache.get("tags_t", 0) > TAGLIST_REFRESH_SECS:
            try:
                self.cache["tags"] = self.steam.tag_names()
                self.cache["tags_t"] = now
            except Exception as e:
                log("tag list failed:", e)

        # 3. reviews/tags for anything not fetched yet (and weekly refreshes)
        if not self.fetch_reviews(now):
            return

        # 4. Steam's product info (its own protocol, hundreds of games a request): install sizes,
        # Steam Deck compatibility, controller support, Metascores
        self.sync_steam_info(now)

        # 5. IGDB details: scores, play styles, series, similar games, lengths, covers…
        self.sync_igdb_details(now)

        # 6. Metascores Steam's product info didn't have: they come with Steam's search results,
        # so games matched another way (store ID, app list) get one search each, last.
        self.backfill_metascores(now)
        self.set_progress("done", len(self.games), len(self.games))

    # -- matching helpers
    def exact_matches(self, games: list[dict]) -> dict[str, tuple[int, str]]:
        """{game id: (Steam app ID, "store-id")} for games whose store ID Wikidata or IGDB
        links to exactly one Steam app."""
        epic = {g["id"]: g["store_ids"]["epic"] for g in games if (g.get("store_ids") or {}).get("epic")}
        gog = {g["id"]: g["store_ids"]["gog"] for g in games if (g.get("store_ids") or {}).get("gog")}
        if not epic and not gog:
            return {}
        cands: dict[str, set[int]] = {}
        try:
            wd = self.wikidata.steam_ids_by_epic(list(epic.values()))
            for gid, slug in epic.items():
                cands.setdefault(gid, set()).update(wd.get(slug, ()))
        except Exception as e:      # optional: title search covers these
            log("Wikidata store-ID lookup failed:", e)
        creds = igdb_api.twitch_credentials()
        if creds:
            try:
                ig = igdb_api.IGDB(*creds)
                games_ = ig.games_by_store(list(epic.values()), list(gog.values()))
                steam = {}
                ids = sorted(set(games_.values()))
                for i in range(0, len(ids), 400):
                    steam.update(ig.igdb_to_steam(ids[i:i + 400]))
                for gid, key in [(g, ("epic", s)) for g, s in epic.items()] + [(g, ("gog", s)) for g, s in gog.items()]:
                    if games_.get(key) in steam:
                        cands.setdefault(gid, set()).add(steam[games_[key]])
            except Exception as e:
                log("IGDB store-ID lookup failed:", e)
        out = {gid: (next(iter(c)), "store-id") for gid, c in cands.items() if len(c) == 1}
        log(f"store IDs: {len(out)} exact Steam matches for {len(games)} games "
            f"({sum(1 for c in cands.values() if len(c) > 1)} ambiguous, left to the title search)")
        return out

    def search_matches(self, todo: list[dict], now: float) -> bool:
        """Steam store search for each title, SEARCH_WORKERS at a time. Ratings for each block
        of new matches are fetched straight away. False if Steam was unreachable."""
        matches = self.cache["matches"]
        done = 0
        with ThreadPoolExecutor(SEARCH_WORKERS) as pool:
            futures = {pool.submit(matching.best_match, self.steam, g["title"]): g for g in todo}
            try:
                for fut in as_completed(futures):
                    g = futures[fut]
                    appid, name, score, meta = fut.result()
                    matches[g["id"]] = {"title": g["title"], "appid": appid, "name": name,
                                        "score": round(score, 3), "metascore": meta, "t": now}
                    done += 1
                    self.set_progress("matching", done, len(todo), g["title"])
                    if done % REVIEW_BLOCK == 0:
                        self.save()
                        self.fetch_reviews(now, quiet=True)
            except Exception as e:  # network down etc.: keep what we have
                for f in futures:
                    f.cancel()
                log("match failed:", futures[fut]["title"], e)
                self.set_progress("error", done, len(todo), f"Steam unreachable: {e}")
                self.save()
                return False
        self.save()
        return True

    def fetch_reviews(self, now: float, quiet: bool = False) -> bool:
        """Steam reviews/tags for matched games not fetched yet (or due their weekly refresh),
        250 per request. False if Steam was unreachable."""
        matches, sdata = self.cache["matches"], self.cache["steam"]
        appids = sorted({m["appid"] for g in self.games if (m := matches.get(g["id"])) and m.get("appid")})
        stale = [a for a in appids if str(a) not in sdata or now - sdata[str(a)].get("t", 0) > STEAM_REFRESH_SECS]
        for i in range(0, len(stale), STEAM_ITEMS_BATCH):
            batch = stale[i:i + STEAM_ITEMS_BATCH]
            if not quiet:
                self.set_progress("ratings", i, len(stale), "Fetching Steam reviews")
            try:
                items = self.steam.items(batch)
            except Exception as e:
                log("GetItems failed:", e)
                if not quiet:
                    self.set_progress("error", i, len(stale), f"Steam unreachable: {e}")
                self.save()
                return False
            for it in items:
                aid = it.get("appid") or it.get("id")
                if not aid:
                    continue
                rev = (it.get("reviews") or {}).get("summary_filtered") or {}
                basic = it.get("basic_info") or {}
                rel = (it.get("release") or {}).get("steam_release_date")
                sdata[str(aid)] = {
                    "t": now,
                    "ok": it.get("success") == 1,
                    "percent": rev.get("percent_positive"),
                    "count": rev.get("review_count", 0),
                    "label": rev.get("review_score_label", ""),
                    "tagids": [t["tagid"] for t in sorted(it.get("tags") or [],
                                                          key=lambda t: -t.get("weight", 0))],
                    "desc": basic.get("short_description", ""),
                    "devs": [d.get("name") for d in basic.get("developers", []) if d.get("name")],
                    "year": time.gmtime(int(rel)).tm_year if rel else None,
                    "name": it.get("name", ""),
                    "movies": steam_api.Steam.trailers(it),
                }
            for a in batch:  # remember appids Steam returned nothing for
                sdata.setdefault(str(a), {"t": now, "ok": False})
            self.save()
        if stale:
            with self.lock:
                self.version += 1    # the list shows the new ratings
        return True

    def sync_steam_info(self, now: float):
        """Product info for every matched Steam app, in one anonymous Steam session (seconds for a
        whole library). Kept compact in the cache and refreshed monthly."""
        info = self.cache["steam_info"]
        if now - self.cache.get("steam_info_fail_t", 0) < STEAM_INFO_RETRY_SECS:
            return
        matches = self.cache["matches"]
        appids = {m["appid"] for g in self.games if (m := matches.get(g["id"])) and m.get("appid")}
        appids |= {g["steam_appid"] for g in self.games if g.get("steam_appid")}
        todo = sorted(a for a in appids if now - (info.get(str(a)) or {}).get("t", 0) > STEAM_INFO_REFRESH_SECS)
        if not todo:
            return
        self.set_progress("steaminfo", 0, len(todo), "Fetching sizes and Steam Deck ratings")
        try:
            got = steam_cm.fetch(todo)
        except Exception as e:                       # Steam's own servers: retried tomorrow
            log_error("Steam product info failed:", exc=e)
            self.cache["steam_info_fail_t"] = now
            self.save()
            return
        for a in todo:
            kv = got.get(a)
            info[str(a)] = steam_info_entry(kv, now) if kv else {"t": now}
        # their Metascore saves the one-search-per-game backfill
        for g in self.games:
            m = matches.get(g["id"])
            ms = (info.get(str(m["appid"])) or {}).get("metacritic") if m and m.get("appid") else None
            if ms and not m.get("metascore"):
                m["metascore"] = ms
        self.save()
        with self.lock:
            self.version += 1

    def backfill_metascores(self, now: float):
        """One Steam search (by the Steam name) for each game matched without searching, to
        pick up its Metascore. Retried monthly for games Steam has none for."""
        matches, sdata = self.cache["matches"], self.cache["steam"]
        sinfo = self.cache["steam_info"]
        # (Steam's product info carries the Metascore too: a game it answered for has none)
        todo = [m for g in self.games if (m := matches.get(g["id"])) and m.get("appid") and not m.get("metascore")
                and m.get("via") in ("store-id", "applist", "heroic") and now - m.get("ms_t", 0) > NOMATCH_RETRY_SECS
                and (sdata.get(str(m["appid"])) or {}).get("ok") and len(sinfo.get(str(m["appid"])) or {}) <= 1]
        if not todo:
            return

        def one(m):
            name = sdata[str(m["appid"])].get("name") or m["title"]
            for item in self.steam.search(name):
                if item.get("id") == m["appid"]:
                    ms = item.get("metascore")
                    return int(ms) if str(ms or "").isdigit() and int(ms) > 0 else None
            return None
        done = 0
        with ThreadPoolExecutor(SEARCH_WORKERS) as pool:
            futures = {pool.submit(one, m): m for m in todo}
            for fut in as_completed(futures):
                m = futures[fut]
                done += 1
                self.set_progress("metascores", done, len(todo), m["title"])
                try:
                    ms = fut.result()
                except Exception as e:
                    log("Metascore lookup failed:", m["title"], e)
                    continue
                m["ms_t"] = now
                if ms:
                    m["metascore"] = ms
                if done % 50 == 0:
                    self.save()
        self.save()
        with self.lock:
            self.version += 1

    def sync_igdb_map(self, now: float):
        creds = igdb_api.twitch_credentials()
        if not creds:
            return
        igdb = igdb_api.IGDB(*creds)
        imap = self.cache.setdefault("igdb_map", {})
        matches = self.cache["matches"]

        def stale(g):
            e, m = imap.get(g["id"]), matches.get(g["id"]) or {}
            if not e or e.get("appid") != m.get("appid"):
                return True
            return now - e.get("t", 0) > (IGDB_MISS_RETRY_SECS if not e.get("id") else IGDB_REFRESH_SECS)

        todo = [g for g in self.games if not EXTRA_RE.search(g["title"]) and stale(g)]
        if not todo:
            return
        try:
            with_appid = [g for g in todo if (matches.get(g["id"]) or {}).get("appid")]
            for i in range(0, len(with_appid), 400):          # (a Steam ID can have two IGDB rows: headroom under 500)
                batch = with_appid[i:i + 400]
                self.set_progress("igdb", i, len(todo), "Matching on IGDB")
                found = igdb.steam_to_igdb([matches[g["id"]]["appid"] for g in batch])
                for g in batch:
                    a = matches[g["id"]]["appid"]
                    imap[g["id"]] = {"id": found.get(a), "appid": a, "t": now}
            rest = [g for g in todo if g not in with_appid]
            for k in range(0, len(rest), 50):                   # 10 name searches a request
                chunk = rest[k:k + 50]
                self.set_progress("igdb", len(with_appid) + k, len(todo), "Searching IGDB by name")
                found = igdb.search_names([g["title"] for g in chunk])
                for g in chunk:
                    r = found.get(g["title"])
                    imap[g["id"]] = {"id": r[0] if r else None, "appid": None, "t": now,
                                     "name": r[1] if r else "", "score": r[2] if r else 0}
            # Steam pages for games Steam search missed, from IGDB's own links
            want = {imap[g["id"]]["id"]: g for g in rest
                    if imap[g["id"]]["id"] and not (matches.get(g["id"]) or {}).get("override")}
            ids = list(want)
            for i in range(0, len(ids), 400):
                for gid_igdb, appid in igdb.igdb_to_steam(ids[i:i + 400]).items():
                    g = want[gid_igdb]
                    m = matches.setdefault(g["id"], {"title": g["title"]})
                    m.update({"appid": appid, "name": imap[g["id"]]["name"], "score": imap[g["id"]]["score"], "via": "igdb"})
                    imap[g["id"]]["appid"] = appid
                    log("IGDB linked", g["title"], "to Steam app", appid)
        except Exception as e:   # optional source: keep what we have, try again next sync
            log("IGDB matching failed:", repr(e))
        self.save()

    def sync_igdb_details(self, now: float):
        creds = igdb_api.twitch_credentials()
        if not creds:
            return
        imap, details = self.cache.get("igdb_map", {}), self.cache.setdefault("igdb", {})
        ids = sorted({e["id"] for e in imap.values() if e.get("id")})
        stale = [i for i in ids if str(i) not in details
                 or now - details[str(i)].get("t", 0) > IGDB_REFRESH_SECS]
        if not stale:
            return
        igdb = igdb_api.IGDB(*creds)
        try:
            for i in range(0, len(stale), 500):
                batch = stale[i:i + 500]
                self.set_progress("igdb", i, len(stale), "Fetching IGDB details")
                got = igdb.details(batch)
                for gid_igdb in batch:
                    details[str(gid_igdb)] = {**got.get(gid_igdb, {"id": gid_igdb, "missing": True}), "t": now}
                self.save()
        except Exception as e:
            log("IGDB details failed:", repr(e))
        self.save()
        with self.lock:
            self.version += 1

    def worker(self):
        while True:
            try:
                self.sync()
            except Exception as e:  # never let the thread die
                log_error("sync crashed:", repr(e), exc=e)
                self.set_progress("error", message=str(e))
            self.wake.wait()
            self.wake.clear()

    # -- API view
    def game_view(self, g: dict) -> dict:
        m = self.cache["matches"].get(g["id"]) or {}
        out = dict(g)
        appid = m.get("appid")
        out.update({"appid": appid, "steam_name": m.get("name", ""), "match_score": m.get("score"),
                    "metascore": m.get("metascore"), "override": bool(m.get("override")),
                    "matched": g["id"] in self.cache["matches"]})
        s = self.cache["steam"].get(str(appid)) if appid else None
        tags_map = self.cache["tags"]
        if s and s.get("ok"):
            names = [tags_map.get(str(t)) for t in s.get("tagids", [])]
            names = [n for n in names if n]
            pct, cnt = s.get("percent"), s.get("count") or 0
            out.update({
                "percent": pct, "reviews": cnt, "label": s.get("label", ""),
                "rating": round(matching.weighted_rating(pct, cnt), 1) if pct is not None and cnt else None,
                "genres": [n for n in names if n in GENRE_SET][:8],
                "tags": names[:12], "desc": s.get("desc", ""), "devs": s.get("devs", []),
                "year": s.get("year"),
            })
            if not out["steam_name"]:
                out["steam_name"] = s.get("name", "")
        sid = g.get("steam_appid") or appid
        si = self.cache["steam_info"].get(str(sid)) if sid else None
        if si:
            out.update({"steam_size": si.get("disk"), "deck": si.get("deck"), "controller": si.get("controller")})
        ig = self._add_igdb(g, out)
        self._pick_critic(out, m.get("critic"), ig)
        out["via"] = m.get("via")
        out["extra"] = bool(EXTRA_RE.search(g["title"]))
        if not out.get("art") and appid:
            out["art"] = f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid}/library_600x900.jpg"
        out.setdefault("genres", [])
        out.setdefault("tags", [])
        return out

    def _add_igdb(self, g: dict, out: dict):
        """IGDB data for one game: fills gaps only, Steam stays first."""
        e = self.cache.get("igdb_map", {}).get(g["id"]) or {}
        ig = self.cache.get("igdb", {}).get(str(e.get("id"))) if e.get("id") else None
        if not ig or ig.get("missing"):
            return None
        idx = getattr(self, "_igdb_index", {})
        mine = lambda ids: [x for i in ids for x in idx.get("by_id", {}).get(i, []) if x != g["id"]]
        out["igdb"] = {
            "name": ig.get("name"), "user": ig.get("user"), "user_n": ig.get("user_n"),
            "critic": ig.get("critic"), "critic_n": ig.get("critic_n"), "mp": ig.get("mp") or {},
            "series": ig.get("series") or [],
            "same_series": sorted({x for s_ in ig.get("series") or [] for x in idx.get("by_series", {}).get(s_, []) if x != g["id"]}),
            "similar": mine(ig.get("similar") or [])[:8],
        }
        out["modes"] = ig.get("modes") or []
        out["persp"] = ig.get("persp") or []
        sane = lambda v: v if v and v < 900 else None   # 999h-style placeholders (also in data saved earlier)
        if sane(ig.get("main")) or sane(ig.get("extra")) or sane(ig.get("comp")):
            out["length"] = {"main": sane(ig.get("main")), "extra": sane(ig.get("extra")), "comp": sane(ig.get("comp")), "src": "igdb"}
        # games without Steam data: fill the blanks from IGDB
        if not out.get("desc"):
            out["desc"] = ig.get("summary", "")
        if not out.get("year"):
            out["year"] = ig.get("year")
        if not out.get("devs"):
            out["devs"] = ig.get("devs") or []
        if not out.get("genres"):
            out["genres"] = [IGDB_GENRES[x] for x in (ig.get("genres") or []) + (ig.get("themes") or []) if x in IGDB_GENRES][:8]
            out["tags"] = list(dict.fromkeys(out["genres"] + (ig.get("themes") or [])))[:12]
        if not out.get("art") and ig.get("cover") and not out.get("appid"):   # Steam's art first
            out["art"] = ig["cover"]
        return ig

    @staticmethod
    def _pick_critic(out: dict, wd: dict | None, ig: dict | None):
        """Choose the critic score (IGDB vs Wikidata's OpenCritic/Metacritic) and fill the
        Critic score sort and, for games without Steam reviews, the main rating.

        IGDB wins unless its score is thin (under IGDB_MIN_CRITICS reviews) or Wikidata's
        is backed by more reviews. A Metascore still comes first for the Critic score sort.
        """
        ig_c = {"score": ig["critic"], "by": "IGDB", "n": ig.get("critic_n") or 0} if ig and ig.get("critic") else None
        wd_c = {"score": wd["score"], "by": wd["by"], "n": wd.get("n")} if wd else None
        ig_ok = bool(ig_c) and ig_c["n"] >= IGDB_MIN_CRITICS
        if ig_ok and not (wd_c and (wd_c["n"] or 0) > ig_c["n"]):
            best = ig_c
        else:
            best = wd_c
        if best:
            out["critic"], out["critic_by"], out["critic_n"] = best["score"], best["by"], best["n"]
        if out.get("metascore"):
            out["critic_score"], out["critic_src"] = out["metascore"], "Metascore"
        elif best:
            out["critic_score"] = best["score"]
            out["critic_src"] = best["by"] + (f" · {best['n']} reviews" if best["n"] else "")
        if out.get("rating") is None and out.get("percent") is None:   # no Steam reviews
            if best:
                out["rating"], out["rating_src"] = float(best["score"]), "critic"
            elif ig and ig.get("user") and (ig.get("user_n") or 0) >= IGDB_MIN_USERS:
                out["rating"], out["rating_src"] = float(ig["user"]), "igdb-user"

    def rematch_unmatched(self) -> int:
        """Look for every game without a Steam page again now (Steam search, Wikidata, IGDB),
        instead of waiting for the monthly retry. Editors and hand-set matches are left alone."""
        ov = self.overrides()
        n = 0
        with self.lock:
            matches, imap = self.cache["matches"], self.cache.get("igdb_map", {})
            for g in self.games:
                m = matches.get(g["id"])
                if g["id"] in ov or EXTRA_RE.search(g["title"]) or (m and m.get("appid")):
                    continue
                if m:
                    m["t"] = 0
                    m["wd_t"] = 0
                imap.pop(g["id"], None)
                n += 1
            self.version += 1
        if n:
            log("re-matching", n, "unmatched games")
            self.wake.set()
        return n

    def match_candidates(self, query: str, title: str = "") -> list[dict]:
        """Steam pages a user can pick for a game: Steam's store search, IGDB's games that list
        a Steam page (finds delisted games and other names), or a typed Steam app ID.
        Name results are ranked by how well they match the game's title and the search."""
        query = query.strip()
        out, seen = [], set()

        def add(appid, name, src, year=None):
            if appid and appid not in seen:
                seen.add(appid)
                out.append({"appid": int(appid), "name": name, "src": src, "year": year})
        if query.isdigit():                       # a Steam app ID
            try:
                for it in self.steam.items([int(query)]):
                    if it.get("success") == 1 or it.get("name"):
                        rel = (it.get("release") or {}).get("steam_release_date")
                        add(int(query), it.get("name") or f"app {query}", "Steam app ID", time.gmtime(int(rel)).tm_year if rel else None)
            except Exception as e:
                log("app ID lookup failed:", query, repr(e))
            return out
        if not query:
            return out
        try:
            for it in self.steam.search(query)[:8]:
                add(it.get("id"), it.get("name", ""), "Steam")
        except Exception as e:
            log("Steam search failed:", repr(e))
        creds = igdb_api.twitch_credentials()
        if creds:
            try:
                igdb = igdb_api.IGDB(*creds)
                safe = query.replace('"', " ")
                rows = igdb.query("games", f'search "{safe}"; fields id,name,first_release_date; limit 15;')
                steam = igdb.igdb_to_steam([r["id"] for r in rows])
                for r in rows:
                    rel = r.get("first_release_date")
                    add(steam.get(r["id"]), r.get("name", ""), "IGDB", time.gmtime(rel).tm_year if rel else None)
            except Exception as e:
                log("IGDB search failed:", repr(e))
        wanted = [q for q in [title, query, *matching.search_queries(title or query)] if q]
        out.sort(key=lambda x: -max(matching.similarity(w, x["name"]) for w in wanted))   # stable: ties keep source order
        return out[:15]

    def videos_for(self, gid: str) -> list[dict]:
        """Videos to show for one game: Steam's store videos (main trailer first), then
        IGDB's YouTube "gameplay" videos, then (only if Steam has none) IGDB's other videos."""
        now = time.time()
        g = next((x for x in self.games if x["id"] == gid), None)
        if not g:
            return []
        m = self.cache["matches"].get(gid) or {}
        out = []
        appid = m.get("appid")
        if appid:
            vc = self.cache.setdefault("videos", {})
            e = vc.get(str(appid))
            s = self.cache["steam"].get(str(appid)) or {}
            if "movies" in s:                       # came with the reviews: no request of its own
                e = {"movies": s["movies"]}
            elif not e or now - e.get("t", 0) > IGDB_REFRESH_SECS:
                try:
                    j = self.steam.get("https://store.steampowered.com/api/appdetails",
                                       {"appids": appid, "filters": "movies"})
                    movies = ((j.get(str(appid)) or {}).get("data") or {}).get("movies") or []
                    e = {"t": now, "movies": [{"name": mv.get("name", "Trailer"), "thumb": mv.get("thumbnail"),
                                               "hls": mv.get("hls_h264"), "highlight": bool(mv.get("highlight"))}
                                              for mv in movies if mv.get("hls_h264")]}
                    vc[str(appid)] = e
                    self.save()
                except Exception as ex:
                    log("Steam videos failed:", appid, repr(ex))
                    e = e or {"movies": []}
            for mv in sorted(e.get("movies", []), key=lambda mv: not mv["highlight"]):
                out.append({"src": "steam", "name": mv["name"], "thumb": mv["thumb"], "url": mv["hls"]})
        gid_igdb = (self.cache.get("igdb_map", {}).get(gid) or {}).get("id")
        if gid_igdb and igdb_api.twitch_credentials():
            det = self.cache.setdefault("igdb", {}).setdefault(str(gid_igdb), {"id": gid_igdb})
            if "videos" not in det:   # details saved before videos were fetched
                try:
                    det["videos"] = igdb_api.IGDB(*igdb_api.twitch_credentials()).videos(gid_igdb)
                    self.save()
                except Exception as ex:
                    log("IGDB videos failed:", gid_igdb, repr(ex))
            yt = det.get("videos") or []
            gameplay = [v for v in yt if re.search(r"gameplay|walkthrough|let'?s play", v["name"], re.I)]
            others = [v for v in yt if v not in gameplay] if not out else []
            for v in gameplay + others:
                out.append({"src": "youtube", "name": v["name"], "id": v["id"],
                            "thumb": f"https://i.ytimg.com/vi/{v['id']}/hqdefault.jpg"})
        return out[:10]

    def _build_igdb_index(self):
        """Which library games each IGDB ID and series belongs to (for "similar"/"same series")."""
        imap, det = self.cache.get("igdb_map", {}), self.cache.get("igdb", {})
        by_id, by_series = {}, {}
        for g in self.games:
            i = (imap.get(g["id"]) or {}).get("id")
            if not i:
                continue
            by_id.setdefault(i, []).append(g["id"])
            for s_ in (det.get(str(i)) or {}).get("series") or []:
                by_series.setdefault(s_, []).append(g["id"])
        self._igdb_index = {"by_id": by_id, "by_series": by_series}

    def snapshot(self) -> dict:
        self._build_igdb_index()
        with self.lock:
            return {
                "version": self.version,
                "progress": dict(self.progress),
                "heroic_dir": str(self.heroic) if self.heroic else None,
                "steam_deck": STEAM_DECK,
                "app_version": APP_VERSION,
                "desktop_layout": DESKTOP_LAYOUT,
                "lengths": bool(igdb_api.twitch_credentials()),   # IGDB data (lengths, play styles…) only with a Twitch key
                "games": [self.game_view(g) for g in self.games],
            }


def steam_info_entry(kv: dict, now: float) -> dict:
    """What we keep from one app's product info."""
    common = kv.get("common") if isinstance(kv.get("common"), dict) else {}
    size = steam_cm.install_size(kv) or {}
    deck = common.get("steam_deck_compatibility") if isinstance(common.get("steam_deck_compatibility"), dict) else {}
    ms = str(common.get("metacritic_score") or "")
    out = {"t": now, "disk": size.get("disk"), "download": size.get("download"),
           "deck": int(deck["category"]) if str(deck.get("category", "")).isdigit() else None,
           "controller": common.get("controller_support") or None,
           "metacritic": int(ms) if ms.isdigit() and int(ms) > 0 else None}
    return {k: v for k, v in out.items() if v is not None}
