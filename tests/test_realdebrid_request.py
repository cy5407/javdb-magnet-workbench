"""Tests for realdebrid.RealDebrid._request error/retry branches.

Covers:
- _parse_retry_after: header present, missing, malformed → fallback
- 429 retry path uses Retry-After header and gives up after 3 retries
- 401 / 403 mapped to RealDebridError with the expected Chinese message
- Generic non-ok status (e.g. 500) surfaces the API error message
- 204 / empty body → None return
- RealDebrid(token="") raises RealDebridError immediately

``load_env`` was removed from ``realdebrid.py`` (F-06 hardening) and now
lives in ``legacy._legacy_env`` — see ``tests/test_legacy_env.py``.

All HTTP traffic is mocked via patch.object(rd.session, "request"). No
network or token is required.
"""

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import requests as req_lib

from realdebrid import RealDebrid, RealDebridError, _RdRateLimiter  # noqa: E402


def _resp(status: int, *, json_body=None, headers=None, content: bytes = b"{}") -> mock.MagicMock:
    """Build a fake requests.Response-like mock."""
    r = mock.MagicMock()
    r.status_code = status
    r.ok = 200 <= status < 300
    r.headers = headers or {}
    r.content = content
    if json_body is None:
        r.json.return_value = {}
    else:
        r.json.return_value = json_body
    r.text = "" if json_body is None else str(json_body)
    return r


# ---------------------------------------------------------------------------
# RealDebrid construction
# ---------------------------------------------------------------------------

class Construction(unittest.TestCase):
    def test_empty_token_raises(self):
        with self.assertRaises(RealDebridError):
            RealDebrid("")

    def test_token_set_as_bearer_auth_header(self):
        rd = RealDebrid("tok-xyz")
        self.assertEqual(rd.session.headers["Authorization"], "Bearer tok-xyz")
        # Default min_size_mb is 500 per source default.
        self.assertEqual(rd.min_size_mb, 500)

    def test_min_size_mb_override(self):
        rd = RealDebrid("tok-xyz", min_size_mb=1000)
        self.assertEqual(rd.min_size_mb, 1000)

    def test_shared_session_sets_header_and_close_leaves_open(self):
        shared = mock.MagicMock()
        shared.headers = {}
        rd = RealDebrid("tok-xyz", session=shared)
        self.assertIs(rd.session, shared)
        self.assertEqual(shared.headers["Authorization"], "Bearer tok-xyz")
        rd.close()
        shared.close.assert_not_called()


# ---------------------------------------------------------------------------
# _parse_retry_after
# ---------------------------------------------------------------------------

class ParseRetryAfter(unittest.TestCase):
    def test_integer_seconds(self):
        resp = mock.MagicMock()
        resp.headers = {"Retry-After": "7"}
        self.assertEqual(RealDebrid._parse_retry_after(resp), 7.0)

    def test_float_seconds(self):
        resp = mock.MagicMock()
        resp.headers = {"Retry-After": "2.5"}
        self.assertEqual(RealDebrid._parse_retry_after(resp), 2.5)

    def test_missing_header_falls_back_to_5(self):
        resp = mock.MagicMock()
        resp.headers = {}
        self.assertEqual(RealDebrid._parse_retry_after(resp), 5.0)

    def test_non_numeric_falls_back_to_5(self):
        # HTTP allows Retry-After to be an HTTP-date string; the simple
        # float parse can't read it, so the implementation falls back.
        resp = mock.MagicMock()
        resp.headers = {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}
        self.assertEqual(RealDebrid._parse_retry_after(resp), 5.0)


# ---------------------------------------------------------------------------
# _request status-code branches
# ---------------------------------------------------------------------------

class RequestStatusBranches(unittest.TestCase):
    def setUp(self):
        self.rd = RealDebrid("tok")

    def test_401_raises_token_invalid(self):
        with mock.patch.object(self.rd.session, "request",
                               return_value=_resp(401)):
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("GET", "/user")
        # The classifier in sidecar matches "401" OR "token 無效".
        msg = str(cm.exception)
        self.assertTrue("401" in msg or "token" in msg.lower() or "無效" in msg,
                        f"unexpected message: {msg!r}")

    def test_403_raises_premium_required(self):
        with mock.patch.object(self.rd.session, "request",
                               return_value=_resp(403)):
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("GET", "/user")
        msg = str(cm.exception)
        # Sidecar's classifier matches "403" OR "權限不足" OR "premium".
        self.assertTrue("403" in msg or "權限不足" in msg or "premium" in msg.lower(),
                        f"unexpected message: {msg!r}")

    def test_generic_non_ok_surfaces_api_error_field(self):
        bad = _resp(500, json_body={"error": "boom internal"}, content=b'{"error":"boom internal"}')
        with mock.patch.object(self.rd.session, "request", return_value=bad):
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("GET", "/torrents/info/x")
        self.assertIn("500", str(cm.exception))
        self.assertIn("boom internal", str(cm.exception))

    def test_non_ok_without_json_body_falls_back_to_text(self):
        bad = mock.MagicMock()
        bad.status_code = 502
        bad.ok = False
        bad.headers = {}
        bad.content = b"<html>bad gateway</html>"
        bad.text = "<html>bad gateway</html>"
        bad.json.side_effect = ValueError("not json")
        with mock.patch.object(self.rd.session, "request", return_value=bad):
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("GET", "/anything")
        self.assertIn("502", str(cm.exception))

    def test_non_ok_html_text_not_echoed_in_user_message(self):
        # SEC-py-rd-01: when RD returns non-JSON (e.g. an HTML error page from
        # an upstream proxy), the response text MUST NOT bleed into the user-
        # visible RealDebridError message — that text reaches the IPC error
        # envelope and would be a log/XSS vector. Fall back to a generic
        # "API error" string instead.
        bad = mock.MagicMock()
        bad.status_code = 502
        bad.ok = False
        bad.headers = {}
        bad.content = b"<html>bad gateway</html>"
        bad.text = "<html>bad gateway</html>"
        bad.json.side_effect = ValueError("not json")
        with mock.patch.object(self.rd.session, "request", return_value=bad):
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("GET", "/anything")
        msg = str(cm.exception)
        self.assertIn("502", msg)
        self.assertNotIn("<html>", msg)
        self.assertNotIn("bad gateway", msg)
        self.assertIn("API error", msg)

    def test_oversized_json_error_truncated_to_80_chars(self):
        # SEC-py-rd-01: even when RD returns a typed json["error"] string,
        # bound it to 80 chars before placing it in the user-visible message —
        # an unbounded server-controlled string in the error envelope is a
        # log-spam / DoS vector.
        bad = _resp(500,
                    json_body={"error": "x" * 500},
                    content=b'{"error":"' + b"x" * 500 + b'"}')
        with mock.patch.object(self.rd.session, "request", return_value=bad):
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("GET", "/x")
        msg = str(cm.exception)
        self.assertIn("500", msg)
        # Format is "HTTP <code>: <msg>"; the <msg> chunk must be exactly
        # 80 'x' characters (bounded by the slice).
        payload = msg.split(": ", 1)[1]
        self.assertEqual(payload, "x" * 80)
        self.assertEqual(len(payload), 80)

    def test_3xx_response_rejected_as_redirect(self):
        # With allow_redirects=False on the request layer, any 3xx that
        # surfaces is an unexpected upstream redirect — treat it as an error
        # rather than silently following or returning success.
        redirect = mock.MagicMock()
        redirect.status_code = 301
        # requests.Response.ok is True for 301 (since it's < 400); the guard
        # must fire before the ok-fast-path runs.
        redirect.ok = True
        redirect.headers = {"Location": "https://evil.example/"}
        redirect.content = b""
        redirect.json.return_value = {}
        redirect.text = ""
        with mock.patch.object(self.rd.session, "request", return_value=redirect):
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("GET", "/x")
        msg = str(cm.exception)
        self.assertIn("301", msg)
        self.assertIn("redirect", msg.lower())

    def test_request_passes_allow_redirects_false(self):
        # Defense-in-depth: the underlying session.request call must opt out
        # of redirect-following so Authorization can't be auto-replayed to a
        # rogue Location host. (requests strips Authorization on cross-host
        # redirects, but we don't want to depend on that.)
        captured: dict = {}

        def _capture(*args, **kwargs):
            captured.update(kwargs)
            return _resp(200, json_body={}, content=b"{}")

        with mock.patch.object(self.rd.session, "request", side_effect=_capture):
            self.rd._request("GET", "/x")
        self.assertIs(captured.get("allow_redirects"), False)

    def test_204_returns_none(self):
        # No body — selectFiles and deleteTorrent return 204 No Content.
        nobody = mock.MagicMock()
        nobody.status_code = 204
        nobody.ok = True
        nobody.headers = {}
        nobody.content = b""
        nobody.json.return_value = None
        with mock.patch.object(self.rd.session, "request", return_value=nobody):
            self.assertIsNone(self.rd._request("DELETE", "/torrents/delete/x"))

    def test_200_with_json_returns_parsed(self):
        ok = _resp(200, json_body={"id": "abc", "filename": "x"},
                   content=b'{"id":"abc","filename":"x"}')
        with mock.patch.object(self.rd.session, "request", return_value=ok):
            out = self.rd._request("GET", "/torrents/info/abc")
        self.assertEqual(out, {"id": "abc", "filename": "x"})

    def test_non_ok_non_dict_or_empty_error_json_falls_back_to_api_error(self):
        for body in (["unexpected"], {"error": ""}, {"error": 123}):
            with self.subTest(body=body):
                bad = _resp(500, json_body=body, content=b"{}")
                with mock.patch.object(self.rd.session, "request", return_value=bad):
                    with self.assertRaises(RealDebridError) as cm:
                        self.rd._request("GET", "/x")
                self.assertEqual(str(cm.exception), "HTTP 500: API error")


# ---------------------------------------------------------------------------
# _request 429 retry path
# ---------------------------------------------------------------------------

class RequestRateLimit(unittest.TestCase):
    def setUp(self):
        self.rd = RealDebrid("tok")

    def test_429_then_200_retries_and_succeeds(self):
        first = _resp(429, headers={"Retry-After": "1"})
        second = _resp(200, json_body={"ok": True}, content=b'{"ok":true}')
        with mock.patch.object(self.rd.session, "request",
                               side_effect=[first, second]) as mock_req, \
             mock.patch("realdebrid.time.sleep") as mock_sleep:
            out = self.rd._request("GET", "/torrents")
        self.assertEqual(out, {"ok": True})
        self.assertEqual(mock_req.call_count, 2)
        # Retry-After=1 must drive the sleep duration.
        mock_sleep.assert_called_once_with(1.0)

    def test_429_uses_default_5s_when_no_retry_after(self):
        first = _resp(429)  # no Retry-After header
        second = _resp(200, json_body={}, content=b"{}")
        with mock.patch.object(self.rd.session, "request",
                               side_effect=[first, second]), \
             mock.patch("realdebrid.time.sleep") as mock_sleep:
            self.rd._request("GET", "/torrents")
        mock_sleep.assert_called_once_with(5.0)

    def test_429_negative_retry_after_retries_immediately_if_remaining_budget(self):
        first = _resp(429, headers={"Retry-After": "-5"})
        second = _resp(200, json_body={"ok": True}, content=b'{"ok":true}')
        import time
        deadline = time.monotonic() + 50.0
        with mock.patch.object(self.rd.session, "request", side_effect=[first, second]) as mock_req, \
             mock.patch("realdebrid.time.sleep") as mock_sleep:
            out = self.rd._request("GET", "/torrents", deadline=deadline)
        self.assertEqual(out, {"ok": True})
        self.assertEqual(mock_req.call_count, 2)
        mock_sleep.assert_not_called()

    def test_429_gives_up_after_3_retries(self):
        resps = [_resp(429, headers={"Retry-After": "1"}) for _ in range(4)]
        with mock.patch.object(self.rd.session, "request", side_effect=resps) as mock_req, \
             mock.patch("realdebrid.time.sleep") as mock_sleep:
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("GET", "/torrents")
        self.assertIn("HTTP 429", str(cm.exception))
        self.assertEqual(mock_req.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 3)

    def test_429_deadline_exhausted_during_retry_check_raises(self):
        r429 = _resp(429, headers={"Retry-After": "1"})
        # First monotonic() check in _request has budget (0.0 < 5.0); second check
        # inside _retry_after_rate_limit sees elapsed past deadline (6.0 >= 5.0).
        with mock.patch.object(self.rd.session, "request", return_value=r429), \
             mock.patch("realdebrid.time.monotonic", side_effect=[0.0, 6.0]), \
             mock.patch("realdebrid.time.sleep") as mock_sleep:
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("GET", "/torrents", deadline=5.0)
        self.assertIn("429", str(cm.exception))
        mock_sleep.assert_not_called()


# ---------------------------------------------------------------------------
# add_magnet / select_files / delete_torrent thin wrappers
# ---------------------------------------------------------------------------

class ApiWrappers(unittest.TestCase):
    def setUp(self):
        self.rd = RealDebrid("tok")

    def test_add_magnet_returns_id_from_json(self):
        with mock.patch.object(self.rd.session, "request",
                               return_value=_resp(201,
                                                  json_body={"id": "TID-1", "uri": "x"},
                                                  content=b'{"id":"TID-1"}')):
            self.assertEqual(self.rd.add_magnet("magnet:?xt=urn:btih:abc"), "TID-1")

    def test_add_magnet_validates_response_result(self):
        invalid_bodies = [
            _resp(200, json_body="not-a-dict", content=b'"not-a-dict"'),
            _resp(200, json_body={}, content=b'{}'),
            _resp(200, json_body={"id": ""}, content=b'{"id":""}'),
            _resp(200, json_body={"id": 123}, content=b'{"id":123}'),
        ]
        for resp_obj in invalid_bodies:
            with mock.patch.object(self.rd.session, "request", return_value=resp_obj):
                with self.assertRaises(RealDebridError) as cm:
                    self.rd.add_magnet("magnet:?xt=urn:btih:abc")
                self.assertIn("無效的 torrent id", str(cm.exception))

    def test_select_files_joins_list_into_csv(self):
        captured: dict = {}

        def _capture(*args, **kwargs):
            captured.update(kwargs)
            return _resp(204, content=b"")

        with mock.patch.object(self.rd.session, "request", side_effect=_capture):
            self.rd.select_files("TID-1", [1, 3, 5])
        self.assertEqual(captured["data"], {"files": "1,3,5"})

    def test_select_files_string_passthrough(self):
        captured: dict = {}

        def _capture(*args, **kwargs):
            captured.update(kwargs)
            return _resp(204, content=b"")

        with mock.patch.object(self.rd.session, "request", side_effect=_capture):
            self.rd.select_files("TID-1", "all")
        self.assertEqual(captured["data"], {"files": "all"})

    def test_delete_torrent_swallows_rd_error(self):
        # delete is best-effort; the public method must not propagate.
        with mock.patch.object(self.rd.session, "request",
                               return_value=_resp(404,
                                                  json_body={"error": "nope"},
                                                  content=b'{"error":"nope"}')):
            # Should NOT raise.
            self.rd.delete_torrent("TID-missing")

    def test_user_calls_get_user_and_returns_payload(self):
        payload = {"username": "demo", "type": "premium", "points": 10}
        with mock.patch.object(self.rd.session, "request",
                               return_value=_resp(200, json_body=payload, content=b"{}")) as mock_req:
            out = self.rd.user()
        self.assertEqual(out, payload)
        self.assertEqual(mock_req.call_args.args[0], "GET")
        self.assertTrue(mock_req.call_args.args[1].endswith("/user"))


# ---------------------------------------------------------------------------
# check_torrent branches (network mocked at _request level)
# ---------------------------------------------------------------------------

class CheckTorrent(unittest.TestCase):
    def setUp(self):
        self.rd = RealDebrid("tok")

    def test_404_returns_missing(self):
        with mock.patch.object(self.rd, "_request",
                               side_effect=RealDebridError("HTTP 404: not found")):
            out = self.rd.check_torrent("TID-x")
        self.assertEqual(out, {"status": "missing", "torrent_id": "TID-x"})

    def test_non_404_error_propagates(self):
        with mock.patch.object(self.rd, "_request",
                               side_effect=RealDebridError("HTTP 500: boom")):
            with self.assertRaises(RealDebridError):
                self.rd.check_torrent("TID-x")

    def test_downloaded_returns_completed_with_links(self):
        info = {"status": "downloaded", "filename": "n", "links": ["https://l/1"]}
        unrestricted = {"download": "https://dl/1", "filename": "n.mp4",
                        "filesize": 100, "streamable": 1}
        with mock.patch.object(self.rd, "_request") as mock_req:
            # First call: torrent_info; second call: unrestrict_link
            mock_req.side_effect = [info, unrestricted]
            out = self.rd.check_torrent("TID-x")
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["torrent_id"], "TID-x")
        self.assertEqual(out["links"][0]["download"], "https://dl/1")

    def test_pending_returns_progress_and_status(self):
        info = {"status": "downloading", "filename": "n", "progress": 42}
        with mock.patch.object(self.rd, "_request", return_value=info):
            out = self.rd.check_torrent("TID-x")
        self.assertEqual(out["status"], "pending")
        self.assertEqual(out["rd_status"], "downloading")
        self.assertEqual(out["progress"], 42)

    def test_waiting_files_selection_auto_selects_then_downloaded(self):
        # 1st info: waiting_files_selection with files
        # 2nd info (after select): downloaded
        # 3rd call: unrestrict_link
        files = [
            {"id": 1, "path": "/x/big.mp4", "bytes": 2 * 1024**3},
            {"id": 2, "path": "/x/small.txt", "bytes": 1},
        ]
        info_wait = {"status": "waiting_files_selection", "files": files,
                     "filename": "x"}
        info_done = {"status": "downloaded", "filename": "x.mp4",
                     "links": ["https://l/1"]}
        unrestricted = {"download": "https://dl/1", "filename": "x.mp4",
                        "filesize": 0, "streamable": 0}
        with mock.patch.object(self.rd, "_request") as mock_req:
            # torrent_info → select_files (204) → torrent_info → unrestrict_link
            mock_req.side_effect = [info_wait, None, info_done, unrestricted]
            out = self.rd.check_torrent("TID-x", strategy="largest")
        self.assertEqual(out["status"], "completed")
        self.assertEqual(len(out["links"]), 1)
        # The select_files POST call should have happened
        select_calls = [c for c in mock_req.call_args_list
                        if c.args[0] == "POST" and "selectFiles" in c.args[1]]
        self.assertEqual(len(select_calls), 1)

    def test_waiting_files_selection_no_pick_falls_through_to_pending(self):
        # pick_files returns [] when files is empty; no select_files call,
        # status stays as waiting_files_selection → returns pending.
        info_wait = {"status": "waiting_files_selection", "files": [],
                     "filename": "x", "progress": 0}
        with mock.patch.object(self.rd, "_request", return_value=info_wait):
            out = self.rd.check_torrent("TID-x")
        self.assertEqual(out["status"], "pending")
        self.assertEqual(out["rd_status"], "waiting_files_selection")


# ---------------------------------------------------------------------------
# _collect_links branches
# ---------------------------------------------------------------------------

class CollectLinks(unittest.TestCase):
    def setUp(self):
        self.rd = RealDebrid("tok")

    def test_empty_links_returns_empty_list(self):
        # torrent info without `links` → early-return []
        out = self.rd._collect_links({"links": []})
        self.assertEqual(out, [])

    def test_missing_links_key_returns_empty_list(self):
        out = self.rd._collect_links({})
        self.assertEqual(out, [])

    def test_unrestrict_failure_recorded_as_error_entry(self):
        # First link succeeds, second raises → second slot preserves the
        # cross-language RdLink shape and carries an error string.
        good = {"download": "https://dl/ok", "filename": "ok.mp4",
                "filesize": 1, "streamable": 0}
        info = {"links": ["https://l/a", "https://l/b"]}
        with mock.patch.object(self.rd, "unrestrict_link") as un:
            un.side_effect = [good, RealDebridError("HTTP 503: gone")]
            out = self.rd._collect_links(info)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["download"], "https://dl/ok")
        self.assertEqual(out[1]["original"], "https://l/b")
        self.assertEqual(out[1]["download"], "")
        self.assertEqual(out[1]["filename"], "")
        self.assertEqual(out[1]["filesize"], 0)
        self.assertEqual(out[1]["streamable"], 0)
        self.assertIn("503", out[1]["error"])

    def test_multiple_links_unrestricted_in_parallel_preserving_order(self):
        links = [f"https://l/{i}" for i in range(5)]
        def fake_unrestrict(link):
            return {"download": f"https://dl/{link.split('/')[-1]}", "filename": f"f_{link.split('/')[-1]}.mp4", "filesize": 100, "streamable": 1}
        with mock.patch.object(self.rd, "unrestrict_link", side_effect=fake_unrestrict) as mock_un:
            out = self.rd._collect_links({"links": links})
        self.assertEqual(len(out), 5)
        for i in range(5):
            self.assertEqual(out[i]["original"], f"https://l/{i}")
            self.assertEqual(out[i]["download"], f"https://dl/{i}")
        self.assertEqual(mock_un.call_count, 5)


# ---------------------------------------------------------------------------
# process_magnet branches
#
# All HTTP boundaries are mocked at the RealDebrid method level (add_magnet,
# torrent_info, etc.) so no requests/Session is touched.
#
# Time is driven by a small fake-clock helper rather than a finite
# `side_effect=[...]` list. Reason: `mock.patch("realdebrid.time.time", ...)`
# patches the SHARED `time` module — the `logging` module also calls
# `time.time()` when formatting records, so a finite list runs out and
# raises StopIteration mid-test. The fake clock is an unbounded callable
# that advances only when `time.sleep` is called, which (a) survives any
# number of incidental logging calls and (b) still lets us push past the
# `cache_wait` deadline deterministically.
# ---------------------------------------------------------------------------


class _FakeClock:
    """Monotonic clock that advances only when `sleep` is called.

    Returns the current `now` for every `time()` invocation — incidental
    callers (e.g. logging's record timestamp) just see the same value
    repeatedly and never affect loop control. A real sleep advances
    `now` by `sleep_advance` regardless of the requested seconds; tests
    set `sleep_advance` large enough that one sleep can push past the
    cache_wait deadline (so timeout cases finish in O(1) iterations).
    """

    def __init__(self, start: float = 0.0, sleep_advance: float = 0.0):
        self.now = start
        self.sleep_advance = sleep_advance

    def time(self) -> float:
        return self.now

    def sleep(self, _secs: float) -> None:
        self.now += self.sleep_advance


class ProcessMagnet(unittest.TestCase):
    SAMPLE_MAGNET = "magnet:?xt=urn:btih:0123456789abcdef&dn=SNOS-192"

    def setUp(self):
        self.rd = RealDebrid("tok")

    def _patch_clock(self, sleep_advance: float = 0.0):
        """Patch realdebrid.time.time / .sleep with a fake clock and return
        a context that yields the clock. Default sleep_advance=0 keeps the
        clock pinned at 0 — use a value > cache_wait to drive timeout tests."""
        clk = _FakeClock(sleep_advance=sleep_advance)
        # Patch via the module reference so `import time` in realdebrid uses
        # our fake. We use `new` (not `side_effect`) so the wrapped function
        # IS the clock method — no MagicMock list bookkeeping to exhaust.
        p_time = mock.patch("realdebrid.time.time", new=clk.time)
        p_sleep = mock.patch("realdebrid.time.sleep", new=clk.sleep)
        return clk, p_time, p_sleep

    def test_downloaded_immediately_returns_completed(self):
        info = {"status": "downloaded", "filename": "f.mp4",
                "links": ["https://l/1"], "progress": 100}
        unrestricted = {"download": "https://dl/1", "filename": "f.mp4",
                        "filesize": 1, "streamable": 0}
        _, p_t, p_s = self._patch_clock()
        with p_t, p_s, \
             mock.patch.object(self.rd, "add_magnet", return_value="T-1"), \
             mock.patch.object(self.rd, "torrent_info", return_value=info), \
             mock.patch.object(self.rd, "unrestrict_link", return_value=unrestricted):
            out = self.rd.process_magnet(self.SAMPLE_MAGNET)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["torrent_id"], "T-1")
        self.assertEqual(out["name"], "f.mp4")
        self.assertEqual(out["links"][0]["download"], "https://dl/1")

    def test_waiting_files_selection_then_downloaded(self):
        files = [{"id": 1, "path": "/x/movie.mp4", "bytes": 5 * 1024**3}]
        info_wait = {"status": "waiting_files_selection", "files": files,
                     "filename": "m.mp4", "progress": 0}
        info_done = {"status": "downloaded", "filename": "m.mp4",
                     "links": [], "progress": 100}
        _, p_t, p_s = self._patch_clock()
        # Clock pinned at 0, waiting_files_selection does `continue` (no
        # sleep), then second iteration sees downloaded → returns. No
        # timeout risk.
        with p_t, p_s, \
             mock.patch.object(self.rd, "add_magnet", return_value="T-2"), \
             mock.patch.object(self.rd, "torrent_info",
                               side_effect=[info_wait, info_done]), \
             mock.patch.object(self.rd, "select_files") as sel:
            out = self.rd.process_magnet(self.SAMPLE_MAGNET, strategy="largest")
        self.assertEqual(out["status"], "completed")
        # select_files must have been invoked with the only candidate id.
        sel.assert_called_once_with("T-2", [1])

    def test_magnet_error_raises_and_deletes(self):
        info = {"status": "magnet_error", "filename": "bad", "progress": 0}
        _, p_t, p_s = self._patch_clock()
        with p_t, p_s, \
             mock.patch.object(self.rd, "add_magnet", return_value="T-3"), \
             mock.patch.object(self.rd, "torrent_info", return_value=info), \
             mock.patch.object(self.rd, "delete_torrent") as dele:
            with self.assertRaises(RealDebridError) as cm:
                self.rd.process_magnet(self.SAMPLE_MAGNET)
        self.assertIn("磁力解析失敗", str(cm.exception))
        dele.assert_called_once_with("T-3")

    def test_error_status_raises_and_deletes(self):
        info = {"status": "error", "filename": "", "progress": 0}
        _, p_t, p_s = self._patch_clock()
        with p_t, p_s, \
             mock.patch.object(self.rd, "add_magnet", return_value="T-4"), \
             mock.patch.object(self.rd, "torrent_info", return_value=info), \
             mock.patch.object(self.rd, "delete_torrent") as dele:
            with self.assertRaises(RealDebridError) as cm:
                self.rd.process_magnet(self.SAMPLE_MAGNET)
        self.assertIn("下載失敗", str(cm.exception))
        dele.assert_called_once_with("T-4")

    def test_pick_files_empty_raises_and_deletes(self):
        # waiting_files_selection but pick_files returns [] → delete + raise.
        info_wait = {"status": "waiting_files_selection", "files": [],
                     "progress": 0}
        _, p_t, p_s = self._patch_clock()
        with p_t, p_s, \
             mock.patch.object(self.rd, "add_magnet", return_value="T-5"), \
             mock.patch.object(self.rd, "torrent_info", return_value=info_wait), \
             mock.patch.object(self.rd, "pick_files", return_value=[]), \
             mock.patch.object(self.rd, "delete_torrent") as dele:
            with self.assertRaises(RealDebridError) as cm:
                self.rd.process_magnet(self.SAMPLE_MAGNET)
        self.assertIn("沒有可選的檔案", str(cm.exception))
        dele.assert_called_once_with("T-5")

    def test_poll_backoff_schedule_is_0_4_then_0_8_then_1_5_then_2_5(self):
        # Five non-terminal polls then downloaded: the waits between polls must
        # follow the 0.4 / 0.8 / 1.5 / 2.5 schedule and stay at 2.5 afterwards.
        info_dl = {"status": "downloading", "filename": "p", "progress": 10}
        info_done = {"status": "downloaded", "filename": "p",
                     "links": [], "progress": 100}
        clk = _FakeClock(sleep_advance=1.0)
        waits = []

        def _sleep(secs):
            waits.append(secs)
            clk.sleep(secs)

        with mock.patch("realdebrid.time.time", new=clk.time),              mock.patch("realdebrid.time.sleep", new=_sleep),              mock.patch.object(self.rd, "add_magnet", return_value="T-8"),              mock.patch.object(self.rd, "torrent_info",
                               side_effect=[info_dl] * 5 + [info_done]):
            out = self.rd.process_magnet(self.SAMPLE_MAGNET, cache_wait=100)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(waits, [0.4, 0.8, 1.5, 2.5, 2.5])

    def test_timeout_returns_pending(self):
        # Loop enters once (status=downloading), sleeps once → clock jumps
        # past deadline → while-check fails → return pending. One sleep is
        # enough because sleep_advance > cache_wait.
        info = {"status": "downloading", "filename": "p", "progress": 17}
        _, p_t, p_s = self._patch_clock(sleep_advance=1000.0)
        with p_t, p_s, \
             mock.patch.object(self.rd, "add_magnet", return_value="T-6"), \
             mock.patch.object(self.rd, "torrent_info", return_value=info):
            out = self.rd.process_magnet(self.SAMPLE_MAGNET, cache_wait=15)
        self.assertEqual(out["status"], "pending")
        self.assertEqual(out["torrent_id"], "T-6")
        self.assertEqual(out["rd_status"], "downloading")
        self.assertEqual(out["progress"], 17)
        self.assertFalse(out["files_selected"])

    def test_timeout_after_files_selected_returns_pending(self):
        # waiting_files_selection → select → still downloading → timeout.
        files = [{"id": 1, "path": "/x/m.mp4", "bytes": 3 * 1024**3}]
        info_wait = {"status": "waiting_files_selection", "files": files,
                     "filename": "n", "progress": 0}
        info_dl = {"status": "downloading", "filename": "n", "progress": 50}
        _, p_t, p_s = self._patch_clock(sleep_advance=1000.0)
        with p_t, p_s, \
             mock.patch.object(self.rd, "add_magnet", return_value="T-7"), \
             mock.patch.object(self.rd, "torrent_info",
                               side_effect=[info_wait, info_dl, info_dl]), \
             mock.patch.object(self.rd, "select_files"):
            out = self.rd.process_magnet(self.SAMPLE_MAGNET)
        self.assertEqual(out["status"], "pending")
        self.assertTrue(out["files_selected"])
        self.assertEqual(out["progress"], 50)

    def test_progress_callback_invoked_on_each_log(self):
        info = {"status": "downloaded", "filename": "f", "links": [], "progress": 100}
        progress_calls: list[str] = []
        _, p_t, p_s = self._patch_clock()
        with p_t, p_s, \
             mock.patch.object(self.rd, "add_magnet", return_value="T-8"), \
             mock.patch.object(self.rd, "torrent_info", return_value=info):
            self.rd.process_magnet(self.SAMPLE_MAGNET,
                                    progress=progress_calls.append)
        # At minimum: "新增磁力...", "等待解析檔案清單...", "已快取..."
        self.assertGreaterEqual(len(progress_calls), 2)
        self.assertTrue(any("新增磁力" in m for m in progress_calls))

    def test_magnet_without_btih_uses_unknown_marker(self):
        # The function should still process a malformed magnet (no btih hash);
        # the log marker just becomes "unknown" — no exception path here.
        info = {"status": "downloaded", "filename": "x", "links": [], "progress": 100}
        _, p_t, p_s = self._patch_clock()
        with p_t, p_s, \
             mock.patch.object(self.rd, "add_magnet", return_value="T-9"), \
             mock.patch.object(self.rd, "torrent_info", return_value=info):
            out = self.rd.process_magnet("magnet:?xt=urn:sha1:zz&dn=no-btih")
        self.assertEqual(out["status"], "completed")

    def test_observer_exception_is_swallowed_and_send_succeeds(self):
        info = {"status": "downloaded", "filename": "x.mp4", "links": [], "progress": 100}
        _, p_t, p_s = self._patch_clock()

        def failing_observer(_status: str) -> None:
            raise RuntimeError("observer failed")

        with p_t, p_s, \
             mock.patch.object(self.rd, "add_magnet", return_value="T-10"), \
             mock.patch.object(self.rd, "torrent_info", return_value=info):
            out = self.rd.process_magnet(self.SAMPLE_MAGNET, observer=failing_observer)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["torrent_id"], "T-10")


# ---------------------------------------------------------------------------
# Deadline and Retry-After Bounds
# ---------------------------------------------------------------------------

class DeadlineAndRetryAfterBounds(unittest.TestCase):
    def setUp(self):
        self.rd = RealDebrid("tok")

    def test_max_retry_after_constant_exists(self):
        from realdebrid import MAX_RETRY_AFTER_SECONDS
        self.assertEqual(MAX_RETRY_AFTER_SECONDS, 10)

    def test_retry_after_capped_at_max(self):
        r429 = _resp(429, headers={"Retry-After": "999"})
        r200 = _resp(200, json_body={"ok": True})
        with mock.patch.object(self.rd.session, "request", side_effect=[r429, r200]), \
             mock.patch("time.sleep") as mock_sleep:
            res = self.rd._request("GET", "/user", deadline=time.monotonic() + 100.0)
            self.assertEqual(res, {"ok": True})
            mock_sleep.assert_called_once()
            self.assertAlmostEqual(mock_sleep.call_args[0][0], 10.0, places=2)

    def test_retry_after_negative_clamped_to_zero(self):
        r429 = _resp(429, headers={"Retry-After": "-5"})
        r200 = _resp(200, json_body={"ok": True})
        with mock.patch.object(self.rd.session, "request", side_effect=[r429, r200]), \
             mock.patch("time.sleep") as mock_sleep:
            res = self.rd._request("GET", "/user")
            self.assertEqual(res, {"ok": True})
            mock_sleep.assert_not_called()

    def test_deadline_exhausted_raises_realdebrid_error_rate(self):
        with mock.patch.object(self.rd.session, "request") as mock_req:
            deadline = time.monotonic() - 1.0
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("GET", "/user", deadline=deadline)
            self.assertIn("429", str(cm.exception))
            mock_req.assert_not_called()

    def test_close_method_closes_session(self):
        with mock.patch.object(self.rd.session, "close") as mock_close:
            self.rd.close()
            mock_close.assert_called_once()


class RealDebridPoolAndRateLimiterTests(unittest.TestCase):
    def test_rd_session_pool_generation_evicts_stale_sessions_on_token_change(self):
        from realdebrid import RealDebridSessionPool

        created = []

        def factory():
            s = mock.MagicMock()
            s.headers = {"Authorization": "Bearer old"}
            created.append(s)
            return s

        pool = RealDebridSessionPool(max_size=4, factory=factory)
        s1, g1 = pool.acquire()
        pool.release(s1, g1)

        s2, g2 = pool.acquire()
        self.assertIs(s2, s1)
        self.assertEqual(len(created), 1)

        # Token change closes all queued sessions and bumps generation
        pool.close_all()
        s2.close.assert_not_called()  # still in flight
        pool.release(s2, g2)  # stale generation -> closed & Authorization cleared
        s2.close.assert_called_once()
        self.assertNotIn("Authorization", s2.headers)

        s3, g3 = pool.acquire()
        self.assertIsNot(s3, s2)
        pool.release(s3, g3)
        pool.close_all()
        s3.close.assert_called_once()
        self.assertNotIn("Authorization", s3.headers)

    def test_rd_rate_limiter_429_propagates_global_cooldown(self):
        import threading
        from realdebrid import _RdRateLimiter

        limiter = _RdRateLimiter(rate_per_sec=100.0, burst=10)
        limiter.notify_rate_limited(0.25)

        t0 = time.monotonic()
        errors = []

        def worker():
            try:
                limiter.acquire()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = time.monotonic() - t0
        self.assertEqual(errors, [])
        self.assertGreaterEqual(elapsed, 0.18)

    def test_rd_rate_limiter_does_not_burst_after_cooldown(self):
        from realdebrid import _RdRateLimiter

        limiter = _RdRateLimiter(rate_per_sec=10.0, burst=8)
        limiter.notify_rate_limited(0.15)
        time.sleep(0.16)

        t0 = time.monotonic()
        for _ in range(3):
            limiter.acquire()
        elapsed = time.monotonic() - t0
        # At 10 req/s with 0 tokens after cooldown, 3 acquires need ~0.3s (must not burst all 3 at 0ms).
        self.assertGreaterEqual(elapsed, 0.18)

    def test_rd_rate_limiter_default_rate_and_burst(self):
        from realdebrid import _RdRateLimiter

        limiter = _RdRateLimiter()
        self.assertEqual(limiter._rate, 2.0)
        self.assertEqual(limiter._burst, 2.0)

    def test_request_retries_transient_connection_error_and_succeeds(self):
        import requests as req_lib

        rd = RealDebrid("tok")
        ok_resp = mock.MagicMock()
        ok_resp.status_code = 200
        ok_resp.ok = True
        ok_resp.content = b'{"username": "u"}'
        ok_resp.json.return_value = {"username": "u"}

        with mock.patch("realdebrid.time.sleep") as mock_sleep, \
             mock.patch.object(
                 rd.session,
                 "request",
                 side_effect=[req_lib.ConnectionError("reset"), ok_resp],
             ) as mock_req:
            out = rd._request("GET", "/user")

        self.assertEqual(out, {"username": "u"})
        self.assertEqual(mock_req.call_count, 2)
        mock_sleep.assert_called_once()

    def test_request_converts_exhausted_connection_error_to_realdebrid_error(self):
        import requests as req_lib

        rd = RealDebrid("tok")
        with mock.patch("realdebrid.time.sleep"), \
             mock.patch.object(
                 rd.session,
                 "request",
                 side_effect=req_lib.ConnectionError("reset"),
             ) as mock_req:
            with self.assertRaises(RealDebridError) as cm:
                rd._request("GET", "/user")

        self.assertIn("網路連線異常", str(cm.exception))
        self.assertIn("ConnectionError", str(cm.exception))
        self.assertEqual(mock_req.call_count, 3)

    def test_request_converts_invalid_json_to_realdebrid_error(self):
        rd = RealDebrid("tok")
        bad_resp = mock.MagicMock()
        bad_resp.status_code = 200
        bad_resp.ok = True
        bad_resp.content = b"<html>502 Bad Gateway</html>"
        bad_resp.json.side_effect = ValueError("Expecting value")

        with mock.patch.object(rd.session, "request", return_value=bad_resp):
            with self.assertRaises(RealDebridError) as cm:
                rd._request("GET", "/user")

        self.assertIn("無效 JSON", str(cm.exception))

    def test_request_does_not_sleep_or_misclassify_when_deadline_below_backoff(self):
        import requests as req_lib

        rd = RealDebrid("tok")
        deadline = time.monotonic() + 0.2
        with mock.patch("realdebrid.time.sleep") as mock_sleep, \
             mock.patch.object(
                 rd.session,
                 "request",
                 side_effect=req_lib.ConnectionError("reset"),
             ):
            with self.assertRaises(RealDebridError) as cm:
                rd._request("GET", "/user", deadline=deadline)

        mock_sleep.assert_not_called()
        self.assertIn("網路連線異常", str(cm.exception))
        self.assertNotIn("429", str(cm.exception))


class NetworkRetryIdempotency(unittest.TestCase):
    def setUp(self):
        self.rd = RealDebrid("tok")

    def test_post_read_timeout_is_not_retried(self):
        with mock.patch("realdebrid.time.sleep") as mock_sleep, \
             mock.patch.object(self.rd.session, "request", side_effect=req_lib.ReadTimeout("t")) as mock_req:
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("POST", "/torrents/addMagnet", data={"magnet": "m"})
        self.assertIn("網路連線異常", str(cm.exception))
        self.assertIn("ReadTimeout", str(cm.exception))
        self.assertEqual(mock_req.call_count, 1)
        mock_sleep.assert_not_called()

    def test_post_connection_error_is_not_retried(self):
        with mock.patch("realdebrid.time.sleep") as mock_sleep, \
             mock.patch.object(self.rd.session, "request", side_effect=req_lib.ConnectionError("reset")) as mock_req:
            with self.assertRaises(RealDebridError) as cm:
                self.rd._request("POST", "/torrents/addMagnet", data={"magnet": "m"})
        self.assertIn("網路連線異常", str(cm.exception))
        self.assertIn("ConnectionError", str(cm.exception))
        self.assertEqual(mock_req.call_count, 1)
        mock_sleep.assert_not_called()

    def test_add_magnet_read_timeout_sends_exactly_once(self):
        with mock.patch("realdebrid.time.sleep") as mock_sleep, \
             mock.patch.object(self.rd.session, "request", side_effect=req_lib.ReadTimeout("t")) as mock_req:
            with self.assertRaises(RealDebridError):
                self.rd.add_magnet("magnet:?xt=urn:btih:AAAA")
        self.assertEqual(mock_req.call_count, 1)
        mock_sleep.assert_not_called()

    def test_unrestrict_link_connection_error_sends_exactly_once(self):
        with mock.patch("realdebrid.time.sleep") as mock_sleep, \
             mock.patch.object(self.rd.session, "request", side_effect=req_lib.ConnectionError("reset")) as mock_req:
            with self.assertRaises(RealDebridError):
                self.rd.unrestrict_link("https://x")
        self.assertEqual(mock_req.call_count, 1)
        mock_sleep.assert_not_called()

    def test_post_connect_timeout_is_retried_and_succeeds(self):
        ok_resp = _resp(200, json_body={"id": "T1"}, content=b'{"id":"T1"}')
        with mock.patch("realdebrid.time.sleep"), \
             mock.patch.object(self.rd.session, "request", side_effect=[req_lib.ConnectTimeout("c"), ok_resp]) as mock_req:
            out = self.rd._request("POST", "/torrents/addMagnet", data={"magnet": "m"})
        self.assertEqual(out, {"id": "T1"})
        self.assertEqual(mock_req.call_count, 2)

    def test_lowercase_post_method_is_not_retried(self):
        with mock.patch("realdebrid.time.sleep") as mock_sleep, \
             mock.patch.object(self.rd.session, "request", side_effect=req_lib.ReadTimeout("t")) as mock_req:
            with self.assertRaises(RealDebridError):
                self.rd._request("post", "/torrents/addMagnet", data={"magnet": "m"})
        self.assertEqual(mock_req.call_count, 1)
        mock_sleep.assert_not_called()

    def test_get_read_timeout_is_still_retried(self):
        ok_resp = _resp(200, json_body={"username": "u"}, content=b'{"username":"u"}')
        with mock.patch("realdebrid.time.sleep"), \
             mock.patch.object(self.rd.session, "request", side_effect=[req_lib.ReadTimeout("t"), ok_resp]) as mock_req:
            out = self.rd._request("GET", "/user")
        self.assertEqual(out, {"username": "u"})
        self.assertEqual(mock_req.call_count, 2)

    def test_delete_connection_error_is_still_retried(self):
        ok_204 = _resp(204, content=b"")
        with mock.patch("realdebrid.time.sleep"), \
             mock.patch.object(self.rd.session, "request", side_effect=[req_lib.ConnectionError("reset"), ok_204]) as mock_req:
            out = self.rd._request("DELETE", "/torrents/delete/x")
        self.assertIsNone(out)
        self.assertEqual(mock_req.call_count, 2)

    def test_limiter_budget_exhaustion_after_network_error_keeps_network_classification(self):
        limiter = _RdRateLimiter(rate_per_sec=0.1, burst=1)
        rd = RealDebrid("tok", rate_limiter=limiter)
        deadline = time.monotonic() + 5.0
        conn_err = req_lib.ConnectionError("reset")
        with mock.patch("realdebrid.time.sleep"), \
             mock.patch.object(rd.session, "request", side_effect=conn_err) as mock_req:
            with self.assertRaises(RealDebridError) as cm:
                rd._request("GET", "/user", deadline=deadline)
        self.assertIn("ConnectionError", str(cm.exception))
        self.assertNotIn("429", str(cm.exception))
        self.assertIs(cm.exception.__cause__, conn_err)
        self.assertEqual(mock_req.call_count, 1)

    def test_limiter_budget_exhaustion_without_network_error_still_reports_429(self):
        limiter = _RdRateLimiter(rate_per_sec=0.1, burst=1)
        limiter.acquire()
        rd = RealDebrid("tok", rate_limiter=limiter)
        deadline = time.monotonic() + 1.0
        with mock.patch("realdebrid.time.sleep"), \
             mock.patch.object(rd.session, "request") as mock_req:
            with self.assertRaises(RealDebridError) as cm:
                rd._request("GET", "/user", deadline=deadline)
        self.assertEqual(str(cm.exception), "HTTP 429: 請求超過時間預算")
        self.assertEqual(mock_req.call_count, 0)


class MagnetReuseAndBtihExtraction(unittest.TestCase):
    _HEX_LOWER = "0123456789abcdef0123456789abcdef01234567"
    _HEX_UPPER = "ABCDEF0123456789ABCDEF0123456789ABCDEF01"
    _MAGNET_LOWER = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=SNOS-192"
    _MAGNET_UPPER = "MAGNET:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01&dn=SNOS-192"

    def test_extract_btih_hex_40_char_lower_and_upper(self):
        self.assertEqual(RealDebrid.extract_btih_hex(self._MAGNET_LOWER), self._HEX_LOWER)
        self.assertEqual(RealDebrid.extract_btih_hex(self._MAGNET_UPPER), self._HEX_UPPER.lower())

    def test_extract_btih_hex_32_char_base32(self):
        import base64

        b32 = base64.b32encode(bytes.fromhex(self._HEX_LOWER)).decode("ascii")
        self.assertEqual(len(b32), 32)
        magnet_b32 = "magnet:?xt=" + "urn:btih:" + b32.lower() + "&dn=SNOS-192"
        self.assertEqual(RealDebrid.extract_btih_hex(magnet_b32), self._HEX_LOWER)

    def test_extract_btih_hex_invalid_returns_none(self):
        for bad in ("", "not-a-magnet", "magnet:?xt=urn:btih:1234", None, 123):
            with self.subTest(bad=bad):
                self.assertIsNone(RealDebrid.extract_btih_hex(bad))  # type: ignore[arg-type]

    def test_list_torrents_returns_list_or_empty(self):
        rd = RealDebrid("tok")
        items = [{"id": "T1", "hash": self._HEX_LOWER, "status": "downloaded"}]
        with mock.patch.object(rd, "_request", return_value=items) as mock_req:
            self.assertEqual(rd.list_torrents(limit=250), items)
        mock_req.assert_called_once_with("GET", "/torrents", params={"limit": 250})

        with mock.patch.object(rd, "_request", return_value={"unexpected": True}):
            self.assertEqual(rd.list_torrents(), [])

    def test_process_magnet_reuses_existing_downloaded_without_add_magnet(self):
        rd = RealDebrid("tok")
        existing = {
            self._HEX_LOWER: {"id": "EX-DONE", "hash": self._HEX_LOWER, "status": "downloaded"},
        }
        info_resp = {
            "id": "EX-DONE",
            "filename": "SNOS-192.mp4",
            "status": "downloaded",
            "progress": 100,
            "links": ["https://real-debrid.com/d/EX-DONE"],
        }
        unrestrict_resp = {
            "filename": "SNOS-192.mp4",
            "filesize": 5_000_000_000,
            "download": "https://download.real-debrid.com/d/EX-DONE/SNOS-192.mp4",
            "streamable": 1,
        }
        trail: list[str] = []
        with mock.patch.object(rd, "add_magnet") as mock_add, \
             mock.patch.object(rd, "torrent_info", return_value=info_resp) as mock_info, \
             mock.patch.object(rd, "unrestrict_link", return_value=unrestrict_resp):
            out = rd.process_magnet(
                self._MAGNET_LOWER,
                cache_wait=1,
                observer=trail.append,
                existing_torrents=existing,
            )
        mock_add.assert_not_called()
        mock_info.assert_called_once_with("EX-DONE")
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["torrent_id"], "EX-DONE")
        self.assertEqual(len(out["links"]), 1)
        self.assertEqual(trail, ["downloaded"])

    def test_process_magnet_reuses_existing_downloading_returns_pending_without_add_magnet(self):
        rd = RealDebrid("tok")
        existing = {
            self._HEX_LOWER: {"id": "EX-DL", "hash": self._HEX_LOWER, "status": "downloading"},
        }
        info_resp = {
            "id": "EX-DL",
            "filename": "SNOS-192.mp4",
            "status": "downloading",
            "progress": 42,
            "links": [],
        }
        with mock.patch.object(rd, "add_magnet") as mock_add, \
             mock.patch.object(rd, "torrent_info", return_value=info_resp), \
             mock.patch("realdebrid.time.sleep"):
            out = rd.process_magnet(
                self._MAGNET_LOWER,
                cache_wait=0,
                existing_torrents=existing,
            )
        mock_add.assert_not_called()
        self.assertEqual(out["status"], "pending")
        self.assertEqual(out["torrent_id"], "EX-DL")
        self.assertEqual(out["rd_status"], "downloading")
        self.assertEqual(out["progress"], 42)
        self.assertTrue(out["files_selected"])

    def test_process_magnet_reuse_magnet_conversion_still_selects_files_later(self):
        # 複用仍在 magnet_conversion 的 torrent：之後轉成 waiting_files_selection
        # 時必須照常選檔，不能因為複用當下不是 waiting_files_selection 就當作已選。
        rd = RealDebrid("tok")
        existing = {
            self._HEX_LOWER: {"id": "EX-CONV", "hash": self._HEX_LOWER, "status": "magnet_conversion"},
        }
        files = [{"id": 1, "path": "/SNOS-192.mp4", "bytes": 3 * 1024 ** 3}]
        infos = [
            {"id": "EX-CONV", "status": "magnet_conversion", "progress": 0, "files": [], "links": []},
            {"id": "EX-CONV", "status": "waiting_files_selection", "progress": 0, "files": files, "links": []},
            {"id": "EX-CONV", "filename": "SNOS-192.mp4", "status": "downloaded",
             "progress": 100, "files": files, "links": ["https://rd/x"]},
        ]
        with mock.patch.object(rd, "add_magnet") as mock_add, \
             mock.patch.object(rd, "torrent_info", side_effect=infos), \
             mock.patch.object(rd, "select_files") as mock_select, \
             mock.patch.object(rd, "_collect_links", return_value=[{"url": "u"}]), \
             mock.patch("realdebrid.time.sleep"):
            out = rd.process_magnet(
                self._MAGNET_LOWER,
                cache_wait=30,
                existing_torrents=existing,
            )
        mock_add.assert_not_called()
        mock_select.assert_called_once_with("EX-CONV", [1])
        self.assertEqual(out["status"], "completed")

    def test_process_magnet_ignores_error_and_dead_existing_torrents_and_calls_add_magnet(self):
        for bad_status in ("error", "dead"):
            with self.subTest(bad_status=bad_status):
                rd = RealDebrid("tok")
                existing = {
                    self._HEX_LOWER: {"id": "EX-BAD", "hash": self._HEX_LOWER, "status": bad_status},
                }
                fresh_info = {
                    "id": "NEW-1",
                    "filename": "SNOS-192.mp4",
                    "status": "downloaded",
                    "progress": 100,
                    "links": ["https://real-debrid.com/d/NEW-1"],
                }
                unrestrict_resp = {
                    "filename": "SNOS-192.mp4",
                    "filesize": 100,
                    "download": "https://download.real-debrid.com/d/NEW-1",
                    "streamable": 1,
                }
                with mock.patch.object(rd, "add_magnet", return_value="NEW-1") as mock_add, \
                     mock.patch.object(rd, "torrent_info", return_value=fresh_info), \
                     mock.patch.object(rd, "unrestrict_link", return_value=unrestrict_resp):
                    out = rd.process_magnet(
                        self._MAGNET_LOWER,
                        cache_wait=5,
                        existing_torrents=existing,
                    )
                mock_add.assert_called_once_with(self._MAGNET_LOWER)
                self.assertEqual(out["status"], "completed")
                self.assertEqual(out["torrent_id"], "NEW-1")

    def test_process_magnet_falls_back_to_add_magnet_when_existing_torrent_info_404(self):
        rd = RealDebrid("tok")
        existing = {
            self._HEX_LOWER: {"id": "EX-GONE", "hash": self._HEX_LOWER, "status": "downloaded"},
        }
        fresh_info = {
            "id": "NEW-404",
            "filename": "SNOS-192.mp4",
            "status": "downloaded",
            "progress": 100,
            "links": ["https://real-debrid.com/d/NEW-404"],
        }
        unrestrict_resp = {
            "filename": "SNOS-192.mp4",
            "filesize": 100,
            "download": "https://download.real-debrid.com/d/NEW-404",
            "streamable": 1,
        }
        with mock.patch.object(rd, "add_magnet", return_value="NEW-404") as mock_add, \
             mock.patch.object(
                 rd,
                 "torrent_info",
                 side_effect=[RealDebridError("HTTP 404: unknown_ressource"), fresh_info],
             ) as mock_info, \
             mock.patch.object(rd, "unrestrict_link", return_value=unrestrict_resp), \
             mock.patch.object(rd, "delete_torrent") as mock_del:
            out = rd.process_magnet(
                self._MAGNET_LOWER,
                cache_wait=5,
                existing_torrents=existing,
            )
        mock_del.assert_not_called()
        mock_add.assert_called_once_with(self._MAGNET_LOWER)
        self.assertEqual(mock_info.call_count, 2)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["torrent_id"], "NEW-404")


class SelectFiles5xxRetryAndRebuild(unittest.TestCase):
    _HEX_LOWER = "0123456789abcdef0123456789abcdef01234567"
    _MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=SNOS-192"
    _FILES = [
        {"id": 1, "path": "/x/SNOS-192.mp4", "bytes": 3 * 1024**3},
        {"id": 2, "path": "/x/readme.txt", "bytes": 100},
    ]

    def setUp(self):
        self.rd = RealDebrid("tok")

    def test_select_files_retries_5xx_and_succeeds(self):
        r500 = _resp(500, json_body={"error": "internal_error"}, content=b'{"error":"internal_error"}')
        r204 = _resp(204, content=b"")
        with mock.patch.object(self.rd.session, "request", side_effect=[r500, r500, r204]) as mock_req, \
             mock.patch("realdebrid.time.sleep") as mock_sleep:
            self.rd.select_files("T-1", [1])
        self.assertEqual(mock_req.call_count, 3)
        self.assertEqual(mock_sleep.call_args_list, [mock.call(1.0), mock.call(2.0)])

    def test_select_files_5xx_exhausted_raises_select_files_error(self):
        resps = [
            _resp(500, json_body={"error": "internal_error"}, content=b'{"error":"internal_error"}')
            for _ in range(4)
        ]
        with mock.patch.object(self.rd.session, "request", side_effect=resps) as mock_req, \
             mock.patch("realdebrid.time.sleep") as mock_sleep:
            with self.assertRaises(RealDebridError) as cm:
                self.rd.select_files("T-1", [1])
        self.assertTrue(str(cm.exception).startswith("RD 選檔失敗 ("), repr(str(cm.exception)))
        self.assertIn("HTTP 500: internal_error", str(cm.exception))
        self.assertEqual(getattr(cm.exception, "status_code", None), 500)
        self.assertEqual(mock_req.call_count, 4)
        self.assertEqual(mock_sleep.call_args_list, [mock.call(1.0), mock.call(2.0), mock.call(4.0)])

    def test_select_files_5xx_respects_deadline_budget(self):
        self.rd.deadline = 10.5
        r500 = _resp(500, json_body={"error": "internal_error"}, content=b'{"error":"internal_error"}')
        with mock.patch.object(self.rd.session, "request", return_value=r500) as mock_req, \
             mock.patch("realdebrid.time.monotonic", return_value=10.0), \
             mock.patch("realdebrid.time.sleep") as mock_sleep:
            with self.assertRaises(RealDebridError) as cm:
                self.rd.select_files("T-1", [1])
        self.assertTrue(str(cm.exception).startswith("RD 選檔失敗 ("), repr(str(cm.exception)))
        self.assertEqual(mock_req.call_count, 1)
        mock_sleep.assert_not_called()

    def test_select_files_does_not_retry_4xx(self):
        r400 = _resp(400, json_body={"error": "bad_request"}, content=b'{"error":"bad_request"}')
        with mock.patch.object(self.rd.session, "request", return_value=r400) as mock_req, \
             mock.patch("realdebrid.time.sleep") as mock_sleep:
            with self.assertRaises(RealDebridError) as cm:
                self.rd.select_files("T-1", [1])
        self.assertEqual(str(cm.exception), "HTTP 400: bad_request")
        self.assertEqual(getattr(cm.exception, "status_code", None), 400)
        self.assertEqual(mock_req.call_count, 1)
        mock_sleep.assert_not_called()

    def test_process_magnet_rebuilds_once_after_select_files_5xx_and_succeeds(self):
        clk = _FakeClock(sleep_advance=0.0)
        bad_ids: list[str] = []
        info_wait = {"status": "waiting_files_selection", "files": self._FILES, "filename": "f", "progress": 0}
        info_done = {"status": "downloaded", "filename": "SNOS-192.mp4", "links": ["https://l/ok"], "progress": 100}
        unrestrict_resp = {"download": "https://dl/ok", "filename": "SNOS-192.mp4", "filesize": 100, "streamable": 1}

        def fake_request(method, path, **kwargs):
            if method == "POST" and path == "/torrents/selectFiles/T-BAD":
                raise RealDebridError("HTTP 500: internal_error", status_code=500)
            if method == "POST" and path == "/torrents/selectFiles/T-GOOD":
                return None
            raise AssertionError(f"unexpected _request: {method} {path}")

        with mock.patch("realdebrid.time.time", new=clk.time), \
             mock.patch("realdebrid.time.sleep", new=clk.sleep), \
             mock.patch.object(self.rd, "add_magnet", side_effect=["T-BAD", "T-GOOD"]) as mock_add, \
             mock.patch.object(self.rd, "torrent_info", side_effect=[info_wait, info_wait, info_done]), \
             mock.patch.object(self.rd, "delete_torrent") as mock_del, \
             mock.patch.object(self.rd, "unrestrict_link", return_value=unrestrict_resp), \
             mock.patch.object(self.rd, "_request", side_effect=fake_request):
            out = self.rd.process_magnet(
                self._MAGNET,
                cache_wait=15,
                on_bad_torrent=bad_ids.append,
            )

        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["torrent_id"], "T-GOOD")
        self.assertEqual(mock_add.call_count, 2)
        self.assertEqual(bad_ids, ["T-BAD"])
        mock_del.assert_called_once_with("T-BAD")

    def test_process_magnet_reuse_waiting_selection_5xx_deletes_and_rebuilds(self):
        clk = _FakeClock(sleep_advance=0.0)
        bad_ids: list[str] = []
        existing = {
            self._HEX_LOWER: {"id": "EX-BAD", "hash": self._HEX_LOWER, "status": "waiting_files_selection"},
        }
        info_wait = {"status": "waiting_files_selection", "files": self._FILES, "filename": "f", "progress": 0}
        info_done = {"status": "downloaded", "filename": "SNOS-192.mp4", "links": ["https://l/new"], "progress": 100}
        unrestrict_resp = {"download": "https://dl/new", "filename": "SNOS-192.mp4", "filesize": 100, "streamable": 1}

        def fake_request(method, path, **kwargs):
            if method == "POST" and path == "/torrents/selectFiles/EX-BAD":
                raise RealDebridError("HTTP 500: internal_error", status_code=500)
            raise AssertionError(f"unexpected _request: {method} {path}")

        with mock.patch("realdebrid.time.time", new=clk.time), \
             mock.patch("realdebrid.time.sleep", new=clk.sleep), \
             mock.patch.object(self.rd, "add_magnet", return_value="T-NEW") as mock_add, \
             mock.patch.object(self.rd, "torrent_info", side_effect=[info_wait, info_done]), \
             mock.patch.object(self.rd, "delete_torrent") as mock_del, \
             mock.patch.object(self.rd, "unrestrict_link", return_value=unrestrict_resp), \
             mock.patch.object(self.rd, "_request", side_effect=fake_request):
            out = self.rd.process_magnet(
                self._MAGNET,
                cache_wait=15,
                existing_torrents=existing,
                on_bad_torrent=bad_ids.append,
            )

        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["torrent_id"], "T-NEW")
        self.assertEqual(bad_ids, ["EX-BAD"])
        mock_del.assert_called_once_with("EX-BAD")
        mock_add.assert_called_once_with(self._MAGNET)

    def test_process_magnet_rebuild_also_5xx_deletes_both_and_raises(self):
        clk = _FakeClock(sleep_advance=0.0)
        bad_ids: list[str] = []
        info_wait = {"status": "waiting_files_selection", "files": self._FILES, "filename": "f", "progress": 0}

        def fake_request(method, path, **kwargs):
            if method == "POST" and path.startswith("/torrents/selectFiles/"):
                raise RealDebridError("HTTP 500: internal_error", status_code=500)
            raise AssertionError(f"unexpected _request: {method} {path}")

        with mock.patch("realdebrid.time.time", new=clk.time), \
             mock.patch("realdebrid.time.sleep", new=clk.sleep), \
             mock.patch.object(self.rd, "add_magnet", side_effect=["T-BAD-1", "T-BAD-2"]) as mock_add, \
             mock.patch.object(self.rd, "torrent_info", side_effect=[info_wait, info_wait]), \
             mock.patch.object(self.rd, "delete_torrent") as mock_del, \
             mock.patch.object(self.rd, "_request", side_effect=fake_request):
            with self.assertRaises(RealDebridError) as cm:
                self.rd.process_magnet(
                    self._MAGNET,
                    cache_wait=15,
                    on_bad_torrent=bad_ids.append,
                )

        self.assertTrue(str(cm.exception).startswith("RD 選檔失敗 ("), repr(str(cm.exception)))
        self.assertEqual(mock_add.call_count, 2)
        self.assertEqual(bad_ids, ["T-BAD-1", "T-BAD-2"])
        self.assertEqual(mock_del.call_args_list, [mock.call("T-BAD-1"), mock.call("T-BAD-2")])

    def test_check_torrent_select_files_5xx_retries_without_deleting(self):
        info_wait = {"status": "waiting_files_selection", "files": self._FILES, "filename": "f", "progress": 0}
        select_attempts = 0

        def fake_request(method, path, **kwargs):
            nonlocal select_attempts
            if method == "GET" and path == "/torrents/info/T-PEND":
                return info_wait
            if method == "POST" and path == "/torrents/selectFiles/T-PEND":
                select_attempts += 1
                raise RealDebridError("HTTP 500: internal_error", status_code=500)
            raise AssertionError(f"unexpected _request: {method} {path}")

        with mock.patch("realdebrid.time.sleep") as mock_sleep, \
             mock.patch.object(self.rd, "delete_torrent") as mock_del, \
             mock.patch.object(self.rd, "_request", side_effect=fake_request):
            with self.assertRaises(RealDebridError) as cm:
                self.rd.check_torrent("T-PEND", strategy="largest")

        self.assertTrue(str(cm.exception).startswith("RD 選檔失敗 ("), repr(str(cm.exception)))
        self.assertEqual(select_attempts, 4)
        self.assertEqual(mock_sleep.call_count, 3)
        mock_del.assert_not_called()

    def test_process_magnet_swallows_on_bad_torrent_exception(self):
        clk = _FakeClock(sleep_advance=0.0)
        info_wait = {"status": "waiting_files_selection", "files": self._FILES, "filename": "f", "progress": 0}
        info_done = {"status": "downloaded", "filename": "SNOS-192.mp4", "links": ["https://l/ok"], "progress": 100}
        unrestrict_resp = {"download": "https://dl/ok", "filename": "SNOS-192.mp4", "filesize": 100, "streamable": 1}

        def failing_cb(_tid: str) -> None:
            raise RuntimeError("callback boom")

        def fake_request(method, path, **kwargs):
            if method == "POST" and path == "/torrents/selectFiles/T-BAD":
                raise RealDebridError("HTTP 500: internal_error")
            if method == "POST" and path == "/torrents/selectFiles/T-GOOD":
                return None
            raise AssertionError(f"unexpected _request: {method} {path}")

        with mock.patch("realdebrid.time.time", new=clk.time), \
             mock.patch("realdebrid.time.sleep", new=clk.sleep), \
             mock.patch.object(self.rd, "add_magnet", side_effect=["T-BAD", "T-GOOD"]), \
             mock.patch.object(self.rd, "torrent_info", side_effect=[info_wait, info_wait, info_done]), \
             mock.patch.object(self.rd, "delete_torrent") as mock_del, \
             mock.patch.object(self.rd, "unrestrict_link", return_value=unrestrict_resp), \
             mock.patch.object(self.rd, "_request", side_effect=fake_request):
            out = self.rd.process_magnet(self._MAGNET, cache_wait=15, on_bad_torrent=failing_cb)

        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["torrent_id"], "T-GOOD")
        mock_del.assert_called_once_with("T-BAD")

    def test_process_magnet_skips_rebuild_when_deadline_remaining_too_low(self):
        clk = _FakeClock(sleep_advance=0.0)
        bad_ids: list[str] = []
        self.rd.deadline = 15.0  # remaining = 5.0 when monotonic() == 10.0 -> NOT > 5.0
        info_wait = {"status": "waiting_files_selection", "files": self._FILES, "filename": "f", "progress": 0}

        def fake_request(method, path, **kwargs):
            if method == "POST" and path == "/torrents/selectFiles/T-BAD":
                raise RealDebridError("HTTP 500: internal_error", status_code=500)
            raise AssertionError(f"unexpected _request: {method} {path}")

        with mock.patch("realdebrid.time.time", new=clk.time), \
             mock.patch("realdebrid.time.sleep", new=clk.sleep), \
             mock.patch("realdebrid.time.monotonic", return_value=10.0), \
             mock.patch.object(self.rd, "add_magnet", return_value="T-BAD") as mock_add, \
             mock.patch.object(self.rd, "torrent_info", return_value=info_wait), \
             mock.patch.object(self.rd, "delete_torrent") as mock_del, \
             mock.patch.object(self.rd, "_request", side_effect=fake_request):
            with self.assertRaises(RealDebridError) as cm:
                self.rd.process_magnet(self._MAGNET, cache_wait=15, on_bad_torrent=bad_ids.append)

        self.assertTrue(str(cm.exception).startswith("RD 選檔失敗 ("), repr(str(cm.exception)))
        self.assertEqual(mock_add.call_count, 1)
        self.assertEqual(bad_ids, ["T-BAD"])
        mock_del.assert_called_once_with("T-BAD")

    def test_process_magnet_select_files_4xx_does_not_delete_or_rebuild(self):
        clk = _FakeClock(sleep_advance=0.0)
        bad_ids: list[str] = []
        select_attempts = 0
        info_wait = {"status": "waiting_files_selection", "files": self._FILES, "filename": "f", "progress": 0}

        def fake_request(method, path, **kwargs):
            nonlocal select_attempts
            if method == "POST" and path == "/torrents/selectFiles/T-1":
                select_attempts += 1
                raise RealDebridError("HTTP 400: bad_request", status_code=400)
            raise AssertionError(f"unexpected _request: {method} {path}")

        with mock.patch("realdebrid.time.time", new=clk.time), \
             mock.patch("realdebrid.time.sleep", new=clk.sleep), \
             mock.patch.object(self.rd, "add_magnet", return_value="T-1") as mock_add, \
             mock.patch.object(self.rd, "torrent_info", return_value=info_wait), \
             mock.patch.object(self.rd, "delete_torrent") as mock_del, \
             mock.patch.object(self.rd, "_request", side_effect=fake_request):
            with self.assertRaises(RealDebridError) as cm:
                self.rd.process_magnet(
                    self._MAGNET,
                    cache_wait=15,
                    on_bad_torrent=bad_ids.append,
                )

        self.assertFalse(str(cm.exception).startswith("RD 選檔失敗 ("), repr(str(cm.exception)))
        self.assertEqual(str(cm.exception), "HTTP 400: bad_request")
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(select_attempts, 1)
        mock_del.assert_not_called()
        mock_add.assert_called_once_with(self._MAGNET)
        self.assertEqual(bad_ids, [])

    def test_process_magnet_reuse_waiting_selection_4xx_does_not_delete_or_rebuild(self):
        clk = _FakeClock(sleep_advance=0.0)
        bad_ids: list[str] = []
        select_attempts = 0
        existing = {
            self._HEX_LOWER: {"id": "EX-400", "hash": self._HEX_LOWER, "status": "waiting_files_selection"},
        }
        info_wait = {"status": "waiting_files_selection", "files": self._FILES, "filename": "f", "progress": 0}

        def fake_request(method, path, **kwargs):
            nonlocal select_attempts
            if method == "POST" and path == "/torrents/selectFiles/EX-400":
                select_attempts += 1
                raise RealDebridError("HTTP 400: bad_request", status_code=400)
            raise AssertionError(f"unexpected _request: {method} {path}")

        with mock.patch("realdebrid.time.time", new=clk.time), \
             mock.patch("realdebrid.time.sleep", new=clk.sleep), \
             mock.patch.object(self.rd, "add_magnet", return_value="T-NEW") as mock_add, \
             mock.patch.object(self.rd, "torrent_info", return_value=info_wait), \
             mock.patch.object(self.rd, "delete_torrent") as mock_del, \
             mock.patch.object(self.rd, "_request", side_effect=fake_request):
            with self.assertRaises(RealDebridError) as cm:
                self.rd.process_magnet(
                    self._MAGNET,
                    cache_wait=15,
                    existing_torrents=existing,
                    on_bad_torrent=bad_ids.append,
                )

        self.assertFalse(str(cm.exception).startswith("RD 選檔失敗 ("), repr(str(cm.exception)))
        self.assertEqual(str(cm.exception), "HTTP 400: bad_request")
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(select_attempts, 1)
        mock_del.assert_not_called()
        mock_add.assert_not_called()
        self.assertEqual(bad_ids, [])

    def test_process_magnet_select_files_401_does_not_delete_or_rebuild(self):
        clk = _FakeClock(sleep_advance=0.0)
        bad_ids: list[str] = []
        select_attempts = 0
        info_wait = {"status": "waiting_files_selection", "files": self._FILES, "filename": "f", "progress": 0}

        def fake_request(method, path, **kwargs):
            nonlocal select_attempts
            if method == "POST" and path == "/torrents/selectFiles/T-1":
                select_attempts += 1
                raise RealDebridError("API token 無效或已過期", status_code=401)
            raise AssertionError(f"unexpected _request: {method} {path}")

        with mock.patch("realdebrid.time.time", new=clk.time), \
             mock.patch("realdebrid.time.sleep", new=clk.sleep), \
             mock.patch.object(self.rd, "add_magnet", return_value="T-1") as mock_add, \
             mock.patch.object(self.rd, "torrent_info", return_value=info_wait), \
             mock.patch.object(self.rd, "delete_torrent") as mock_del, \
             mock.patch.object(self.rd, "_request", side_effect=fake_request):
            with self.assertRaises(RealDebridError) as cm:
                self.rd.process_magnet(
                    self._MAGNET,
                    cache_wait=15,
                    on_bad_torrent=bad_ids.append,
                )

        self.assertFalse(str(cm.exception).startswith("RD 選檔失敗 ("), repr(str(cm.exception)))
        self.assertEqual(str(cm.exception), "API token 無效或已過期")
        self.assertEqual(cm.exception.status_code, 401)
        self.assertEqual(select_attempts, 1)
        mock_del.assert_not_called()
        mock_add.assert_called_once_with(self._MAGNET)
        self.assertEqual(bad_ids, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
