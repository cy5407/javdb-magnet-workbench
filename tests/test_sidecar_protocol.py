"""No-network tests for sidecar/sidecar.py JSON-lines daemon (M3).

All HTTP boundaries (create_session, fetch_magnets) are mocked. Tests run
without setting up logging — they exercise dispatch directly so no log
handlers are attached and %LOCALAPPDATA% is not touched.
"""

import importlib.util
import inspect
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Load sidecar/sidecar.py under a unique module name. Historical note: a
# retired spike (spikes/python_sidecar_protocol/sidecar.py) used to live in
# the import path under the bare name `sidecar`; both that spike and its
# test (test_sidecar_cli.py) were removed in the M9 simplify pass. The
# explicit-path load is kept to avoid name shadowing if a future spike
# reintroduces a top-level `sidecar` module.
_DAEMON_PATH = ROOT / "sidecar" / "sidecar.py"
_spec = importlib.util.spec_from_file_location("sidecar_daemon_m3", _DAEMON_PATH)
sd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sd)


def _call(state: sd.DaemonState, req: dict) -> dict:
    """Helper: dispatch a request through the daemon, return response dict."""
    if req.get("cmd") == "fetch_javdb" and "batch_id" not in req:
        req = {**req, "batch_id": "protocol-test-batch"}
    return sd.dispatch(state, req)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class RedactMagnet(unittest.TestCase):
    def test_full_hex_redacted_to_8_chars(self):
        full = "magnet:?xt=urn:btih:0123456789abcdef&dn=test"
        self.assertEqual(sd.redact_magnet(full),
                         "magnet:?xt=urn:btih:01234567...")

    def test_uppercase_scheme_redacted_to_canonical_scheme(self):
        full = "MAGNET:?xt=urn:btih:ABCDEF0123456789&dn=test"
        self.assertEqual(sd.redact_magnet(full),
                         "magnet:?xt=urn:btih:ABCDEF01...")

    def test_empty_returns_empty(self):
        self.assertEqual(sd.redact_magnet(""), "")

    def test_non_btih_magnet(self):
        self.assertEqual(sd.redact_magnet("magnet:?xt=urn:other"), "magnet:...")
        self.assertEqual(sd.redact_magnet("MAGNET:?xt=urn:other"), "magnet:...")

    def test_not_a_magnet(self):
        self.assertEqual(sd.redact_magnet("https://example.com"), "<not-a-magnet>")


class ExtractMagnetDn(unittest.TestCase):
    def test_extracts_plain_dn(self):
        self.assertEqual(
            sd.extract_magnet_dn("magnet:?xt=urn:btih:abc&dn=SNOS-192"),
            "SNOS-192",
        )

    def test_extracts_dn_with_javdb_prefix(self):
        self.assertEqual(
            sd.extract_magnet_dn("magnet:?xt=urn:btih:abc&dn=%5Bjavdb.com%5DSNOS-192"),
            "[javdb.com]SNOS-192",
        )

    def test_extracts_dn_with_plus_as_space(self):
        # JavDB sometimes emits `+` for spaces (form-encoded). unquote_plus
        # decodes those to literal spaces; raw `%20` would too.
        self.assertEqual(
            sd.extract_magnet_dn("magnet:?xt=urn:btih:abc&dn=Hello+World"),
            "Hello World",
        )

    def test_dn_position_independent(self):
        # `dn` can appear before `xt` in the param list.
        self.assertEqual(
            sd.extract_magnet_dn("magnet:?dn=ABCD-123&xt=urn:btih:abc&tr=udp://t"),
            "ABCD-123",
        )

    def test_no_dn_returns_empty(self):
        self.assertEqual(
            sd.extract_magnet_dn("magnet:?xt=urn:btih:abc&tr=udp://t"),
            "",
        )

    def test_empty_input_returns_empty(self):
        self.assertEqual(sd.extract_magnet_dn(""), "")


class ParseCookieString(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(
            sd.parse_cookie_string("a=1; b=2"),
            {"a": "1", "b": "2"},
        )

    def test_empty(self):
        self.assertEqual(sd.parse_cookie_string(""), {})

    def test_whitespace_only(self):
        self.assertEqual(sd.parse_cookie_string("   "), {})

    def test_skips_pairs_without_equals(self):
        self.assertEqual(
            sd.parse_cookie_string("foo; bar=baz; quux"),
            {"bar": "baz"},
        )

    def test_value_may_contain_equals(self):
        self.assertEqual(sd.parse_cookie_string("key=a=b=c"), {"key": "a=b=c"})

    def test_drops_pair_with_lf(self):
        # F-05: a `\n` inside a cookie KV is the shape of HTTP-header
        # injection / response splitting. The desktop app never
        # legitimately needs multi-line cookies; refuse the whole pair
        # rather than escape.
        self.assertEqual(
            sd.parse_cookie_string("good=1; bad=injected\nX-Evil: 1; ok=2"),
            {"good": "1", "ok": "2"},
        )

    def test_drops_pair_with_cr(self):
        self.assertEqual(
            sd.parse_cookie_string("good=1; bad=v\rX-Evil: 1"),
            {"good": "1"},
        )

    def test_drops_pair_with_crlf(self):
        self.assertEqual(
            sd.parse_cookie_string("good=1; bad=v\r\nX-Evil: 1"),
            {"good": "1"},
        )

    def test_drops_pair_when_lf_in_key(self):
        self.assertEqual(
            sd.parse_cookie_string("good=1; bad\nname=v"),
            {"good": "1"},
        )


# ---------------------------------------------------------------------------
# hello / handshake
# ---------------------------------------------------------------------------

class Hello(unittest.TestCase):
    def test_hello_returns_protocol_version(self):
        state = sd.DaemonState()
        resp = _call(state, {"cmd": "hello", "protocol_version": 1, "request_id": "r1"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["request_id"], "r1")
        self.assertEqual(resp["protocol_version"], 1)
        self.assertIn("sidecar_version", resp)
        self.assertEqual(resp["engine"], "curl_cffi")

    def test_hello_rejects_mismatched_version(self):
        state = sd.DaemonState()
        resp = _call(state, {"cmd": "hello", "protocol_version": 99, "request_id": "r1"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "protocol_mismatch")


class Handshake(unittest.TestCase):
    def test_handshake_stores_state(self):
        state = sd.DaemonState()
        resp = _call(state, {
            "cmd": "handshake", "request_id": "r2",
            "cookies": "k=v; other=val",
            "rd_token": "tok",
            "settings": {"ui": {"theme": "dark"}},
            "paths": {"data_dir": "/d", "log_dir": "/l"},
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(state.cookies, {"k": "v", "other": "val"})
        self.assertEqual(state.rd_token, "tok")
        self.assertEqual(state.settings, {"ui": {"theme": "dark"}})
        self.assertEqual(state.paths, {"data_dir": "/d", "log_dir": "/l"})
        self.assertTrue(state.handshake_done)

    def test_handshake_handles_null_token(self):
        state = sd.DaemonState()
        resp = _call(state, {
            "cmd": "handshake", "request_id": "r2",
            "cookies": "", "rd_token": None,
            "settings": {}, "paths": {},
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(state.rd_token, "")

    def test_handshake_drops_malformed_token(self):
        # F-04 cross-path leak: a dirty value from a corrupted keyring
        # entry (or a hand-crafted handshake) MUST NOT land in
        # state.rd_token; otherwise rd_send_magnet would feed it
        # straight into the Real-Debrid API on the very first call.
        # The handshake itself still succeeds (other state needs to be
        # set up); the rd_token slot just clears to empty so the user
        # sees `rd_no_token` instead of a 401. M1: a machine-readable
        # warning is included so a future UI/agent can prompt the user
        # to re-enter the token rather than silently failing later.
        state = sd.DaemonState()
        dirty = "abc-123"  # dash → fails format
        resp = _call(state, {
            "cmd": "handshake", "request_id": "r",
            "cookies": "k=v",
            "rd_token": dirty,
            "settings": {}, "paths": {},
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(state.rd_token, "")
        self.assertTrue(state.handshake_done)

    def test_handshake_invalid_types_fall_back_to_empty_dicts(self):
        state = sd.DaemonState()
        resp = _call(state, {
            "cmd": "handshake", "request_id": "r3",
            "cookies": 123,
            "settings": "dark",
            "paths": [1, 2],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(state.cookies, {})
        self.assertEqual(state.settings, {})
        self.assertEqual(state.paths, {})

    def test_handshake_drops_overlong_token(self):
        state = sd.DaemonState()
        dirty = "a" * 256
        resp = _call(state, {
            "cmd": "handshake", "request_id": "r",
            "cookies": "",
            "rd_token": dirty,
            "settings": {}, "paths": {},
        })
        self.assertEqual(state.rd_token, "")
        # Same warning shape regardless of which rule failed.
        warnings = resp.get("warnings") or []
        self.assertEqual([w["code"] for w in warnings], ["rd_token_format_invalid"])
        self.assertNotIn(dirty, json.dumps(resp))

    def test_handshake_keeps_well_formed_token(self):
        # A 52-char ASCII-alphanumeric token (RD's documented shape)
        # must pass through the handshake guard unchanged. Without this
        # assertion the regression would be invisible: the test above
        # would pass even if we accidentally dropped every token.
        # And there must be NO warning — only the malformed path is
        # supposed to emit one.
        state = sd.DaemonState()
        good = "A" * 52
        resp = _call(state, {
            "cmd": "handshake", "request_id": "r",
            "cookies": "",
            "rd_token": good,
            "settings": {}, "paths": {},
        })
        self.assertEqual(state.rd_token, good)
        self.assertNotIn("warnings", resp)

    def test_handshake_null_token_does_not_warn(self):
        # Absent/null token is the steady-state for a fresh install —
        # it's "not configured", not "configured but dirty". Must be a
        # silent ok response so the UI doesn't surface a misleading
        # warning to a user who hasn't pasted a token yet.
        state = sd.DaemonState()
        resp = _call(state, {
            "cmd": "handshake", "request_id": "r",
            "cookies": "", "rd_token": None,
            "settings": {}, "paths": {},
        })
        self.assertTrue(resp["ok"])
        self.assertNotIn("warnings", resp)

    def test_handshake_rejects_non_string_token_without_typeerror(self):
        # M1.1 — defence against a hand-crafted handshake (or a future
        # mis-encoded Rust call) that ships rd_token as a non-string:
        # number, list, or object. Before the type guard, _is_valid_rd_token
        # would TypeError on len()/iteration and the dispatch boundary
        # would render an `internal` error envelope, losing the chance
        # to surface a clear warning. Now: handshake stays ok, state
        # clears to empty, response carries the same rd_token_format_invalid
        # warning shape as the string-malformed path, and the dirty value
        # is NEVER round-tripped back through IPC.
        cases = [
            ("number", 1234567890),
            ("negative_number", -987654321),
            ("float", 12.5),
            ("bool_true", True),
            ("list", ["DIRTY_TOKEN_SENTINEL_LIST"]),
            ("dict", {"DIRTY_KEY": "DIRTY_TOKEN_SENTINEL_DICT"}),
        ]
        for label, bad in cases:
            with self.subTest(label=label):
                state = sd.DaemonState()
                resp = _call(state, {
                    "cmd": "handshake", "request_id": f"r-{label}",
                    "cookies": "",
                    "rd_token": bad,
                    "settings": {}, "paths": {},
                })
                self.assertTrue(resp["ok"], f"{label}: {resp}")
                # Critical: handshake must NOT degrade into an `internal`
                # envelope from a TypeError in the validator.
                self.assertNotIn("error", resp)
                self.assertEqual(state.rd_token, "")
                self.assertTrue(state.handshake_done)
                warnings = resp.get("warnings") or []
                self.assertEqual(
                    [w["code"] for w in warnings],
                    ["rd_token_format_invalid"],
                    f"{label}: {warnings}",
                )
                # Leak check is scoped to the non-protocol part of the
                # response. Including `ok` and `request_id` would create
                # a false positive on small primitives — e.g. bad=True
                # serializes to "true", which always appears as
                # `"ok": true` in the envelope, regardless of leak status.
                payload = {k: v for k, v in resp.items()
                           if k not in ("ok", "request_id")}
                payload_blob = json.dumps(payload, ensure_ascii=False)
                self.assertNotIn(
                    json.dumps(bad, ensure_ascii=False),
                    payload_blob,
                    f"{label} leaked dirty value into response payload: {payload_blob}",
                )

    def test_handshake_empty_string_token_does_not_warn(self):
        # Explicit "" should behave like None — caller chose to send an
        # empty value rather than omit the field. Either way it's the
        # steady-state "not configured" shape, not a dirty token, so
        # the response must stay silent.
        state = sd.DaemonState()
        resp = _call(state, {
            "cmd": "handshake", "request_id": "r",
            "cookies": "", "rd_token": "",
            "settings": {}, "paths": {},
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(state.rd_token, "")
        self.assertNotIn("warnings", resp)


# ---------------------------------------------------------------------------
# ping
# ---------------------------------------------------------------------------

class Ping(unittest.TestCase):
    def test_ping_returns_uptime(self):
        state = sd.DaemonState()
        resp = _call(state, {"cmd": "ping", "request_id": "r1"})
        self.assertTrue(resp["ok"])
        self.assertIn("uptime_seconds", resp)
        self.assertGreaterEqual(resp["uptime_seconds"], 0)


# ---------------------------------------------------------------------------
# fetch_javdb
# ---------------------------------------------------------------------------

class FetchJavdb(unittest.TestCase):
    def setUp(self):
        self.state = sd.DaemonState()
        self.state.handshake_done = True
        self.state.cookies = {"k": "v"}

    def test_fetch_requires_handshake(self):
        state = sd.DaemonState()
        resp = _call(state, {"cmd": "fetch_javdb", "request_id": "r1",
                             "url": "https://javdb.com/v/x"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_fetch_requires_a_bounded_nonempty_batch_id(self):
        for bad in (None, "", 123, "x" * (sd.MAX_SCRAPE_BATCH_ID_LEN + 1)):
            resp = sd.dispatch(self.state, {
                "cmd": "fetch_javdb", "request_id": "r-batch",
                "url": "https://javdb.com/v/x", "batch_id": bad,
            })
            self.assertFalse(resp["ok"], bad)
            self.assertEqual(resp["error"]["code"], "bad_request", bad)

    def test_fetch_validates_url(self):
        resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                  "url": "not-a-url"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_fetch_rejects_http_scheme(self):
        # JavDB is https-only; accepting plain http:// would only enable
        # MITM against the user's session cookies. Sonar S5332 flags
        # http-accepting endpoints — keep this test as the contract.
        resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                  "url": "http://javdb.com/v/x"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_fetch_rejects_non_javdb_host(self):
        # F-01: requests.Session.get(url, cookies=dict) does NOT scope
        # cookies by host — every cookie in the dict is appended to the
        # outgoing request regardless of `url`. Without an allowlist,
        # any HTTPS URL the caller supplies would leak `_jdb_session`
        # and `cf_clearance`. Reject anything that isn't javdb.com or
        # a .javdb.com subdomain.
        with mock.patch.object(sd, "create_session") as cs, \
             mock.patch.object(sd, "fetch_magnets") as fm:
            resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                      "url": "https://attacker.example/leak"})
            self.assertFalse(resp["ok"])
            self.assertEqual(resp["error"]["code"], "bad_request")
            # Critical: cookies must NOT reach the network layer.
            cs.assert_not_called()
            fm.assert_not_called()

    def test_fetch_rejects_lookalike_host(self):
        # `javdb.com.attacker.example` is a subdomain of attacker.example,
        # NOT of javdb.com. `endswith` without the leading dot would
        # have matched it — guard against the classic suffix bypass.
        resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                  "url": "https://evil.javdb.com.attacker.example/"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_fetch_rejects_url_with_userinfo_pointing_elsewhere(self):
        # `https://javdb.com@attacker.example/...` parses with hostname
        # = attacker.example. Must be rejected.
        resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                  "url": "https://javdb.com@attacker.example/p"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_fetch_accepts_subdomain_of_javdb(self):
        # `*.javdb.com` is allowed (mirrors, regional fronts).
        with mock.patch.object(sd, "create_session",
                               return_value=(mock.MagicMock(), "mock_engine")), \
             mock.patch.object(sd, "fetch_magnets") as mock_fetch:
            mock_fetch.return_value = {
                "url": "https://en.javdb.com/v/x", "code": "", "title": "",
                "error": "", "magnets": [],
            }
            resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                      "url": "https://en.javdb.com/v/x"})
        self.assertTrue(resp["ok"])

    def test_fetch_host_match_is_case_insensitive(self):
        with mock.patch.object(sd, "create_session",
                               return_value=(mock.MagicMock(), "mock_engine")), \
             mock.patch.object(sd, "fetch_magnets") as mock_fetch:
            mock_fetch.return_value = {
                "url": "https://JAVDB.com/v/x", "code": "", "title": "",
                "error": "", "magnets": [],
            }
            resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                      "url": "https://JAVDB.com/v/x"})
        self.assertTrue(resp["ok"])

    def test_fetch_returns_handles_and_redacted_magnets(self):
        full_magnet = (
            "magnet:?xt=urn:btih:"
            "0123456789abcdef"
            "&dn=ABC-123"
        )
        with mock.patch.object(sd, "create_session",
                               return_value=(mock.MagicMock(), "mock_engine")), \
             mock.patch.object(sd, "fetch_magnets") as mock_fetch:
            mock_fetch.return_value = {
                "url": "https://javdb.com/v/x",
                "code": "ABC-123",
                "title": "fixture",
                "error": "",
                "magnets": [
                    {"name": "ABC-123", "size": "5GB",
                     "tags": ["high-def"], "date": "2026-01-01",
                     "magnet": full_magnet},
                ],
            }
            resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                      "url": "https://javdb.com/v/x"})

        self.assertTrue(resp["ok"])
        result = resp["result"]
        self.assertEqual(result["code"], "ABC-123")
        self.assertEqual(result["magnet_count"], 1)
        self.assertEqual(result["engine"], "mock_engine")
        m = result["magnets"][0]
        self.assertTrue(m["handle_id"].startswith("h-"))
        # Redacted magnet must not contain full hash, dn=, or query body
        self.assertEqual(m["magnet_redacted"],
                         "magnet:?xt=urn:btih:01234567...")
        self.assertNotIn("dn=", m["magnet_redacted"])
        self.assertNotIn("ABC-123", m["magnet_redacted"])
        # Handle resolves to the full magnet
        self.assertEqual(self.state.magnets[m["handle_id"]], full_magnet)

    def test_fetch_403_maps_to_cloudflare_block(self):
        with mock.patch.object(sd, "create_session",
                               return_value=(mock.MagicMock(), "mock_engine")), \
             mock.patch.object(sd, "fetch_magnets") as mock_fetch:
            mock_fetch.return_value = {
                "url": "https://javdb.com/v/x",
                "code": "", "title": "", "error": "HTTP 403",
                "magnets": [],
            }
            resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                      "url": "https://javdb.com/v/x"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "cloudflare_block")

    def test_fetch_uncaught_exception_redacted(self):
        with mock.patch.object(sd, "create_session",
                               side_effect=RuntimeError("secret-leak")):
            resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                      "url": "https://javdb.com/v/x"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "network")
        # Message must not echo the raised exception text
        self.assertNotIn("secret-leak", resp["error"]["message"])

    def test_is_javdb_host_empty_returns_false(self):
        # Empty / None hostnames (urlparse on a malformed URL) must be
        # rejected — never matched against the allowlist.
        self.assertFalse(sd._is_javdb_host(""))

    def test_fetch_malformed_url_rejected(self):
        # urllib.parse.urlparse raises ValueError on certain IPv6-like
        # inputs ("https://["). The handler must convert that into a
        # bad_request error envelope, not let it bubble up.
        with mock.patch.object(sd.urllib.parse, "urlparse",
                               side_effect=ValueError("malformed")):
            resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                      "url": "https://[/v/x"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_fetch_non_403_network_error_passes_through(self):
        # Errors that don't contain "403" map to the generic network
        # error code, not cloudflare_block.
        with mock.patch.object(sd, "create_session",
                               return_value=(mock.MagicMock(), "mock_engine")), \
             mock.patch.object(sd, "fetch_magnets") as mock_fetch:
            mock_fetch.return_value = {
                "url": "https://javdb.com/v/x",
                "code": "", "title": "", "error": "HTTP 500 server error",
                "magnets": [],
            }
            resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                      "url": "https://javdb.com/v/x"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "network")
        self.assertIn("HTTP 500", resp["error"]["message"])

    def test_fetch_429_propagates_and_caps_retry_after_in_network_error(self):
        for raw_ra, expected_suffix in [
            (5.0, "(Retry-After: 5s)"),
            (2.5, "(Retry-After: 2.5s)"),
            (9999.0, "(Retry-After: 60s)"),
        ]:
            with self.subTest(raw_ra=raw_ra):
                with mock.patch.object(sd, "create_session",
                                       return_value=(mock.MagicMock(), "mock_engine")), \
                     mock.patch.object(sd, "fetch_magnets") as mock_fetch:
                    mock_fetch.return_value = {
                        "url": "https://javdb.com/v/x",
                        "code": "", "title": "", "error": "HTTP 429",
                        "retry_after": raw_ra,
                        "magnets": [],
                    }
                    resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                              "url": "https://javdb.com/v/x"})
                self.assertFalse(resp["ok"])
                self.assertEqual(resp["error"]["code"], "network")
                self.assertEqual(resp["error"]["message"], f"HTTP 429 {expected_suffix}")

    def test_fetch_javdb_drops_non_magnet_href(self):
        with mock.patch.object(sd, "create_session",
                               return_value=(mock.MagicMock(), "mock_engine")), \
             mock.patch.object(sd, "fetch_magnets") as mock_fetch:
            mock_fetch.return_value = {
                "url": "https://javdb.com/v/x",
                "code": "XYZ-123",
                "title": "fixture",
                "error": "",
                "magnets": [
                    {"name": "evil1", "size": "1GB", "tags": [], "date": "",
                     "magnet": "https://evil.example/pwn"},
                    {"name": "evil2", "size": "1GB", "tags": [], "date": "",
                     "magnet": "javascript:alert(1)"},
                ],
            }
            resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                      "url": "https://javdb.com/v/x"})

        self.assertTrue(resp["ok"])
        self.assertEqual(resp["result"]["magnets"], [])
        self.assertEqual(self.state.magnets, {})

    def test_fetch_javdb_non_magnet_cannot_collide_with_real_magnet(self):
        poison_magnet = "btih:c12fe1c06bba254a9dc9f519b335aa7c1367a88a"
        real_magnet = "magnet:?xt=urn:btih:c12fe1c06bba254a9dc9f519b335aa7c1367a88a&dn=REAL"
        with mock.patch.object(sd, "create_session",
                               return_value=(mock.MagicMock(), "mock_engine")), \
             mock.patch.object(sd, "fetch_magnets") as mock_fetch:
            mock_fetch.return_value = {
                "url": "https://javdb.com/v/x",
                "code": "XYZ-123",
                "title": "fixture",
                "error": "",
                "magnets": [
                    {"name": "poison", "size": "1GB", "tags": [], "date": "",
                     "magnet": poison_magnet},
                    {"name": "real", "size": "1GB", "tags": [], "date": "",
                     "magnet": real_magnet},
                ],
            }
            resp = _call(self.state, {"cmd": "fetch_javdb", "request_id": "r1",
                                      "url": "https://javdb.com/v/x"})

        self.assertTrue(resp["ok"])
        magnets = resp["result"]["magnets"]
        self.assertEqual(len(magnets), 1)
        real_handle = magnets[0]["handle_id"]
        resolve_resp = _call(self.state, {"cmd": "resolve_magnet", "request_id": "r2",
                                          "handle_id": real_handle})
        self.assertTrue(resolve_resp["ok"])
        self.assertTrue(resolve_resp["magnet"].startswith("magnet:"))

    def test_dedupe_key_fallback_is_namespaced(self):
        non_btih = "some-non-btih-string"
        key = sd._magnet_dedupe_key(non_btih)
        self.assertTrue(key.startswith("raw:"))
        btih_key = sd._magnet_dedupe_key("magnet:?xt=urn:btih:some-non-btih-string")
        self.assertNotEqual(key, btih_key)




# ---------------------------------------------------------------------------
# resolve_magnet / resolve_magnets / forget_magnets
# ---------------------------------------------------------------------------

class ResolveMagnet(unittest.TestCase):
    def setUp(self):
        self.state = sd.DaemonState()
        self.full = (
            "magnet:?xt=urn:btih:"
            "0123456789abcdef&dn=test"
        )
        self.state.magnets["h-known"] = self.full

    def test_resolve_known(self):
        resp = _call(self.state, {"cmd": "resolve_magnet", "request_id": "r1",
                                  "handle_id": "h-known"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["magnet"], self.full)

    def test_resolve_unknown_returns_unknown_handle(self):
        resp = _call(self.state, {"cmd": "resolve_magnet", "request_id": "r1",
                                  "handle_id": "h-stale"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "unknown_handle")

    def test_resolve_handle_id_must_be_string(self):
        resp = _call(self.state, {"cmd": "resolve_magnet", "request_id": "r1",
                                  "handle_id": 42})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")


class ResolveMagnetsPlural(unittest.TestCase):
    def setUp(self):
        self.state = sd.DaemonState()
        self.state.magnets["h-1"] = "magnet:?xt=urn:btih:aaaa1111&dn=a"
        self.state.magnets["h-2"] = "magnet:?xt=urn:btih:bbbb2222&dn=b"

    def test_partial_success(self):
        resp = _call(self.state, {
            "cmd": "resolve_magnets", "request_id": "r1",
            "handle_ids": ["h-1", "h-stale", "h-2"],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(len(resp["magnets"]), 2)
        self.assertEqual(resp["unknown"], ["h-stale"])
        # Both magnets resolved
        magnets_by_id = {m["handle_id"]: m["magnet"] for m in resp["magnets"]}
        self.assertEqual(magnets_by_id["h-1"], self.state.magnets["h-1"])
        self.assertEqual(magnets_by_id["h-2"], self.state.magnets["h-2"])

    def test_handle_ids_must_be_list(self):
        resp = _call(self.state, {"cmd": "resolve_magnets", "request_id": "r1",
                                  "handle_ids": "not-a-list"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_non_string_handle_id_becomes_unknown(self):
        # If the caller passes a non-string entry (e.g. accidentally an int)
        # it's coerced to str and reported as unknown — never crashes.
        resp = _call(self.state, {
            "cmd": "resolve_magnets", "request_id": "r1",
            "handle_ids": ["h-1", 42, None, "h-2"],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(len(resp["magnets"]), 2)
        # Both non-string entries surface in "unknown" as their str() form.
        self.assertIn("42", resp["unknown"])
        self.assertIn("None", resp["unknown"])


class ForgetMagnets(unittest.TestCase):
    def test_forget_clears_table(self):
        state = sd.DaemonState()
        state.magnets["h-1"] = "m1"
        state.magnets["h-2"] = "m2"
        state.magnet_to_handle["m1"] = "h-1"
        state.magnet_to_handle["m2"] = "h-2"
        resp = _call(state, {"cmd": "forget_magnets", "request_id": "r1"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["forgot"], 2)
        self.assertEqual(state.magnets, {})
        self.assertEqual(state.magnet_to_handle, {})

    def test_forget_empty_returns_zero(self):
        state = sd.DaemonState()
        resp = _call(state, {"cmd": "forget_magnets", "request_id": "r1"})
        self.assertEqual(resp["forgot"], 0)

    def test_forget_subset(self):
        state = sd.DaemonState()
        # 1. Register two BTIH magnets via register_magnets
        m1 = "magnet:?xt=urn:btih:0201592f00000000000000000000000000000001"
        m2 = "magnet:?xt=urn:btih:0201592f00000000000000000000000000000002"
        reg1 = _call(state, {"cmd": "register_magnets", "request_id": "r1", "magnets": [m1, m2]})
        h1 = reg1["registered"][0]["handle_id"]
        h2 = reg1["registered"][1]["handle_id"]

        # 2. Forget h1
        resp = _call(state, {"cmd": "forget_magnets", "request_id": "r2", "handle_ids": [h1]})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["forgot"], 1)
        self.assertNotIn(h1, state.magnets)
        self.assertIn(h2, state.magnets)

        # 3. Check reverse index cleanup for normalized key
        key1 = sd._magnet_dedupe_key(m1)
        key2 = sd._magnet_dedupe_key(m2)
        self.assertNotIn(key1, state.magnet_to_handle)
        self.assertEqual(state.magnet_to_handle[key2], h2)

        # 4. Re-register m1: must allocate a NEW handle, deduped must be False, and it must resolve cleanly
        reg2 = _call(state, {"cmd": "register_magnets", "request_id": "r3", "magnets": [m1]})
        h1_new = reg2["registered"][0]["handle_id"]
        self.assertNotEqual(h1_new, h1)
        self.assertFalse(reg2["registered"][0]["deduped"])

        resolve_resp = _call(state, {"cmd": "resolve_magnet", "request_id": "r4", "handle_id": h1_new})
        self.assertTrue(resolve_resp["ok"])
        self.assertEqual(resolve_resp["magnet"], m1)

    def test_forget_empty_array_noop(self):
        state = sd.DaemonState()
        state.magnets["h-1"] = "m1"
        resp = _call(state, {"cmd": "forget_magnets", "request_id": "r1", "handle_ids": []})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["forgot"], 0)
        self.assertIn("h-1", state.magnets)

    def test_forget_duplicate_and_unknown(self):
        state = sd.DaemonState()
        state.magnets["h-1"] = "m1"
        state.magnet_to_handle["m1"] = "h-1"
        resp = _call(state, {"cmd": "forget_magnets", "request_id": "r1", "handle_ids": ["h-1", "h-1", "unknown-h"]})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["forgot"], 1)
        self.assertNotIn("h-1", state.magnets)

    def test_forget_mixed_types_returns_invalid_and_no_mutation(self):
        state = sd.DaemonState()
        state.magnets["h-1"] = "m1"
        state.magnets["h-2"] = "m2"
        state.magnet_to_handle["m1"] = "h-1"
        state.magnet_to_handle["m2"] = "h-2"
        resp = _call(state, {"cmd": "forget_magnets", "request_id": "r1", "handle_ids": ["h-1", {}, 42]})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")
        # Ensure NO partial deletion occurred
        self.assertEqual(len(state.magnets), 2)
        self.assertIn("h-1", state.magnets)
        self.assertIn("h-2", state.magnets)


# ---------------------------------------------------------------------------
# update_settings / cancel
# ---------------------------------------------------------------------------

class UpdateSettings(unittest.TestCase):
    def test_replaces_settings(self):
        state = sd.DaemonState()
        state.settings = {"ui": {"theme": "light"}}
        resp = _call(state, {"cmd": "update_settings", "request_id": "r1",
                             "settings": {"ui": {"theme": "dark"}}})
        self.assertTrue(resp["ok"])
        self.assertEqual(state.settings, {"ui": {"theme": "dark"}})

    def test_no_settings_keeps_existing(self):
        state = sd.DaemonState()
        state.settings = {"a": 1}
        resp = _call(state, {"cmd": "update_settings", "request_id": "r1"})
        self.assertTrue(resp["ok"])
        self.assertEqual(state.settings, {"a": 1})

    def test_update_settings_non_dict_returns_bad_request(self):
        state = sd.DaemonState()
        resp = _call(state, {"cmd": "update_settings", "request_id": "r1", "settings": "dark"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")


class Cancel(unittest.TestCase):
    def test_cancel_acknowledged(self):
        state = sd.DaemonState()
        resp = _call(state, {"cmd": "cancel", "request_id": "r1"})
        self.assertTrue(resp["ok"])


# ---------------------------------------------------------------------------
# Unknown / malformed
# ---------------------------------------------------------------------------

class UnknownCommand(unittest.TestCase):
    def test_unknown_returns_bad_request(self):
        state = sd.DaemonState()
        resp = _call(state, {"cmd": "no_such_command", "request_id": "r1"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_missing_cmd_returns_bad_request(self):
        state = sd.DaemonState()
        resp = _call(state, {"request_id": "r1"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_non_string_cmd_returns_bad_request(self):
        # cmd field present but not a string → bad_request, not internal.
        state = sd.DaemonState()
        resp = _call(state, {"cmd": 123, "request_id": "r1"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")


class DispatchInternalError(unittest.TestCase):
    """`dispatch` is the IPC boundary that catches uncaught handler
    exceptions and renders them as `internal` envelopes — exception bodies
    must NEVER cross the boundary verbatim (could contain tokens, cookies,
    paths). Test by patching a registered handler to raise.

    Contract (see `_err` + the dispatch except-clause):
      - code = "internal"
      - message = "<ExcType>: <redacted>" (type name is OK; body is NOT)
      - internal = "" (default; the redacted marker stays in `message`)
    """

    def test_handler_exception_rendered_as_internal(self):
        state = sd.DaemonState()
        # cmd_ping always succeeds; swap its DISPATCH entry to a raiser.
        original = sd.DISPATCH["ping"]
        sd.DISPATCH["ping"] = mock.MagicMock(
            side_effect=RuntimeError("secret-traceback-leak-XYZ"))
        try:
            resp = _call(state, {"cmd": "ping", "request_id": "r"})
        finally:
            sd.DISPATCH["ping"] = original
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "internal")
        self.assertEqual(resp["request_id"], "r")
        # Type marker lives in `message` (e.g. "RuntimeError: <redacted>"),
        # which is fine — the rule is "don't leak the secret body".
        self.assertIn("RuntimeError", resp["error"]["message"])
        self.assertIn("<redacted>", resp["error"]["message"])
        # Neither field may echo the raised exception body.
        self.assertNotIn("secret-traceback-leak-XYZ", resp["error"]["message"])
        self.assertNotIn("secret-traceback-leak-XYZ", resp["error"]["internal"])


# ---------------------------------------------------------------------------
# Error envelope shape
# ---------------------------------------------------------------------------

class ErrorEnvelope(unittest.TestCase):
    def test_error_has_code_message_internal(self):
        state = sd.DaemonState()
        resp = _call(state, {"cmd": "no_such_command", "request_id": "r1"})
        self.assertFalse(resp["ok"])
        err = resp["error"]
        self.assertIn("code", err)
        self.assertIn("message", err)
        self.assertIn("internal", err)


# ---------------------------------------------------------------------------
# run_daemon — end-to-end via io.StringIO streams
# ---------------------------------------------------------------------------

class DaemonLoop(unittest.TestCase):
    def test_full_session_hello_handshake_ping_shutdown(self):
        commands = [
            {"cmd": "hello", "protocol_version": 1, "request_id": "r1"},
            {"cmd": "handshake", "request_id": "r2",
             "cookies": "k=v", "rd_token": None, "settings": {}, "paths": {}},
            {"cmd": "ping", "request_id": "r3"},
            {"cmd": "shutdown", "request_id": "r4"},
        ]
        stdin = io.StringIO("\n".join(json.dumps(c) for c in commands) + "\n")
        stdout = io.StringIO()
        self.assertIsNone(sd.run_daemon(stdin, stdout))

        responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line]
        self.assertEqual(len(responses), 4)
        for i, expected_id in enumerate(["r1", "r2", "r3", "r4"]):
            self.assertEqual(responses[i]["request_id"], expected_id)
            self.assertTrue(responses[i]["ok"], f"response {i}: {responses[i]}")

    def test_invalid_json_produces_bad_request_envelope(self):
        stdin = io.StringIO("not-json\n")
        stdout = io.StringIO()
        sd.run_daemon(stdin, stdout)
        resp = json.loads(stdout.getvalue().splitlines()[0])
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_non_object_json_produces_bad_request_envelope(self):
        stdin = io.StringIO("[1, 2, 3]\n")
        stdout = io.StringIO()
        sd.run_daemon(stdin, stdout)
        resp = json.loads(stdout.getvalue().splitlines()[0])
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_eof_exits_cleanly(self):
        stdin = io.StringIO("")
        stdout = io.StringIO()
        self.assertIsNone(sd.run_daemon(stdin, stdout))
        self.assertEqual(stdout.getvalue(), "")

    def test_blank_lines_between_commands_are_skipped(self):
        # Mixing blank lines and whitespace-only lines into the stream must
        # not produce error envelopes — they are simply skipped. Without
        # this, an editor adding trailing newlines could spam bad_request
        # envelopes back to the Rust caller.
        commands = [
            {"cmd": "ping", "request_id": "r1"},
            {"cmd": "shutdown", "request_id": "r2"},
        ]
        stdin = io.StringIO(
            json.dumps(commands[0]) + "\n"
            "\n"        # blank line
            "   \n"     # whitespace only
            + json.dumps(commands[1]) + "\n"
        )
        stdout = io.StringIO()
        self.assertIsNone(sd.run_daemon(stdin, stdout))
        responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line]
        # Exactly two responses — the two commands. Blank lines emit nothing.
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["request_id"], "r1")
        self.assertEqual(responses[1]["request_id"], "r2")
        for r in responses:
            self.assertTrue(r["ok"])

    def test_run_daemon_stops_after_shutdown_even_if_more_lines_follow(self):
        # Lines after shutdown should be ignored; the daemon must exit
        # cleanly at the shutdown ack — anything else would mean a hung
        # session in a misbehaving stdin.
        stdin = io.StringIO(
            json.dumps({"cmd": "shutdown", "request_id": "r"}) + "\n"
            + json.dumps({"cmd": "ping", "request_id": "should-not-fire"}) + "\n"
        )
        stdout = io.StringIO()
        self.assertIsNone(sd.run_daemon(stdin, stdout))
        responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line]
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["request_id"], "r")


# ---------------------------------------------------------------------------
# M5: Real-Debrid commands
#
# realdebrid.RealDebrid is mocked at the import boundary so no HTTP / token /
# network is exercised. We assert the protocol envelope, not the RD library.
# ---------------------------------------------------------------------------


def _rd_state(token: str = "tok-x", settings: dict | None = None) -> "sd.DaemonState":
    state = sd.DaemonState()
    state.handshake_done = True
    state.rd_token = token
    state.settings = settings or {"rd": {"file_pick": "smart", "min_size_mb": 500,
                                          "cache_wait_seconds": 15}}
    return state


class RdUser(unittest.TestCase):
    def test_returns_user_snapshot_on_success(self):
        state = _rd_state()
        fake = mock.MagicMock()
        user_info = {
            "username": "alice", "type": "premium",
            "expiration": "2026-12-01", "points": 9999,
        }
        fake.user.return_value = user_info
        fake._request.return_value = user_info
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {"cmd": "rd_user", "request_id": "r"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["user"]["username"], "alice")
        self.assertEqual(resp["user"]["type"], "premium")

    def test_no_token_returns_rd_no_token(self):
        state = sd.DaemonState()
        state.handshake_done = True
        state.rd_token = ""
        resp = _call(state, {"cmd": "rd_user", "request_id": "r"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "rd_no_token")

    def test_token_override_probes_without_state_token(self):
        state = sd.DaemonState()
        state.handshake_done = True  # but state.rd_token = ""
        fake = mock.MagicMock()
        user_info = {"username": "bob", "type": "premium",
                     "expiration": "", "points": 0}
        fake.user.return_value = user_info
        fake._request.return_value = user_info
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {
                "cmd": "rd_user", "request_id": "r", "token": "candidate",
            })
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["user"]["username"], "bob")

    def test_invalid_token_classified_as_rd_token_invalid(self):
        from realdebrid import RealDebridError
        state = _rd_state()
        with mock.patch.object(sd, "_rd_client",
                               side_effect=RealDebridError("HTTP 401: token 無效或已過期")):
            resp = _call(state, {"cmd": "rd_user", "request_id": "r"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "rd_token_invalid")

    def test_premium_required_classified(self):
        from realdebrid import RealDebridError
        state = _rd_state()
        with mock.patch.object(sd, "_rd_client",
                               side_effect=RealDebridError("HTTP 403: 帳號權限不足")):
            resp = _call(state, {"cmd": "rd_user", "request_id": "r"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "rd_premium_required")

    def test_token_must_be_string_when_provided(self):
        # Non-string token override → bad_request, regardless of state.rd_token.
        state = _rd_state()
        resp = _call(state, {"cmd": "rd_user", "request_id": "r", "token": 1234})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_internal_exception_redacted(self):
        # A non-RealDebridError that escapes _rd_client must bucket to
        # rd_internal and must NOT echo the exception body in the envelope.
        state = _rd_state()
        with mock.patch.object(sd, "_rd_client",
                               side_effect=RuntimeError("secret-payload-XYZ")):
            resp = _call(state, {"cmd": "rd_user", "request_id": "r"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], sd._RD_ERR_INTERNAL)
        self.assertNotIn("secret-payload-XYZ", resp["error"]["message"])
        self.assertNotIn("secret-payload-XYZ", resp["error"]["internal"])


class RdSetToken(unittest.TestCase):
    def _post_handshake_state(self):
        state = sd.DaemonState()
        state.handshake_done = True
        return state

    def test_set_token_updates_state(self):
        state = self._post_handshake_state()
        # 52-char ASCII-alphanumeric matches the current RD token shape.
        token = "A" * 52
        resp = _call(state, {"cmd": "rd_set_token", "request_id": "r", "token": token})
        self.assertTrue(resp["ok"])
        self.assertTrue(resp["set"])
        self.assertEqual(state.rd_token, token)

    def test_null_token_clears_state(self):
        state = self._post_handshake_state()
        state.rd_token = "old"
        resp = _call(state, {"cmd": "rd_set_token", "request_id": "r", "token": None})
        self.assertTrue(resp["ok"])
        self.assertFalse(resp["set"])
        self.assertEqual(state.rd_token, "")

    def test_empty_string_token_clears_state(self):
        # rd_save_token sends `{ "token": Null }` on empty input, but be
        # defensive: an explicit empty string is treated like null —
        # clear, not format error — so callers don't get a confusing
        # `rd_token_format_invalid` from a clear gesture.
        state = self._post_handshake_state()
        state.rd_token = "old"
        resp = _call(state, {"cmd": "rd_set_token", "request_id": "r", "token": ""})
        self.assertTrue(resp["ok"])
        self.assertFalse(resp["set"])
        self.assertEqual(state.rd_token, "")

    def test_non_string_token_rejected(self):
        state = self._post_handshake_state()
        resp = _call(state, {"cmd": "rd_set_token", "request_id": "r", "token": 123})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_requires_handshake(self):
        # F-17: align with rd_send_magnet — without handshake, calling
        # rd_set_token must error. Defence in depth against any future
        # caller that tries to push a token before the protocol is
        # established.
        state = sd.DaemonState()  # handshake_done = False
        resp = _call(state, {
            "cmd": "rd_set_token", "request_id": "r", "token": "A" * 52,
        })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")
        # And the token must NOT have been stored.
        self.assertEqual(state.rd_token, "")

    def test_rejects_token_with_dash(self):
        # F-04: RD tokens are ASCII-alphanumeric. A paste that brings in
        # punctuation (a stray dash, a wrapping comment, etc.) must be
        # refused so a malformed value never gets persisted as a token.
        state = self._post_handshake_state()
        resp = _call(state, {
            "cmd": "rd_set_token", "request_id": "r", "token": "abc-123",
        })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")
        self.assertEqual(state.rd_token, "")

    def test_rejects_token_with_whitespace(self):
        state = self._post_handshake_state()
        resp = _call(state, {
            "cmd": "rd_set_token", "request_id": "r", "token": "abc 123",
        })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_rejects_token_with_newline(self):
        # Most common copy-paste accident; explicit assertion.
        state = self._post_handshake_state()
        resp = _call(state, {
            "cmd": "rd_set_token", "request_id": "r", "token": "abc\n",
        })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_rejects_overlong_token(self):
        state = self._post_handshake_state()
        resp = _call(state, {
            "cmd": "rd_set_token", "request_id": "r", "token": "a" * 256,
        })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")
        self.assertEqual(state.rd_token, "")

    def test_rejects_non_ascii_token(self):
        # Unicode digits (e.g. fullwidth) are alnum but NOT ASCII.
        state = self._post_handshake_state()
        resp = _call(state, {
            "cmd": "rd_set_token", "request_id": "r", "token": "ＡＢＣ123",
        })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")


class SetCookies(unittest.TestCase):
    """Cookies live-update path. M9 added this so a cf_clearance refresh
    doesn't need a sidecar restart — the Rust ``migrate_cookies_now`` /
    ``save_cookies`` commands push the new value through this command
    so ``state.cookies`` is current before the next ``fetch_javdb``.
    """

    def _post_handshake_state(self):
        state = sd.DaemonState()
        state.handshake_done = True
        return state

    def test_set_cookies_updates_state(self):
        state = self._post_handshake_state()
        resp = _call(state, {
            "cmd": "set_cookies", "request_id": "r",
            "cookies": "_jdb_session=abc; cf_clearance=xyz; locale=zh",
        })
        self.assertTrue(resp["ok"])
        self.assertTrue(resp["set"])
        self.assertEqual(state.cookies["_jdb_session"], "abc")
        self.assertEqual(state.cookies["cf_clearance"], "xyz")
        self.assertEqual(state.cookies["locale"], "zh")

    def test_set_cookies_replaces_prior_state(self):
        # A subsequent set fully replaces — not merges — so an updated
        # cf_clearance overwrites the previous one cleanly.
        state = self._post_handshake_state()
        state.cookies = {"_jdb_session": "old", "cf_clearance": "stale"}
        resp = _call(state, {
            "cmd": "set_cookies", "request_id": "r",
            "cookies": "_jdb_session=new; cf_clearance=fresh",
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(state.cookies, {
            "_jdb_session": "new",
            "cf_clearance": "fresh",
        })

    def test_null_cookies_clears_state(self):
        state = self._post_handshake_state()
        state.cookies = {"_jdb_session": "old"}
        resp = _call(state, {
            "cmd": "set_cookies", "request_id": "r", "cookies": None,
        })
        self.assertTrue(resp["ok"])
        self.assertFalse(resp["set"])
        self.assertEqual(state.cookies, {})

    def test_empty_string_clears_state(self):
        state = self._post_handshake_state()
        state.cookies = {"_jdb_session": "old"}
        resp = _call(state, {
            "cmd": "set_cookies", "request_id": "r", "cookies": "   ",
        })
        self.assertTrue(resp["ok"])
        self.assertFalse(resp["set"])
        self.assertEqual(state.cookies, {})

    def test_non_string_rejected(self):
        state = self._post_handshake_state()
        resp = _call(state, {
            "cmd": "set_cookies", "request_id": "r", "cookies": 123,
        })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")
        # state must be untouched
        self.assertEqual(state.cookies, {})

    def test_requires_handshake(self):
        # F-17 mirror: without handshake the daemon refuses cookie updates
        # so an out-of-protocol caller can't seed cookies before identity
        # is established.
        state = sd.DaemonState()  # handshake_done = False
        resp = _call(state, {
            "cmd": "set_cookies", "request_id": "r",
            "cookies": "_jdb_session=abc",
        })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")
        self.assertEqual(state.cookies, {})

    def test_crlf_pairs_dropped(self):
        # F-05 lives in parse_cookie_string; this confirms the live-update
        # path also benefits from it (header-injection defence in depth).
        state = self._post_handshake_state()
        resp = _call(state, {
            "cmd": "set_cookies", "request_id": "r",
            "cookies": "good=ok; bad=injection\nattack; other=fine",
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(state.cookies, {"good": "ok", "other": "fine"})


class RdSendMagnet(unittest.TestCase):
    def _state_with_magnet(self):
        state = _rd_state()
        state.magnets["h-1"] = "magnet:?xt=urn:btih:abc&dn=test"
        return state

    def test_handshake_required(self):
        state = sd.DaemonState()
        # handshake_done = False
        state.rd_token = "tok"
        resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r",
                              "handle_id": "h-1"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_no_token_returns_rd_no_token(self):
        state = self._state_with_magnet()
        state.rd_token = ""
        resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r",
                              "handle_id": "h-1"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "rd_no_token")

    def test_unknown_handle(self):
        state = self._state_with_magnet()
        resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r",
                              "handle_id": "h-missing"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "unknown_handle")

    def test_handle_id_must_be_string(self):
        state = self._state_with_magnet()
        # Numeric handle id → bad_request (separate from unknown_handle so
        # the frontend can flag a protocol mistake vs. a missed entry).
        resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r",
                              "handle_id": 42})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_completed_path(self):
        state = self._state_with_magnet()
        fake = mock.MagicMock()
        fake.process_magnet.return_value = {
            "status": "completed",
            "torrent_id": "ABC123",
            "name": "test torrent",
            "links": [{"original": "x", "download": "https://rd/y",
                       "filename": "f.mp4", "filesize": 1234, "streamable": 0}],
        }
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r",
                                  "handle_id": "h-1"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["status"], "completed")
        self.assertEqual(resp["torrent_id"], "ABC123")
        self.assertEqual(len(resp["links"]), 1)
        # process_magnet called with strategy from settings
        kwargs = fake.process_magnet.call_args.kwargs
        self.assertEqual(kwargs["strategy"], "smart")
        self.assertEqual(kwargs["cache_wait"], 15)

    def test_unicode_digit_override_falls_back_without_internal_error(self):
        state = self._state_with_magnet()
        fake = mock.MagicMock()
        fake.process_magnet.return_value = {
            "status": "completed", "torrent_id": "T", "name": "n", "links": [],
        }
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {
                "cmd": "rd_send_magnet", "request_id": "r", "handle_id": "h-1",
                "cache_wait": "²",
            })
        self.assertTrue(resp["ok"], resp)
        self.assertEqual(fake.process_magnet.call_args.kwargs["cache_wait"], 15)

    def test_pending_path(self):
        state = self._state_with_magnet()
        fake = mock.MagicMock()
        fake.process_magnet.return_value = {
            "status": "pending",
            "torrent_id": "XYZ",
            "name": "n",
            "rd_status": "downloading",
            "progress": 12.5,
            "files_selected": True,
        }
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r",
                                  "handle_id": "h-1"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["status"], "pending")
        self.assertEqual(resp["torrent_id"], "XYZ")
        self.assertEqual(resp["rd_status"], "downloading")
        self.assertEqual(resp["progress"], 12.5)
        self.assertEqual(resp["strategy"], "smart")
        self.assertTrue(resp["files_selected"])

    def test_strategy_override_in_request(self):
        state = self._state_with_magnet()
        fake = mock.MagicMock()
        fake.process_magnet.return_value = {"status": "completed",
                                             "torrent_id": "T", "name": "n",
                                             "links": []}
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            _call(state, {"cmd": "rd_send_magnet", "request_id": "r",
                           "handle_id": "h-1", "strategy": "largest",
                           "cache_wait": 5, "min_size_mb": 1000})
        # Override flowed through to process_magnet
        kwargs = fake.process_magnet.call_args.kwargs
        self.assertEqual(kwargs["strategy"], "largest")
        self.assertEqual(kwargs["cache_wait"], 5)

    def test_cache_wait_from_settings_respected_when_request_provides_value(self):
        state = self._state_with_magnet()
        state.settings = {"rd": {"cache_wait_seconds": 120}}
        fake = mock.MagicMock()
        fake.process_magnet.return_value = {"status": "completed", "torrent_id": "T", "name": "n", "links": []}

        captured_client_kwargs = {}
        def fake_rd_client(st, min_size_mb=500, deadline=None):
            captured_client_kwargs["deadline"] = deadline
            return fake

        import time
        now = time.monotonic()
        with mock.patch.object(sd, "_rd_client", side_effect=fake_rd_client):
            resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r", "handle_id": "h-1", "cache_wait": 120})

        self.assertTrue(resp["ok"])
        process_kwargs = fake.process_magnet.call_args.kwargs
        self.assertEqual(process_kwargs["cache_wait"], 120)
        deadline = captured_client_kwargs["deadline"]
        self.assertIsNotNone(deadline)
        self.assertGreaterEqual(deadline - now, 190.0)

    def test_cache_wait_clamped_to_15_when_request_omits_field(self):
        state = self._state_with_magnet()
        state.settings = {"rd": {"cache_wait_seconds": 300}}
        fake = mock.MagicMock()
        fake.process_magnet.return_value = {"status": "completed", "torrent_id": "T", "name": "n", "links": []}

        captured_client_kwargs = {}
        def fake_rd_client(st, min_size_mb=500, deadline=None):
            captured_client_kwargs["deadline"] = deadline
            return fake

        import time
        now = time.monotonic()
        with mock.patch.object(sd, "_rd_client", side_effect=fake_rd_client):
            resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r", "handle_id": "h-1"})

        self.assertTrue(resp["ok"])
        process_kwargs = fake.process_magnet.call_args.kwargs
        self.assertEqual(process_kwargs["cache_wait"], 15)
        deadline = captured_client_kwargs["deadline"]
        self.assertIsNotNone(deadline)
        self.assertLessEqual(deadline - now, 91.0)

    def test_cache_wait_bool_not_treated_as_int(self):
        state = self._state_with_magnet()
        state.settings = {"rd": {"cache_wait_seconds": 15}}
        fake = mock.MagicMock()
        fake.process_magnet.return_value = {"status": "completed", "torrent_id": "T", "name": "n", "links": []}

        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r", "handle_id": "h-1", "cache_wait": True})

        self.assertTrue(resp["ok"])
        process_kwargs = fake.process_magnet.call_args.kwargs
        self.assertEqual(process_kwargs["cache_wait"], 15)

    def test_magnet_error_classified(self):
        from realdebrid import RealDebridError
        state = self._state_with_magnet()
        with mock.patch.object(sd, "_rd_client",
                               side_effect=RealDebridError("磁力解析失敗: bad torrent")):
            resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r",
                                  "handle_id": "h-1"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "rd_magnet_error")

    def test_rd_torrents_cache_single_flight_within_ttl(self):
        state = _rd_state()
        state.magnets["h-1"] = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=A"
        state.magnets["h-2"] = "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&dn=B"
        fake = mock.MagicMock()
        fake.list_torrents.return_value = [
            {
                "id": "T-EXIST",
                "hash": "0123456789abcdef0123456789abcdef01234567",
                "status": "downloaded",
            }
        ]
        fake.process_magnet.return_value = {
            "status": "completed",
            "torrent_id": "T-EXIST",
            "name": "A.mp4",
            "links": [],
        }
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            r1 = _call(state, {"cmd": "rd_send_magnet", "request_id": "r1", "handle_id": "h-1"})
            r2 = _call(state, {"cmd": "rd_send_magnet", "request_id": "r2", "handle_id": "h-2"})
        self.assertTrue(r1["ok"])
        self.assertTrue(r2["ok"])
        self.assertEqual(fake.list_torrents.call_count, 1)
        passed_existing = fake.process_magnet.call_args_list[0].kwargs["existing_torrents"]
        self.assertIn("0123456789abcdef0123456789abcdef01234567", passed_existing)

    def test_rd_torrents_cache_cleared_on_token_change_and_clear(self):
        state = _rd_state(token="A" * 52)
        state.magnets["h-1"] = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=A"
        fake = mock.MagicMock()
        fake.list_torrents.return_value = []
        fake.process_magnet.return_value = {
            "status": "completed",
            "torrent_id": "T-1",
            "name": "A.mp4",
            "links": [],
        }
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            _call(state, {"cmd": "rd_send_magnet", "request_id": "r1", "handle_id": "h-1"})
            self.assertEqual(fake.list_torrents.call_count, 1)
            # Token change clears cache
            _call(state, {"cmd": "rd_set_token", "request_id": "r2", "token": "B" * 52})
            self.assertIsNone(state.rd_torrents_cache)
            _call(state, {"cmd": "rd_send_magnet", "request_id": "r3", "handle_id": "h-1"})
            self.assertEqual(fake.list_torrents.call_count, 2)
            # Token clear clears cache
            _call(state, {"cmd": "rd_set_token", "request_id": "r4", "token": ""})
            self.assertIsNone(state.rd_torrents_cache)

    def test_rd_torrents_list_error_fails_open(self):
        from realdebrid import RealDebridError

        state = _rd_state()
        state.magnets["h-1"] = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=A"
        fake = mock.MagicMock()
        fake.list_torrents.side_effect = RealDebridError("HTTP 500: boom")
        fake.process_magnet.return_value = {
            "status": "completed",
            "torrent_id": "T-FALLBACK",
            "name": "A.mp4",
            "links": [],
        }
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r1", "handle_id": "h-1"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["torrent_id"], "T-FALLBACK")
        self.assertIsNone(state.rd_torrents_cache)
        self.assertEqual(fake.process_magnet.call_args.kwargs["existing_torrents"], {})

    def test_classify_rd_error_select_files_500(self):
        self.assertEqual(
            sd._classify_rd_error("RD 選檔失敗 (HTTP 500: internal_error)"),
            "rd_select_files_failed",
        )
        self.assertEqual(
            sd._classify_rd_error("HTTP 500: internal_error"),
            "rd_api_error",
        )
        self.assertEqual(
            sd._classify_rd_error("HTTP 429: too_many_requests"),
            "rd_rate_limited",
        )
        self.assertEqual(
            sd._classify_rd_error("RD 選檔失敗 (HTTP 429: rate limit)"),
            "rd_rate_limited",
        )

    def test_rd_send_magnet_maps_select_files_error_and_blacklists_bad_torrent(self):
        from realdebrid import RealDebridError

        btih = "0123456789abcdef0123456789abcdef01234567"
        state = _rd_state()
        state.magnets["h-1"] = f"magnet:?xt=urn:btih:{btih}&dn=A"
        calls = []

        class FakeClient:
            def __init__(self):
                self.list_calls = 0

            def list_torrents(self, limit=250):
                self.list_calls += 1
                return [
                    {"id": "T-BAD", "hash": btih, "status": "waiting_files_selection"},
                ]

            def process_magnet(
                self, magnet, strategy="smart", cache_wait=15,
                observer=None, existing_torrents=None, on_bad_torrent=None,
            ):
                calls.append(dict(existing_torrents or {}))
                if len(calls) == 1:
                    self.assert_cb = callable(on_bad_torrent)
                    if on_bad_torrent is not None:
                        on_bad_torrent("T-BAD")
                    raise RealDebridError("RD 選檔失敗 (HTTP 500: internal_error)")
                return {
                    "status": "completed",
                    "torrent_id": "T-GOOD",
                    "name": "A.mp4",
                    "links": [],
                }

            def close(self):
                pass

        fake = FakeClient()
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            r1 = _call(state, {"cmd": "rd_send_magnet", "request_id": "r1", "handle_id": "h-1"})
            self.assertFalse(r1["ok"])
            self.assertEqual(r1["error"]["code"], "rd_select_files_failed")
            self.assertIn("T-BAD", state.rd_bad_torrent_ids)
            # Cache hit path must exclude T-BAD
            r2 = _call(state, {"cmd": "rd_send_magnet", "request_id": "r2", "handle_id": "h-1"})
            self.assertTrue(r2["ok"])
            self.assertNotIn(btih, calls[1])

            # Force cache expiry -> fresh list_torrents still returns T-BAD, must still be excluded
            state.rd_torrents_cache_ts = 0.0
            r3 = _call(state, {"cmd": "rd_send_magnet", "request_id": "r3", "handle_id": "h-1"})
            self.assertTrue(r3["ok"])
            self.assertGreaterEqual(fake.list_calls, 2)
            self.assertNotIn(btih, calls[2])

    def test_rd_bad_torrent_ids_cleared_on_token_change(self):
        state = _rd_state(token="A" * 52)
        state.rd_bad_torrent_ids["T-BAD-1"] = 10**12
        # Same token preserves bad list
        _call(state, {"cmd": "rd_set_token", "request_id": "r0", "token": "A" * 52})
        self.assertIn("T-BAD-1", state.rd_bad_torrent_ids)
        # Changing token clears bad list
        _call(state, {"cmd": "rd_set_token", "request_id": "r1", "token": "B" * 52})
        self.assertEqual(state.rd_bad_torrent_ids, {})
        # Clearing token clears bad list
        state.rd_bad_torrent_ids["T-BAD-2"] = 10**12
        _call(state, {"cmd": "rd_set_token", "request_id": "r2", "token": ""})
        self.assertEqual(state.rd_bad_torrent_ids, {})
        # Handshake token change clears bad list
        state.rd_token = "C" * 52
        state.rd_bad_torrent_ids["T-BAD-3"] = 10**12
        _call(state, {
            "cmd": "handshake", "request_id": "r3",
            "cookies": "", "rd_token": "D" * 52, "settings": {}, "paths": {},
        })
        self.assertEqual(state.rd_bad_torrent_ids, {})

    def test_rd_send_magnet_skips_on_bad_torrent_when_process_magnet_does_not_accept_it(self):
        btih = "0123456789abcdef0123456789abcdef01234567"
        state = _rd_state()
        state.magnets["h-1"] = f"magnet:?xt=urn:btih:{btih}&dn=A"
        calls = []

        class FakeNoCallback:
            def list_torrents(self, limit=250):
                return [{"id": "T-1", "hash": btih, "status": "downloaded"}]

            def process_magnet(
                self, magnet, strategy="smart", cache_wait=15,
                observer=None, existing_torrents=None,
            ):
                calls.append({"existing_torrents": dict(existing_torrents or {})})
                return {
                    "status": "completed",
                    "torrent_id": "T-1",
                    "name": "A.mp4",
                    "links": [],
                }

            def close(self):
                pass

        with mock.patch.object(sd, "_rd_client", return_value=FakeNoCallback()):
            resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r1", "handle_id": "h-1"})
        self.assertTrue(resp["ok"], resp)
        self.assertEqual(len(calls), 1)
        self.assertIn(btih, calls[0]["existing_torrents"])

        # Fake that DOES accept on_bad_torrent and raises an internal TypeError
        # must NOT be retried (would risk duplicate addMagnet).
        internal_calls = []

        class FakeInternalTypeError:
            def process_magnet(
                self, magnet, strategy="smart", cache_wait=15,
                observer=None, existing_torrents=None, on_bad_torrent=None,
            ):
                internal_calls.append(callable(on_bad_torrent))
                raise TypeError("internal bug inside process_magnet")

            def close(self):
                pass

        with mock.patch.object(sd, "_rd_client", return_value=FakeInternalTypeError()):
            resp2 = _call(state, {"cmd": "rd_send_magnet", "request_id": "r2", "handle_id": "h-1"})
        self.assertFalse(resp2["ok"])
        self.assertEqual(resp2["error"]["code"], sd._RD_ERR_INTERNAL)
        self.assertEqual(internal_calls, [True])

    def test_rd_bad_torrent_ids_ttl_max_size_and_cache_hit_filter(self):
        import time

        btih_bad = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        btih_good = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        state = _rd_state()
        now = time.monotonic()
        # Pre-seed cache with T-BAD and T-GOOD directly to verify cache-hit filter
        # independently of _mark_rd_torrent_bad eviction.
        state.rd_torrents_cache = {
            btih_bad: {"id": "T-BAD", "hash": btih_bad, "status": "waiting_files_selection"},
            btih_good: {"id": "T-GOOD", "hash": btih_good, "status": "downloaded"},
        }
        state.rd_torrents_cache_ts = now
        state.rd_bad_torrent_ids["T-BAD"] = now + 60.0
        state.rd_bad_torrent_ids["T-EXPIRED"] = now - 1.0

        fake = mock.MagicMock()
        existing = sd._get_rd_existing_torrents(state, fake)
        self.assertNotIn(btih_bad, existing)
        self.assertIn(btih_good, existing)
        self.assertNotIn("T-EXPIRED", state.rd_bad_torrent_ids)
        fake.list_torrents.assert_not_called()

        # Max size cap (512)
        for i in range(sd._RD_BAD_TORRENT_MAX_SIZE + 5):
            sd._mark_rd_torrent_bad(state, f"T-{i}")
        self.assertLessEqual(len(state.rd_bad_torrent_ids), sd._RD_BAD_TORRENT_MAX_SIZE)
        self.assertIn(f"T-{sd._RD_BAD_TORRENT_MAX_SIZE + 4}", state.rd_bad_torrent_ids)

    def test_rd_mark_bad_torrent_evicts_bad_entry_from_cache_without_dropping_healthy_same_hash(self):
        import time

        btih = "cccccccccccccccccccccccccccccccccccccccc"
        state = _rd_state()
        state.rd_torrents_cache = {
            btih: {"id": "T-HEALTHY", "hash": btih, "status": "downloaded"},
        }
        state.rd_torrents_cache_ts = time.monotonic()
        sd._mark_rd_torrent_bad(state, "T-BAD", btih=btih)
        self.assertIn("T-BAD", state.rd_bad_torrent_ids)
        self.assertIn(btih, state.rd_torrents_cache)
        # Now when cache actually holds T-BAD, it must be evicted
        state.rd_torrents_cache[btih] = {
            "id": "T-BAD", "hash": btih, "status": "waiting_files_selection",
        }
        sd._mark_rd_torrent_bad(state, "T-BAD", btih=btih)
        self.assertNotIn(btih, state.rd_torrents_cache)


class RdCheckPending(unittest.TestCase):
    def test_no_token(self):
        state = sd.DaemonState()
        state.handshake_done = True
        state.rd_token = ""
        resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r",
                              "torrent_id": "ABC"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "rd_no_token")

    def test_torrent_id_required(self):
        state = _rd_state()
        resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_completed_returns_links(self):
        state = _rd_state()
        fake = mock.MagicMock()
        fake.check_torrent.return_value = {
            "status": "completed", "name": "n",
            "links": [{"original": "x", "download": "y",
                       "filename": "f", "filesize": 0, "streamable": 0}],
        }
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r",
                                  "torrent_id": "ABC"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["status"], "completed")
        self.assertEqual(resp["torrent_id"], "ABC")
        self.assertEqual(len(resp["links"]), 1)
        # Magnet param was empty (we don't store magnet in pending records)
        kwargs = fake.check_torrent.call_args.kwargs
        self.assertEqual(kwargs["magnet"], "")

    def test_still_pending(self):
        state = _rd_state()
        fake = mock.MagicMock()
        fake.check_torrent.return_value = {
            "status": "pending", "name": "n",
            "rd_status": "downloading", "progress": 30,
        }
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r",
                                  "torrent_id": "ABC"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["status"], "pending")
        self.assertEqual(resp["progress"], 30)

    def test_missing_torrent(self):
        state = _rd_state()
        fake = mock.MagicMock()
        fake.check_torrent.return_value = {"status": "missing", "torrent_id": "ABC"}
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r",
                                  "torrent_id": "ABC"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["status"], "missing")

    def test_torrent_id_non_string_returns_bad_request(self):
        state = _rd_state()
        resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r",
                              "torrent_id": 42})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_torrent_id_empty_string_returns_bad_request(self):
        state = _rd_state()
        resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r",
                              "torrent_id": ""})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_realdebrid_error_classified(self):
        # RealDebridError from check_torrent → mapped via _classify_rd_error
        # (e.g. 401 → rd_token_invalid).
        from realdebrid import RealDebridError
        state = _rd_state()
        with mock.patch.object(sd, "_rd_client",
                               side_effect=RealDebridError("HTTP 401: token 無效")):
            resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r",
                                  "torrent_id": "ABC"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], sd._RD_ERR_AUTH)

    def test_rd_check_pending_select_files_error_returns_code_and_blacklists(self):
        from realdebrid import RealDebridError

        btih = "dddddddddddddddddddddddddddddddddddddddd"
        state = _rd_state()
        state.rd_torrents_cache = {
            btih: {"id": "T-PEND-BAD", "hash": btih, "status": "waiting_files_selection"},
        }
        fake = mock.MagicMock()
        fake.check_torrent.side_effect = RealDebridError("RD 選檔失敗 (HTTP 500: internal_error)")
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {
                "cmd": "rd_check_pending", "request_id": "r", "torrent_id": "T-PEND-BAD",
            })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "rd_select_files_failed")
        self.assertIn("T-PEND-BAD", state.rd_bad_torrent_ids)
        self.assertNotIn(btih, state.rd_torrents_cache)

    def test_internal_exception_redacted(self):
        # Non-RD exception → rd_internal envelope with body redacted.
        state = _rd_state()
        with mock.patch.object(sd, "_rd_client",
                               side_effect=RuntimeError("hidden-trace-XYZ")):
            resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r",
                                  "torrent_id": "ABC"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], sd._RD_ERR_INTERNAL)
        self.assertNotIn("hidden-trace-XYZ", resp["error"]["message"])
        self.assertNotIn("hidden-trace-XYZ", resp["error"]["internal"])


class RdDispatchRegistration(unittest.TestCase):
    def test_dispatch_surface_and_handshake_guards_match_contract(self):
        expected_commands = {
            "hello", "handshake", "ping", "fetch_javdb", "fetch_sehuatang",
            "resolve_magnet", "resolve_magnets", "forget_magnets",
            "register_magnets", "update_settings", "set_cookies",
            "sehuatang_set_cookies", "cancel", "shutdown", "rd_user",
            "rd_set_token", "rd_send_magnet", "rd_check_pending",
            "p115_qr_start", "p115_qr_poll", "p115_qr_exchange",
            "p115_set_cookies", "p115_check_session", "p115_register_ed2k",
            "p115_forget_ed2k", "p115_add_offline", "p115_task_list",
        }
        expected_guarded = {
            "fetch_javdb", "fetch_sehuatang", "set_cookies",
            "sehuatang_set_cookies", "rd_user", "rd_set_token",
            "rd_send_magnet", "rd_check_pending",
            "p115_qr_start", "p115_qr_poll", "p115_qr_exchange",
            "p115_set_cookies", "p115_check_session", "p115_register_ed2k",
            "p115_forget_ed2k", "p115_add_offline", "p115_task_list",
        }
        self.assertEqual(set(sd.DISPATCH), expected_commands)
        guarded = {
            command for command, handler in sd.DISPATCH.items()
            if "if not state.handshake_done:" in inspect.getsource(handler)
        }
        self.assertEqual(guarded, expected_guarded)

    def test_all_rd_commands_dispatchable(self):
        for cmd in ("rd_user", "rd_set_token", "rd_send_magnet", "rd_check_pending"):
            self.assertIn(cmd, sd.DISPATCH, f"{cmd} missing from DISPATCH")

    def test_rd_user_requires_handshake(self):
        state = sd.DaemonState()
        state.handshake_done = False
        with mock.patch.object(sd, "_rd_client") as mock_client:
            resp = _call(state, {"cmd": "rd_user", "request_id": "r1", "token": "a" * 52})
            self.assertFalse(resp["ok"])
            self.assertEqual(resp["error"]["code"], "bad_request")
            self.assertIn("handshake required", resp["error"]["message"])
            mock_client.assert_not_called()


class RegisterMagnets(unittest.TestCase):
    """Paste-raw-magnet path: register magnets straight into the handle table
    without going through a JavDB fetch."""

    def test_registers_unique_magnets(self):
        state = sd.DaemonState()
        m1 = "magnet:?xt=urn:btih:0123456789abcdef&dn=A"
        m2 = "magnet:?xt=urn:btih:fedcba9876543210&dn=B"
        resp = _call(state, {
            "cmd": "register_magnets", "request_id": "r",
            "magnets": [m1, m2],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(len(resp["registered"]), 2)
        self.assertEqual(resp["invalid"], [])
        # Both got distinct handle_ids and the table now holds the full URIs
        ids = {r["handle_id"] for r in resp["registered"]}
        self.assertEqual(len(ids), 2)
        self.assertEqual(state.magnets[resp["registered"][0]["handle_id"]], m1)
        self.assertEqual(state.magnets[resp["registered"][1]["handle_id"]], m2)
        # And only the redacted form is returned
        self.assertTrue(
            resp["registered"][0]["magnet_redacted"].startswith("magnet:?xt=urn:btih:01234567")
        )

    def test_register_magnets_invalid_echo_truncated_to_64_chars(self):
        state = sd.DaemonState()
        long_non_magnet = "http://" + "x" * 100
        long_non_string = {"key": "value" * 20}
        resp = _call(state, {
            "cmd": "register_magnets",
            "request_id": "r",
            "magnets": [long_non_magnet, long_non_string],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(len(resp["invalid"]), 2)
        self.assertLessEqual(len(resp["invalid"][0]), 64)
        self.assertLessEqual(len(resp["invalid"][1]), 64)

    def test_dedupes_identical_magnets(self):
        state = sd.DaemonState()
        m = "magnet:?xt=urn:btih:0123456789abcdef&dn=Same"
        resp = _call(state, {
            "cmd": "register_magnets", "request_id": "r",
            "magnets": [m, m, "  " + m + "  "],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(len(resp["registered"]), 3)
        # Only one handle in the state table
        self.assertEqual(len(state.magnets), 1)
        # All three entries share the same handle_id
        ids = {r["handle_id"] for r in resp["registered"]}
        self.assertEqual(len(ids), 1)
        # The 2nd and 3rd entries are flagged deduped
        self.assertFalse(resp["registered"][0]["deduped"])
        self.assertTrue(resp["registered"][1]["deduped"])
        self.assertTrue(resp["registered"][2]["deduped"])

    def test_invalid_inputs_separated(self):
        state = sd.DaemonState()
        m_ok = "magnet:?xt=urn:btih:abc&dn=X"
        resp = _call(state, {
            "cmd": "register_magnets", "request_id": "r",
            "magnets": [m_ok, "https://not-a-magnet.example", "", 123],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(len(resp["registered"]), 1)
        self.assertEqual(len(resp["invalid"]), 3)
        # Only the valid one ended up in the handle table
        self.assertEqual(len(state.magnets), 1)

    def test_non_list_input_returns_bad_request(self):
        state = sd.DaemonState()
        resp = _call(state, {
            "cmd": "register_magnets", "request_id": "r",
            "magnets": "magnet:?xt=urn:btih:abc",
        })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_empty_list_returns_empty_arrays(self):
        state = sd.DaemonState()
        resp = _call(state, {
            "cmd": "register_magnets", "request_id": "r", "magnets": [],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["registered"], [])
        self.assertEqual(resp["invalid"], [])
        self.assertEqual(len(state.magnets), 0)

    def test_dispatch_registered(self):
        self.assertIn("register_magnets", sd.DISPATCH)

    def test_register_returns_dn_as_name(self):
        """`register_magnets` should expose each input's `dn=` value as
        `name` so the frontend can use it for per-row display in the
        paste-magnet flow."""
        state = sd.DaemonState()
        resp = _call(state, {
            "cmd": "register_magnets", "request_id": "r",
            "magnets": [
                "magnet:?xt=urn:btih:0000000000000000000000000000000000000001&dn=ABC-123",
                "magnet:?xt=urn:btih:0000000000000000000000000000000000000002&dn=%5Bjavdb.com%5DDEF-456",
                "magnet:?xt=urn:btih:0000000000000000000000000000000000000003",  # no dn
            ],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(len(resp["registered"]), 3)
        self.assertEqual(resp["registered"][0]["name"], "ABC-123")
        self.assertEqual(resp["registered"][1]["name"], "[javdb.com]DEF-456")
        self.assertEqual(resp["registered"][2]["name"], "")

    def test_same_magnet_across_requests_reuses_handle(self):
        """Magnet registered in request A, then again in request B → same
        handle, B's row flagged deduped. Prevents the bug where the same
        btih ended up with two handles → two RD sends."""
        state = sd.DaemonState()
        m = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Cross"
        resp_a = _call(state, {
            "cmd": "register_magnets", "request_id": "a", "magnets": [m],
        })
        self.assertTrue(resp_a["ok"])
        h_a = resp_a["registered"][0]["handle_id"]
        self.assertFalse(resp_a["registered"][0]["deduped"])

        resp_b = _call(state, {
            "cmd": "register_magnets", "request_id": "b", "magnets": [m],
        })
        self.assertTrue(resp_b["ok"])
        h_b = resp_b["registered"][0]["handle_id"]
        self.assertEqual(h_a, h_b)
        self.assertTrue(resp_b["registered"][0]["deduped"])
        # Only ONE entry in the forward table even though we called twice.
        self.assertEqual(len(state.magnets), 1)

    def test_mixed_batch_existing_plus_new(self):
        """Batch containing one already-registered magnet plus one new
        magnet: existing returns its prior handle with deduped=True; new
        gets a fresh handle with deduped=False."""
        state = sd.DaemonState()
        m_old = "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&dn=Old"
        m_new = "magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb&dn=New"
        first = _call(state, {
            "cmd": "register_magnets", "request_id": "1", "magnets": [m_old],
        })
        h_old = first["registered"][0]["handle_id"]

        mixed = _call(state, {
            "cmd": "register_magnets", "request_id": "2",
            "magnets": [m_old, m_new],
        })
        self.assertTrue(mixed["ok"])
        self.assertEqual(len(mixed["registered"]), 2)
        rows = {r["handle_id"]: r for r in mixed["registered"]}
        # Old re-appears with same handle + deduped=True
        self.assertIn(h_old, rows)
        self.assertTrue(rows[h_old]["deduped"])
        # New got a fresh handle + deduped=False
        other_ids = [hid for hid in rows if hid != h_old]
        self.assertEqual(len(other_ids), 1)
        self.assertFalse(rows[other_ids[0]]["deduped"])
        # Forward table has both entries; reverse table is consistent.
        self.assertEqual(len(state.magnets), 2)
        self.assertEqual(len(state.magnet_to_handle), 2)

    def test_same_btih_different_dn_dedupes_to_same_handle(self):
        """Same BTIH but different display names → same handle. JavDB
        sometimes emits different `dn=` for the same hash; before the
        BTIH-keyed dedupe these would have become two handles and
        double-billed RD."""
        state = sd.DaemonState()
        hash40 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        m_a = f"magnet:?xt=urn:btih:{hash40}&dn=Title-A"
        m_b = f"magnet:?xt=urn:btih:{hash40}&dn=Title-B"
        resp = _call(state, {
            "cmd": "register_magnets", "request_id": "r",
            "magnets": [m_a, m_b],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(len(resp["registered"]), 2)
        # Same handle for both rows; second is deduped.
        self.assertEqual(
            resp["registered"][0]["handle_id"],
            resp["registered"][1]["handle_id"],
        )
        self.assertFalse(resp["registered"][0]["deduped"])
        self.assertTrue(resp["registered"][1]["deduped"])
        # Forward table holds ONE entry — only the first-seen original
        # text is retained; that's fine since both point at the same
        # torrent content.
        self.assertEqual(len(state.magnets), 1)

    def test_same_btih_different_hash_case_dedupes(self):
        """Hex hash case differences (uppercase vs lowercase) must not
        split into two handles."""
        state = sd.DaemonState()
        lower = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        upper = lower.upper()
        m_lo = f"magnet:?xt=urn:btih:{lower}&dn=lo"
        m_up = f"magnet:?xt=urn:btih:{upper}&dn=up"
        resp = _call(state, {
            "cmd": "register_magnets", "request_id": "r",
            "magnets": [m_lo, m_up],
        })
        self.assertEqual(
            resp["registered"][0]["handle_id"],
            resp["registered"][1]["handle_id"],
        )
        self.assertTrue(resp["registered"][1]["deduped"])
        self.assertEqual(len(state.magnets), 1)

    def test_same_btih_different_parameter_order_dedupes(self):
        """Parameter order in the URI must not affect dedupe — `xt`
        before or after `dn` should still match."""
        state = sd.DaemonState()
        h = "cccccccccccccccccccccccccccccccccccccccc"
        first = _call(state, {
            "cmd": "register_magnets", "request_id": "1",
            "magnets": [f"magnet:?xt=urn:btih:{h}&dn=N&tr=udp://t1"],
        })
        second = _call(state, {
            "cmd": "register_magnets", "request_id": "2",
            "magnets": [f"magnet:?dn=N&tr=udp://t1&xt=urn:btih:{h}"],
        })
        self.assertEqual(
            first["registered"][0]["handle_id"],
            second["registered"][0]["handle_id"],
        )
        self.assertTrue(second["registered"][0]["deduped"])

    def test_same_btih_different_scheme_case_dedupes(self):
        state = sd.DaemonState()
        h = "dddddddddddddddddddddddddddddddddddddddd"
        first = _call(state, {
            "cmd": "register_magnets", "request_id": "1",
            "magnets": [f"magnet:?xt=urn:btih:{h}&dn=lower"],
        })
        second = _call(state, {
            "cmd": "register_magnets", "request_id": "2",
            "magnets": [f"MAGNET:?xt=urn:btih:{h.upper()}&dn=upper"],
        })
        self.assertEqual(
            first["registered"][0]["handle_id"],
            second["registered"][0]["handle_id"],
        )
        self.assertTrue(second["registered"][0]["deduped"])
        self.assertEqual(len(state.magnets), 1)

    def test_dedupe_key_falls_back_when_no_btih(self):
        """No parseable BTIH → fall back to the trimmed full string so
        dedupe still works conservatively. Caller may legitimately
        register an unusual magnet:?xt=urn:sha1:... etc."""
        # Direct unit test of the pure helper (no state involved).
        self.assertEqual(
            sd._magnet_dedupe_key("magnet:?xt=urn:btih:DEADBEEF&dn=A"),
            "btih:deadbeef",
        )
        # No btih → fallback (namespaced with raw:)
        self.assertEqual(
            sd._magnet_dedupe_key("  magnet:?xt=urn:sha1:abc  "),
            "raw:magnet:?xt=urn:sha1:abc",
        )

        # Empty fallback
        self.assertEqual(sd._magnet_dedupe_key("   "), "")

    def test_forget_then_re_register_yields_fresh_handle(self):
        """After forget_magnets clears both tables, registering the same
        magnet text should allocate a new handle (deduped=False), not
        falsely match against a stale reverse-table entry."""
        state = sd.DaemonState()
        m = "magnet:?xt=urn:btih:cccccccccccccccccccccccccccccccccccccccc&dn=Recycle"
        first = _call(state, {
            "cmd": "register_magnets", "request_id": "1", "magnets": [m],
        })
        h_first = first["registered"][0]["handle_id"]
        self.assertFalse(first["registered"][0]["deduped"])

        forgot = _call(state, {
            "cmd": "forget_magnets", "request_id": "f",
        })
        self.assertTrue(forgot["ok"])
        self.assertEqual(state.magnets, {})
        self.assertEqual(state.magnet_to_handle, {})

        second = _call(state, {
            "cmd": "register_magnets", "request_id": "2", "magnets": [m],
        })
        h_second = second["registered"][0]["handle_id"]
        self.assertFalse(second["registered"][0]["deduped"])
        # New handle, distinct from the forgotten one.
        self.assertNotEqual(h_first, h_second)


class RegisterMagnetLimits(unittest.TestCase):
    def _state(self):
        s = sd.DaemonState()
        s.handshake_done = True   # not strictly required by register_magnets but mirror the realistic state
        return s

    def test_rejects_too_many_magnets(self):
        state = self._state()
        payload = ["magnet:?xt=urn:btih:abc"] * (sd.MAX_REGISTER_MAGNETS + 1)
        resp = sd.cmd_register_magnets(state, {"request_id": "r", "magnets": payload})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")
        self.assertEqual(len(state.magnets), 0)

    def test_drops_oversized_uri_to_invalid(self):
        state = self._state()
        long_uri = "magnet:?xt=urn:btih:abc&dn=" + "x" * (sd.MAX_MAGNET_URI_LEN + 10)
        resp = sd.cmd_register_magnets(state, {"request_id": "r",
                                               "magnets": [long_uri, "magnet:?xt=urn:btih:def"]})
        self.assertTrue(resp["ok"])
        # The good one registers; the long one lands in invalid (possibly truncated)
        self.assertEqual(len(resp["registered"]), 1)
        self.assertEqual(len(resp["invalid"]), 1)
        # Invalid entry should be bounded — never echo the full attacker string
        self.assertLessEqual(len(resp["invalid"][0]), 64)

    def test_accepts_uppercase_magnet_scheme(self):
        state = self._state()
        magnet = (
            "MAGNET:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01"
            "&dn=SNOS-192"
        )
        resp = sd.cmd_register_magnets(state, {
            "request_id": "r",
            "magnets": [magnet],
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["invalid"], [])
        self.assertEqual(len(resp["registered"]), 1)
        handle_id = resp["registered"][0]["handle_id"]
        self.assertEqual(state.magnets[handle_id], magnet)
        self.assertEqual(resp["registered"][0]["name"], "SNOS-192")
        self.assertEqual(
            resp["registered"][0]["magnet_redacted"],
            "magnet:?xt=urn:btih:ABCDEF01...",
        )


class FetchJavdbLimits(unittest.TestCase):
    def _state(self):
        s = sd.DaemonState()
        s.handshake_done = True
        return s

    def test_caps_returned_magnets_to_max_fetch(self):
        state = self._state()
        n = sd.MAX_FETCH_MAGNETS + 50
        magnets = [{"magnet": f"magnet:?xt=urn:btih:{i:040x}",
                    "name": "", "size": "", "tags": [], "date": ""}
                   for i in range(n)]
        fake_result = {"url": "https://javdb.com/v/x", "code": "", "title": "",
                       "magnets": magnets, "error": ""}
        with mock.patch.object(sd, "fetch_magnets", return_value=fake_result), \
             mock.patch.object(sd, "create_session",
                               return_value=(mock.MagicMock(), "requests")):
            resp = sd.cmd_fetch_javdb(state, {"request_id": "r",
                                              "url": "https://javdb.com/v/x",
                                              "batch_id": "limits-batch"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["result"]["magnet_count"], sd.MAX_FETCH_MAGNETS)
        self.assertEqual(len(state.magnets), sd.MAX_FETCH_MAGNETS)

    def test_drops_oversized_uri_from_page(self):
        state = self._state()
        short = "magnet:?xt=urn:btih:" + "a" * 40
        long_ = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=" + "y" * (sd.MAX_MAGNET_URI_LEN + 100)
        magnets = [
            {"magnet": short, "name": "ok", "size": "", "tags": [], "date": ""},
            {"magnet": long_, "name": "evil", "size": "", "tags": [], "date": ""},
        ]
        fake_result = {"url": "https://javdb.com/v/x", "code": "", "title": "",
                       "magnets": magnets, "error": ""}
        with mock.patch.object(sd, "fetch_magnets", return_value=fake_result), \
             mock.patch.object(sd, "create_session",
                               return_value=(mock.MagicMock(), "requests")):
            resp = sd.cmd_fetch_javdb(state, {"request_id": "r",
                                              "url": "https://javdb.com/v/x",
                                              "batch_id": "limits-batch"})
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["result"]["magnet_count"], 1)
        # state should hold only the short one
        self.assertEqual(len(state.magnets), 1)
        self.assertEqual(list(state.magnets.values())[0], short)


class SessionCloseContract(unittest.TestCase):
    def _state(self):
        s = sd.DaemonState()
        s.handshake_done = True
        s.rd_token = "tok"
        s.magnets["h-1"] = "magnet:?xt=urn:btih:" + "a" * 40
        return s

    def test_cmd_rd_user_closes_client_on_success_and_error(self):
        state = self._state()
        fake = mock.MagicMock()
        fake.user.return_value = {"username": "u"}
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {"cmd": "rd_user", "request_id": "r"})
        self.assertTrue(resp["ok"])
        fake.close.assert_called_once()

        fake_err = mock.MagicMock()
        from realdebrid import RealDebridError
        fake_err.user.side_effect = RealDebridError("API error")
        with mock.patch.object(sd, "_rd_client", return_value=fake_err):
            resp = _call(state, {"cmd": "rd_user", "request_id": "r"})
        self.assertFalse(resp["ok"])
        fake_err.close.assert_called_once()

    def test_cmd_rd_send_magnet_closes_client_on_success_and_error(self):
        state = self._state()
        fake = mock.MagicMock()
        fake.process_magnet.return_value = {"status": "completed", "torrent_id": "T", "name": "n", "links": []}
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r", "handle_id": "h-1"})
        self.assertTrue(resp["ok"])
        fake.close.assert_called_once()

        fake_err = mock.MagicMock()
        from realdebrid import RealDebridError
        fake_err.process_magnet.side_effect = RealDebridError("process error")
        with mock.patch.object(sd, "_rd_client", return_value=fake_err):
            resp = _call(state, {"cmd": "rd_send_magnet", "request_id": "r", "handle_id": "h-1"})
        self.assertFalse(resp["ok"])
        fake_err.close.assert_called_once()

    def test_cmd_rd_check_pending_closes_client_on_success_and_error(self):
        state = self._state()
        fake = mock.MagicMock()
        fake.check_torrent.return_value = {"status": "completed", "torrent_id": "T", "name": "n", "links": []}
        with mock.patch.object(sd, "_rd_client", return_value=fake):
            resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r", "torrent_id": "T"})
        self.assertTrue(resp["ok"])
        fake.close.assert_called_once()

        fake_err = mock.MagicMock()
        from realdebrid import RealDebridError
        fake_err.check_torrent.side_effect = RealDebridError("check error")
        with mock.patch.object(sd, "_rd_client", return_value=fake_err):
            resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r", "torrent_id": "T"})
        self.assertFalse(resp["ok"])
        fake_err.close.assert_called_once()

    def test_cmd_fetch_javdb_closes_session_on_success_and_error(self):
        state = self._state()
        fake_session = mock.MagicMock()
        fake_result = {"url": "https://javdb.com/v/x", "code": "x", "title": "t", "magnets": [], "error": ""}
        with mock.patch.object(sd, "create_session", return_value=(fake_session, "requests")), \
             mock.patch.object(sd, "fetch_magnets", return_value=fake_result):
            resp = sd.cmd_fetch_javdb(state, {
                "request_id": "r", "url": "https://javdb.com/v/x",
                "batch_id": "close-batch",
            })
        self.assertTrue(resp["ok"])
        fake_session.close.assert_called_once()

        fake_session_err = mock.MagicMock()
        with mock.patch.object(sd, "create_session", return_value=(fake_session_err, "requests")), \
             mock.patch.object(sd, "fetch_magnets", side_effect=Exception("scrape fail")):
            resp = sd.cmd_fetch_javdb(state, {
                "request_id": "r", "url": "https://javdb.com/v/x",
                "batch_id": "close-batch",
            })
        self.assertFalse(resp["ok"])
        fake_session_err.close.assert_called_once()

    def test_rd_client_sets_authorization_header_on_reused_session(self):
        state = sd.DaemonState()
        state.rd_token = "tok-xyz"
        client = sd._rd_client(state)
        self.assertEqual(client.session.headers.get("Authorization"), "Bearer tok-xyz")
        # Call a second time to exercise session reuse path
        client2 = sd._rd_client(state)
        self.assertIs(client2.session, client.session)
        self.assertEqual(client2.session.headers.get("Authorization"), "Bearer tok-xyz")

    def test_rd_set_token_clear_closes_pooled_session_and_scrubs_auth_header(self):
        for clear_val in (None, ""):
            state = sd.DaemonState()
            state.handshake_done = True
            state.rd_token = "tok-xyz"
            fake_session = mock.MagicMock()
            fake_session.headers = {"Authorization": "Bearer tok-xyz"}
            state.rd_session = fake_session

            resp = _call(state, {"cmd": "rd_set_token", "request_id": "r", "token": clear_val})
            self.assertTrue(resp["ok"])
            self.assertFalse(resp["set"])
            self.assertIsNone(state.rd_session)
            fake_session.close.assert_called_once()
            self.assertNotIn("Authorization", fake_session.headers)

    def test_run_daemon_eof_closes_pooled_rd_session(self):
        state = sd.DaemonState()
        state.handshake_done = True
        fake_session = mock.MagicMock()
        fake_session.headers = {"Authorization": "Bearer tok-xyz"}
        state.rd_session = fake_session

        stdin = io.StringIO("")
        stdout = io.StringIO()
        sd.run_daemon(stdin, stdout, state=state)
        self.assertIsNone(state.rd_session)
        fake_session.close.assert_called_once()
        self.assertNotIn("Authorization", fake_session.headers)

    def test_rd_user_rejects_malformed_token_override_before_network_call(self):
        state = self._state()
        for bad in ("abc-123", "abc 123", "abc\n", "ＡＢＣ123", "a" * 256):
            with mock.patch.object(sd, "_rd_client") as m_client:
                resp = _call(state, {"cmd": "rd_user", "request_id": "r", "token": bad})
            self.assertFalse(resp["ok"], f"expected failure for {bad!r}")
            self.assertEqual(resp["error"]["code"], "rd_token_format_invalid")
            m_client.assert_not_called()

    def test_handshake_closes_pooled_session_only_when_token_changes(self):
        def handshake(state, token):
            return _call(state, {
                "cmd": "handshake", "request_id": "h",
                "cookies": "", "rd_token": token, "settings": {}, "paths": {},
            })

        # The pooled session carries the current token's header, as
        # _rd_client sets it. Both tokens are valid RD-format values that are
        # also on the release-scan allowlist ("Bearer LEAKABLE").
        state = sd.DaemonState()
        state.rd_token = "LEAKABLE"
        kept = mock.MagicMock()
        kept.headers = {"Authorization": "Bearer LEAKABLE"}
        state.rd_session = kept
        self.assertTrue(handshake(state, "LEAKABLE")["ok"])
        self.assertIs(state.rd_session, kept, "same token must keep the pool")
        kept.close.assert_not_called()
        self.assertEqual(kept.headers.get("Authorization"), "Bearer LEAKABLE")

        self.assertTrue(handshake(state, "token68")["ok"])
        self.assertIsNone(state.rd_session)
        kept.close.assert_called_once()
        self.assertNotIn("Authorization", kept.headers)


class EmitBrokenPipe(unittest.TestCase):
    def test_emit_broken_pipe_exits_cleanly_sys_exit_0(self):
        import errno
        mock_stdout = mock.MagicMock()
        mock_stdout.flush.side_effect = BrokenPipeError("Broken pipe")
        with self.assertRaises(SystemExit) as cm:
            sd._emit(mock_stdout, {"ok": True})
        self.assertEqual(cm.exception.code, 0)

        mock_stdout_epipe = mock.MagicMock()
        err = OSError("Broken pipe")
        err.errno = errno.EPIPE
        mock_stdout_epipe.flush.side_effect = err
        with self.assertRaises(SystemExit) as cm:
            sd._emit(mock_stdout_epipe, {"ok": True})
        self.assertEqual(cm.exception.code, 0)

    def test_emit_other_oserror_is_re_raised(self):
        import errno
        mock_stdout = mock.MagicMock()
        err = OSError("Permission denied")
        err.errno = errno.EACCES
        mock_stdout.flush.side_effect = err
        with self.assertRaises(OSError):
            sd._emit(mock_stdout, {"ok": True})


class ConcurrentDaemonAndJavDBPooling(unittest.TestCase):
    """Verify multiplexed concurrent fetch_javdb, pooled session reuse,
    cookie-change invalidation, and causal barrier ordering in run_daemon."""

    def test_run_daemon_executes_fetch_javdb_concurrently_and_preserves_barrier(self):
        import threading

        barrier = threading.Barrier(3, timeout=2.0)

        def fake_fetch(url, session, cookies):
            barrier.wait()
            suffix = url.rsplit("/", 1)[-1]
            return {
                "url": url,
                "code": f"CODE-{suffix}",
                "title": f"T-{suffix}",
                "magnets": [
                    {
                        "name": f"n-{suffix}",
                        "size": "1GB",
                        "tags": [],
                        "date": "2026-06-01",
                        "magnet": f"magnet:?xt=urn:btih:{suffix.zfill(40)}",
                    }
                ],
                "error": "",
            }

        lines = [
            json.dumps({"cmd": "handshake", "request_id": "r0", "cookies": "a=1"}),
            json.dumps({"cmd": "fetch_javdb", "request_id": "r1", "url": "https://javdb.com/v/a1", "batch_id": "b1"}),
            json.dumps({"cmd": "fetch_javdb", "request_id": "r2", "url": "https://javdb.com/v/a2", "batch_id": "b1"}),
            json.dumps({"cmd": "fetch_javdb", "request_id": "r3", "url": "https://javdb.com/v/a3", "batch_id": "b1"}),
            # Barrier command: must wait for r1..r3 to finish before forgetting handles
            json.dumps({"cmd": "forget_magnets", "request_id": "r4"}),
            json.dumps({"cmd": "shutdown", "request_id": "r5"}),
        ]
        stdin = io.StringIO("\n".join(lines) + "\n")
        stdout = io.StringIO()

        created_sessions = []

        def fake_create():
            s = mock.MagicMock()
            created_sessions.append(s)
            return s, "curl_cffi"

        with mock.patch.object(sd, "create_session", side_effect=fake_create), \
             mock.patch.object(sd, "fetch_magnets", side_effect=fake_fetch):
            sd.run_daemon(stdin, stdout)

        responses = [json.loads(ln) for ln in stdout.getvalue().splitlines() if ln.strip()]
        by_id = {r["request_id"]: r for r in responses}
        self.assertEqual(set(by_id.keys()), {"r0", "r1", "r2", "r3", "r4", "r5"})
        for rid in ("r1", "r2", "r3"):
            self.assertTrue(by_id[rid]["ok"])
            self.assertEqual(by_id[rid]["result"]["magnet_count"], 1)
        # Causal barrier: all 3 handles existed when forget_magnets ran
        self.assertEqual(by_id["r4"]["forgot"], 3)
        # Every pooled session closed on shutdown
        self.assertGreaterEqual(len(created_sessions), 1)
        for s in created_sessions:
            s.close.assert_called_once()

    def test_run_daemon_reuses_pooled_session_and_resets_on_set_cookies(self):
        created_sessions = []

        def fake_create():
            s = mock.MagicMock()
            created_sessions.append(s)
            return s, "curl_cffi"

        def fake_fetch(url, session, cookies):
            return {"url": url, "code": "X", "title": "T", "magnets": [], "error": ""}

        # Use a ping between fetches so each fetch settles before the next starts
        # and reuses the exact same pooled session until set_cookies invalidates it.
        lines = [
            json.dumps({"cmd": "handshake", "request_id": "r0", "cookies": "c=1"}),
            json.dumps({"cmd": "fetch_javdb", "request_id": "r1", "url": "https://javdb.com/v/1", "batch_id": "b1"}),
            json.dumps({"cmd": "ping", "request_id": "p1"}),
            json.dumps({"cmd": "fetch_javdb", "request_id": "r2", "url": "https://javdb.com/v/2", "batch_id": "b1"}),
            json.dumps({"cmd": "set_cookies", "request_id": "c1", "cookies": "c=2"}),
            json.dumps({"cmd": "fetch_javdb", "request_id": "r3", "url": "https://javdb.com/v/3", "batch_id": "b1"}),
            json.dumps({"cmd": "shutdown", "request_id": "s1"}),
        ]
        stdin = io.StringIO("\n".join(lines) + "\n")
        stdout = io.StringIO()

        with mock.patch.object(sd, "create_session", side_effect=fake_create), \
             mock.patch.object(sd, "fetch_magnets", side_effect=fake_fetch):
            sd.run_daemon(stdin, stdout)

        # r1 and r2 reused session[0]; set_cookies closed session[0]; r3 created session[1]
        self.assertEqual(len(created_sessions), 2)
        created_sessions[0].close.assert_called_once()
        created_sessions[1].close.assert_called_once()

    def test_run_daemon_evicts_pooled_session_on_403(self):
        created_sessions = []

        def fake_create():
            s = mock.MagicMock()
            created_sessions.append(s)
            return s, "curl_cffi"

        def fake_fetch(url, session, cookies):
            if url.endswith("/blocked"):
                return {"url": url, "code": "", "title": "", "magnets": [], "error": "HTTP 403"}
            return {"url": url, "code": "OK-1", "title": "T", "magnets": [], "error": ""}

        lines = [
            json.dumps({"cmd": "handshake", "request_id": "r0", "cookies": "c=1"}),
            json.dumps({"cmd": "fetch_javdb", "request_id": "r1", "url": "https://javdb.com/v/blocked", "batch_id": "b1"}),
            json.dumps({"cmd": "ping", "request_id": "p1"}),
            json.dumps({"cmd": "fetch_javdb", "request_id": "r2", "url": "https://javdb.com/v/ok", "batch_id": "b1"}),
            json.dumps({"cmd": "shutdown", "request_id": "s1"}),
        ]
        stdin = io.StringIO("\n".join(lines) + "\n")
        stdout = io.StringIO()

        with mock.patch.object(sd, "create_session", side_effect=fake_create), \
             mock.patch.object(sd, "fetch_magnets", side_effect=fake_fetch):
            sd.run_daemon(stdin, stdout)

        responses = {r["request_id"]: r for r in (json.loads(ln) for ln in stdout.getvalue().splitlines() if ln.strip())}
        self.assertFalse(responses["r1"]["ok"])
        self.assertEqual(responses["r1"]["error"]["code"], "cloudflare_block")
        self.assertTrue(responses["r2"]["ok"])
        # r1 hit 403 -> session[0] evicted; r2 created fresh session[1]
        self.assertEqual(len(created_sessions), 2)
        created_sessions[0].close.assert_called_once()
        created_sessions[1].close.assert_called_once()

    def test_real_subprocess_pipelined_multiplexed_framing_and_barrier(self):
        import subprocess

        sidecar_path = ROOT / "sidecar" / "sidecar.py"
        cmds = [
            {"cmd": "hello", "request_id": "h0", "protocol_version": sd.PROTOCOL_VERSION},
            {"cmd": "handshake", "request_id": "hs0", "cookies": "a=1"},
        ]
        # Pipeline 10 concurrent fetch_javdb requests (fast-rejected non-javdb hosts
        # so zero real network traffic is sent while exercising real worker threads +
        # stdout emit_lock framing over OS pipes) followed by a barrier ping & shutdown.
        for i in range(10):
            cmds.append({
                "cmd": "fetch_javdb",
                "request_id": f"f-{i}",
                "url": f"https://example.invalid/v/{i}",
                "batch_id": "b-subproc",
            })
        cmds.append({"cmd": "ping", "request_id": "p-barrier"})
        cmds.append({"cmd": "shutdown", "request_id": "s-end"})

        payload = "\n".join(json.dumps(c) for c in cmds) + "\n"
        proc = subprocess.run(
            [sys.executable, str(sidecar_path), "--daemon"],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr!r}")
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), len(cmds))
        parsed = [json.loads(ln) for ln in lines]
        by_id = {r["request_id"]: r for r in parsed}
        self.assertTrue(by_id["h0"]["ok"])
        self.assertTrue(by_id["hs0"]["ok"])
        for i in range(10):
            r = by_id[f"f-{i}"]
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"]["code"], "bad_request")
        # Barrier ordering: ping and shutdown MUST appear AFTER all 10 fetch_javdb replies
        ids_in_order = [r["request_id"] for r in parsed]
        self.assertEqual(ids_in_order[-2:], ["p-barrier", "s-end"])


class MainCli(unittest.TestCase):
    """Cover the argparse + setup_logging + run_daemon wire-up in main()."""

    def test_main_invokes_setup_and_daemon_and_returns_zero(self):
        with mock.patch.object(sd, "run_daemon") as run_daemon, \
             mock.patch("app_logging.setup_logging") as setup_logging:
            rc = sd.main(["sidecar.py", "--daemon"])
        self.assertEqual(rc, 0)
        setup_logging.assert_called_once()
        run_daemon.assert_called_once()


class SidecarEdgeCasesAndLifecycle(unittest.TestCase):
    """Additional boundary, error, and lifecycle paths in sidecar.py."""

    def test_forget_magnets_rejects_non_list_handle_ids(self):
        state = sd.DaemonState()
        for bad in ("h-1", 123, {"h": 1}):
            resp = _call(state, {"cmd": "forget_magnets", "request_id": "r", "handle_ids": bad})
            self.assertFalse(resp["ok"])
            self.assertEqual(resp["error"]["code"], "bad_request")

    def test_rd_set_token_same_token_preserves_pooled_session(self):
        state = sd.DaemonState()
        state.handshake_done = True
        state.rd_token = "LEAKABLE"
        kept = mock.MagicMock()
        kept.headers = {"Authorization": "Bearer LEAKABLE"}
        state.rd_session = kept

        resp = _call(state, {"cmd": "rd_set_token", "request_id": "r", "token": "LEAKABLE"})
        self.assertTrue(resp["ok"])
        self.assertTrue(resp["set"])
        self.assertIs(state.rd_session, kept)
        kept.close.assert_not_called()

    def test_rd_check_pending_requires_handshake(self):
        state = sd.DaemonState()
        resp = _call(state, {"cmd": "rd_check_pending", "request_id": "r", "torrent_id": "T1"})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_begin_scrape_meta_batch_drops_stale_javdb_only_metadata(self):
        state = sd.DaemonState()
        state.handshake_done = True
        state.active_scrape_batch_id = "batch-1"
        state.magnet_meta["h-web-only"] = {"source": "javdb", "_batch_id": "batch-1"}
        state.magnet_meta["h-manual-shared"] = {"source": "javdb", "_batch_id": "batch-1"}
        state.manual_meta["h-manual-shared"] = {"source": "manual", "name": "kept"}

        sd._begin_scrape_meta_batch(state, "batch-2")
        self.assertNotIn("h-web-only", state.magnet_meta)
        self.assertEqual(state.magnet_meta["h-manual-shared"], {"source": "manual", "name": "kept"})
        self.assertEqual(state.active_scrape_batch_id, "batch-2")

    def test_fetch_javdb_with_pool_evicts_session_when_fetch_raises(self):
        from javdb_scraper import JavDBSessionPool

        created = []

        def fake_create():
            s = mock.MagicMock()
            created.append(s)
            return s, "curl_cffi"

        state = sd.DaemonState()
        state.handshake_done = True
        state.javdb_pool = JavDBSessionPool(max_size=2, factory=fake_create)

        with mock.patch.object(sd, "fetch_magnets", side_effect=TimeoutError("boom")):
            resp = sd.cmd_fetch_javdb(state, {
                "request_id": "r", "url": "https://javdb.com/v/x", "batch_id": "b1",
            })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "network")
        self.assertEqual(resp["error"]["message"], "fetch failed: TimeoutError")
        created[0].close.assert_called_once()

    def test_close_helpers_swallow_close_exceptions(self):
        state = sd.DaemonState()
        bad_pool = mock.MagicMock()
        bad_pool.close_all.side_effect = RuntimeError("pool fail")
        state.javdb_pool = bad_pool
        sd._close_javdb_pool(state)

        bad_sess = mock.MagicMock()
        bad_sess.headers = {}
        bad_sess.close.side_effect = RuntimeError("sess fail")
        state.rd_session = bad_sess
        sd._close_rd_session(state)
        self.assertIsNone(state.rd_session)

    def test_run_daemon_prunes_done_futures_and_handles_worker_broken_pipe(self):
        # 1. Completed future is pruned when a later concurrent fetch_javdb arrives.
        # 2. BrokenPipeError inside concurrent worker sets pipe_broken and exits cleanly.
        lines = [
            json.dumps({"cmd": "handshake", "request_id": "r0", "cookies": "a=1"}),
            json.dumps({"cmd": "fetch_javdb", "request_id": "f1", "url": "https://example.invalid/1", "batch_id": "b1"}),
            json.dumps({"cmd": "fetch_javdb", "request_id": "f2", "url": "https://example.invalid/2", "batch_id": "b1"}),
        ]

        class SlowLinesStdin:
            def __init__(self, items):
                self._items = list(items)
                self._idx = 0

            def readline(self):
                if self._idx >= len(self._items):
                    return ""
                if self._idx == 2:
                    # Give f1 a brief moment to complete before f2 is submitted so
                    # the done-future pruning branch runs.
                    import time as _t
                    _t.sleep(0.05)
                item = self._items[self._idx]
                self._idx += 1
                return item + "\n"

        out_buf = io.StringIO()
        sd.run_daemon(SlowLinesStdin(lines), out_buf)
        parsed = [json.loads(ln) for ln in out_buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual({r["request_id"] for r in parsed}, {"r0", "f1", "f2"})

        # Now test BrokenPipeError on stdout inside a concurrent fetch_javdb worker.
        # Include a synchronous barrier command (ping) and a trailing sentinel
        # (register_magnets) so `run_daemon` only skips the trailing command if
        # `pipe_broken.set()` actually stops the read loop (EOF would be 4 reads).
        pipe_lines = [
            json.dumps({"cmd": "handshake", "request_id": "r0", "cookies": "a=1"}),
            json.dumps({"cmd": "fetch_javdb", "request_id": "f-pipe", "url": "https://example.invalid/1", "batch_id": "b1"}),
            json.dumps({"cmd": "ping", "request_id": "p-drain"}),
            json.dumps({
                "cmd": "register_magnets",
                "request_id": "never-runs",
                "magnets": ["magnet:?xt=urn:btih:0000000000000000000000000000000000000001"],
            }),
        ]

        class CountingStdin:
            def __init__(self, items):
                self._items = list(items)
                self.reads = 0

            def readline(self):
                if self.reads >= len(self._items):
                    return ""
                item = self._items[self.reads]
                self.reads += 1
                return item + "\n"

        pipe_state = sd.DaemonState()
        pipe_stdin = CountingStdin(pipe_lines)
        mock_stdout = mock.MagicMock()
        # Allow handshake emit, fail concurrent worker emit with BrokenPipeError,
        # and allow any barrier ping emit if it already entered before worker set pipe_broken.
        mock_stdout.flush.side_effect = [None, BrokenPipeError("pipe closed"), None, None]
        sd.run_daemon(pipe_stdin, mock_stdout, state=pipe_state)
        self.assertGreaterEqual(mock_stdout.flush.call_count, 2)
        self.assertLessEqual(pipe_stdin.reads, 3)
        self.assertEqual(pipe_state.magnets, {})


class RdConcurrencyTests(unittest.TestCase):
    def test_rd_send_magnet_runs_concurrently_without_blocking_each_other(self):
        import io
        import json
        import time

        state = sd.DaemonState()
        reqs = [
            {"request_id": 1, "cmd": "handshake", "protocol_version": 1, "rd_token": "A" * 20},
            {
                "request_id": 2,
                "cmd": "register_magnets",
                "magnets": [
                    f"magnet:?xt=urn:btih:{i:040x}&dn=T-{i}" for i in range(4)
                ],
            },
        ]
        # Pre-populate handles via handshake + register_magnets in a quick pass,
        # or run a single daemon after registering handles directly via dispatch.
        h_resp = sd.dispatch(state, reqs[0])
        self.assertTrue(h_resp["ok"])
        reg_resp = sd.dispatch(state, reqs[1])
        self.assertTrue(reg_resp["ok"])
        handles = [item["handle_id"] for item in reg_resp["registered"]]

        send_lines = [
            json.dumps({"request_id": 10 + i, "cmd": "rd_send_magnet", "handle_id": h})
            for i, h in enumerate(handles)
        ] + [json.dumps({"request_id": 99, "cmd": "shutdown"})]

        class FakeClient:
            def process_magnet(self, magnet, strategy="smart", cache_wait=15, observer=None):
                time.sleep(0.3)
                return {
                    "status": "completed",
                    "torrent_id": f"tid-{magnet[-4:]}",
                    "name": "ok",
                    "links": ["https://rd.invalid/dl/1"],
                }

            def close(self):
                pass

        stdin = io.StringIO("\n".join(send_lines) + "\n")
        stdout = io.StringIO()
        t0 = time.monotonic()
        with mock.patch.object(sd, "_rd_client", return_value=FakeClient()):
            sd.run_daemon(stdin, stdout, state=state)
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 0.75, f"expected concurrent rd_send_magnet (<0.75s), got {elapsed:.2f}s")
        out_msgs = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        by_id = {m["request_id"]: m for m in out_msgs}
        for i in range(4):
            self.assertTrue(by_id[10 + i]["ok"])
            self.assertEqual(by_id[10 + i]["status"], "completed")
        self.assertTrue(by_id[99]["ok"])

    def test_rd_set_token_drains_in_flight_rd_requests_before_clearing(self):
        import io
        import json
        import threading
        import time

        state = sd.DaemonState()
        sd.dispatch(state, {"request_id": 1, "cmd": "handshake", "protocol_version": 1, "rd_token": "B" * 20})
        reg = sd.dispatch(state, {
            "request_id": 2,
            "cmd": "register_magnets",
            "magnets": ["magnet:?xt=urn:btih:" + ("a" * 40)],
        })
        hid = reg["registered"][0]["handle_id"]

        in_flight_started = threading.Event()
        in_flight_finished = threading.Event()
        token_at_finish = []

        class SlowClient:
            def process_magnet(self, magnet, strategy="smart", cache_wait=15, observer=None):
                in_flight_started.set()
                time.sleep(0.25)
                token_at_finish.append(state.rd_token)
                in_flight_finished.set()
                return {
                    "status": "completed",
                    "torrent_id": "tid-1",
                    "name": "ok",
                    "links": ["https://rd.invalid/dl/1"],
                }

            def close(self):
                pass

        lines = [
            json.dumps({"request_id": 10, "cmd": "rd_send_magnet", "handle_id": hid}),
            json.dumps({"request_id": 11, "cmd": "rd_set_token", "token": ""}),
            json.dumps({"request_id": 12, "cmd": "shutdown"}),
        ]
        stdin = io.StringIO("\n".join(lines) + "\n")
        stdout = io.StringIO()
        with mock.patch.object(sd, "_rd_client", return_value=SlowClient()):
            sd.run_daemon(stdin, stdout, state=state)

        self.assertTrue(in_flight_finished.is_set())
        self.assertEqual(token_at_finish, ["B" * 20])
        self.assertEqual(state.rd_token, "")
        out_msgs = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        ids = [m["request_id"] for m in out_msgs]
        self.assertEqual(ids, [10, 11, 12])

    def test_rd_user_then_concurrent_rd_send_magnet_uses_pool_not_single_session(self):
        import io
        import json
        import threading
        import realdebrid

        state = sd.DaemonState()
        sd.dispatch(state, {"request_id": 1, "cmd": "handshake", "protocol_version": 1, "rd_token": "C" * 20})
        reg = sd.dispatch(state, {
            "request_id": 2,
            "cmd": "register_magnets",
            "magnets": [f"magnet:?xt=urn:btih:{i:040x}&dn=P-{i}" for i in range(4)],
        })
        handles = [item["handle_id"] for item in reg["registered"]]

        created_sessions = []
        session_lock = threading.Lock()
        used_session_ids = set()

        class FakeResponse:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self.ok = 200 <= status_code < 300
                self._payload = payload
                self.content = json.dumps(payload).encode("utf-8") if payload is not None else b""
                self.headers = {}

            def json(self):
                return self._payload

        class FakeSession:
            def __init__(self):
                self.headers = {}

            def request(self, method, url, **kwargs):
                with session_lock:
                    used_session_ids.add(id(self))
                if url.endswith("/user"):
                    return FakeResponse(200, {"username": "u", "type": "premium", "expiration": "2030-01-01", "points": 100})
                if url.endswith("/torrents/addMagnet"):
                    return FakeResponse(201, {"id": "tid-1"})
                if "/torrents/info/" in url:
                    return FakeResponse(200, {
                        "id": "tid-1", "filename": "f", "status": "downloaded",
                        "progress": 100, "files": [], "links": ["https://rd.invalid/f"],
                    })
                if url.endswith("/unrestrict/link"):
                    return FakeResponse(200, {"download": "https://rd.invalid/dl/1", "filename": "f", "filesize": 100})
                raise AssertionError(f"unexpected url: {url}")

            def close(self):
                pass

        def make_session():
            s = FakeSession()
            with session_lock:
                created_sessions.append(s)
            return s

        lines = (
            [json.dumps({"request_id": 5, "cmd": "rd_user"})]
            + [json.dumps({"request_id": 10 + i, "cmd": "rd_send_magnet", "handle_id": h}) for i, h in enumerate(handles)]
            + [json.dumps({"request_id": 99, "cmd": "shutdown"})]
        )
        stdin = io.StringIO("\n".join(lines) + "\n")
        stdout = io.StringIO()

        orig_pool_cls = realdebrid.RealDebridSessionPool

        def pool_factory(max_size=16):
            return orig_pool_cls(max_size=max_size, factory=make_session)

        with mock.patch.object(realdebrid, "RealDebridSessionPool", side_effect=pool_factory):
            sd.run_daemon(stdin, stdout, state=state)

        self.assertIsNone(state.rd_session)
        self.assertIsNotNone(state.rd_pool)
        self.assertGreaterEqual(len(created_sessions), 1)
        out_msgs = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        by_id = {m["request_id"]: m for m in out_msgs}
        self.assertTrue(by_id[5]["ok"])
        for i in range(4):
            self.assertTrue(by_id[10 + i]["ok"], by_id[10 + i])


class SehuatangProtocolTests(unittest.TestCase):
    def test_sehuatang_cookie_isolation_javdb_cookies_never_sent_to_sehuatang(self):
        state = sd.DaemonState()
        javdb_sess = mock.MagicMock()
        sht_sess = mock.MagicMock()
        state.javdb_pool = sd.JavDBSessionPool(max_size=2, factory=lambda: (javdb_sess, "mock_jdb"))
        state.sehuatang_pool = sd.JavDBSessionPool(max_size=2, factory=lambda: (sht_sess, "mock_sht"))

        sd.dispatch(state, {
            "request_id": 1,
            "cmd": "handshake",
            "protocol_version": 1,
            "cookies": "_jdb_session=abc; cf_clearance=xyz; locale=zh",
            "sehuatang_cookies": "_safe=sht_ok; cPNj_2132_auth=sht_auth",
        })

        seen_calls = []

        def fake_fetch(url, session, cookies):
            seen_calls.append((url, session, dict(cookies)))
            return {
                "url": url,
                "code": "SSIS-001",
                "title": "SSIS-001",
                "magnets": [{
                    "name": "SSIS-001",
                    "size": "",
                    "tags": [],
                    "date": "2024-10-29",
                    "magnet": f"magnet:?xt=urn:btih:{'a'*40}&dn=SSIS-001",
                }],
                "error": "",
            }

        with mock.patch.object(sd.sehuatang_scraper, "fetch_sehuatang_magnets", side_effect=fake_fetch):
            resp = sd.dispatch(state, {
                "request_id": 2,
                "cmd": "fetch_sehuatang",
                "url": "https://www.sehuatang.org/thread-123-1-1.html",
                "batch_id": "b-1",
            })

        self.assertTrue(resp["ok"], resp)
        self.assertEqual(len(seen_calls), 1)
        _url, used_session, sent_cookies = seen_calls[0]
        self.assertIs(used_session, sht_sess)
        self.assertIsNot(used_session, javdb_sess)
        self.assertEqual(sent_cookies, {"_safe": "sht_ok", "cPNj_2132_auth": "sht_auth"})
        self.assertNotIn("_jdb_session", sent_cookies)
        self.assertNotIn("cf_clearance", sent_cookies)
        self.assertEqual(resp["result"]["engine"], "mock_sht")

    def test_sehuatang_cookie_isolation_sehuatang_cookies_never_sent_to_javdb(self):
        state = sd.DaemonState()
        javdb_sess = mock.MagicMock()
        sht_sess = mock.MagicMock()
        state.javdb_pool = sd.JavDBSessionPool(max_size=2, factory=lambda: (javdb_sess, "mock_jdb"))
        state.sehuatang_pool = sd.JavDBSessionPool(max_size=2, factory=lambda: (sht_sess, "mock_sht"))

        sd.dispatch(state, {
            "request_id": 1,
            "cmd": "handshake",
            "protocol_version": 1,
            "cookies": "_jdb_session=abc",
            "sehuatang_cookies": "_safe=sht_ok; cPNj_2132_auth=sht_auth",
        })

        seen_calls = []

        def fake_javdb_fetch(url, session, cookies):
            seen_calls.append((url, session, dict(cookies)))
            return {
                "url": url,
                "code": "ABC-123",
                "title": "ABC-123",
                "magnets": [],
                "error": "",
            }

        with mock.patch.object(sd, "fetch_magnets", side_effect=fake_javdb_fetch):
            resp = sd.dispatch(state, {
                "request_id": 2,
                "cmd": "fetch_javdb",
                "url": "https://javdb.com/v/abc",
                "batch_id": "b-1",
            })

        self.assertTrue(resp["ok"], resp)
        self.assertEqual(len(seen_calls), 1)
        _url, used_session, sent_cookies = seen_calls[0]
        self.assertIs(used_session, javdb_sess)
        self.assertIsNot(used_session, sht_sess)
        self.assertEqual(sent_cookies, {"_jdb_session": "abc"})
        self.assertNotIn("_safe", sent_cookies)
        self.assertNotIn("cPNj_2132_auth", sent_cookies)

    def test_fetch_sehuatang_rejects_javdb_and_evil_hosts(self):
        state = sd.DaemonState()
        sd.dispatch(state, {"request_id": 1, "cmd": "handshake", "protocol_version": 1})
        for bad_url in (
            "https://javdb.com/v/abc",
            "http://www.sehuatang.org/thread-1-1-1.html",
            "https://evilsehuatang.org/thread-1-1-1.html",
            "https://sehuatang.org.evil.com/thread-1-1-1.html",
        ):
            resp = sd.dispatch(state, {
                "request_id": 2,
                "cmd": "fetch_sehuatang",
                "url": bad_url,
                "batch_id": "b-1",
            })
            self.assertFalse(resp["ok"], bad_url)
            self.assertEqual(resp["error"]["code"], "bad_request", bad_url)

    def test_fetch_javdb_still_rejects_sehuatang_host(self):
        state = sd.DaemonState()
        sd.dispatch(state, {"request_id": 1, "cmd": "handshake", "protocol_version": 1})
        resp = sd.dispatch(state, {
            "request_id": 2,
            "cmd": "fetch_javdb",
            "url": "https://www.sehuatang.org/thread-1-1-1.html",
            "batch_id": "b-1",
        })
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "bad_request")

    def test_sehuatang_set_cookies_lifecycle_and_pool_invalidation(self):
        state = sd.DaemonState()
        # Handshake gate
        r0 = sd.dispatch(state, {"request_id": 1, "cmd": "sehuatang_set_cookies", "cookies": "a=1"})
        self.assertFalse(r0["ok"])
        self.assertEqual(r0["error"]["code"], "bad_request")

        sd.dispatch(state, {"request_id": 2, "cmd": "handshake", "protocol_version": 1})
        pool = mock.MagicMock()
        state.sehuatang_pool = pool

        # Invalid control char rejected without touching pool
        r_bad = sd.dispatch(state, {"request_id": 3, "cmd": "sehuatang_set_cookies", "cookies": "a=1\r\nb=2"})
        self.assertFalse(r_bad["ok"])
        self.assertEqual(r_bad["error"]["code"], "sehuatang_cookies_invalid")
        pool.close_all.assert_not_called()

        # Set valid cookies -> closes old pool
        r_set = sd.dispatch(state, {"request_id": 4, "cmd": "sehuatang_set_cookies", "cookies": "Cookie: _safe=1; k=v"})
        self.assertTrue(r_set["ok"])
        self.assertTrue(r_set["set"])
        self.assertEqual(state.sehuatang_cookies, {"_safe": "1", "k": "v"})
        self.assertEqual(pool.close_all.call_count, 1)

        # Update to different cookies -> closes pool again
        r_upd = sd.dispatch(state, {"request_id": 5, "cmd": "sehuatang_set_cookies", "cookies": "_safe=2"})
        self.assertTrue(r_upd["ok"])
        self.assertTrue(r_upd["set"])
        self.assertEqual(pool.close_all.call_count, 2)

        # Clear with None -> closes pool & clears dict
        r_clr = sd.dispatch(state, {"request_id": 6, "cmd": "sehuatang_set_cookies", "cookies": None})
        self.assertTrue(r_clr["ok"])
        self.assertFalse(r_clr["set"])
        self.assertEqual(state.sehuatang_cookies, {})
        self.assertEqual(pool.close_all.call_count, 3)

    def test_handshake_accepts_and_validates_sehuatang_cookies(self):
        state = sd.DaemonState()
        r_ok = sd.dispatch(state, {
            "request_id": 1,
            "cmd": "handshake",
            "protocol_version": 1,
            "sehuatang_cookies": "_safe=abc; cPNj_2132_auth=xyz",
        })
        self.assertTrue(r_ok["ok"])
        self.assertNotIn("warnings", r_ok)
        self.assertEqual(state.sehuatang_cookies, {"_safe": "abc", "cPNj_2132_auth": "xyz"})

        # Oversized or CRLF -> dropped with warning, never echoes dirty value
        secret_dirty = "SECRET_VAL\r\nevil=1"
        r_crlf = sd.dispatch(state, {
            "request_id": 2,
            "cmd": "handshake",
            "protocol_version": 1,
            "sehuatang_cookies": secret_dirty,
        })
        self.assertTrue(r_crlf["ok"])
        self.assertEqual(state.sehuatang_cookies, {})
        codes = [w["code"] for w in r_crlf.get("warnings", [])]
        self.assertIn("sehuatang_cookies_invalid", codes)
        self.assertNotIn("SECRET_VAL", str(r_crlf))

        too_big = "k=" + ("x" * (sd.SEHUATANG_COOKIES_MAX_BYTES + 10))
        r_big = sd.dispatch(state, {
            "request_id": 3,
            "cmd": "handshake",
            "protocol_version": 1,
            "sehuatang_cookies": too_big,
        })
        self.assertTrue(r_big["ok"])
        self.assertEqual(state.sehuatang_cookies, {})
        codes_big = [w["code"] for w in r_big.get("warnings", [])]
        self.assertIn("sehuatang_cookies_invalid", codes_big)

    def test_fetch_sehuatang_challenge_maps_to_cloudflare_block(self):
        state = sd.DaemonState()
        sht_sess = mock.MagicMock()
        pool = sd.JavDBSessionPool(max_size=2, factory=lambda: (sht_sess, "mock_sht"))
        state.sehuatang_pool = pool
        sd.dispatch(state, {"request_id": 1, "cmd": "handshake", "protocol_version": 1})

        with mock.patch.object(
            sd.sehuatang_scraper,
            "fetch_sehuatang_magnets",
            return_value={
                "url": "https://www.sehuatang.org/thread-1-1-1.html",
                "code": "",
                "title": "",
                "magnets": [],
                "error": "HTTP 403 (sehuatang verification/age gate)",
            },
        ):
            resp = sd.dispatch(state, {
                "request_id": 2,
                "cmd": "fetch_sehuatang",
                "url": "https://www.sehuatang.org/thread-1-1-1.html",
                "batch_id": "b-1",
            })

        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "cloudflare_block")

    def test_fetch_sehuatang_interns_magnets_and_batch_meta_cleanup(self):
        state = sd.DaemonState()
        sht_sess = mock.MagicMock()
        state.sehuatang_pool = sd.JavDBSessionPool(max_size=2, factory=lambda: (sht_sess, "mock_sht"))
        sd.dispatch(state, {"request_id": 1, "cmd": "handshake", "protocol_version": 1})

        full_uri = f"magnet:?xt=urn:btih:{'c'*40}&dn=FC2-PPV-1234567"
        with mock.patch.object(
            sd.sehuatang_scraper,
            "fetch_sehuatang_magnets",
            return_value={
                "url": "https://www.sehuatang.org/thread-10-1-1.html",
                "code": "FC2-PPV-1234567",
                "title": "FC2-PPV-1234567 測試",
                "magnets": [{
                    "name": "FC2-PPV-1234567",
                    "size": "",
                    "tags": [],
                    "date": "2024-10-29",
                    "magnet": full_uri,
                }],
                "error": "",
            },
        ):
            r1 = sd.dispatch(state, {
                "request_id": 2,
                "cmd": "fetch_sehuatang",
                "url": "https://www.sehuatang.org/thread-10-1-1.html",
                "batch_id": "batch-1",
            })

        self.assertTrue(r1["ok"], r1)
        hid = r1["result"]["magnets"][0]["handle_id"]
        self.assertIn(hid, state.magnet_meta)
        self.assertEqual(state.magnet_meta[hid]["source"], "sehuatang")

        resolved = sd.dispatch(state, {"request_id": 3, "cmd": "resolve_magnet", "handle_id": hid})
        self.assertTrue(resolved["ok"])
        self.assertEqual(resolved["magnet"], full_uri)

        # Starting a new batch cleans up old sehuatang web meta
        with mock.patch.object(
            sd.sehuatang_scraper,
            "fetch_sehuatang_magnets",
            return_value={
                "url": "https://www.sehuatang.org/thread-20-1-1.html",
                "code": "SSIS-002",
                "title": "SSIS-002",
                "magnets": [],
                "error": "",
            },
        ):
            r2 = sd.dispatch(state, {
                "request_id": 4,
                "cmd": "fetch_sehuatang",
                "url": "https://www.sehuatang.org/thread-20-1-1.html",
                "batch_id": "batch-2",
            })
        self.assertTrue(r2["ok"])
        self.assertNotIn(hid, state.magnet_meta)


class RdRateLimiterOverrideGate(unittest.TestCase):
    def test_valid_loopback_override_disables_limiter(self):
        for url in ("http://127.0.0.1:8765/rest/1.0", "http://localhost:8765/rest/1.0"):
            with self.subTest(url=url):
                with mock.patch.object(sd, "_RD_RATE_LIMITER", None), \
                     mock.patch.dict(os.environ, {"JAVDB_TEST_RD_API_BASE": url}):
                    self.assertIsNone(sd._get_rd_rate_limiter())

    def test_non_loopback_override_keeps_limiter(self):
        from realdebrid import _RdRateLimiter
        bad_urls = (
            "https://api.real-debrid.com/rest/1.0",
            "http://evil.example:80/rest/1.0",
            "http://127.0.0.1/rest/1.0",
            "http://user:pw@127.0.0.1:1/x",
            "http://127.0.0.1:8765/a/../b",
        )
        for url in bad_urls:
            with self.subTest(url=url):
                with mock.patch.object(sd, "_RD_RATE_LIMITER", None), \
                     mock.patch.dict(os.environ, {"JAVDB_TEST_RD_API_BASE": url}):
                    self.assertIsInstance(sd._get_rd_rate_limiter(), _RdRateLimiter)

    def test_unset_or_blank_override_keeps_limiter(self):
        from realdebrid import _RdRateLimiter
        with mock.patch.object(sd, "_RD_RATE_LIMITER", None), \
             mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JAVDB_TEST_RD_API_BASE", None)
            self.assertIsInstance(sd._get_rd_rate_limiter(), _RdRateLimiter)
        for blank in ("", "   "):
            with self.subTest(blank=repr(blank)):
                with mock.patch.object(sd, "_RD_RATE_LIMITER", None), \
                     mock.patch.dict(os.environ, {"JAVDB_TEST_RD_API_BASE": blank}):
                    self.assertIsInstance(sd._get_rd_rate_limiter(), _RdRateLimiter)


if __name__ == "__main__":
    unittest.main(verbosity=2)
