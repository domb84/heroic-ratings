"""Steam's own protocol (product info): the wire format, KeyValues, install sizes, a whole
anonymous session against a scripted server, and the sync step that uses it. No network."""
import gzip
import struct
import time
import unittest
import unittest.mock

from helpers import Sandbox, synced_cache, app_state  # noqa: F401
from hr import steam_cm  # noqa: E402
from hr.steam_cm import pb_encode, pb_decode, parse_vdf, install_size  # noqa: E402

CONTROL = """"appinfo"
{
	"appid"		"870780"
	"common"
	{
		"name"		"Control Ultimate Edition"
		"metacritic_score"		"85"
		"controller_support"		"full"
		"steam_deck_compatibility" { "category" "3" }
	}
	"depots"
	{
		"870781" { "config" { "oslist" "windows" } "manifests" { "public" { "gid" "1" "size" "45003193255" "download" "24000000000" } } }
		"870782" { "config" { "oslist" "windows" } "manifests" { "public" { "gid" "2" "size" "45003193255" "download" "24000000000" } } }
		"870785" { "config" { "oslist" "macos" } "manifests" { "public" { "gid" "3" "size" "45883071288" } } }
		"1538740" { "config" { "oslist" "windows" } "dlcappid" "1538740" "manifests" { "public" { "gid" "4" "size" "14" } } }
		"870790" { "config" { "oslist" "windows" "language" "french" } "manifests" { "public" { "gid" "5" "size" "900" } } }
		"228988" { "sharedinstall" "1" "manifests" { "public" { "gid" "6" "size" "1000" } } }
		"branches" { "public" { "buildid" "1" } }
	}
}
"""


class WireFormat(unittest.TestCase):
    def test_protobuf_round_trip(self):
        data = pb_encode([(1, "v", 300), (2, "f64", (1 << 64) - 1), (3, "s", "hé"), (4, "v", 1), (4, "v", 2),
                          (5, "s", pb_encode([(1, "v", 7)])), (6, "v", None)])
        m = pb_decode(data)
        self.assertEqual(m[1], [300])
        self.assertEqual(m[2], [(1 << 64) - 1])
        self.assertEqual(m[3][0].decode(), "hé")
        self.assertEqual(m[4], [1, 2], "repeated fields keep every value")
        self.assertEqual(pb_decode(m[5][0]), {1: [7]})
        self.assertNotIn(6, m, "None fields are left out")

    def test_keyvalues(self):
        kv = parse_vdf(CONTROL + "\x00")["appinfo"]
        self.assertEqual(kv["common"]["name"], "Control Ultimate Edition")
        self.assertEqual(kv["depots"]["870781"]["manifests"]["public"]["size"], "45003193255")
        self.assertEqual(parse_vdf('"a" { "b" "say \\"hi\\"" // note\n "c" { } }'), {"a": {"b": 'say "hi"', "c": {}}})


class Sizes(unittest.TestCase):
    def test_counts_the_games_own_windows_files_once(self):
        kv = parse_vdf(CONTROL)["appinfo"]
        self.assertEqual(install_size(kv), {"disk": 45003193255, "download": 24000000000},
                         "two editions' identical depots once; no Mac, DLC, French or shared redistributables")

    def test_64_bit_build_and_old_format(self):
        kv = {"depots": {"1": {"config": {"osarch": "32"}, "manifests": {"public": {"size": "100"}}},
                         "2": {"config": {"osarch": "64"}, "manifests": {"public": {"size": "200"}}},
                         "3": {"manifests": {"public": {"size": "50"}}}}}
        self.assertEqual(install_size(kv)["disk"], 250)
        self.assertEqual(install_size({"depots": {"9": {"maxsize": "123", "manifests": {"public": "8571"}}}})["disk"], 123)
        self.assertIsNone(install_size({"depots": {"branches": {}}}))
        self.assertIsNone(install_size({}))


class FakeSocket:
    """A scripted Steam connection manager: answers logon, access tokens and product info."""
    def __init__(self, apps: dict[int, str], multi=False, pending=False):
        self.apps, self.multi, self.pending = apps, multi, pending
        self.sent, self.out = [], []

    def frame(self, emsg, body, job=None):
        header = pb_encode([(1, "f64", steam_cm.ANON_STEAMID | 1234), (2, "v", 99), (11, "f64", job)])
        return struct.pack("<II", emsg | steam_cm.PROTO_FLAG, len(header)) + header + body

    def send(self, data):
        emsg, hlen = struct.unpack_from("<II", data)
        emsg &= ~steam_cm.PROTO_FLAG
        header, body = pb_decode(data[8:8 + hlen]), pb_decode(data[8 + hlen:])
        self.sent.append((emsg, header, body))
        job = header.get(10, [None])[0]
        if emsg == steam_cm.EMSG_LOGON:
            msg = self.frame(steam_cm.EMSG_LOGON_RESPONSE, pb_encode([(1, "v", 1)]))
            if self.multi:      # Steam bundles messages, sometimes gzipped
                inner = struct.pack("<I", len(msg)) + msg
                msg = self.frame(steam_cm.EMSG_MULTI, pb_encode([(1, "v", len(inner)), (2, "s", gzip.compress(inner))]))
            self.out.append(msg)
        elif emsg == steam_cm.EMSG_PICS_ACCESS_TOKEN_REQUEST:
            toks = [pb_encode([(1, "v", a), (2, "v", 555)]) for a in body.get(2, [])]
            self.out.append(self.frame(steam_cm.EMSG_PICS_ACCESS_TOKEN_RESPONSE, pb_encode([(3, "s", t) for t in toks]), job))
        elif emsg == steam_cm.EMSG_PICS_PRODUCT_INFO_REQUEST:
            ids = [pb_decode(a)[1][0] for a in body.get(2, [])]
            known = [a for a in ids if a in self.apps]
            halves = [known[:1], known[1:]] if self.pending else [known]
            for k, part in enumerate(halves):
                apps = [pb_encode([(1, "v", a), (5, "s", self.apps[a].encode() + b"\x00")]) for a in part]
                more = [(6, "v", 1)] if k < len(halves) - 1 else []
                self.out.append(self.frame(steam_cm.EMSG_PICS_PRODUCT_INFO_RESPONSE,
                                           pb_encode([(1, "s", a) for a in apps] + more), job))

    def recv(self):
        return self.out.pop(0)

    class sock:
        @staticmethod
        def settimeout(t):
            pass

    def close(self):
        pass


class Session(unittest.TestCase):
    def session(self, sock):
        cm = steam_cm.SteamCM(servers=["cm.example:443"])
        with unittest.mock.patch.object(steam_cm, "_WebSocket", lambda host, timeout: sock):
            cm.connect()
        return cm

    def test_anonymous_logon_tokens_and_product_info(self):
        sock = FakeSocket({870780: CONTROL, 10: '"appinfo" { "common" { "name" "CS" } }'}, multi=True, pending=True)
        cm = self.session(sock)
        self.assertEqual(cm.session, 99)
        info = cm.product_info([870780, 10, 4242])
        self.assertEqual(set(info), {870780, 10}, "unknown apps are left out")
        self.assertEqual(info[10]["common"]["name"], "CS")
        logon = next(b for e, h, b in sock.sent if e == steam_cm.EMSG_LOGON)
        self.assertEqual(logon[1], [steam_cm.PROTOCOL_VERSION])
        req = next(b for e, h, b in sock.sent if e == steam_cm.EMSG_PICS_PRODUCT_INFO_REQUEST)
        self.assertEqual({pb_decode(a)[2][0] for a in req[2]}, {555}, "asks with the access tokens it was given")

    def test_a_refused_logon_is_an_error(self):
        sock = FakeSocket({})
        sock.send = lambda data: sock.out.append(sock.frame(steam_cm.EMSG_LOGON_RESPONSE, pb_encode([(1, "v", 5)])))
        with self.assertRaises(OSError):
            self.session(sock)


class SyncStep(unittest.TestCase):
    def test_sizes_deck_rating_and_metascores_come_from_product_info(self):
        with Sandbox(synced_cache()) as sb:
            st = sb.state()
            st.reload_library()
            st.cache["steam_info"].clear()
            appid = st.cache["matches"]["legendary:beta"]["appid"]
            st.cache["matches"]["legendary:beta"].pop("metascore", None)
            sb.steam_info = {appid: parse_vdf(CONTROL)["appinfo"]}
            now = time.time()
            st.sync_steam_info(now)
            beta = next(g for g in st.snapshot()["games"] if g["id"] == "legendary:beta")
            self.assertEqual((beta["steam_size"], beta["deck"], beta["controller"]), (45003193255, 3, "full"))
            self.assertEqual(st.cache["matches"]["legendary:beta"]["metascore"], 85)
            calls = len(sb.cm_calls)
            st.sync_steam_info(now + 3600)
            self.assertEqual(len(sb.cm_calls), calls, "kept for a month")
            st.sync_steam_info(now + app_state.STEAM_INFO_REFRESH_SECS + 1)
            self.assertEqual(len(sb.cm_calls), calls + 1, "refreshed monthly")

    def test_unreachable_steam_is_retried_tomorrow(self):
        with Sandbox(synced_cache()) as sb:
            st = sb.state()
            st.reload_library()
            st.cache["steam_info"].clear()
            def down(appids, timeout=20):
                sb.cm_calls.append(appids)
                raise OSError("no route")
            steam_cm.fetch = down
            st.sync_steam_info(time.time())
            st.sync_steam_info(time.time() + 3600)
            self.assertEqual(len(sb.cm_calls), 1)
            self.assertEqual(st.cache["steam_info"], {})


if __name__ == "__main__":
    unittest.main()
