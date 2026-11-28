"""Browser tests for the interface (list, sorting, score tiles, filters, menus, error logging).

They run the real page in headless Chromium via Playwright, against the fixture library.
Skipped when Playwright or its browser isn't installed. To run them:

    python -m venv data/.test/venv && data/.test/venv/bin/pip install playwright
    PLAYWRIGHT_BROWSERS_PATH=data/.test/pw data/.test/venv/bin/playwright install chromium-headless-shell
    PLAYWRIGHT_BROWSERS_PATH=data/.test/pw data/.test/venv/bin/python -m unittest discover tests
"""
import json
import logging
import os
import time
import unittest
from unittest import mock
from pathlib import Path

from helpers import Sandbox, Server, synced_cache, cfg, logs, util, library, matching, steam_api, wikidata, igdb_api, heroic_ctl, ops, health, app_state, server  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
if (ROOT / "data/.test/pw").is_dir():   # the local test setup; elsewhere (CI) Playwright's default location
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(ROOT / "data/.test/pw"))
try:
    from playwright.sync_api import sync_playwright
    _pw = sync_playwright().start()
    _browser = _pw.chromium.launch(args=["--no-sandbox"])
except Exception as e:   # not installed, or no browser
    _browser, SKIP = None, f"Playwright not available ({type(e).__name__})"
else:
    SKIP = None


def tearDownModule():
    if _browser:
        _browser.close()
        _pw.stop()


@unittest.skipIf(SKIP, SKIP or "")
class Interface(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sb = Sandbox(synced_cache()).__enter__()
        cls.state = cls.sb.state()
        cls.state.reload_library()
        cls.state.set_progress("done")
        cls.srv = Server(cls.state)
        cls.logfile = logs.setup_logging(cfg.LOG_DIR)

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()
        for hd in [hd for hd in logs.logger.handlers if isinstance(hd, logging.FileHandler)]:
            logs.logger.removeHandler(hd)
            hd.close()
        cls.sb.__exit__(None, None, None)

    def setUp(self):
        self.page = _browser.new_page(viewport={"width": 1280, "height": 800})
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.add_init_script("localStorage.clear()")
        self.page.goto(self.srv.url + "/")
        self.page.wait_for_function("S.games.length > 0", timeout=10000)
        self.ev = self.page.evaluate
        self.ev("S.modal && closeModal()")

    def tearDown(self):
        self.page.close()
        self.assertEqual(self.errors, [], "no errors in the page")

    def rows(self):
        return self.ev("[...document.querySelectorAll('.row .name')].map(n => n.textContent)")

    def test_list_sorted_by_rating(self):
        self.assertEqual(self.rows(), ["Alpha Quest", "Gamma Online", "Bravo Racer", "Unreal Editor"])

    def test_first_tile_always_matches_the_list(self):
        for i in range(len(self.ev("SORTS"))):
            self.ev(f"setSort({i})")
            for title in ("Alpha Quest", "Bravo Racer", "Gamma Online"):
                self.ev(f"select(S.view.findIndex(g => g.title === {title!r}), true)")
                row = self.ev("document.querySelector('.row.sel .score .pct').textContent")
                tile = self.ev("document.querySelector('#detail .tiles div.cur b').textContent")
                self.assertEqual(row, tile, f"sort {i}, {title}")

    def test_sort_by_install_size(self):
        self.ev("""S.games.forEach(g => { if (g.title === 'Bravo Racer') Object.assign(g, {installed: true, size: 750 * 1024 ** 2});
                                     if (g.title === 'Alpha Quest') Object.assign(g, {installed: true, size: 41.92 * 1024 ** 3}); });
                   setSort(SORTS.findIndex(s => s.key === 'size'))""")
        self.assertEqual(self.rows()[:2], ["Alpha Quest", "Bravo Racer"], "biggest first, games not installed last")
        self.assertEqual(self.ev("[...document.querySelectorAll('.row .score .pct')].slice(0, 3).map(p => p.textContent)"),
                         ["41.9 GB", "750 MB", "—"])
        self.ev("setSort(0)")

    def test_steam_deck_badge_and_filters(self):
        self.ev("""S.games.forEach(g => Object.assign(g, {deck: {'Alpha Quest': 3, 'Bravo Racer': 2, 'Gamma Online': 1}[g.title],
                   controller: {'Alpha Quest': 'full', 'Bravo Racer': 'partial'}[g.title]})); rowCache.clear(); buildView()""")
        marks = self.ev("Object.fromEntries([...document.querySelectorAll('.row')].map(r => [r.querySelector('.name').textContent, r.querySelector('.deck')?.title || '']))")
        self.assertEqual(marks, {"Alpha Quest": "Steam Deck: Verified", "Bravo Racer": "Steam Deck: Playable",
                                 "Gamma Online": "Steam Deck: Unsupported", "Unreal Editor": ""})
        self.ev("select(S.view.findIndex(g => g.title === 'Alpha Quest'), true)")
        self.assertIn("Steam Deck Verified · Full controller support", self.ev("document.querySelector('#detail .state').textContent"))
        self.ev("openMenu()")
        deck = "S.modal.items().findIndex(i => i.label === 'Steam Deck')"
        self.ev(f"S.modal.sel = {deck}; input('right')")                     # Any -> Verified
        self.assertEqual(self.rows(), ["Alpha Quest"])
        self.ev("input('right')")                                             # -> Playable or better
        self.assertEqual(sorted(self.rows()), ["Alpha Quest", "Bravo Racer"])
        self.ev("input('right')")                                             # -> Hide unsupported (unknown stays)
        self.assertEqual(sorted(self.rows()), ["Alpha Quest", "Bravo Racer", "Unreal Editor"])
        self.assertIn("Deck: no unsupported", self.ev("$('chipFilters').textContent"))
        self.ev("input('right')")                                             # -> Any
        pad = "S.modal.items().findIndex(i => i.label === 'Controller support')"
        self.ev(f"S.modal.sel = {pad}; input('right')")                       # Full
        self.assertEqual(self.rows(), ["Alpha Quest"])
        self.ev("input('right')")                                             # Full or partial
        self.assertEqual(sorted(self.rows()), ["Alpha Quest", "Bravo Racer"])
        self.ev("input('right'); closeModal()")
        self.assertEqual(len(self.rows()), 4)

    def test_tiles_show_each_score_once_with_counts(self):
        self.ev("setSort(0); select(S.view.findIndex(g => g.title === 'Alpha Quest'), true)")
        tiles = self.ev("[...document.querySelectorAll('#detail .tiles div')].map(d => d.innerText.replace(/\\n/g, ' / '))")
        self.assertEqual(tiles[1], "95% / Steam · 20k reviews")
        self.assertIn("85 / Metascore", tiles)
        self.ev("select(S.view.findIndex(g => g.title === 'Gamma Online'), true)")
        tiles = self.ev("[...document.querySelectorAll('#detail .tiles div')].map(d => d.innerText.replace(/\\n/g, ' / '))")
        self.assertEqual(tiles[0], "81 / Rating · OpenCritic · 40 reviews")
        self.assertEqual(sum("81" in t.split(" / ")[0] for t in tiles), 1, "the critic score isn't shown twice")

    def test_filters(self):
        self.ev("S.installedOnly = true; buildView()")
        self.assertEqual(self.rows(), ["Alpha Quest"])
        self.ev("S.installedOnly = false; S.genre = 'Racing'; buildView()")
        self.assertEqual(self.rows(), ["Bravo Racer"])

    def test_menu_and_genre_picker(self):
        self.ev("input('start')")
        labels = self.ev("S.modal.items().map(i => i.label)")
        for want in ("Installed only", "Settings…", "Quit"):
            self.assertIn(want, labels)
        for gone in ("Sort by", "Order", "Trailer sound", "Controller test", "Search…", "Re-fetch all ratings"):
            self.assertNotIn(gone, labels)
        self.ev("input('b')")
        self.assertFalse(self.ev("!!S.modal"))
        self.ev("input('b')")                                   # B: genre picker
        self.assertEqual(self.ev("S.modal.kind"), "grid")
        self.ev("input('b')")
        self.assertFalse(self.ev("!!S.modal"))

    def test_settings_page_enters_and_saves_twitch_credentials(self):
        from unittest import mock
        self.ev("S.steamDeck = false; input('start')")
        self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'Settings…'); input('a')")
        self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
        labels = lambda: self.ev("S.modal.items().map(i => i.label)")
        self.assertNotIn("Test IGDB connection", labels(), "nothing to test without a key")
        for label, value in [("Twitch client ID", "abcdefghij0123456789"), ("Twitch client secret", "s3cr3tvalue0123456789xyz")]:
            self.ev(f"S.modal.sel = S.modal.items().findIndex(i => i.label === {label!r}); input('a')")
            self.page.wait_for_selector("#promptInput:focus")
            self.page.keyboard.type(value)
            self.page.keyboard.press("Enter")
            self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
        self.assertEqual(self.ev("S.modal.items().find(i => i.label === 'Twitch client secret').value"), "•" * 10 + " (new)")
        with mock.patch.object(igdb_api.IGDB, "_get_token", lambda self_: None):
            self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'Save and check with Twitch'); input('a')")
            self.page.wait_for_function("!S.modal")
        self.ev("openSettings()")
        self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
        self.assertEqual(self.ev("S.modal.items().find(i => i.label === 'Twitch client ID').value"), "abcd…789")
        self.assertIn("Test IGDB connection", labels())
        self.assertNotIn("s3cr3t", self.page.content())
        self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'Remove credentials'); input('a')")
        self.page.wait_for_function("S.modal && S.modal.items().find(i => i.label === 'Twitch client ID').value === 'Not set'")

    def test_y_searches_with_the_on_screen_keyboard_on_a_deck(self):
        self.ev("S.steamDeck = true; input('y')")
        self.assertEqual(self.ev("S.modal.kind"), "keyboard")
        # type "br" with the D-pad and A: 'b' is row 4 col 4, 'r' is row 2 col 3
        for a in ["down", "down", "right", "right", "right", "right", "a",        # row 1 -> 3, col 0 -> 4: 'b'
                  "up", "up", "left", "a"]:                                      # row 1, col 3: 'r'
            self.ev(f"input({a!r})")
        self.assertEqual(self.ev("S.modal.value"), "br")
        self.assertEqual(self.rows(), ["Bravo Racer"], "results update while typing")
        self.ev("input('y'); input('x')")                         # space then delete
        self.assertEqual(self.ev("S.modal.value"), "br")
        self.ev("input('b')")                                     # cancel restores the old search
        self.assertFalse(self.ev("!!S.modal"))
        self.assertEqual(len(self.rows()), 4)
        self.ev("input('y')")
        self.page.keyboard.type("alpha")                          # a physical keyboard types too
        self.page.keyboard.press("Enter")
        self.assertFalse(self.ev("!!S.modal"))
        self.assertEqual(self.rows(), ["Alpha Quest"])

    def test_y_focuses_the_search_box_on_a_pc(self):
        self.ev("S.steamDeck = false; input('y')")
        self.assertFalse(self.ev("!!S.modal"))
        self.assertTrue(self.ev("document.activeElement === els.search"))

    def test_settings_on_a_deck_use_the_on_screen_keyboard(self):
        self.ev("S.steamDeck = true; openSettings()")
        self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
        self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'Twitch client secret'); input('a')")
        self.assertEqual(self.ev("S.modal.kind"), "keyboard")
        self.page.keyboard.type("abc")
        self.assertIn("•••", self.ev("document.querySelector('.kbfield').textContent"))
        self.assertNotIn("abc", self.ev("document.querySelector('.kbfield').textContent"))
        self.ev("input('start')")                                 # Menu: done -> back to settings
        self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
        self.ev("settingsDraft.client_secret = ''; closeModal()")

    def clipboard(self, text):
        """What the app window's clipboard bridge hands back on Paste."""
        self.ev(f"window.shell = {{ ...(window.shell || {{}}), readClipboard: async () => {json.dumps(text)} }}")

    def test_paste_and_reveal_a_key_on_the_deck_keyboard(self):
        self.ev("S.steamDeck = true; settingsDraft.client_secret = ''; openSettings()")
        self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
        self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'Twitch client secret'); input('a')")
        self.assertEqual(self.ev("S.modal.kind"), "keyboard")
        self.assertIn("Paste", self.ev("kbRows(S.modal).at(-1)"))
        self.assertIn("Show", self.ev("kbRows(S.modal).at(-1)"), "a secret can be shown")
        self.clipboard("  s3cr3t KEY\n0123 \n")
        self.ev("input('rb')")                                   # RB: paste
        self.page.wait_for_function("S.modal.value === 's3cr3tKEY0123'")   # spaces and line breaks dropped
        self.assertEqual(self.ev("document.querySelector('.kbfield').textContent"), "•" * 13)
        self.ev("input('select')")                               # View: show it
        self.assertEqual(self.ev("document.querySelector('.kbfield').textContent"), "s3cr3tKEY0123")
        self.assertIn("Hide", self.ev("kbRows(S.modal).at(-1)"))
        self.ev("input('select')")
        self.assertNotIn("s3cr3t", self.ev("document.querySelector('.kbfield').textContent"))
        self.ev("input('start')")                                # done: back in settings with the draft
        self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
        self.assertEqual(self.ev("settingsDraft.client_secret"), "s3cr3tKEY0123")
        self.ev("settingsDraft.client_secret = ''; closeModal(); S.steamDeck = false")

    def test_deck_keyboard_with_steams_desktop_layout(self):
        """Steam's Desktop layout sends keys: D-pad = arrows, A = Enter, RB = Alt."""
        self.ev("S.steamDeck = true; settingsDraft.client_secret = ''; openSettings()")
        self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
        self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'Twitch client secret'); input('a')")
        kb = self.page.keyboard
        for k in ["ArrowDown"] * 4 + ["ArrowRight"] * 3:             # to the bottom row's Paste key
            kb.press(k)
        self.assertEqual(self.ev("kbKey(S.modal)"), "Paste")
        self.clipboard("KEY123\n")
        kb.press("Enter")                                            # A: presses Paste, doesn't close
        self.page.wait_for_function("S.modal && S.modal.value === 'KEY123'")
        self.assertEqual(self.ev("S.modal.kind"), "keyboard")
        self.clipboard("456")
        kb.press("Alt")                                              # RB: paste
        self.page.wait_for_function("S.modal.value === 'KEY123456'")
        kb.press("ArrowRight")                                       # Show
        kb.press("Enter")
        self.assertEqual(self.ev("document.querySelector('.kbfield').textContent"), "KEY123456")
        kb.press("ArrowRight")                                       # Done
        kb.press("Enter")
        self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
        self.assertEqual(self.ev("settingsDraft.client_secret"), "KEY123456")
        self.ev("settingsDraft.client_secret = ''; closeModal(); S.steamDeck = false")

    def test_paste_into_the_search_keyboard_keeps_spaces_and_empty_clipboard_says_so(self):
        self.ev("S.steamDeck = true; input('y')")
        self.clipboard("  Bravo \n Racer ")
        self.ev("input('rb')")
        self.page.wait_for_function("S.modal.value === 'Bravo Racer'")
        self.assertEqual(self.ev("S.query"), "Bravo Racer", "the list filters as with typing")
        self.assertNotIn("Show", self.ev("kbRows(S.modal).at(-1)"), "nothing to hide in a search")
        self.clipboard("")
        self.ev("input('rb')")
        self.page.wait_for_function("$('toast').textContent.startsWith('Nothing to paste')")
        self.ev("input('b'); S.steamDeck = false")

    def test_paste_and_reveal_in_the_pc_text_box(self):
        self.ev("S.steamDeck = false; settingsDraft.steam_key = ''; openSettings()")
        self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
        self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'Steam Web API key'); input('a')")
        self.assertEqual(self.ev("S.modal.kind"), "prompt")
        self.assertEqual(self.ev("$('promptInput').type"), "password")
        self.clipboard("0123456789ABCDEF 0123456789ABCDEF\n")
        self.page.click("[data-act=paste]")
        self.page.wait_for_function("$('promptInput').value === '0123456789ABCDEF0123456789ABCDEF'")
        self.page.click("[data-act=reveal]")
        self.assertEqual(self.ev("$('promptInput').type"), "text")
        self.assertEqual(self.ev("$('promptInput').value"), "0123456789ABCDEF0123456789ABCDEF", "showing keeps what was entered")
        self.ev("input('select')")
        self.assertEqual(self.ev("$('promptInput').type"), "password")
        # Ctrl+V: a paste event, tidied the same way, replacing the selection
        self.ev("""(() => { const i = $('promptInput'); i.select(); const dt = new DataTransfer(); dt.setData('text', ' NEW key '); 
                   i.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true })); })()""")
        self.assertEqual(self.ev("$('promptInput').value"), "NEWkey")
        self.ev("input('b'); settingsDraft.steam_key = ''; S.modal && closeModal()")

    def test_pick_a_steam_match_for_an_unmatched_game(self):
        saved = json.loads(json.dumps(self.state.cache["matches"]["legendary:gamma"]))
        self.addCleanup(lambda: self.state.cache["matches"].__setitem__("legendary:gamma", saved))
        self.ev("S.steamDeck = false; select(S.view.findIndex(g => g.title === 'Gamma Online'), true); input('start')")
        item = self.ev("S.modal.items().find(i => i.label.startsWith('Steam match for'))")
        self.assertEqual((item["label"], item["value"]), ("Steam match for “Gamma Online”…", "none"))
        self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label.startsWith('Steam match for')); input('a')")
        self.page.wait_for_selector("#promptInput:focus")
        self.page.fill("#promptInput", "Alpha")
        self.page.keyboard.press("Enter")
        self.page.wait_for_function("S.modal && S.modal.items && S.modal.items().some(i => i.label === 'Alpha Quest')")
        self.assertEqual(self.ev("S.modal.items().find(i => i.label === 'Alpha Quest').value"), "Steam · app 100")
        self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'Alpha Quest'); input('a')")
        self.page.wait_for_function("!S.modal")
        deadline = time.time() + 5
        while not cfg.OVERRIDES_FILE.exists() and time.time() < deadline:
            time.sleep(0.1)
        self.assertEqual(json.loads(cfg.OVERRIDES_FILE.read_text())["legendary:gamma"], 100)
        cfg.OVERRIDES_FILE.unlink()

    def test_trailer_keeps_playing_when_the_list_reloads(self):
        self.ev("select(S.view.findIndex(g => g.title === 'Alpha Quest'), true)")
        self.page.wait_for_function("document.querySelector('#vbox video')", timeout=5000)
        self.ev("window.__v = document.querySelector('#vbox video'); document.querySelector('#detail').scrollTop = 40")
        self.ev("S.version = -1"); self.ev("loadGames()")              # what a sync does every few seconds
        self.page.wait_for_timeout(300)
        self.assertTrue(self.ev("document.querySelector('#vbox video') === window.__v && document.contains(window.__v)"),
                        "same video element, not restarted")
        self.ev("select(S.view.findIndex(g => g.title === 'Bravo Racer'), true)")
        self.assertFalse(self.ev("document.contains(window.__v)"), "another game: its own trailer")

    def test_match_search_shows_it_is_searching_and_can_be_cancelled(self):
        held = []                                          # searches waiting for an answer
        self.page.route("**/api/match-search", lambda route: held.append(route))
        answer = {"ok": True, "results": [{"appid": 4242, "name": "Gamma Online", "year": 2021, "src": "steam"}]}
        g = "S.games.find(x => x.title === 'Gamma Online')"
        self.ev(f"void matchResults({g}, 'gamma')")
        self.assertEqual(self.ev("S.modal.title"), "Steam match for Gamma Online", "the window opens straight away")
        self.assertIn("Searching Steam for “gamma”…", self.ev("$('modal').innerText"))
        self.assertTrue(self.ev("!!document.querySelector('#modal .opt.loading')"))
        self.page.wait_for_timeout(200)                    # let the request reach the route
        held.pop().fulfill(json=answer)
        self.page.wait_for_function("S.modal && S.modal.items()[0].label === 'Gamma Online'")
        self.assertFalse(self.ev("!!document.querySelector('#modal .opt.loading')"))
        self.assertEqual(self.ev("S.modal.items()[S.modal.sel].label"), "Gamma Online")
        self.ev("input('b')")
        # cancelled while searching: the late answer doesn't pop up
        self.ev(f"void matchResults({g}, 'gamma')")
        self.ev("input('b')")
        self.assertFalse(self.ev("!!S.modal"))
        self.page.wait_for_timeout(200)
        held.pop().fulfill(json=answer)
        self.page.wait_for_timeout(500)
        self.assertFalse(self.ev("!!S.modal"), "stays closed")
        self.page.unroute("**/api/match-search")

    def test_menu_offers_matching_unmatched_games(self):
        self.ev("input('start')")
        label = self.ev("S.modal.items().find(i => i.label.startsWith('Match unmatched'))?.label")
        self.assertEqual(label, "Match unmatched games (1)")
        self.ev("input('b')")

    def test_battery_in_the_header(self):
        self.ev("showBattery({percent: 23, charging: false, status: 'Discharging'})")
        self.assertEqual(self.ev("$('batteryText').textContent"), "23%")
        self.assertFalse(self.ev("$('battery').hidden"))
        self.ev("showBattery({percent: 15, charging: false})")
        self.assertTrue(self.ev("$('battery').classList.contains('low')"))
        self.ev("showBattery({percent: 15, charging: true})")
        self.assertEqual(self.ev("$('batteryText').textContent"), "⚡15%")
        self.assertFalse(self.ev("$('battery').classList.contains('low')"), "not red while charging")
        self.ev("showBattery(null)")
        self.assertTrue(self.ev("$('battery').hidden"), "no battery: hidden")

    def test_wrap_around_at_the_ends_only_on_a_fresh_press(self):
        last = self.ev("S.view.length - 1")
        self.ev("select(0, true); input('up')")
        self.assertEqual(self.ev("S.sel"), last)
        self.ev("input('down')")
        self.assertEqual(self.ev("S.sel"), 0)
        self.ev("input('up', true)")                       # held: stops at the top
        self.assertEqual(self.ev("S.sel"), 0)
        self.ev(f"select({last}, true); input('down', true)")
        self.assertEqual(self.ev("S.sel"), last)

    def test_hold_lt_rt_jumps_to_top_and_bottom(self):
        page = _browser.new_page(viewport={"width": 1280, "height": 800})
        page.add_init_script("""
            window.__pad = { buttons: Array.from({ length: 17 }, () => ({ pressed: false, value: 0 })),
                             axes: [0, 0, 0, 0], connected: true, id: 'test pad', mapping: 'standard' };
            navigator.getGamepads = () => [window.__pad];
            Document.prototype.hasFocus = () => true;
            localStorage.clear();
        """)
        page.goto(self.srv.url + "/")
        page.wait_for_function("S.games.length > 0")
        ev = page.evaluate
        ev("S.modal && closeModal(); pageSize = () => 1; select(0, true)")    # 4 games: page by one to see it
        press = lambda i, ms: (ev(f"__pad.buttons[{i}].pressed = true"), page.wait_for_timeout(ms),
                               ev(f"__pad.buttons[{i}].pressed = false"), page.wait_for_timeout(120))
        press(7, 150)                                       # tap RT: one page
        self.assertEqual(ev("S.sel"), 1)
        press(7, 800)                                       # hold RT: bottom (once, not repeated paging)
        self.assertEqual(ev("S.sel"), ev("S.view.length - 1"))
        press(6, 800)                                       # hold LT: top
        self.assertEqual(ev("S.sel"), 0)
        ev("openMenu()")                                    # in a list: hold RT = last item
        press(7, 800)
        self.assertEqual(ev("S.modal.sel"), ev("S.modal.items().length - 1"))
        page.close()

    def test_queued_jobs_show_on_rows_and_can_be_cancelled(self):
        jobs = [{"id": "legendary:beta", "kind": "install", "state": "running", "position": 1},
                {"id": "legendary:gamma", "kind": "install", "state": "queued", "position": 2},
                {"id": "legendary:alpha", "kind": "uninstall", "state": "queued", "position": 3}]
        self.page.route("**/api/downloads", lambda route: route.fulfill(json={"running": False, "jobs": jobs}))
        self.ev("pollDownloads()")
        self.page.wait_for_function("S.downloads['legendary:gamma']")
        badge = lambda t: self.ev(f"[...document.querySelectorAll('.row')].find(r => r.querySelector('.name').textContent === {t!r}).querySelector('.badge')?.textContent")
        self.assertEqual(badge("Bravo Racer"), "Starting…")
        self.assertEqual(badge("Gamma Online"), "Queued #2")
        self.assertEqual(badge("Alpha Quest"), "Uninstall queued #3")
        self.ev("select(S.view.findIndex(g => g.title === 'Gamma Online'), true); input('a')")
        self.assertFalse(self.ev("!!S.modal"), "a queued game isn't offered again")
        self.ev("input('start')")
        self.assertIn("Cancel queued install of “Gamma Online”", self.ev("S.modal.items().map(i => i.label)"))
        self.ev("input('b')")
        self.page.unroute("**/api/downloads")

    def test_page_uses_the_token_from_its_address(self):
        srv = Server(self.state, token="page-token-9")
        try:
            page = _browser.new_page()
            page.goto(srv.url + "/#t=page-token-9")
            page.wait_for_function("S.games.length > 0", timeout=10000)
            self.assertEqual(page.evaluate("S.games.length"), 4)
            page.goto(srv.url + "/")                          # without it: no data
            page.wait_for_timeout(1500)
            self.assertEqual(page.evaluate("S.games.length"), 0)
            self.assertIn("can't talk to the app", page.evaluate("document.getElementById('progress').innerText"))
            page.close()
        finally:
            srv.close()

    def test_quit_warns_while_heroic_is_busy(self):
        self.ev("S.downloads = { 'legendary:beta': { active: true, percent: 40 }, 'legendary:gamma': { queued: true, kind: 'install', pos: 2 } }")
        self.ev("quit()")
        self.assertEqual(self.ev("S.modal.kind"), "confirm")
        text = self.ev("document.getElementById('modal').innerText")
        self.assertIn("1 install in progress", text)
        self.assertIn("1 more waiting in the queue", text)
        self.ev("input('b')")                                     # cancel: still running
        self.assertFalse(self.ev("!!S.modal"))
        self.assertFalse(self.srv.quit_called.is_set())
        self.ev("S.downloads = {}")

    def test_menu_is_grouped_with_the_selected_game_first(self):
        self.ev("select(S.view.findIndex(g => g.title === 'Alpha Quest'), true); input('start')")
        items = self.ev("S.modal.items().map(i => (i.heading ? '# ' : '') + i.label)")
        self.assertEqual([i for i in items if i.startswith("# ")], ["# Selected game", "# Filters", "# Ratings", "# App"])
        self.assertEqual(items[1:3], ["Steam match for “Alpha Quest”…", "Uninstall “Alpha Quest”"])
        self.assertEqual(items[items.index("# Ratings") + 1:items.index("# App")], ["Match unmatched games (1)", "Refresh"])
        self.assertEqual(items[items.index("# App") + 1:], ["Settings…", "About…", "Quit"])
        sel = lambda: self.ev("S.modal.items()[S.modal.sel].label")
        self.assertEqual(sel(), "Steam match for “Alpha Quest”…", "starts on the first thing, not a heading")
        self.ev("input('down'); input('down')")
        self.assertEqual(sel(), "Store", "headings are skipped")
        self.ev("input('up')")
        self.assertEqual(sel(), "Uninstall “Alpha Quest”")
        self.ev("input('end')")
        self.assertEqual(sel(), "Quit")
        self.ev("input('home')")
        self.assertEqual(sel(), "Steam match for “Alpha Quest”…")
        self.ev("input('b')")

    def test_about_page_shows_versions_and_goes_back_to_the_menu(self):
        self.ev("S.steamDeck = false; openSettings()")
        self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
        labels = self.ev("S.modal.items().map(i => i.label)")
        for gone in ("Version", "Heroic", "About…", "IGDB.com"):
            self.assertNotIn(gone, labels)
        self.ev("closeModal(); input('start')")
        self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'About…'); input('a')")
        self.page.wait_for_function("S.modal && S.modal.title === 'About'")
        about = {i["label"]: i.get("value") for i in self.ev("S.modal.items()")}
        self.assertEqual(about["Heroic Ratings"], cfg.APP_VERSION)
        self.assertEqual(about["Heroic"], "2.22.4")
        self.assertIn("Ratings and details from Steam, Wikidata and IGDB.com", about)
        self.ev("input('b')")
        self.page.wait_for_function("S.modal && S.modal.title === 'Menu'")
        self.ev("closeModal()")

    def test_settings_steam_key_section(self):
        import os
        from unittest import mock
        key_file = cfg.DATA_DIR / "steam_key.json"
        with mock.patch.dict(os.environ, {"HEROIC_RATINGS_STEAM_KEY": ""}):
            key_file.unlink(missing_ok=True)
            self.ev("S.steamDeck = false; openSettings()")
            self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
            items = self.ev("S.modal.items().map(i => (i.heading ? '# ' : '') + i.label + (i.value ? ' = ' + i.value : ''))")
            self.assertIn("# Steam", items)
            self.assertIn("Steam Web API key = Not set", items)
            self.assertTrue(any("steamcommunity.com/dev/apikey" in i for i in items), "says where to get one")
            self.assertNotIn("Test Steam key", items)
            self.assertNotEqual(self.ev("S.modal.items()[S.modal.sel].heading"), True, "cursor isn't on a heading")
            self.ev("closeModal()")
            key_file.write_text(json.dumps({"key": "0123456789ABCDEF0123456789ABCDEF"}))
            try:
                self.ev("openSettings()")
                self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
                items = self.ev("S.modal.items().map(i => i.label + (i.value ? ' = ' + i.value : ''))")
                self.assertIn("Steam Web API key = 0123…CDEF", items)
                self.assertIn("Remove Steam key", items)
                self.assertNotIn("0123456789ABCDEF0123456789ABCDEF", self.page.content())
                self.page.route("**/api/settings/steam-key-test", lambda route: route.fulfill(json={"ok": True}))
                self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'Test Steam key'); input('a')")
                self.page.wait_for_function("$('toast').textContent === 'The Steam key is working'")
                self.page.unroute("**/api/settings/steam-key-test")
                self.ev("closeModal()")
            finally:
                key_file.unlink(missing_ok=True)

    def test_igdb_test_button_reports_the_result(self):
        answers = iter([{"ok": True}, {"ok": False, "error": "Twitch didn't accept the client ID and secret (HTTP 400)."}])
        self.page.route("**/api/settings/twitch-test", lambda route: route.fulfill(json=next(answers)))
        self.ev("testTwitch()")
        self.page.wait_for_function("$('toast').textContent === 'IGDB is working'")
        self.ev("testTwitch()")
        self.page.wait_for_function("S.modal && S.modal.kind === 'confirm'")
        self.assertIn("IGDB test failed: Twitch didn't accept", self.ev("$('modal').innerText"))
        self.ev("closeModal()")
        self.page.unroute("**/api/settings/twitch-test")

    def test_update_chip_follows_the_download_and_asks_to_restart(self):
        u = {"version": "v9.0.0", "url": "https://github.com/x/releases/tag/v9.0.0", "size": 140 * 1048576, "can_install": True}
        self.ev(f"showUpdate({json.dumps({**u, 'install': {}})})")
        self.assertEqual(self.ev("$('updateChip').textContent"), "Update v9.0.0 available")
        self.ev("input('start')")
        item = self.ev("S.modal.items().find(i => i.label === 'Update to v9.0.0')")
        self.assertEqual(item["value"], "Download and install")
        self.ev("closeModal()")
        self.ev(f"showUpdate({json.dumps({**u, 'install': {'phase': 'downloading', 'done': 50, 'total': 200}})})")
        self.assertEqual(self.ev("$('updateChip').textContent"), "Updating… 25%")
        self.ev(f"showUpdate({json.dumps({**u, 'install': {'phase': 'done', 'version': 'v9.0.0'}})})")
        self.assertEqual(self.ev("$('updateChip').textContent"), "Restart to update")
        self.assertEqual(self.ev("S.modal.kind"), "confirm")
        self.assertIn("Updated to v9.0.0", self.ev("$('modal').innerText"))
        self.ev("input('b')")
        self.ev(f"showUpdate({json.dumps({**u, 'install': {'phase': 'done', 'version': 'v9.0.0'}})})")
        self.assertFalse(self.ev("!!S.modal"), "asked once, not on every status poll")
        self.ev("showUpdate(null)")
        self.assertTrue(self.ev("$('updateChip').hidden"))

    def test_update_button_downloads_after_confirming(self):
        posted = []
        self.page.route("**/api/update-install", lambda route: (posted.append(1), route.fulfill(json={"ok": True}))[1])
        self.ev("updateFlow({version: 'v9.0.0', size: 140 * 1048576, can_install: true, install: {}})")
        text = self.ev("$('modal').innerText")
        self.assertIn("Heroic Ratings v9.0.0 (140 MB)", text)
        self.assertIn("checksum", text)
        self.assertEqual(posted, [], "nothing happens before A")
        self.ev("input('a')")
        self.page.wait_for_function("!$('toast').hidden && $('toast').textContent.startsWith('Downloading v9.0.0')")
        self.assertEqual(posted, [1])
        self.page.unroute("**/api/update-install")

    def test_a_failed_update_says_so(self):
        self.ev("showUpdate({version: 'v9.0.1', can_install: true, install: {phase: 'error', error: 'checksum mismatch'}})")
        self.assertIn("Update failed: checksum mismatch", self.ev("$('toast').textContent"))
        self.ev("showUpdate(null)")

    def test_settings_turn_update_checks_off_and_on(self):
        from hr import updates
        old = self.state.updates
        self.state.updates = updates.Updates(cfg.DATA_DIR / "updates-ui.json", current="v1.0.0",
                                             fetch=lambda: {"latest": "v1.0.0", "url": "u"})
        try:
            self.ev("S.steamDeck = false; openSettings()")
            self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
            row = lambda: self.ev("S.modal.items().find(i => i.label === 'Check for updates')")
            self.assertEqual(row()["value"], "On")
            self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'Check for updates'); input('a')")
            self.page.wait_for_function("S.modal && S.modal.items().find(i => i.label === 'Check for updates').value === 'Off'")
            self.assertFalse(self.state.updates.enabled)
            self.ev("input('a')")
            self.page.wait_for_function("S.modal && S.modal.items().find(i => i.label === 'Check for updates').value === 'On'")
            self.assertTrue(self.state.updates.enabled)
            self.ev("closeModal()")
        finally:
            self.state.updates = old

    def test_last_times_queue_waits_to_be_resumed(self):
        held = [{"id": "legendary:beta", "kind": "install", "title": "Bravo Racer"}]
        jobs = [{"id": "legendary:beta", "kind": "install", "state": "held", "position": 1}]
        posted = []
        self.page.route("**/api/downloads", lambda route: route.fulfill(json={"running": False, "jobs": jobs, "held": held}))
        self.page.route("**/api/queue-resume", lambda route: (posted.append(route.request.post_data_json),
                                                              route.fulfill(json={"ok": True, "count": 1})))
        self.ev("S.heldAsked = false; closeModal(); void pollDownloads()")
        self.page.wait_for_function("S.modal && S.modal.kind === 'confirm'")
        self.assertIn("Bravo Racer", self.ev("els.modal.textContent"))
        self.ev("input('b')")                                    # not now: stays paused, not asked again
        self.page.wait_for_function("S.downloads['legendary:beta']?.held")
        self.assertEqual(self.ev("downloadText(S.games.find(g => g.id === 'legendary:beta'))"), "Paused")
        self.ev("void pollDownloads()")
        self.page.wait_for_timeout(300)
        self.assertFalse(self.ev("!!S.modal"), "asked once per run")
        self.ev("openMenu()")
        labels = self.ev("S.modal.items().map(i => i.label)")
        self.assertIn("Resume paused queue (1)", labels)
        self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'Resume paused queue (1)'); input('a')")
        self.page.wait_for_function("$('toast').textContent.startsWith('Resuming 1 job')")
        self.assertEqual(posted[-1], {"resume": True})
        self.page.unroute("**/api/downloads")
        self.page.unroute("**/api/queue-resume")
        self.ev("S.downloads = {}")

    def test_gpu_drawing_setting_applies_after_a_restart(self):
        with mock.patch.dict(os.environ, {"HEROIC_RATINGS_GPU": "on"}):
            self.ev("openSettings()")
            self.page.wait_for_function("S.modal && S.modal.title === 'Settings'")
            gpu = "S.modal.items().find(i => i.label === 'GPU drawing')"
            self.assertEqual(self.ev(gpu + ".value"), "On")
            self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'GPU drawing'); input('a')")
            self.page.wait_for_function("S.modal && S.modal.kind === 'confirm'")
            self.assertIn("next start", self.ev("els.modal.textContent"))
            self.assertFalse(json.loads((cfg.DATA_DIR / "display.json").read_text())["gpu"])
            self.ev("input('b')")                                # not now: back to settings, marked pending
            self.page.wait_for_function(f"S.modal && S.modal.title === 'Settings' && {gpu}.value === 'Off · after restart'")
            self.ev("S.modal.sel = S.modal.items().findIndex(i => i.label === 'GPU drawing'); input('a')")   # back on: matches what's running
            self.page.wait_for_function(f"S.modal && S.modal.title === 'Settings' && {gpu}.value === 'On'")
            self.ev("closeModal()")

    # ------------------------------------------------------------ Heroic support
    def test_unsupported_heroic_is_explained_up_front(self):
        self.assertTrue(self.ev("$('heroicWarn').hidden"), "supported Heroic: no warning")
        self.ev("showHeroicWarn({version: '3.0.0-beta.1', adapter: 'Heroic 2.x', tested: '2.22.4', status: 'unsupported', missing: [], installs: false})")
        text = self.ev("$('heroicWarn').innerText")
        self.assertIn("Heroic 3.0.0-beta.1 isn't supported yet", text)
        self.assertIn("Browsing and launching still work", text)
        self.ev("showHeroicWarn({version: '2.23.0', adapter: 'Heroic 2.x', status: 'api-changed', missing: ['install'], installs: false})")
        self.assertIn("Missing: install", self.ev("$('heroicWarn').innerText"))
        self.ev("showHeroicWarn({version: '2.23.0', status: 'untested', installs: true})")
        self.assertTrue(self.ev("$('heroicWarn').hidden"), "newer but working: no banner")

    def test_install_on_an_unsupported_heroic_explains_why(self):
        detail = "Heroic 3.0.0 isn't supported yet (this app works with Heroic 2.x)"
        self.page.route("**/api/install-options", lambda route: route.fulfill(json={"ok": False, "error": "heroic-unsupported", "detail": detail}))
        self.ev("select(S.view.findIndex(g => g.title === 'Bravo Racer'), true); launchSelected(); input('a')")
        self.page.wait_for_function("S.modal && S.modal.kind === 'confirm' && $('modal').innerText.includes('supported')")
        text = self.ev("$('modal').innerText")
        self.assertIn(detail, text)
        self.assertIn("Do it in Heroic itself for now", text)
        self.ev("input('b')")
        self.page.unroute("**/api/install-options")

    def test_heroic3_steam_and_itch_games_are_left_to_heroic(self):
        # as the backend marks them with Heroic 3: a Steam game (known app ID) and an itch.io game
        self.ev("""(() => { const b = S.games.find(g => g.title === 'Bravo Racer'); Object.assign(b, {store: 'itch.io', managed: false});
                    const a = S.games.find(g => g.title === 'Alpha Quest'); Object.assign(a, {store: 'Steam', managed: false, steam_appid: 100}); })()""")
        self.ev("select(S.view.findIndex(g => g.title === 'Bravo Racer'), true); launchSelected()")
        text = self.ev("$('modal').innerText")
        self.assertIn("Install itch.io games in Heroic itself for now", text)
        self.assertNotIn("Install it with Heroic?", text)
        self.ev("closeModal(); select(S.view.findIndex(g => g.title === 'Alpha Quest'), true); input('start')")
        labels = self.ev("S.modal.items().map(i => i.label)")
        self.assertNotIn("Uninstall “Alpha Quest”", labels, "uninstalled in Heroic")
        self.assertFalse(any(l.startswith("Steam match for") for l in labels), "its Steam app is already known")
        self.ev("closeModal(); loadGames()")
        self.page.wait_for_timeout(300)

    def test_page_errors_reach_the_app_log(self):
        self.ev("setTimeout(() => { throw new Error('ui test boom'); })")
        self.page.wait_for_timeout(500)
        self.errors.clear()                                     # the error was deliberate
        deadline = time.time() + 5
        while "ui test boom" not in self.logfile.read_text() and time.time() < deadline:
            time.sleep(0.1)
        self.assertIn("UI: page: ui test boom", self.logfile.read_text())


if __name__ == "__main__":
    unittest.main()
