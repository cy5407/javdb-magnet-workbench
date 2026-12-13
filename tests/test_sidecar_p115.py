"""Protocol and integration tests for 115 RPC commands in sidecar/sidecar.py."""

import io
import json
import logging
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import sidecar.sidecar as sd
import p115

VALID_COOKIE_HEADER = "UID=12345678_A1_1700000000; CID=cid-fake-01; SEID=seid-fake-02; KID=kid-fake-03"
VALID_COOKIE_HEADER_2 = "UID=87654321_B2_1700000999; CID=cid-fake-09; SEID=seid-fake-08; KID=kid-fake-07"
VALID_MD4_A = "0123456789abcdef0123456789abcdef"
VALID_MD4_B = "fedcba9876543210fedcba9876543210"
VALID_ED2K_A = f"ed2k://|file|MovieA.mp4|1048576|{VALID_MD4_A}|/"
VALID_ED2K_B = f"ed2k://|file|MovieB.mkv|2097152|{VALID_MD4_B}|/"

ALL_P115_CMDS = (
    "p115_qr_start",
    "p115_qr_poll",
    "p115_qr_exchange",
    "p115_set_cookies",
    "p115_check_session",
    "p115_register_ed2k",
    "p115_forget_ed2k",
    "p115_add_offline",
    "p115_task_list",
)


def _handshaked_state(p115_cookies: str | None = VALID_COOKIE_HEADER, settings: dict | None = None) -> sd.DaemonState:
    state = sd.DaemonState()
    req = {"cmd": "handshake", "request_id": "hs-1"}
    if p115_cookies is not None:
        req["p115_cookies"] = p115_cookies
    if settings is not None:
        req["settings"] = settings
    resp = sd.dispatch(state, req)
    assert resp["ok"] is True
    return state


class TestSidecarP115HandshakeAndSettings(unittest.TestCase):
    def test_all_9_p115_commands_require_handshake(self):
        state = sd.DaemonState()
        for cmd in ALL_P115_CMDS:
            with self.subTest(cmd=cmd):
                resp = sd.dispatch(state, {"cmd": cmd, "request_id": f"r-{cmd}"})
                self.assertFalse(resp["ok"])
                self.assertEqual(resp["error"]["code"], "bad_request")
                self.assertIn("handshake", resp["error"]["message"])

    def test_handshake_invalid_p115_cookies_drops_and_warns_without_echo(self):
        state = sd.DaemonState()
        bad_secret = "UID=notnum; CID=secret-cid-value; SEID=s; KID=k"
        resp = sd.dispatch(state, {"cmd": "handshake", "request_id": "hs-bad", "p115_cookies": bad_secret})
        self.assertTrue(resp["ok"])
        self.assertEqual(state.p115_cookies, {})
        warnings = resp.get("warnings", [])
        self.assertTrue(any(w.get("code") == "p115_cookies_invalid" for w in warnings))
        self.assertNotIn("secret-cid-value", json.dumps(resp))

    def test_normalize_runtime_settings_p115(self):
        norm = sd._normalize_runtime_settings({
            "p115": {"qr_app": "web", "wp_path_id": "abc123"},
        })
        self.assertEqual(norm["p115"]["qr_app"], "tv")
        self.assertEqual(norm["p115"]["wp_path_id"], "")

        # qandroid is not in the finalized allowlist ("tv", "linux", "mac", "windows")
        norm2 = sd._normalize_runtime_settings({
            "p115": {"qr_app": "qandroid", "wp_path_id": "9" * 33},
        })
        self.assertEqual(norm2["p115"]["qr_app"], "tv")
        self.assertEqual(norm2["p115"]["wp_path_id"], "")

        for allowed in ("tv", "linux", "mac", "windows"):
            norm3 = sd._normalize_runtime_settings({
                "p115": {"qr_app": allowed, "wp_path_id": "123456"},
            })
            self.assertEqual(norm3["p115"]["qr_app"], allowed)
            self.assertEqual(norm3["p115"]["wp_path_id"], "123456")


class TestSidecarP115SessionLifecycleAndPureExchange(unittest.TestCase):
    def test_qr_exchange_is_pure_does_not_mutate_cookies_or_close_session(self):
        state = _handshaked_state(VALID_COOKIE_HEADER)
        fake_session = MagicMock()
        fake_session.headers = {"Cookie": VALID_COOKIE_HEADER}
        state.p115_session = fake_session
        before_cookies = dict(state.p115_cookies)

        with patch("p115.P115Client.qr_exchange", return_value={
            "cookie_header": VALID_COOKIE_HEADER_2,
            "uid_masked": "876***21",
            "app": "linux",
        }):
            resp = sd.dispatch(state, {
                "cmd": "p115_qr_exchange",
                "request_id": "ex-1",
                "uid": "qruid-1",
                "app": "linux",
            })

        self.assertTrue(resp["ok"])
        self.assertEqual(resp["exchange"]["cookie_header"], VALID_COOKIE_HEADER_2)
        self.assertEqual(resp["exchange"]["app"], "linux")
        self.assertEqual(state.p115_cookies, before_cookies)
        self.assertIs(state.p115_session, fake_session)
        fake_session.close.assert_not_called()

    def test_qr_exchange_rejects_disallowed_app(self):
        state = _handshaked_state(VALID_COOKIE_HEADER)
        for bad_app in ("web", "android", "qandroid", ""):
            resp = sd.dispatch(state, {
                "cmd": "p115_qr_exchange",
                "request_id": "ex-bad",
                "uid": "qruid-1",
                "app": bad_app,
            })
            self.assertFalse(resp["ok"])
            self.assertEqual(resp["error"]["code"], "bad_request")

    def test_session_teardown_on_cookie_change_clear_handshake_shutdown_and_daemon_exit(self):
        # 1. p115_set_cookies change tears down old session
        state = _handshaked_state(VALID_COOKIE_HEADER)
        sess1 = MagicMock()
        sess1.headers = {"Cookie": VALID_COOKIE_HEADER}
        state.p115_session = sess1

        # Same cookies: keep session
        resp_same = sd.dispatch(state, {"cmd": "p115_set_cookies", "request_id": "s-same", "cookies": VALID_COOKIE_HEADER})
        self.assertTrue(resp_same["ok"])
        self.assertIs(state.p115_session, sess1)
        sess1.close.assert_not_called()

        # Different cookies: close and pop Cookie header
        resp_new = sd.dispatch(state, {"cmd": "p115_set_cookies", "request_id": "s-new", "cookies": VALID_COOKIE_HEADER_2})
        self.assertTrue(resp_new["ok"])
        self.assertTrue(resp_new["set"])
        self.assertEqual(resp_new["uid_masked"], "876***21")
        self.assertNotIn("Cookie", sess1.headers)
        sess1.close.assert_called_once()
        self.assertIsNone(state.p115_session)

        # 2. p115_set_cookies clear (None)
        sess2 = MagicMock()
        sess2.headers = {"Cookie": VALID_COOKIE_HEADER_2}
        state.p115_session = sess2
        resp_clr = sd.dispatch(state, {"cmd": "p115_set_cookies", "request_id": "s-clr", "cookies": None})
        self.assertTrue(resp_clr["ok"])
        self.assertFalse(resp_clr["set"])
        self.assertEqual(resp_clr["uid_masked"], "")
        self.assertNotIn("Cookie", sess2.headers)
        sess2.close.assert_called_once()
        self.assertIsNone(state.p115_session)

        # 3. handshake change tears down session
        state = _handshaked_state(VALID_COOKIE_HEADER)
        sess3 = MagicMock()
        sess3.headers = {"Cookie": VALID_COOKIE_HEADER}
        state.p115_session = sess3
        sd.dispatch(state, {"cmd": "handshake", "request_id": "hs-2", "p115_cookies": VALID_COOKIE_HEADER_2})
        self.assertNotIn("Cookie", sess3.headers)
        sess3.close.assert_called_once()

        # 4. cmd_shutdown tears down session
        sess4 = MagicMock()
        sess4.headers = {"Cookie": VALID_COOKIE_HEADER_2}
        state.p115_session = sess4
        sd.dispatch(state, {"cmd": "shutdown", "request_id": "sd-1"})
        self.assertNotIn("Cookie", sess4.headers)
        sess4.close.assert_called_once()

        # 5. run_daemon finally tears down session on EOF
        state_eof = _handshaked_state(VALID_COOKIE_HEADER)
        sess5 = MagicMock()
        sess5.headers = {"Cookie": VALID_COOKIE_HEADER}
        state_eof.p115_session = sess5
        sd.run_daemon(io.StringIO(""), io.StringIO(), state=state_eof)
        self.assertNotIn("Cookie", sess5.headers)
        sess5.close.assert_called_once()


class TestSidecarP115Ed2kAndOffline(unittest.TestCase):
    def test_register_ed2k_dedupe_bounds_and_isolation_from_magnets(self):
        state = _handshaked_state(VALID_COOKIE_HEADER)
        u_leading_zero = f"ed2k://|file|DifferentName.mp4|001048576|{VALID_MD4_A.upper()}|h=AAA|/"
        u_oversize_file = f"ed2k://|file|Huge.mp4|{p115.MAX_ED2K_FILE_SIZE + 1}|{VALID_MD4_B}|/"
        resp = sd.dispatch(state, {
            "cmd": "p115_register_ed2k",
            "request_id": "reg-1",
            "links": [VALID_ED2K_A, u_leading_zero, u_oversize_file, "not-an-ed2k"],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(len(resp["registered"]), 2)
        self.assertFalse(resp["registered"][0]["deduped"])
        self.assertTrue(resp["registered"][1]["deduped"])
        self.assertEqual(resp["registered"][0]["handle_id"], resp["registered"][1]["handle_id"])
        self.assertEqual(len(resp["invalid"]), 2)
        # Never touches state.magnets
        self.assertEqual(state.magnets, {})
        self.assertEqual(state.magnet_to_handle, {})

        # Over MAX_REGISTER_ED2K (1000) rejected
        resp_too_many = sd.dispatch(state, {
            "cmd": "p115_register_ed2k",
            "request_id": "reg-max",
            "links": [VALID_ED2K_A] * (sd.MAX_REGISTER_ED2K + 1),
        })
        self.assertFalse(resp_too_many["ok"])
        self.assertEqual(resp_too_many["error"]["code"], "bad_request")

        # Forget specific and forget all
        hid = resp["registered"][0]["handle_id"]
        f1 = sd.dispatch(state, {"cmd": "p115_forget_ed2k", "request_id": "fg-1", "handle_ids": [hid]})
        self.assertTrue(f1["ok"])
        self.assertEqual(f1["forgot"], 1)
        self.assertEqual(state.ed2k_links, {})

    def test_add_offline_all_unknown_handles_makes_zero_http_calls(self):
        state = _handshaked_state(VALID_COOKIE_HEADER)
        with patch("p115.P115Client") as mock_cls:
            resp = sd.dispatch(state, {
                "cmd": "p115_add_offline",
                "request_id": "off-unk",
                "handle_ids": ["e-does-not-exist"],
            })
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["batch"], {
            "results": [],
            "unknown_handles": ["e-does-not-exist"],
            "circuit_break": None,
        })
        mock_cls.assert_not_called()

    def test_add_offline_over_20_handles_rejected(self):
        state = _handshaked_state(VALID_COOKIE_HEADER)
        resp = sd.dispatch(state, {
            "cmd": "p115_add_offline",
            "request_id": "off-21",
            "handle_ids": [f"e-{i}" for i in range(21)],
        })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_add_offline_auth_expired_tears_down_session(self):
        state = _handshaked_state(VALID_COOKIE_HEADER)
        reg = sd.dispatch(state, {"cmd": "p115_register_ed2k", "request_id": "r1", "links": [VALID_ED2K_A]})
        hid = reg["registered"][0]["handle_id"]
        sess = MagicMock()
        sess.headers = {"Cookie": VALID_COOKIE_HEADER}
        state.p115_session = sess

        with patch("p115.P115Client.add_offline_urls", side_effect=p115.P115Error("p115_auth_expired", "expired")):
            resp = sd.dispatch(state, {
                "cmd": "p115_add_offline",
                "request_id": "off-exp",
                "handle_ids": [hid],
            })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "p115_auth_expired")
        self.assertIsNone(state.p115_session)
        sess.close.assert_called_once()

    def test_add_offline_subitem_auth_expired_circuit_break_tears_down_session(self):
        state = _handshaked_state(VALID_COOKIE_HEADER)
        reg = sd.dispatch(state, {"cmd": "p115_register_ed2k", "request_id": "r1", "links": [VALID_ED2K_A]})
        hid = reg["registered"][0]["handle_id"]
        sess = MagicMock()
        sess.headers = {"Cookie": VALID_COOKIE_HEADER}
        state.p115_session = sess

        with patch("p115.P115Client.add_offline_urls", return_value={
            "results": [{"handle_id": hid, "status": "failed", "info_hash": "", "errcode": 99, "message": "relogin"}],
            "circuit_break": "p115_auth_expired",
        }):
            resp = sd.dispatch(state, {
                "cmd": "p115_add_offline",
                "request_id": "off-cb",
                "handle_ids": [hid],
            })
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["batch"]["circuit_break"], "p115_auth_expired")
        self.assertIsNone(state.p115_session)
        sess.close.assert_called_once()

    def test_check_session_and_task_list_guards_and_envelopes(self):
        state = _handshaked_state(p115_cookies="")
        self.assertEqual(
            sd.dispatch(state, {"cmd": "p115_check_session", "request_id": "cs-0"})["error"]["code"],
            "p115_not_logged_in",
        )
        self.assertEqual(
            sd.dispatch(state, {"cmd": "p115_task_list", "request_id": "tl-0"})["error"]["code"],
            "p115_not_logged_in",
        )

        state = _handshaked_state(VALID_COOKIE_HEADER)
        bad_page = sd.dispatch(state, {"cmd": "p115_task_list", "request_id": "tl-bad", "page": 101})
        self.assertFalse(bad_page["ok"])
        self.assertEqual(bad_page["error"]["code"], "bad_request")

        with patch("p115.P115Client.task_list", return_value={"page": 1, "page_count": 1, "count": 0, "tasks": []}):
            ok_tl = sd.dispatch(state, {"cmd": "p115_task_list", "request_id": "tl-1", "page": 1})
        self.assertTrue(ok_tl["ok"])
        self.assertEqual(ok_tl["task_list"]["page"], 1)

    def test_p115_client_reuses_session_and_syncs_cookie_header(self):
        state = _handshaked_state(VALID_COOKIE_HEADER)
        c1 = sd._p115_client(state)
        c2 = sd._p115_client(state)
        self.assertIs(c1.session, c2.session)
        self.assertEqual(c2.session.headers.get("Cookie"), VALID_COOKIE_HEADER)
        sd._close_p115_session(state)

    def test_add_offline_wp_path_id_fallback_and_validation(self):
        state = _handshaked_state(
            VALID_COOKIE_HEADER,
            settings={"p115": {"qr_app": "tv", "wp_path_id": "987654"}},
        )
        reg = sd.dispatch(state, {"cmd": "p115_register_ed2k", "request_id": "r1", "links": [VALID_ED2K_A]})
        hid = reg["registered"][0]["handle_id"]

        captured = {}

        def _fake_add(self_client, items, wp_path_id=""):
            captured["wp_path_id"] = wp_path_id
            return {"results": [{"handle_id": hid, "status": "added", "info_hash": "h", "errcode": 0, "message": ""}], "circuit_break": None}

        with patch("p115.P115Client.add_offline_urls", new=_fake_add):
            resp = sd.dispatch(state, {"cmd": "p115_add_offline", "request_id": "off-wp", "handle_ids": [hid]})
        self.assertTrue(resp["ok"])
        self.assertEqual(captured["wp_path_id"], "987654")

        bad_wp = sd.dispatch(state, {"cmd": "p115_add_offline", "request_id": "off-badwp", "handle_ids": [hid], "wp_path_id": "not-digits"})
        self.assertFalse(bad_wp["ok"])
        self.assertEqual(bad_wp["error"]["code"], "bad_request")

    def test_qr_poll_validation_and_set_cookies_invalid_preserves_state(self):
        state = _handshaked_state(VALID_COOKIE_HEADER)
        bad_poll = sd.dispatch(state, {"cmd": "p115_qr_poll", "request_id": "p-bad", "uid": "u", "time": True, "sign": "s"})
        self.assertFalse(bad_poll["ok"])
        self.assertEqual(bad_poll["error"]["code"], "bad_request")

        before = dict(state.p115_cookies)
        bad_set = sd.dispatch(state, {"cmd": "p115_set_cookies", "request_id": "sc-bad", "cookies": "UID=123; CID=c"})
        self.assertFalse(bad_set["ok"])
        self.assertEqual(bad_set["error"]["code"], "p115_cookies_invalid")
        self.assertEqual(state.p115_cookies, before)

    def test_check_session_auth_expired_tears_down_session(self):
        state = _handshaked_state(VALID_COOKIE_HEADER)
        sess = MagicMock()
        sess.headers = {"Cookie": VALID_COOKIE_HEADER}
        state.p115_session = sess
        with patch("p115.P115Client.check_session", side_effect=p115.P115Error("p115_auth_expired", "expired")):
            resp = sd.dispatch(state, {"cmd": "p115_check_session", "request_id": "cs-exp"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "p115_auth_expired")
        self.assertIsNone(state.p115_session)
        sess.close.assert_called_once()

    def test_http_302_tears_down_session_across_all_auth_commands(self):
        def _fake_302_resp(status_code=200, json_data=None):
            r = MagicMock()
            r.status_code = status_code
            r.ok = 200 <= status_code < 300
            r.content = b"{}"
            if json_data is not None:
                r.json.return_value = json_data
            return r

        # 1. p115_check_session on HTTP 302
        state1 = _handshaked_state(VALID_COOKIE_HEADER)
        sess1 = MagicMock()
        sess1.headers = {"Cookie": VALID_COOKIE_HEADER}
        sess1.request.return_value = _fake_302_resp(302)
        state1.p115_session = sess1
        r1 = sd.dispatch(state1, {"cmd": "p115_check_session", "request_id": "cs-302"})
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["error"]["code"], "p115_auth_expired")
        self.assertIsNone(state1.p115_session)
        self.assertNotIn("Cookie", sess1.headers)
        sess1.close.assert_called_once()

        # 2. p115_add_offline on HTTP 302
        state2 = _handshaked_state(VALID_COOKIE_HEADER)
        reg = sd.dispatch(state2, {"cmd": "p115_register_ed2k", "request_id": "r-302", "links": [VALID_ED2K_A]})
        hid = reg["registered"][0]["handle_id"]
        sess2 = MagicMock()
        sess2.headers = {"Cookie": VALID_COOKIE_HEADER}
        sess2.request.side_effect = [
            _fake_302_resp(200, {"state": True, "sign": "sig-ok", "time": 1700000100}),
            _fake_302_resp(302),
        ]
        state2.p115_session = sess2
        r2 = sd.dispatch(state2, {"cmd": "p115_add_offline", "request_id": "ao-302", "handle_ids": [hid]})
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "p115_auth_expired")
        self.assertIsNone(state2.p115_session)
        self.assertNotIn("Cookie", sess2.headers)
        sess2.close.assert_called_once()

        # 3. p115_task_list on HTTP 302
        state3 = _handshaked_state(VALID_COOKIE_HEADER)
        sess3 = MagicMock()
        sess3.headers = {"Cookie": VALID_COOKIE_HEADER}
        sess3.request.side_effect = [
            _fake_302_resp(200, {"state": True, "sign": "sig-ok", "time": 1700000100}),
            _fake_302_resp(302),
        ]
        state3.p115_session = sess3
        r3 = sd.dispatch(state3, {"cmd": "p115_task_list", "request_id": "tl-302", "page": 1})
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["error"]["code"], "p115_auth_expired")
        self.assertIsNone(state3.p115_session)
        self.assertNotIn("Cookie", sess3.headers)
        sess3.close.assert_called_once()

    def test_forget_ed2k_null_clears_all(self):
        state = _handshaked_state(VALID_COOKIE_HEADER)
        sd.dispatch(state, {"cmd": "p115_register_ed2k", "request_id": "r-all", "links": [VALID_ED2K_A, VALID_ED2K_B]})
        resp = sd.dispatch(state, {"cmd": "p115_forget_ed2k", "request_id": "fg-all", "handle_ids": None})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["forgot"], 2)
        self.assertEqual(state.ed2k_links, {})
        self.assertEqual(state.ed2k_to_handle, {})

    def test_build_sidecar_includes_p115_hidden_import(self):
        build_py = Path(__file__).resolve().parent.parent / "spikes" / "pyinstaller_sidecar" / "build_sidecar.py"
        text = build_py.read_text(encoding="utf-8")
        self.assertIn('"--hidden-import", "p115"', text)


if __name__ == "__main__":
    unittest.main()
