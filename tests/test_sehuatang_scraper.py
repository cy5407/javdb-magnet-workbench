"""Unit tests for sehuatang_scraper.py (WP-1)."""

from types import SimpleNamespace

import pytest

import sehuatang_scraper as sht


BTIH_A = "a" * 40
BTIH_B = "b" * 40
BTIH_C = "2" * 32  # 32-char base32


def test_parse_discuz_blockcode_li_clean_magnets():
    html_text = f"""
    <html>
      <head><title>SSIS-001 測試標題 - 亞洲有碼原創 - Powered by Discuz!</title></head>
      <body>
        <h1 id="thread_subject">SSIS-001 主樓標題</h1>
        <div class="authi"><em>发表于 2024-10-29 07:17:56</em></div>
        <div class="t_f">
          <div class="blockcode">
            <div id="code_abc"><ol><li>magnet:?xt=urn:btih:{BTIH_A}&amp;dn=SSIS-001</li></ol></div>
            <em onclick="copycode($('code_abc'));">复制代码</em>
          </div>
        </div>
        <div class="t_f">
          <div class="blockcode">
            <ol><li>magnet:?xt=urn:btih:{BTIH_B}</li></ol>
          </div>
        </div>
      </body>
    </html>
    """
    parsed = sht.parse_sehuatang_html(html_text)
    assert parsed["has_thread_dom"] is True
    assert parsed["title"] == "SSIS-001 主樓標題"
    assert parsed["code"] == "SSIS-001"
    assert parsed["date"] == "2024-10-29"
    # Only first .t_f is collected; second .t_f (reply) is ignored
    assert len(parsed["magnets"]) == 1
    assert parsed["magnets"][0] == {
        "name": "SSIS-001",
        "size": "",
        "tags": [],
        "date": "2024-10-29",
        "magnet": f"magnet:?xt=urn:btih:{BTIH_A}&dn=SSIS-001",
    }


def test_parse_inline_text_and_anchor_magnets_strips_chinese_noise():
    html_text = f"""
    <html>
      <body>
        <span id="thread_subject">FC2-PPV-1234567 測試</span>
        <div class="t_f">
          <a href="magnet:?dn=MovieA&amp;xt=urn:btih:{BTIH_A}复制代码">下載</a>
          <p>純文字磁力：magnet:?xt=urn:btih:{BTIH_B}&amp;tr=https://tracker.example/announce複製代碼請勿轉載</p>
          <p>Base32：magnet:?xt=urn:btih:{BTIH_C}，後面中文</p>
          <script>var x = "magnet:?xt=urn:btih:{'f'*40}";</script>
        </div>
      </body>
    </html>
    """
    parsed = sht.parse_sehuatang_html(html_text)
    magnets = parsed["magnets"]
    assert len(magnets) == 3
    assert magnets[0]["magnet"] == f"magnet:?dn=MovieA&xt=urn:btih:{BTIH_A}"
    assert magnets[0]["name"] == "MovieA"
    assert magnets[1]["magnet"] == f"magnet:?xt=urn:btih:{BTIH_B}&tr=https://tracker.example/announce"
    assert magnets[2]["magnet"] == f"magnet:?xt=urn:btih:{BTIH_C}"
    assert parsed["code"] == "FC2-PPV-1234567"


def test_parse_dedupes_by_btih_and_upgrades_dn():
    btih_upper = BTIH_A.upper()
    html_text = f"""
    <html>
      <body>
        <span id="thread_subject">無番號標題</span>
        <div class="t_f">
          <div class="blockcode"><ol><li>magnet:?xt=urn:btih:{BTIH_A}</li></ol></div>
          <a href="magnet:?xt=urn:btih:{btih_upper}&amp;dn=Upgraded%20Name">link</a>
          <div class="blockcode"><ol><li>magnet:?xt=urn:btih:{BTIH_B}&amp;dn=Second</li></ol></div>
        </div>
      </body>
    </html>
    """
    parsed = sht.parse_sehuatang_html(html_text)
    assert len(parsed["magnets"]) == 2
    # Order preserved; first item upgraded with dn=
    assert parsed["magnets"][0]["magnet"] == f"magnet:?xt=urn:btih:{btih_upper}&dn=Upgraded%20Name"
    assert parsed["magnets"][0]["name"] == "Upgraded Name"
    assert parsed["magnets"][1]["name"] == "Second"


def test_parse_title_fallback_chain():
    # 1. #thread_subject takes priority over <title>
    p1 = sht.parse_sehuatang_html(
        '<html><head><title>Fallback - 版塊 - Powered by Discuz!</title></head>'
        '<body><span id="thread_subject">  Subject\n  Title  </span></body></html>'
    )
    assert p1["title"] == "Subject Title"

    # 2. <title> with Discuz suffix stripped
    p2 = sht.parse_sehuatang_html(
        "<html><head><title>ABC-123 好片分享 - 亞洲無碼原創 - Powered by Discuz!</title></head></html>"
    )
    assert p2["title"] == "ABC-123 好片分享"

    p2b = sht.parse_sehuatang_html(
        "<html><head><title>XYZ-999 測試 - Powered by Discuz!</title></head></html>"
    )
    assert p2b["title"] == "XYZ-999 測試"

    # 3. Fallback to "未知"
    p3 = sht.parse_sehuatang_html("<html><head><title>   </title></head><body></body></html>")
    assert p3["title"] == "未知"


def test_parse_date_from_authi_em_and_span_title():
    html_text_1 = """
    <html><body>
      <div class="authi"><em>发表于 2024-10-29 07:17:56</em></div>
      <div class="authi"><em>发表于 2025-12-31 23:59:59</em></div>
    </body></html>
    """
    assert sht.parse_sehuatang_html(html_text_1)["date"] == "2024-10-29"

    html_text_2 = """
    <html><body>
      <div class="authi"><em>發表於 <span title="2024-1-5 08:00">3 天前</span></em></div>
      <div class="authi"><em>發表於 2025-02-02 10:00:00</em></div>
    </body></html>
    """
    assert sht.parse_sehuatang_html(html_text_2)["date"] == "2024-01-05"
    assert sht.normalize_discuz_date("invalid 2024-13-40") == ""


def test_extract_code_fc2_and_standard_and_empty():
    assert sht.extract_code_from_text("【FC2-PPV-1234567】某標題") == "FC2-PPV-1234567"
    assert sht.extract_code_from_text("fc2 ppv 7654321 測試") == "FC2-PPV-7654321"
    assert sht.extract_code_from_text("FC2-123456 無PPV") == "FC2-123456"
    assert sht.extract_code_from_text("ssis-001 高清") == "SSIS-001"
    assert sht.extract_code_from_text("HTTP-403 UTF-8 SHA-256") == ""
    assert sht.extract_code_from_text("HTTP-403 UTF-8 IPX-999") == "IPX-999"
    assert sht.extract_code_from_text("純文字無番號") == ""


def test_detect_age_gate_and_cloudflare_challenge_pages():
    class FakeSession:
        def __init__(self, resp):
            self._resp = resp

        def get(self, url, cookies=None, timeout=30, allow_redirects=False):
            return self._resp

    # Short / empty SEHUATANG.ORG gate
    short_html = "<html><head><title>SEHUATANG.ORG</title></head><body></body></html>"
    parsed_short = sht.parse_sehuatang_html(short_html)
    assert sht.is_sehuatang_challenge_page(short_html, parsed_short) is True

    # Age gate keywords (even if > 2000 chars)
    age_html = (
        "<html><head><title>年齡驗證</title></head><body>"
        "<div class='enter-btn' data-safeid='123'>满18岁請進入</div>"
        + (" " * 2500)
        + "</body></html>"
    )
    parsed_age = sht.parse_sehuatang_html(age_html)
    assert sht.is_sehuatang_challenge_page(age_html, parsed_age) is True

    # Cloudflare Just a moment
    cf_html = "<html><head><title>Just a moment...</title></head><body>" + ("x" * 2500) + "</body></html>"
    res_cf = sht.fetch_sehuatang_magnets(
        "https://www.sehuatang.org/thread-1-1-1.html",
        FakeSession(SimpleNamespace(status_code=200, content=cf_html.encode("utf-8"), headers={})),
        {},
    )
    assert "403" in res_cf["error"]
    assert res_cf["magnets"] == []

    # HTTP 403 / 503 / 302
    res_403 = sht.fetch_sehuatang_magnets(
        "https://www.sehuatang.org/thread-1-1-1.html",
        FakeSession(SimpleNamespace(status_code=403, content=b"", headers={})),
        {},
    )
    assert res_403["error"] == "HTTP 403"

    res_503 = sht.fetch_sehuatang_magnets(
        "https://www.sehuatang.org/thread-1-1-1.html",
        FakeSession(SimpleNamespace(status_code=503, content=b"", headers={"Retry-After": "12"})),
        {},
    )
    assert res_503["error"] == "HTTP 503"
    assert res_503["retry_after"] == 12.0

    res_302 = sht.fetch_sehuatang_magnets(
        "https://www.sehuatang.org/thread-1-1-1.html",
        FakeSession(SimpleNamespace(status_code=302, content=b"", headers={"Location": "/gate"})),
        {},
    )
    assert "302" in res_302["error"]
    assert "redirect" in res_302["error"]


def test_validate_sehuatang_url_allowlist():
    assert sht.validate_sehuatang_url("https://sehuatang.org/forum.php?mod=viewthread&tid=123") is None
    assert sht.validate_sehuatang_url("https://www.sehuatang.org/thread-123-1-1.html") is None
    assert sht.validate_sehuatang_url("https://sub.sehuatang.org/path") is None

    bad_urls = [
        "",
        None,
        123,
        "http://www.sehuatang.org/thread-123-1-1.html",
        "https://javdb.com/v/abc",
        "https://evilsehuatang.org/thread-123-1-1.html",
        "https://sehuatang.org.evil.com/thread-123-1-1.html",
        "https://user:pass@www.sehuatang.org/thread-123-1-1.html",
        "https://user@www.sehuatang.org/thread-123-1-1.html",
        "https://www.sehuatang.org/thread\n-123.html",
        "https://www.sehuatang.org/thread\\123.html",
        "https://.sehuatang.org/thread-123-1-1.html",
        "https://sehuatang.org./thread-123-1-1.html",
        "https://a..sehuatang.org/thread-123-1-1.html",
    ]
    for bad in bad_urls:
        err = sht.validate_sehuatang_url(bad)
        assert err is not None, f"expected rejection for {bad!r}"
        assert err[0] == "bad_request"


def test_create_sehuatang_session_sets_sehuatang_referer():
    session, engine = sht.create_sehuatang_session()
    try:
        assert engine in ("curl_cffi", "requests")
        referer = session.headers.get("Referer") or session.headers.get("referer") or ""
        assert referer == "https://www.sehuatang.org/"
        assert "javdb.com" not in referer.lower()
    finally:
        if hasattr(session, "close"):
            session.close()


def test_parse_discuz_unclosed_li_keeps_all_magnets():
    html_text = f"""
    <html>
      <body>
        <span id="thread_subject">SSIS-777 多行磁力</span>
        <div class="t_f">
          <div class="blockcode">
            <div id="code_x"><ol>
              <li>magnet:?xt=urn:btih:{BTIH_A}&amp;dn=Part1<br />
              <li>magnet:?xt=urn:btih:{BTIH_B}&amp;dn=Part2<br />
              <li>magnet:?xt=urn:btih:{BTIH_C}&amp;dn=Part3<br />
            </ol></div>
          </div>
        </div>
      </body>
    </html>
    """
    parsed = sht.parse_sehuatang_html(html_text)
    assert len(parsed["magnets"]) == 3
    assert [m["name"] for m in parsed["magnets"]] == ["Part1", "Part2", "Part3"]


def test_discuz_showmessage_permission_page_returns_error():
    class FakeSession:
        def __init__(self, resp):
            self._resp = resp

        def get(self, url, cookies=None, timeout=30, allow_redirects=False):
            return self._resp

    msg_html = (
        "<html><head><title>提示信息 - 色花堂 - Powered by Discuz!</title></head>"
        "<body><div id='messagetext' class='alert_info'>"
        "<p>抱歉，您没有权限访问该版块或本帖要求阅读权限高于 20</p>"
        "</div>"
        + ("<!-- padding -->" * 200)
        + "</body></html>"
    )
    assert len(msg_html) > 3000
    result = sht.fetch_sehuatang_magnets(
        "https://www.sehuatang.org/thread-999-1-1.html",
        FakeSession(SimpleNamespace(status_code=200, content=msg_html.encode("utf-8"), headers={})),
        {},
    )
    assert result["error"]
    assert "403" in result["error"]
    assert result["magnets"] == []


def test_parse_date_skips_pls_author_authi_and_uses_plc_em():
    html_text = """
    <html><body>
      <table><tr>
        <td class="pls"><div class="authi"><a class="xw1">作者</a></div></td>
        <td class="plc"><div class="authi"><em id="authorposton1">发表于 2024-10-29 07:17:56</em></div></td>
      </tr></table>
    </body></html>
    """
    parsed = sht.parse_sehuatang_html(html_text)
    assert parsed["date"] == "2024-10-29"
