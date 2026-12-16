"""Tests for javdb_scraper.fetch_magnets — no network.

Mocks the session.get boundary with a hand-written JavDB-shaped HTML
fixture and asserts:
- 200 success path parses title / code / magnet rows (name, size, tags, date, href)
- non-200 status maps to error dict (HTTP <code>) with empty magnets
- malformed / empty pages do not crash and return empty magnets
"""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from javdb_scraper import (  # noqa: E402
    JavDBSessionPool,
    fetch_magnets,
    parse_javdb_html,
)


# A trimmed-down JavDB detail page fragment that contains exactly the
# DOM nodes fetch_magnets selectors target. Two magnet rows so we can
# assert order is preserved.
_SUCCESS_HTML = """
<html>
  <head><title>JavDB</title></head>
  <body>
    <h2 class="title is-4">
      <strong class="current-title">SNOS-192 Sample Title</strong>
    </h2>
    <div class="panel-block">
      <span class="value"><a href="/codes/SNOS-192">SNOS-192</a></span>
    </div>
    <div id="magnets-content">
      <div class="item">
        <div class="magnet-name">
          <a href="magnet:?xt=urn:btih:AAAA1111&dn=SNOS-192">
            <span class="name">SNOS-192-FHD</span>
            <span class="meta">5.67GB, 1個文件</span>
            <span class="tag is-warning">高清</span>
            <span class="tag is-info">中字</span>
          </a>
        </div>
        <div class="date">
          <span class="time">2026-05-01</span>
        </div>
      </div>
      <div class="item">
        <div class="magnet-name">
          <a href="magnet:?xt=urn:btih:BBBB2222&dn=other">
            <span class="name">SNOS-192-SD</span>
            <span class="meta">1.2GB, 2個文件</span>
          </a>
        </div>
        <div class="date">
          <span class="time">2026-04-30</span>
        </div>
      </div>
      <div class="item">
        <!-- intentionally has no .magnet-name a -->
        <div class="bogus">noise</div>
      </div>
    </div>
  </body>
</html>
"""


def _resp(status: int, text: str = "") -> mock.MagicMock:
    r = mock.MagicMock()
    r.status_code = status
    r.text = text
    return r


class FetchMagnetsSuccess(unittest.TestCase):
    def setUp(self):
        self.session = mock.MagicMock()
        self.session.get.return_value = _resp(200, _SUCCESS_HTML)
        self.cookies = {"sess": "abc"}

    def test_parses_title_and_code(self):
        result = fetch_magnets("https://javdb.com/v/x", self.session, self.cookies)
        self.assertEqual(result["error"], "")
        self.assertEqual(result["url"], "https://javdb.com/v/x")
        self.assertEqual(result["title"], "SNOS-192 Sample Title")
        # The selector grabs the parent's text — for our fixture that's just
        # the code itself. Important: it must NOT be empty.
        self.assertIn("SNOS-192", result["code"])

    def test_session_called_with_cookies_and_timeout(self):
        fetch_magnets("https://javdb.com/v/x", self.session, self.cookies)
        call = self.session.get.call_args
        # url is positional
        self.assertEqual(call.args[0], "https://javdb.com/v/x")
        self.assertEqual(call.kwargs["cookies"], self.cookies)
        self.assertEqual(call.kwargs["timeout"], 30)

    def test_parses_each_magnet_row(self):
        result = fetch_magnets("https://javdb.com/v/x", self.session, self.cookies)
        # The third <div class="item"> has no link → skipped.
        self.assertEqual(len(result["magnets"]), 2)

        m0 = result["magnets"][0]
        self.assertEqual(m0["name"], "SNOS-192-FHD")
        self.assertEqual(m0["size"], "5.67GB, 1個文件")
        self.assertEqual(m0["tags"], ["高清", "中字"])
        self.assertEqual(m0["date"], "2026-05-01")
        self.assertTrue(m0["magnet"].startswith("magnet:?xt=urn:btih:AAAA1111"))

        m1 = result["magnets"][1]
        self.assertEqual(m1["name"], "SNOS-192-SD")
        self.assertEqual(m1["tags"], [])  # no .tag children in second row
        self.assertEqual(m1["date"], "2026-04-30")
        self.assertTrue(m1["magnet"].startswith("magnet:?xt=urn:btih:BBBB2222"))


class FetchMagnetsHttpError(unittest.TestCase):
    def test_non_200_returns_error_dict(self):
        session = mock.MagicMock()
        session.get.return_value = _resp(500, "<html>boom</html>")
        result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(result["error"], "HTTP 500")
        self.assertEqual(result["magnets"], [])
        self.assertEqual(result["code"], "")
        self.assertEqual(result["title"], "")
        # url is echoed back so the caller can match the response to the request.
        self.assertEqual(result["url"], "https://javdb.com/v/x")

    def test_403_returns_http_403_error(self):
        # sidecar maps "403" substring → cloudflare_block, so this string
        # shape is part of the contract.
        session = mock.MagicMock()
        session.get.return_value = _resp(403, "")
        result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertIn("403", result["error"])
        self.assertEqual(result["magnets"], [])

    def test_404_returns_http_404_error(self):
        session = mock.MagicMock()
        session.get.return_value = _resp(404, "")
        result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(result["error"], "HTTP 404")


class FetchMagnetsRedirectDefense(unittest.TestCase):
    """Guards the allow_redirects=False fix (see
    docs/architecture/contracts/python-legacy.md) — a hostile 3xx must not auto-follow
    and leak cf_clearance / _jdb_session cookies to the redirect target.
    """

    def test_302_redirect_treated_as_error_not_followed(self):
        session = mock.MagicMock()
        session.get.return_value = _resp(302, "")
        result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(result["error"], "HTTP 302")
        self.assertEqual(result["magnets"], [])
        self.assertEqual(result["code"], "")
        self.assertEqual(result["title"], "")

    def test_session_get_called_with_allow_redirects_false(self):
        session = mock.MagicMock()
        session.get.return_value = _resp(200, _SUCCESS_HTML)
        fetch_magnets("https://javdb.com/v/x", session, {"sess": "abc"})
        self.assertEqual(session.get.call_count, 1)
        self.assertIs(session.get.call_args.kwargs["allow_redirects"], False)


class FetchMagnetsEdgeCases(unittest.TestCase):
    def test_empty_html_yields_unknown_title_and_no_magnets(self):
        session = mock.MagicMock()
        session.get.return_value = _resp(200, "<html><body></body></html>")
        result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(result["error"], "")
        # title defaults to "未知" when h2.title.is-4 .current-title is missing
        self.assertEqual(result["title"], "未知")
        self.assertEqual(result["code"], "")
        self.assertEqual(result["magnets"], [])

    def test_magnets_content_present_but_empty(self):
        html = """
        <html><body>
          <h2 class="title is-4"><span class="current-title">T</span></h2>
          <div id="magnets-content"></div>
        </body></html>
        """
        session = mock.MagicMock()
        session.get.return_value = _resp(200, html)
        result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(result["title"], "T")
        self.assertEqual(result["magnets"], [])

    def test_magnet_row_without_name_or_meta_tags(self):
        # link exists but inner .name / .meta / .tag / date are all missing
        html = """
        <html><body>
          <div id="magnets-content">
            <div class="item">
              <div class="magnet-name">
                <a href="magnet:?xt=urn:btih:CAFEBABE"></a>
              </div>
            </div>
          </div>
        </body></html>
        """
        session = mock.MagicMock()
        session.get.return_value = _resp(200, html)
        result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(len(result["magnets"]), 1)
        m = result["magnets"][0]
        self.assertEqual(m["name"], "")
        self.assertEqual(m["size"], "")
        self.assertEqual(m["tags"], [])
        self.assertEqual(m["date"], "")
        self.assertTrue(m["magnet"].startswith("magnet:?xt=urn:btih:CAFEBABE"))


class CreateSessionTests(unittest.TestCase):
    """Cover the create_session factory — header set + engine label."""

    def test_returns_session_and_engine_label(self):
        from javdb_scraper import create_session

        session, engine = create_session()
        # Engine is one of two known labels depending on curl_cffi availability.
        self.assertIn(engine, ("curl_cffi", "requests"))
        # Either branch sets browser-like Accept-Language; if it falls back to
        # requests it also sets a User-Agent.
        if engine == "requests":
            self.assertIn("User-Agent", session.headers)
            self.assertIn("Chrome", session.headers["User-Agent"])
        # Common headers are present regardless of engine.
        self.assertIn("Accept-Language", session.headers)
        self.assertIn("zh-TW", session.headers["Accept-Language"])

    def test_falls_back_to_requests_when_curl_cffi_missing(self):
        # When curl_cffi isn't importable (e.g. minimal CI image), the
        # factory must still return a usable session via stdlib `requests`.
        # Patch the module flag to simulate the missing-extension branch.
        import javdb_scraper as js

        with mock.patch.object(js, "HAS_CURL_CFFI", False):
            session, engine = js.create_session()
        self.assertEqual(engine, "requests")
        self.assertIn("User-Agent", session.headers)
        self.assertIn("Chrome", session.headers["User-Agent"])
        # Common headers still set in this branch.
        self.assertIn("Accept-Language", session.headers)
        self.assertEqual(
            session.headers["Accept-Encoding"], "gzip, deflate, br"
        )


class FetchMagnetsLogging(unittest.TestCase):
    def test_log_warning_on_302_redirect_with_location(self):
        session = mock.MagicMock()
        resp = _resp(302, "")
        resp.headers = {"Location": "https://javdb.com/login"}
        session.get.return_value = resp
        with self.assertLogs("javdb_scraper", level="INFO") as cm:
            result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(result["error"], "HTTP 302")
        self.assertEqual(len(cm.output), 1)
        self.assertIn("WARNING:javdb_scraper:", cm.output[0])
        self.assertIn("HTTP 302", cm.output[0])
        self.assertIn("https://javdb.com/login", cm.output[0])

    def test_log_info_on_200_success(self):
        session = mock.MagicMock()
        resp = _resp(200, _SUCCESS_HTML)
        resp.headers = {}
        session.get.return_value = resp
        with self.assertLogs("javdb_scraper", level="INFO") as cm:
            result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(result["error"], "")
        self.assertEqual(len(cm.output), 1)
        self.assertIn("INFO:javdb_scraper:", cm.output[0])
        self.assertIn("HTTP 200", cm.output[0])
        self.assertIn("SNOS-192", cm.output[0])
        self.assertIn("magnets=2", cm.output[0])

    def test_log_warning_on_exception_without_error_message(self):
        session = mock.MagicMock()
        session.get.side_effect = TimeoutError("secret-detail")
        with self.assertLogs("javdb_scraper", level="INFO") as cm:
            with self.assertRaises(TimeoutError):
                fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(len(cm.output), 1)
        self.assertIn("WARNING:javdb_scraper:", cm.output[0])
        self.assertIn("TimeoutError", cm.output[0])
        self.assertNotIn("secret-detail", cm.output[0])

    def test_logs_do_not_contain_cookies(self):
        cookies = {"_jdb_session": "COOKIEVALUE123"}
        session = mock.MagicMock()

        # 200 success
        resp200 = _resp(200, _SUCCESS_HTML)
        resp200.headers = {}
        session.get.return_value = resp200
        with self.assertLogs("javdb_scraper", level="INFO") as cm200:
            fetch_magnets("https://javdb.com/v/x", session, cookies)
        for line in cm200.output:
            self.assertNotIn("COOKIEVALUE123", line)

        # 302 redirect
        resp302 = _resp(302, "")
        resp302.headers = {"Location": "https://javdb.com/login"}
        session.get.return_value = resp302
        with self.assertLogs("javdb_scraper", level="INFO") as cm302:
            fetch_magnets("https://javdb.com/v/x", session, cookies)
        for line in cm302.output:
            self.assertNotIn("COOKIEVALUE123", line)

    def test_log_location_truncated_to_200_chars(self):
        session = mock.MagicMock()
        resp = _resp(302, "")
        long_loc = "https://javdb.com/redirect?" + ("a" * 250)
        resp.headers = {"Location": long_loc}
        session.get.return_value = resp
        with self.assertLogs("javdb_scraper", level="INFO") as cm:
            fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(len(cm.output), 1)
        expected_loc = long_loc[:200]
        self.assertIn(f"location={expected_loc}", cm.output[0])
        self.assertNotIn(long_loc, cm.output[0])


class ParseJavDBHtmlEdgeCases(unittest.TestCase):
    def test_empty_and_non_javdb_html(self):
        self.assertEqual(parse_javdb_html(""), ("未知", "", []))
        self.assertEqual(parse_javdb_html("<html><body><p>hello</p></body></html>"), ("未知", "", []))

    def test_case_insensitive_tags_and_entities(self):
        html = """
        <HTML><BODY>
          <H2 CLASS="title is-4"><SPAN CLASS="current-title">A &amp; B</SPAN></H2>
          <DIV CLASS="panel-block"><SPAN CLASS="value">no-link</SPAN></DIV>
          <DIV CLASS="panel-block"><SPAN CLASS="value"><STRONG><A HREF="/v">CODE-001</A>-X</STRONG></SPAN></DIV>
          <DIV ID="magnets-content">
            <DIV CLASS="item">
              <DIV CLASS="magnet-name"><A HREF="magnet:?xt=urn:btih:AAAA1111&amp;dn=X"><SPAN CLASS="name">N&amp;1</SPAN><BR/><SPAN CLASS="meta">2.5GB</SPAN><SPAN CLASS="tag">HD</SPAN></A></DIV>
              <DIV CLASS="date"><SPAN CLASS="time">2026-06-01</SPAN></DIV>
            </DIV>
          </DIV>
        </BODY></HTML>
        """
        title, code, magnets = parse_javdb_html(html)
        self.assertEqual(title, "A & B")
        self.assertEqual(code, "CODE-001-X")
        self.assertEqual(len(magnets), 1)
        self.assertEqual(magnets[0]["name"], "N&1")
        self.assertEqual(magnets[0]["size"], "2.5GB")
        self.assertEqual(magnets[0]["tags"], ["HD"])
        self.assertEqual(magnets[0]["date"], "2026-06-01")
        self.assertEqual(magnets[0]["magnet"], "magnet:?xt=urn:btih:AAAA1111&dn=X")

    def test_empty_current_title_returns_empty_string_not_default(self):
        html = '<h2 class="title"><strong class="current-title">   </strong></h2>'
        title, code, magnets = parse_javdb_html(html)
        self.assertEqual(title, "")
        self.assertEqual(code, "")
        self.assertEqual(magnets, [])

    def test_malformed_unclosed_span_does_not_drop_next_item(self):
        html = """
        <div id="magnets-content">
          <div class="item">
            <div class="magnet-name">
              <a href="magnet:?xt=urn:btih:AAAA1111"><span class="name">FIRST</a>
            </div>
          </div>
          <div class="item">
            <div class="magnet-name">
              <a href="magnet:?xt=urn:btih:BBBB2222"><span class="name">SECOND</span></a>
            </div>
          </div>
        </div>
        """
        _title, _code, magnets = parse_javdb_html(html)
        self.assertEqual([m["name"] for m in magnets], ["FIRST", "SECOND"])

    def test_ignores_markers_inside_comments_scripts_and_styles(self):
        cases = [
            (
                '<!-- <div class="panel-block"><span class="value"><a href="#">FAKE-001</a></span></div> -->'
                '<div class="panel-block"><span class="value"><a href="#">REAL-002</a></span></div>',
                ("未知", "REAL-002", []),
            ),
            (
                '<html><head><script>if (a < b) { var s = "<div class=\'panel-block\'><span class=\'value\'><a href=\'#\'>JS-FAKE</a></span></div>"; }</script></head>'
                '<body><div class="panel-block"><span class="value"><a href="#">REAL-003</a></span></div></body></html>',
                ("未知", "REAL-003", []),
            ),
            (
                '<style>/* 1 < 2 */ .panel-block { color: red; }</style>'
                '<div class="panel-block"><span class="value"><a href="#">STYLE-001</a></span></div>',
                ("未知", "STYLE-001", []),
            ),
            (
                '<!-- <div> <h2 class="title"><strong class="current-title">COMMENT-TITLE</strong></h2> </div> -->'
                '<h2 class="title"><strong class="current-title">REAL-TITLE</strong></h2>',
                ("REAL-TITLE", "", []),
            ),
            (
                '<!-- <div class="panel-block"><span class="value"><a href="#">HIDDEN</a></span></div>',
                ("未知", "", []),
            ),
        ]
        for html, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(parse_javdb_html(html), expected)

    def test_truncated_eof_flushes_open_title_code_and_magnet(self):
        html = (
            '<h2 class="title"><strong class="current-title">TRUNC-TITLE</strong></h2>'
            '<div class="panel-block"><span class="value"><a href="#">TRUNC-001</a>'
            '<div id="magnets-content"><div class="item"><div class="magnet-name">'
            '<a href="magnet:?xt=urn:btih:AAAA1111"><span class="name">M1</span></a></div>'
        )
        title, code, magnets = parse_javdb_html(html)
        self.assertEqual(title, "TRUNC-TITLE")
        self.assertIn("TRUNC-001", code)
        self.assertEqual(len(magnets), 1)
        self.assertEqual(magnets[0]["name"], "M1")
        self.assertEqual(magnets[0]["magnet"], "magnet:?xt=urn:btih:AAAA1111")

    def test_multiline_code_parent_and_first_element_parity(self):
        # Multiline .panel-block .value matches BS4 get_text(strip=True)
        html_code = (
            '<div class="panel-block"><span class="value">\n'
            '  <span>SNOS</span>\n'
            '  -192\n'
            '  <a href="#">copy</a>\n'
            '</span></div>'
        )
        self.assertEqual(parse_javdb_html(html_code), ("未知", "SNOS-192copy", []))

        # First h2.title without .current-title stays "未知" (does not skip to second h2)
        html_h2 = (
            '<h2 class="title">Navbar Header</h2>'
            '<h2 class="title is-4"><strong class="current-title">SECOND</strong></h2>'
        )
        self.assertEqual(parse_javdb_html(html_h2), ("未知", "", []))

        # Empty first .name/.meta wins over subsequent sibling .name/.meta
        html_empty = (
            '<div id="magnets-content"><div class="item"><div class="magnet-name">'
            '<a href="magnet:?xt=urn:btih:CAFEBABE">'
            '<span class="name"></span><span class="name">SECOND</span>'
            '<span class="meta"></span><span class="meta">4GB</span>'
            '</a></div></div></div>'
        )
        _t, _c, magnets = parse_javdb_html(html_empty)
        self.assertEqual(len(magnets), 1)
        self.assertEqual(magnets[0]["name"], "")
        self.assertEqual(magnets[0]["size"], "")

    def test_non_void_self_closing_tags_preserve_text_and_siblings(self):
        html = (
            '<h2 class="title"><span class="current-title">A<i />B</span></h2>'
            '<div class="panel-block"><span class="value"><span>CODE</span><b /><a href="#">-1</a></span></div>'
            '<div id="magnets-content">'
            '<div class="item" />'
            '<div class="item"><div class="magnet-name">'
            '<a href="magnet:?xt=urn:btih:AAAA1111"><span class="name" /><span class="meta">2GB</span></a>'
            '</div></div></div>'
        )
        title, code, magnets = parse_javdb_html(html)
        self.assertEqual(title, "AB")
        self.assertEqual(code, "CODE-1")
        self.assertEqual(len(magnets), 1)
        self.assertEqual(magnets[0]["name"], "")
        self.assertEqual(magnets[0]["size"], "2GB")

    def test_unclosed_script_or_style_returns_empty(self):
        for html in (
            '<script>var x = "<div class=\'panel-block\'></div>";',
            '<style>.magnets-content { color: red; }',
        ):
            with self.subTest(html=html):
                self.assertEqual(parse_javdb_html(html), ("未知", "", []))

    def test_attribute_marker_outside_tag_falls_back_to_full_parse(self):
        html = (
            'panel-block text before tags'
            '<h2 class="title"><span class="current-title">FALLBACK</span></h2>'
            '<div class="panel-block"><span class="value"><a href="#">FB-01</a></span></div>'
        )
        self.assertEqual(parse_javdb_html(html), ("FALLBACK", "FB-01", []))

    def test_void_tags_and_unmatched_end_tags_do_not_corrupt_stack(self):
        html = (
            '<h2 class="title"><span class="current-title">T1<br><img src="x">T2</span></h2>'
            '</bogus>'
            '<div id="magnets-content">'
            '<div class="item"><div class="magnet-name">'
            '<a href="magnet:?xt=urn:btih:BBBB2222"><span class="name">M</bogus></span></a>'
            '</div></div></div>'
        )
        title, _code, magnets = parse_javdb_html(html)
        self.assertEqual(title, "T1T2")
        self.assertEqual(len(magnets), 1)
        self.assertEqual(magnets[0]["name"], "M")


class SessionPoolTests(unittest.TestCase):
    def test_reuses_released_session_and_closes_on_close_all(self):
        created = []

        def factory():
            s = mock.MagicMock()
            created.append(s)
            return s, "curl_cffi"

        pool = JavDBSessionPool(max_size=2, factory=factory)
        s1, eng1, g1 = pool.acquire()
        self.assertEqual(eng1, "curl_cffi")
        pool.release(s1, eng1, g1)

        s2, eng2, g2 = pool.acquire()
        self.assertIs(s2, s1)
        self.assertEqual(len(created), 1)
        pool.release(s2, eng2, g2)

        pool.close_all()
        s1.close.assert_called_once()

    def test_broken_and_stale_generation_sessions_are_closed_not_reused(self):
        created = []

        def factory():
            s = mock.MagicMock()
            created.append(s)
            return s, "curl_cffi"

        pool = JavDBSessionPool(max_size=2, factory=factory)
        s_broken, e_b, g_b = pool.acquire()
        pool.release(s_broken, e_b, g_b, broken=True)
        s_broken.close.assert_called_once()

        # Borrow s_stale, invalidate via close_all() while in flight, then release
        s_stale, e_s, g_s = pool.acquire()
        pool.close_all()
        s_stale.close.assert_not_called()
        pool.release(s_stale, e_s, g_s)
        s_stale.close.assert_called_once()

        # Next acquire creates a brand-new session
        s_fresh, e_f, g_f = pool.acquire()
        self.assertIsNot(s_fresh, s_stale)
        pool.release(s_fresh, e_f, g_f)
        pool.close_all()
        s_fresh.close.assert_called_once()

    def test_release_beyond_max_size_closes_excess_and_swallows_close_error(self):
        def factory():
            s = mock.MagicMock()
            return s, "curl_cffi"

        pool = JavDBSessionPool(max_size=1, factory=factory)
        s1, e1, g1 = pool.acquire()
        s2, e2, g2 = pool.acquire()
        s2.close.side_effect = RuntimeError("close boom")

        pool.release(s1, e1, g1)
        pool.release(s2, e2, g2)  # queue.Full -> closes s2 quietly
        s1.close.assert_not_called()
        s2.close.assert_called_once()

        # Stale queued item is discarded quietly when generation advances
        pool._pool.get_nowait()
        pool._pool.put_nowait((s2, e2, g2 - 1))
        s3, _e3, _g3 = pool.acquire()
        self.assertIsNot(s3, s2)
        self.assertEqual(s2.close.call_count, 2)

    def test_default_max_size_is_24(self):
        pool = JavDBSessionPool(factory=lambda: (mock.MagicMock(), "curl_cffi"))
        self.assertEqual(pool._max_size, 24)


class FetchMagnetsRetryAfterTests(unittest.TestCase):
    def test_429_and_503_numeric_retry_after_attached(self):
        for status, raw, expected in [
            (429, "5", 5.0),
            (429, "2.5", 2.5),
            (503, "0", 0.0),
            (503, " 12 ", 12.0),
        ]:
            with self.subTest(status=status, raw=raw):
                session = mock.MagicMock()
                resp = _resp(status, "")
                resp.headers = {"Retry-After": raw}
                session.get.return_value = resp
                result = fetch_magnets("https://javdb.com/v/x", session, {})
                self.assertEqual(result["error"], f"HTTP {status}")
                self.assertEqual(result.get("retry_after"), expected)

    def test_429_http_date_retry_after_parsed(self):
        session = mock.MagicMock()
        resp = _resp(429, "")
        future = datetime.now(timezone.utc) + timedelta(seconds=10)
        resp.headers = {"retry-after": format_datetime(future, usegmt=True)}
        session.get.return_value = resp
        result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(result["error"], "HTTP 429")
        ra = result.get("retry_after")
        self.assertIsNotNone(ra)
        self.assertGreater(ra, 0.0)
        self.assertLessEqual(ra, 12.0)

    def test_case_insensitive_dict_headers_and_non_mapping_headers(self):
        for headers, expected in [
            ({"RETRY-AFTER": "7"}, 7.0),
            ({"Retry-after": "3.5"}, 3.5),
            ("not-a-mapping", None),
        ]:
            with self.subTest(headers=headers):
                session = mock.MagicMock()
                resp = _resp(429, "")
                resp.headers = headers
                session.get.return_value = resp
                result = fetch_magnets("https://javdb.com/v/x", session, {})
                self.assertEqual(result["error"], "HTTP 429")
                if expected is None:
                    self.assertNotIn("retry_after", result)
                else:
                    self.assertEqual(result.get("retry_after"), expected)

    def test_invalid_or_non_throttle_retry_after_ignored(self):
        for status, headers in [
            (429, {"Retry-After": "not-a-number"}),
            (429, {"Retry-After": "-5"}),
            (429, {"Retry-After": "nan"}),
            (429, {"Retry-After": "inf"}),
            (429, {"Retry-After": ""}),
            (429, {"Retry-After": None}),
            (429, {}),
            (403, {"Retry-After": "5"}),
            (500, {"Retry-After": "5"}),
        ]:
            with self.subTest(status=status, headers=headers):
                session = mock.MagicMock()
                resp = _resp(status, "")
                resp.headers = headers
                session.get.return_value = resp
                result = fetch_magnets("https://javdb.com/v/x", session, {})
                self.assertNotIn("retry_after", result)

    def test_429_naive_http_date_treated_as_utc(self):
        session = mock.MagicMock()
        resp = _resp(429, "")
        future_naive = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=10)
        resp.headers = {"Retry-After": future_naive.strftime("%a, %d %b %Y %H:%M:%S")}
        session.get.return_value = resp
        result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(result["error"], "HTTP 429")
        ra = result.get("retry_after")
        self.assertIsNotNone(ra)
        self.assertGreater(ra, 0.0)
        self.assertLessEqual(ra, 12.0)


class LazyRequestsImportTests(unittest.TestCase):
    def test_requests_not_imported_eagerly_at_module_top_level(self):
        import javdb_scraper as js

        self.assertNotIn("requests", js.__dict__)
        self.assertFalse(hasattr(js, "AdaptiveRateLimiter"))
        self.assertFalse(hasattr(js, "fetch_magnets_batch"))


class DecodeHtmlResponseTests(unittest.TestCase):
    def test_fetch_magnets_decodes_utf8_bytes_without_touching_resp_text(self):
        class BytesOnlyResp:
            status_code = 200
            headers = {"Content-Type": "text/html; charset=utf-8"}
            content = _SUCCESS_HTML.encode("utf-8")

            @property
            def text(self):
                raise AssertionError("resp.text must not be accessed when resp.content is bytes")

        session = mock.MagicMock()
        session.get.return_value = BytesOnlyResp()
        result = fetch_magnets("https://javdb.com/v/x", session, {})
        self.assertEqual(result["error"], "")
        self.assertEqual(result["title"], "SNOS-192 Sample Title")
        self.assertEqual(result["code"], "SNOS-192")
        self.assertEqual(len(result["magnets"]), 2)

    def test_decode_html_response_charset_and_fallbacks(self):
        from javdb_scraper import _decode_html_response

        class Resp:
            def __init__(self, content, headers=None, text=""):
                self.content = content
                self.headers = headers or {}
                self._text = text

            @property
            def text(self):
                return self._text

        # Explicit non-UTF-8 charset in Content-Type
        big5_html = "<title>中文測試</title>".encode("big5")
        self.assertEqual(
            _decode_html_response(Resp(big5_html, {"content-type": "text/html; charset=big5"})),
            "<title>中文測試</title>",
        )
        # Invalid charset falls back to utf-8
        utf8_bytes = bytearray("<div>合法UTF8</div>".encode("utf-8"))
        self.assertEqual(
            _decode_html_response(Resp(utf8_bytes, {"Content-Type": "text/html; charset=invalid-xyz"})),
            "<div>合法UTF8</div>",
        )
        # Non-bytes content falls back to resp.text
        self.assertEqual(
            _decode_html_response(Resp(None, {}, text="fallback-text")),
            "fallback-text",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
