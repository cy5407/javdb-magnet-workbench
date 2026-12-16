"""色花堂（sehuatang.org）抓取核心：HTTP session 與串流 HTML 解析。

純 library 模組，零新增第三方依賴，只用 stdlib（`html.parser`、`re`、`urllib.parse`）
與既有 `curl_cffi`（缺省時 fallback `requests`），並複用 `javdb_scraper` 的
`_decode_html_response`、`_parse_retry_after_header`、`_is_loopback_http_url`、
`_RETRY_AFTER_STATUS_CODES`。

Cookie / Session 隔離：
- 本模組的 `create_sehuatang_session()` 固定帶入 `Referer: https://www.sehuatang.org/`，
  絕不混用 JavDB session 或 cookie jar。
"""

import logging
import os
import re
import time
import urllib.parse
from html.parser import HTMLParser
from typing import Any, Optional

from javdb_scraper import (
    _RETRY_AFTER_STATUS_CODES,
    _decode_html_response,
    _is_loopback_http_url,
    _parse_retry_after_header,
)

try:
    from curl_cffi import requests as cffi_requests
    HAS_CURL_CFFI = True
except ImportError:  # pragma: no cover — env-dependent fallback (curl_cffi missing)
    cffi_requests = None
    HAS_CURL_CFFI = False

logger = logging.getLogger("sehuatang_scraper")

SEHUATANG_ALLOWED_HOST = "sehuatang.org"
MAX_SEHUATANG_MAGNET_LEN = 4096
SEHUATANG_COOKIES_MAX_BYTES = 64 * 1024

_MAGNET_EXTRACT_RX = re.compile(
    r"magnet:\?xt=urn:btih:(?:[0-9a-fA-F]{40}|[A-Za-z2-7]{32})"
    r"(?:&[A-Za-z0-9._~%!$'()*+,;=:@/?-]{1,512}){0,16}",
    re.IGNORECASE,
)
_BTIH_URN_RX = re.compile(
    r"^urn:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})$",
    re.IGNORECASE,
)
_BTIH_IN_URI_RX = re.compile(
    r"xt=urn:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})",
    re.IGNORECASE,
)
_DISCUZ_DATE_RX = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_FC2_CODE_RX = re.compile(
    r"\bFC2(?:[-_\s]{0,2}PPV)?[-_\s]{0,2}(\d{5,8})\b",
    re.IGNORECASE,
)
_STANDARD_CODE_RX = re.compile(r"\b([A-Z]{2,6}-\d{3,5})\b", re.IGNORECASE)
_CODE_PREFIX_BLACKLIST = frozenset({
    "HTTP", "HTML", "UTF", "ISO", "SHA", "MD",
    "RFC", "MIME", "MPEG", "H264", "H265",
})

_CHALLENGE_TITLES = frozenset({
    "",
    "SEHUATANG.ORG",
    "JUST A MOMENT...",
    "ATTENTION REQUIRED! | CLOUDFLARE",
})
_CHALLENGE_TITLE_SUBSTRS = (
    "just a moment",
    "cloudflare",
    "checking your browser",
    "安全验证",
    "安全驗證",
)
_CHALLENGE_HTML_MARKERS = (
    "safeid",
    "enter-btn",
    "满18岁",
    "滿18歲",
    "未满18",
    "未滿18",
    "cf-challenge",
    "cf_chl_opt",
    "challenges.cloudflare.com",
    "turnstile",
)
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_VOID_HTML_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


def is_sehuatang_host(host: str) -> bool:
    """True iff `host` is sehuatang.org or a subdomain of sehuatang.org."""
    if not isinstance(host, str) or not host:
        return False
    h = host.lower()
    if h.startswith(".") or ".." in h:
        return False
    return h == SEHUATANG_ALLOWED_HOST or h.endswith("." + SEHUATANG_ALLOWED_HOST)


def validate_sehuatang_url(url: Any) -> Optional[tuple[str, str]]:
    """Validate a Sehuatang thread URL against the strict HTTPS allowlist."""
    if not isinstance(url, str) or not url:
        return ("bad_request", "url must be a non-empty string")
    if "\\" in url or any(ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        return ("bad_request", "url contains invalid characters")
    if not url.startswith("https://"):
        return ("bad_request", "url must start with https://")
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return ("bad_request", "url is not a valid URL")
    if parsed.scheme != "https":
        return ("bad_request", "url must use https")
    if parsed.username is not None or parsed.password is not None:
        return ("bad_request", "url must not contain credentials")
    host = (parsed.hostname or "").lower()
    if not is_sehuatang_host(host):
        return ("bad_request", "url host not allowed")
    return None


def create_sehuatang_session() -> tuple[object, str]:
    """Create an isolated HTTP session configured for sehuatang.org."""
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,ja;q=0.8,en-US;q=0.7,en;q=0.6",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Referer": "https://www.sehuatang.org/",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-User": "?1",
        "Cache-Control": "max-age=0",
    }
    if HAS_CURL_CFFI:
        return cffi_requests.Session(impersonate="chrome124", headers=headers), "curl_cffi"
    import requests
    headers["User-Agent"] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
    session = requests.Session()
    session.headers.update(headers)
    return session, "requests"


def extract_code_from_text(text: str) -> str:
    """Extract normalized JAV code (e.g. FC2-PPV-1234567, SSIS-001) or ''."""
    if not text:
        return ""
    m_fc2 = _FC2_CODE_RX.search(text)
    if m_fc2:
        matched = m_fc2.group(0)
        digits = m_fc2.group(1)
        if "ppv" in matched.lower():
            return f"FC2-PPV-{digits}"
        return f"FC2-{digits}"

    for m_std in _STANDARD_CODE_RX.finditer(text):
        candidate = m_std.group(1).upper()
        prefix = candidate.split("-", 1)[0]
        if prefix in _CODE_PREFIX_BLACKLIST:
            continue
        return candidate
    return ""


def normalize_discuz_date(text: str) -> str:
    """Extract first YYYY-M-D date from Discuz text and normalize to YYYY-MM-DD."""
    if not text:
        return ""
    m = _DISCUZ_DATE_RX.search(text)
    if not m:
        return ""
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return ""
    return f"{year:04d}-{month:02d}-{day:02d}"


def extract_magnets_from_text(text: str) -> list[str]:
    """Extract bounded magnet URIs from text, stopping cleanly at non-URI noise."""
    if not text:
        return []
    out: list[str] = []
    for m in _MAGNET_EXTRACT_RX.finditer(text):
        uri = m.group(0)
        if len(uri) <= MAX_SEHUATANG_MAGNET_LEN:
            out.append(uri)
    return out


def _truncate_anchor_magnet(href: str) -> Optional[str]:
    """Validate and clean a magnet URI from an `<a href>` attribute."""
    if not isinstance(href, str) or not href.lower().startswith("magnet:"):
        return None
    # Cut at first whitespace, non-ASCII, control char, or delimiter noise.
    end = len(href)
    for idx, ch in enumerate(href):
        code = ord(ch)
        if code <= 0x20 or code >= 0x7F or ch in "<>\"'[]":
            end = idx
            break
    candidate = href[:end]
    if not candidate or len(candidate) > MAX_SEHUATANG_MAGNET_LEN:
        return None
    if _MAGNET_EXTRACT_RX.fullmatch(candidate):
        return candidate
    try:
        parsed = urllib.parse.urlparse(candidate)
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    except ValueError:
        return None
    for xt in params.get("xt", []):
        if _BTIH_URN_RX.match(xt):
            return candidate
    return None


def _extract_btih(uri: str) -> str:
    m = _BTIH_IN_URI_RX.search(uri)
    if m:
        return m.group(1).lower()
    return ""


def _extract_dn(uri: str) -> str:
    try:
        parsed = urllib.parse.urlparse(uri)
        values = urllib.parse.parse_qs(parsed.query, keep_blank_values=False).get("dn")
    except ValueError:
        return ""
    if not values:
        return ""
    return values[0].strip()


class _SehuatangHTMLParser(HTMLParser):
    """Single-pass streaming HTMLParser for Discuz thread pages."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.has_thread_dom = False

        # Tag stack: list of (tag_name, role_set)
        self._stack: list[tuple[str, set[str]]] = []

        # Title tracking
        self._in_title_tag = False
        self._raw_title_parts: list[str] = []
        self._captured_subject = False
        self._in_subject = False
        self._subject_parts: list[str] = []

        # Date tracking (first .authi -> <em> that yields a valid YYYY-MM-DD)
        self._in_authi_depth = 0
        self._in_em = False
        self._date_resolved = False
        self.post_date = ""
        self._em_text_parts: list[str] = []
        self._em_span_titles: list[str] = []

        # First .t_f tracking
        self._seen_first_tf = False
        self._in_first_tf = False

        # Blockcode / <ol> / <li> tracking
        self._in_blockcode = False
        self._in_blockcode_ol = False
        self._in_blockcode_li = False
        self._blockcode_li_parts: list[str] = []
        self._in_ignored_media = 0

        # Collected magnet candidates by priority tier
        self.blockcode_magnets_in_tf: list[str] = []
        self.blockcode_magnets_all: list[str] = []
        self.anchor_magnets_in_tf: list[str] = []
        self.anchor_magnets_all: list[str] = []
        self.text_magnets_in_tf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v if v is not None else "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())
        elem_id = attr_map.get("id", "")
        roles: set[str] = set()

        if tag_l == "title" and not self._raw_title_parts:
            self._in_title_tag = True
            roles.add("title")

        if elem_id == "thread_subject":
            self.has_thread_dom = True
            if not self._captured_subject:
                self._captured_subject = True
                self._in_subject = True
                roles.add("subject")

        if "t_f" in classes:
            self.has_thread_dom = True
            if not self._seen_first_tf:
                self._seen_first_tf = True
                self._in_first_tf = True
                roles.add("first_tf")

        if "authi" in classes and not self._date_resolved:
            self._in_authi_depth += 1
            roles.add("authi")

        if self._in_authi_depth > 0 and tag_l == "em" and not self._date_resolved and not self._in_em:
            self._in_em = True
            self._em_text_parts = []
            self._em_span_titles = []
            roles.add("authi_em")

        if self._in_em and tag_l == "span":
            span_title = attr_map.get("title", "")
            if span_title:
                self._em_span_titles.append(span_title)

        if tag_l == "div" and "blockcode" in classes:
            self._in_blockcode = True
            roles.add("blockcode")
        elif self._in_blockcode and tag_l == "ol" and not self._in_blockcode_ol:
            self._in_blockcode_ol = True
            roles.add("blockcode_ol")
        elif self._in_blockcode_ol and tag_l == "li":
            if self._in_blockcode_li:
                for idx in range(len(self._stack) - 1, -1, -1):
                    if self._stack[idx][0] == "li":
                        while len(self._stack) > idx:
                            _, prev_roles = self._stack.pop()
                            self._exit_roles(prev_roles)
                        break
                if self._in_blockcode_li:
                    self._flush_blockcode_li()
                    self._in_blockcode_li = False
            self._in_blockcode_li = True
            self._blockcode_li_parts = []
            roles.add("blockcode_li")

        if tag_l in ("script", "style"):
            self._in_ignored_media += 1
            roles.add("ignored_media")

        if tag_l == "a":
            href = attr_map.get("href", "")
            if href.lower().startswith("magnet:"):
                cleaned = _truncate_anchor_magnet(href)
                if cleaned:
                    self.anchor_magnets_all.append(cleaned)
                    if self._in_first_tf:
                        self.anchor_magnets_in_tf.append(cleaned)

        if tag_l not in _VOID_HTML_TAGS:
            self._stack.append((tag_l, roles))
        else:
            # Void tags cannot contain children; immediately clear any role they might have opened.
            self._exit_roles(roles)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _VOID_HTML_TAGS:
            return
        # Unwind stack to matching tag if present.
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == tag_l:
                while len(self._stack) > idx:
                    _, roles = self._stack.pop()
                    self._exit_roles(roles)
                break

    def _flush_blockcode_li(self) -> None:
        if not self._blockcode_li_parts:
            return
        li_text = "".join(self._blockcode_li_parts)
        self._blockcode_li_parts = []
        extracted = extract_magnets_from_text(li_text)
        if extracted:
            self.blockcode_magnets_all.extend(extracted)
            if self._in_first_tf:
                self.blockcode_magnets_in_tf.extend(extracted)

    def _exit_roles(self, roles: set[str]) -> None:
        if "title" in roles:
            self._in_title_tag = False
        if "subject" in roles:
            self._in_subject = False
        if "first_tf" in roles:
            self._in_first_tf = False
        if "authi" in roles:
            self._in_authi_depth = max(0, self._in_authi_depth - 1)
        if "authi_em" in roles:
            self._in_em = False
            if not self._date_resolved:
                resolved = ""
                for span_title in self._em_span_titles:
                    resolved = normalize_discuz_date(span_title)
                    if resolved:
                        break
                if not resolved:
                    resolved = normalize_discuz_date("".join(self._em_text_parts))
                if resolved:
                    self.post_date = resolved
                    self._date_resolved = True
            self._em_text_parts = []
            self._em_span_titles = []
        if "blockcode_li" in roles:
            self._in_blockcode_li = False
            self._flush_blockcode_li()
        if "blockcode_ol" in roles:
            self._in_blockcode_ol = False
        if "blockcode" in roles:
            self._in_blockcode = False
        if "ignored_media" in roles:
            self._in_ignored_media = max(0, self._in_ignored_media - 1)

    def handle_data(self, data: str) -> None:
        if self._in_title_tag:
            self._raw_title_parts.append(data)
        if self._in_subject:
            self._subject_parts.append(data)
        if self._in_em:
            self._em_text_parts.append(data)
        if self._in_blockcode_li:
            self._blockcode_li_parts.append(data)
        elif self._in_first_tf and self._in_ignored_media == 0 and not self._in_blockcode:
            if "magnet:?" in data.lower():
                self.text_magnets_in_tf.extend(extract_magnets_from_text(data))


def _strip_discuz_title_suffix(raw_title: str) -> str:
    cleaned = re.sub(
        r"\s+-\s+[^-]{1,80}\s+-\s+Powered by Discuz!.*$",
        "",
        raw_title,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\s*-\s*Powered by Discuz!.*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", cleaned).strip()


def parse_sehuatang_html(html_text: str) -> dict:
    """Parse a Sehuatang Discuz thread HTML page into structured metadata and magnets."""
    parser = _SehuatangHTMLParser()
    if html_text:
        parser.feed(html_text)
        parser.close()

    raw_title = re.sub(r"\s+", " ", "".join(parser._raw_title_parts)).strip()
    subject = re.sub(r"\s+", " ", "".join(parser._subject_parts)).strip()
    if subject:
        title = subject
    else:
        fallback_title = _strip_discuz_title_suffix(raw_title)
        title = fallback_title if fallback_title else "未知"

    post_date = parser.post_date

    if parser._seen_first_tf:
        ordered_candidates = (
            parser.blockcode_magnets_in_tf
            + parser.anchor_magnets_in_tf
            + parser.text_magnets_in_tf
        )
    else:
        ordered_candidates = parser.blockcode_magnets_all + parser.anchor_magnets_all

    deduped: list[dict[str, str]] = []
    seen_btih: dict[str, int] = {}
    for uri in ordered_candidates:
        btih = _extract_btih(uri)
        if not btih:
            continue
        dn = _extract_dn(uri)
        if btih not in seen_btih:
            seen_btih[btih] = len(deduped)
            deduped.append({"uri": uri, "btih": btih, "dn": dn})
        else:
            idx = seen_btih[btih]
            if not deduped[idx]["dn"] and dn:
                deduped[idx]["uri"] = uri
                deduped[idx]["dn"] = dn

    magnets: list[dict] = []
    first_dn = ""
    for item in deduped:
        dn = item["dn"]
        if dn and not first_dn:
            first_dn = dn
        display_name = dn or (title if title != "未知" else item["btih"][:8].lower())
        magnets.append({
            "name": display_name,
            "size": "",
            "tags": [],
            "date": post_date,
            "magnet": item["uri"],
        })

    code = extract_code_from_text(title if title != "未知" else "")
    if not code and first_dn:
        code = extract_code_from_text(first_dn)

    return {
        "title": title,
        "code": code,
        "date": post_date,
        "magnets": magnets,
        "has_thread_dom": parser.has_thread_dom,
        "raw_title": raw_title,
    }


def is_sehuatang_challenge_page(html_text: str, parsed: dict) -> bool:
    """Detect Cloudflare / age-gate / verification pages when 0 magnets were found."""
    if parsed.get("magnets"):
        return False
    if parsed.get("has_thread_dom"):
        return False
    raw_title = (parsed.get("raw_title") or "").strip()
    if raw_title.upper() in _CHALLENGE_TITLES:
        return True
    raw_title_lower = raw_title.lower()
    if any(sub in raw_title_lower for sub in _CHALLENGE_TITLE_SUBSTRS):
        return True
    html_lower = (html_text or "").lower()
    if any(marker in html_lower for marker in _CHALLENGE_HTML_MARKERS):
        return True
    if len((html_text or "").strip()) < 2000:
        return True
    return False


def _resolve_sehuatang_transport_url(url: str) -> str:
    override = os.environ.get("JAVDB_TEST_SEHUATANG_BASE", "").strip()
    if not override or not _is_loopback_http_url(override):
        return url
    base = urllib.parse.urlparse(override)
    orig = urllib.parse.urlparse(url)
    base_path = base.path.rstrip("/")
    orig_path = orig.path or "/"
    if not orig_path.startswith("/"):
        orig_path = "/" + orig_path
    return urllib.parse.urlunparse((
        "http",
        base.netloc,
        f"{base_path}{orig_path}",
        orig.params,
        orig.query,
        orig.fragment,
    ))


def fetch_sehuatang_magnets(url: str, session, cookies: dict) -> dict:
    """Fetch and parse a Sehuatang thread URL using an isolated session & cookies."""
    start = time.monotonic()
    transport_url = _resolve_sehuatang_transport_url(url)
    try:
        resp = session.get(transport_url, cookies=cookies, timeout=30, allow_redirects=False)
    except Exception as e:
        elapsed = time.monotonic() - start
        logger.warning("fetch %s -> %s (%.1fs)", url, type(e).__name__, elapsed)
        raise

    elapsed = time.monotonic() - start
    if resp.status_code != 200:
        logger.warning("fetch %s -> HTTP %d (%.1fs)", url, resp.status_code, elapsed)
        if resp.status_code in _REDIRECT_STATUS_CODES:
            error = f"HTTP {resp.status_code} (verification/login redirect)"
        else:
            error = f"HTTP {resp.status_code}"
        out: dict = {
            "url": url,
            "error": error,
            "code": "",
            "title": "",
            "magnets": [],
        }
        if resp.status_code in _RETRY_AFTER_STATUS_CODES:
            retry_after = _parse_retry_after_header(resp)
            if retry_after is not None:
                out["retry_after"] = retry_after
        return out

    html_text = _decode_html_response(resp)
    parsed = parse_sehuatang_html(html_text)
    if is_sehuatang_challenge_page(html_text, parsed):
        logger.warning("fetch %s -> verification/age gate (%.1fs)", url, elapsed)
        return {
            "url": url,
            "code": "",
            "title": "",
            "magnets": [],
            "error": "HTTP 403 (sehuatang verification/age gate)",
        }
    if not parsed.get("has_thread_dom") and not parsed.get("magnets"):
        logger.warning("fetch %s -> not a thread page / permission required (%.1fs)", url, elapsed)
        return {
            "url": url,
            "code": "",
            "title": "",
            "magnets": [],
            "error": "HTTP 403 (sehuatang not a thread page / permission or login required)",
        }

    logger.info(
        "fetch %s -> HTTP 200 code=%s magnets=%d (%.1fs)",
        url,
        parsed["code"],
        len(parsed["magnets"]),
        elapsed,
    )
    return {
        "url": url,
        "code": parsed["code"],
        "title": parsed["title"],
        "magnets": parsed["magnets"],
        "error": "",
    }
