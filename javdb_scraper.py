"""JavDB 抓取核心：HTTP session pool + 串流 HTML 解析。

從 javdb_magnet_gui.py 抽出，讓 sidecar/sidecar.py 與測試不必 import
整個 Tkinter GUI 檔案。本模組沒有 app_logging / realdebrid / tkinter / bs4
依賴，只用 stdlib（`html.parser`, `queue`, `threading`）與 `curl_cffi`
（缺省時才延遲載入 `requests`），可被 PyInstaller 乾淨打包進 sidecar.exe。

Source-of-truth note:
- M9 起 sidecar 使用本檔；javdb_magnet_gui.py 仍保留同名函數（legacy
  GUI 內部用），但 sidecar.exe 不再 bundle javdb_magnet_gui。
- stdout encoding 不在這裡處理 —— 那是 daemon entry (sidecar/sidecar.py)
  的責任，本檔是純 library。
"""

import html
import logging
import math
import os
import queue
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Callable, Optional

try:
    from curl_cffi import requests as cffi_requests
    HAS_CURL_CFFI = True
except ImportError:  # pragma: no cover — env-dependent fallback (curl_cffi missing)
    cffi_requests = None
    HAS_CURL_CFFI = False

logger = logging.getLogger("javdb_scraper")

# Status codes whose HTTP Retry-After header is extracted and propagated
# upstream to the adaptive rate-limit controller.
_RETRY_AFTER_STATUS_CODES = frozenset({429, 503})


def create_session():
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,ja;q=0.8,en-US;q=0.7,en;q=0.6",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Referer": "https://javdb.com/",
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
    headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    session = requests.Session()
    session.headers.update(headers)
    return session, "requests"


class JavDBSessionPool:
    """Thread-safe pool of reusable HTTP/2 keep-alive sessions.

    Reusing `curl_cffi` sessions avoids repeated TCP/TLS handshakes (~150-400ms
    per page) and looks like a real browser tab pool rather than a burst of cold
    TLS connections. Bumping `generation` on `close_all()` ensures any in-flight
    session borrowed before a cookie refresh is closed on release instead of
    being returned to the pool.
    """

    def __init__(self, max_size: int = 24, factory: Callable = create_session):
        self._max_size = max(1, int(max_size))
        self._factory = factory
        self._pool: queue.LifoQueue = queue.LifoQueue(maxsize=self._max_size)
        self._lock = threading.Lock()
        self._generation = 0

    def acquire(self) -> tuple[object, str, int]:
        with self._lock:
            gen = self._generation
        while True:
            try:
                session, engine, item_gen = self._pool.get_nowait()
            except queue.Empty:
                break
            if item_gen == gen:
                return session, engine, gen
            self._close_quietly(session)
        session, engine = self._factory()
        return session, engine, gen

    def release(self, session, engine: str, gen: int, *, broken: bool = False) -> None:
        if broken:
            self._close_quietly(session)
            return
        with self._lock:
            stale = gen != self._generation
        if stale:
            self._close_quietly(session)
            return
        try:
            self._pool.put_nowait((session, engine, gen))
        except queue.Full:
            self._close_quietly(session)

    def close_all(self) -> None:
        with self._lock:
            self._generation += 1
        while True:
            try:
                session, _engine, _gen = self._pool.get_nowait()
            except queue.Empty:
                break
            self._close_quietly(session)

    @staticmethod
    def _close_quietly(session) -> None:
        close_fn = getattr(session, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:  # nosec B110
                pass


# Bounded number quantifiers keep the size/count regexes linear: with `+`
# on `[\d.]` the engine can revisit the same bytes O(n) times across
# starting positions, which Sonar flags as super-linear (polynomial)
# backtracking. JavDB never emits sizes wider than a handful of digits,
# so a tight upper bound is both safe and behavior-preserving.
_SIZE_GB_RX = re.compile(r"(\d{1,12}(?:\.\d{1,12})?)\s{0,4}GB", re.IGNORECASE)
_SIZE_MB_RX = re.compile(r"(\d{1,12}(?:\.\d{1,12})?)\s{0,4}MB", re.IGNORECASE)
_FILE_COUNT_RX = re.compile(r"(\d{1,9})\s{0,4}個文件")


def parse_size_gb(size_str: str) -> float:
    """從 '5.67GB, 5個文件' 這類字串中解析出 GB 數值"""
    m = _SIZE_GB_RX.search(size_str)
    if m:
        return float(m.group(1))
    m = _SIZE_MB_RX.search(size_str)
    if m:
        return float(m.group(1)) / 1024
    return 0.0


def parse_file_count(size_str: str) -> int:
    """從 '5.67GB, 5個文件' 這類字串中解析出文件數量"""
    m = _FILE_COUNT_RX.search(size_str)
    if m:
        return int(m.group(1))
    return 999


# ---------------------------------------------------------------------------
# Streaming JavDB HTML parser (zero-DOM-tree single-pass extraction)
# ---------------------------------------------------------------------------

_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
# Linear-time token scanner: skips comments, <script>, and <style> blocks
# completely so markers appearing inside them can never hijack pre-slicing.
_MARKER_OR_SKIP_RE = re.compile(
    r"<!--|<script\b|<style\b|<h2\b|panel-block|magnets-content",
    re.IGNORECASE,
)
_MC_OR_SKIP_RE = re.compile(
    r"<!--|<script\b|<style\b|magnets-content",
    re.IGNORECASE,
)
_END_SCRIPT_RE = re.compile(r"</script\s*>", re.IGNORECASE)
_END_STYLE_RE = re.compile(r"</style\s*>", re.IGNORECASE)
_CHARSET_RE = re.compile(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", re.IGNORECASE)
_MC_ANY_RE = re.compile(r"magnets-content", re.IGNORECASE)
# HTMLParser lowercases attribute *names* but compares the id *value* exactly, so the
# name is case-insensitive and the value is case-sensitive. The look-behind rejects
# `data-id=`, `x:id=`, `foo.id=` decoys that `\bid` would accept.
_MC_QUOTED_ID_RE = re.compile(r"(?<![\w.:-])[iI][dD]\s*=\s*(?:\"magnets-content\"|'magnets-content')")
_MC_UNQUOTED_ID_RE = re.compile(r"(?<![\w.:-])[iI][dD]\s*=\s*magnets-content(?![\w.:-])")


def _find_safe_slice_start(html_text: str) -> Optional[int]:
    """Return a safe byte/char offset to begin HTMLParser scanning, or None if
    no JavDB marker exists outside comments / script / style blocks.
    """
    pos = 0
    length = len(html_text)
    while pos < length:
        match = _MARKER_OR_SKIP_RE.search(html_text, pos)
        if match is None:
            return None
        tok = match.group(0).lower()
        if tok == "<!--":
            end = html_text.find("-->", match.end())
            if end < 0:
                return None
            pos = end + 3
            continue
        if tok == "<script":
            end_m = _END_SCRIPT_RE.search(html_text, match.end())
            if end_m is None:
                return None
            pos = end_m.end()
            continue
        if tok == "<style":
            end_m = _END_STYLE_RE.search(html_text, match.end())
            if end_m is None:
                return None
            pos = end_m.end()
            continue

        # Live marker found outside comments/scripts/styles.
        if tok.startswith("<"):
            return match.start()
        # Attribute marker (`panel-block` / `magnets-content`): locate the
        # enclosing tag's opening `<` strictly after the previous `>`.
        last_gt = html_text.rfind(">", 0, match.start())
        tag_start = html_text.find("<", last_gt + 1, match.start())
        if tag_start >= 0:
            return tag_start
        # Marker appeared outside `<...>` (or after a literal `>` inside an
        # attribute); parse from offset 0 to stay 100% safe.
        return 0
    return None


def _find_live_magnets_content_start(html_text: str, start_pos: int = 0) -> Optional[int]:
    """Return the `<` offset of the first live tag mentioning `magnets-content`
    outside HTML comments, `<script>`, and `<style>` blocks, or None.

    Uses C-level `str.find` to scan over tens of KB of benign HTML in O(N)
    native speed, falling back to `_MC_OR_SKIP_RE` only when lowercase
    `magnets-content` is absent.
    """
    pos = start_pos
    length = len(html_text)
    while pos < length:
        cand = html_text.find("magnets-content", pos)
        if cand < 0:
            # Check case-insensitively in case of uppercase `MAGNETS-CONTENT`.
            if _MC_OR_SKIP_RE.search(html_text, pos) is None:
                return None
            # Rare uppercase path: use the regex scanner.
            while pos < length:
                match = _MC_OR_SKIP_RE.search(html_text, pos)
                if match is None:
                    return None
                tok = match.group(0).lower()
                if tok == "<!--":
                    end = html_text.find("-->", match.end())
                    if end < 0:
                        return None
                    pos = end + 3
                    continue
                if tok == "<script":
                    end_m = _END_SCRIPT_RE.search(html_text, match.end())
                    if end_m is None:
                        return None
                    pos = end_m.end()
                    continue
                if tok == "<style":
                    end_m = _END_STYLE_RE.search(html_text, match.end())
                    if end_m is None:
                        return None
                    pos = end_m.end()
                    continue
                last_gt = html_text.rfind(">", 0, match.start())
                tag_start = html_text.find("<", last_gt + 1, match.start())
                if tag_start >= 0:
                    return tag_start
                pos = match.end()
            return None

        # Check if any comment, <script>, or <style> starts in [pos, cand).
        chunk_lower = html_text[pos:cand].lower()
        earliest = -1
        kind = ""
        c_idx = chunk_lower.find("<!--")
        if c_idx >= 0:
            earliest = pos + c_idx
            kind = "c"
        for tag_needle, k in (("<script", "s"), ("<style", "st")):
            search_from = 0
            nlen = len(tag_needle)
            while True:
                t_idx = chunk_lower.find(tag_needle, search_from)
                if t_idx < 0:
                    break
                after_pos = t_idx + nlen
                if after_pos >= len(chunk_lower) or chunk_lower[after_pos] in " \t\r\n>/":
                    abs_idx = pos + t_idx
                    if earliest < 0 or abs_idx < earliest:
                        earliest = abs_idx
                        kind = k
                    break
                search_from = after_pos

        if earliest >= 0:
            if kind == "c":
                end = html_text.find("-->", earliest + 4)
                if end < 0:
                    return None
                pos = end + 3
            elif kind == "s":
                end_m = _END_SCRIPT_RE.search(html_text, earliest + 7)
                if end_m is None:
                    return None
                pos = end_m.end()
            else:
                end_m = _END_STYLE_RE.search(html_text, earliest + 6)
                if end_m is None:
                    return None
                pos = end_m.end()
            continue

        last_gt = html_text.rfind(">", 0, cand)
        tag_start = html_text.find("<", last_gt + 1, cand)
        if tag_start < 0:
            # Not provably inside a tag prefix (e.g. a `>` inside an earlier quoted
            # attribute value, or plain text). Refuse to guess; caller falls back.
            return None
        tag_prefix = html_text[tag_start:min(len(html_text), cand + 16)]
        if _MC_QUOTED_ID_RE.search(tag_prefix):
            return tag_start
        if _MC_UNQUOTED_ID_RE.search(tag_prefix):
            return None
        pos = cand + 15
    return None


class _ParseDone(Exception):
    """Sentinel raised once title, code, and #magnets-content have all closed."""


class _JavDBHTMLParser(HTMLParser):
    """Single-pass streaming parser targeting only JavDB's title, code, and magnets.

    Avoids building a full BeautifulSoup DOM tree over ~150KB of navigation,
    scripts, and related-video cards while matching BeautifulSoup's extraction
    semantics (including per-text-node `get_text(strip=True)` and EOF tag
    auto-closing on truncated HTML).
    """

    def __init__(
        self,
        *,
        stop_on_header: bool = False,
        title: Optional[str] = None,
        code: Optional[str] = None,
    ):
        super().__init__(convert_charrefs=True)
        self._stack: list[str] = []
        self._stop_on_header = stop_on_header
        self.title: Optional[str] = title
        self.code: Optional[str] = code
        self.magnets: list[dict] = []

        # Coalesced text-node buffer for BS4 `get_text(strip=True)` parity.
        self._text_buf: list[str] = []

        # Title state: first h2.title -> first .current-title
        self._h2_seen = False
        self._h2_depth = -1
        self._cur_title_depth = -1
        self._title_parts: list[str] = []

        # Code state: first .panel-block .value a -> direct parent text
        self._panel_depth = -1
        self._value_depth = -1
        # Stack of (depth, parts_list) for elements from .value downward so
        # `code_tag.parent.get_text(strip=True)` works even with nested wrappers.
        self._value_frames: list[tuple[int, list[str]]] = []
        self._code_parent_depth = -1

        # Magnets state: #magnets-content -> .item -> (.magnet-name a, .date .time)
        self._mc_depth = -1
        self._item_depth = -1
        self._mname_depth = -1
        self._link_depth = -1
        self._date_depth = -1
        self._field_kind: Optional[str] = None
        self._field_depth = -1
        self._field_parts: list[str] = []
        self._cur_item: Optional[dict] = None

    def _flush_text_node(self) -> None:
        if not self._text_buf:
            return
        stripped = "".join(self._text_buf).strip()
        self._text_buf.clear()
        if not stripped:
            return
        if self._cur_title_depth >= 0:
            self._title_parts.append(stripped)
        if self._value_frames:
            for _d, buf in self._value_frames:
                buf.append(stripped)

    def handle_comment(self, data: str) -> None:
        self._flush_text_node()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _VOID_TAGS:
            self._flush_text_node()
            return
        self.handle_starttag(t, attrs)
        self.handle_endtag(t)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self._flush_text_node()
        t = tag.lower()
        if t in _VOID_TAGS:
            return
        self._stack.append(t)
        depth = len(self._stack)

        if self.code is None and self._value_depth >= 0:
            if t == "a" and self._code_parent_depth < 0 and self._value_frames:
                self._code_parent_depth = self._value_frames[-1][0]
            self._value_frames.append((depth, []))

        if not attrs and self._link_depth < 0 and self._mname_depth < 0:
            return

        cls_raw: Optional[str] = None
        tag_id: Optional[str] = None
        href_val: Optional[str] = None
        if attrs:
            for k, v in attrs:
                if k == "class":
                    cls_raw = v
                elif k == "id":
                    tag_id = v
                elif k == "href":
                    href_val = v

        # 1. Title: first h2.title -> first .current-title
        if self.title is None and cls_raw:
            if not self._h2_seen and t == "h2":
                if "title" in cls_raw and "title" in cls_raw.split():
                    self._h2_seen = True
                    self._h2_depth = depth
            elif self._h2_depth >= 0 and self._cur_title_depth < 0:
                if "current-title" in cls_raw and "current-title" in cls_raw.split():
                    self._cur_title_depth = depth
                    self._title_parts = []

        # 2. Code: first .panel-block .value a
        if self.code is None and cls_raw:
            if self._panel_depth < 0:
                if "panel-block" in cls_raw and "panel-block" in cls_raw.split():
                    self._panel_depth = depth
            elif self._panel_depth >= 0 and self._value_depth < 0:
                if "value" in cls_raw and "value" in cls_raw.split():
                    self._value_depth = depth
                    self._value_frames = [(depth, [])]
                    self._code_parent_depth = -1

        if self._stop_on_header:
            return

        # 3. Magnets: #magnets-content -> .item
        if self._mc_depth < 0:
            if tag_id == "magnets-content":
                self._mc_depth = depth
        elif self._item_depth < 0:
            if cls_raw and "item" in cls_raw and "item" in cls_raw.split():
                self._item_depth = depth
                self._cur_item = {
                    "has_mname": False,
                    "has_link": False,
                    "has_name": False,
                    "has_meta": False,
                    "has_date": False,
                    "has_time": False,
                    "href": "",
                    "name": "",
                    "size": "",
                    "tags": [],
                    "date": "",
                }
        elif self._cur_item is not None:
            self._handle_magnet_item_tag(t, depth, href_val, cls_raw)

    def _handle_magnet_item_tag(
        self, tag: str, depth: int, href_val: Optional[str], cls_raw: Optional[str],
    ) -> None:
        item = self._cur_item
        assert item is not None
        if not item["has_mname"] and cls_raw and "magnet-name" in cls_raw and "magnet-name" in cls_raw.split():
            item["has_mname"] = True
            self._mname_depth = depth
        elif self._mname_depth >= 0 and not item["has_link"] and tag == "a":
            self._link_depth = depth
            item["has_link"] = True
            item["href"] = href_val or ""
        elif self._link_depth >= 0 and self._field_depth < 0:
            if cls_raw and ("name" in cls_raw or "meta" in cls_raw or "tag" in cls_raw):
                classes = cls_raw.split()
                if "name" in classes and not item["has_name"]:
                    item["has_name"] = True
                    self._start_field("name", depth)
                elif "meta" in classes and not item["has_meta"]:
                    item["has_meta"] = True
                    self._start_field("meta", depth)
                elif "tag" in classes:
                    self._start_field("tag", depth)
        elif not item["has_date"]:
            if cls_raw and "date" in cls_raw and "date" in cls_raw.split():
                item["has_date"] = True
                self._date_depth = depth
        elif self._date_depth >= 0 and self._field_depth < 0 and not item["has_time"]:
            if cls_raw and "time" in cls_raw and "time" in cls_raw.split():
                item["has_time"] = True
                self._start_field("time", depth)

    def _start_field(self, kind: str, depth: int) -> None:
        self._field_kind = kind
        self._field_depth = depth
        self._field_parts = []

    def handle_data(self, data: str) -> None:
        if self._cur_title_depth >= 0 or self._value_frames:
            self._text_buf.append(data)
        if self._field_depth >= 0:
            self._field_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        self._flush_text_node()
        t = tag.lower()
        if t in _VOID_TAGS or not self._stack:
            return
        # Match the nearest open tag of the same name so unclosed child tags
        # don't corrupt depth tracking on slightly malformed HTML.
        pop_count = 0
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx] == t:
                pop_count = len(self._stack) - idx
                break
        if pop_count == 0:
            return
        for _ in range(pop_count):
            depth = len(self._stack)
            self._close_at_depth(depth)
            self._stack.pop()

    def finish(self) -> None:
        """Auto-close any remaining open tags at EOF (matching BS4 html.parser)."""
        self._flush_text_node()
        while self._stack:
            depth = len(self._stack)
            self._close_at_depth(depth)
            self._stack.pop()

    def _close_at_depth(self, depth: int) -> None:
        if self._cur_title_depth == depth:
            self.title = "".join(self._title_parts)
            self._cur_title_depth = -1
            if self._stop_on_header and self.code is not None:
                raise _ParseDone
        if self._h2_depth == depth:
            self._h2_depth = -1

        if self._value_frames and self._value_frames[-1][0] == depth:
            frame_depth, parts = self._value_frames.pop()
            if self._code_parent_depth == frame_depth and self.code is None:
                self.code = "".join(parts)
                self._code_parent_depth = -1
                if self._stop_on_header and self.title is not None:
                    raise _ParseDone
        if self._value_depth == depth:
            self._value_depth = -1
            self._value_frames.clear()
            self._code_parent_depth = -1
        if self._panel_depth == depth:
            self._panel_depth = -1

        if self._field_depth == depth:
            text = "".join(self._field_parts).strip()
            if self._cur_item is not None:
                if self._field_kind == "name":
                    self._cur_item["name"] = text
                elif self._field_kind == "meta":
                    self._cur_item["size"] = text
                elif self._field_kind == "tag":
                    self._cur_item["tags"].append(text)
                elif self._field_kind == "time":
                    self._cur_item["date"] = text
            self._field_kind = None
            self._field_depth = -1
        if self._link_depth == depth:
            self._link_depth = -1
        if self._mname_depth == depth:
            self._mname_depth = -1
        if self._date_depth == depth:
            self._date_depth = -1
        if self._item_depth == depth:
            if self._cur_item is not None and self._cur_item["has_link"]:
                self.magnets.append({
                    "name": self._cur_item["name"],
                    "size": self._cur_item["size"],
                    "tags": self._cur_item["tags"],
                    "date": self._cur_item["date"],
                    "magnet": self._cur_item["href"],
                })
            self._cur_item = None
            self._item_depth = -1
        if self._mc_depth == depth:
            self._mc_depth = -1
            if (self.title is not None or self._h2_seen) and self.code is not None:
                raise _ParseDone


_DIV_TOKEN_RE = re.compile(r"<(/?)div\b([^>]*)>", re.IGNORECASE)
_FAST_SPAN_TAG_RE = re.compile(r'<span\b[^>]*\bclass="[^"]*\btag\b[^"]*"[^>]*>([^<]*)</span>')
_FAST_ITEM_RE = re.compile(
    r'<div\b[^>]*\bclass="[^"]*\bmagnet-name\b[^"]*"[^>]*>'
    r'\s*<a\b[^>]*\bhref\s*=\s*(?:"([^"]*)"|\'([^\']*)\')[^>]*>'
    r'\s*<span\b[^>]*\bclass="[^"]*\bname\b[^"]*"[^>]*>([^<]*)</span>'
    r'\s*<span\b[^>]*\bclass="[^"]*\bmeta\b[^"]*"[^>]*>([^<]*)</span>'
    r'(.*?)</a>\s*</div>'
    r'\s*<div\b[^>]*\bclass="[^"]*\bdate\b[^"]*"[^>]*>'
    r'\s*<span\b[^>]*\bclass="[^"]*\btime\b[^"]*"[^>]*>([^<]*)</span>',
    re.DOTALL,
)


def _unescape_strip(text: str) -> str:
    if "&" in text:
        text = html.unescape(text)
    return text.strip()


def _try_fast_parse_magnets(mc_slice: str) -> Optional[list[dict]]:
    """Strict whitelist fast-path for standard `#magnets-content` blocks.

    Returns `None` on any non-standard, commented, single-quoted, nested-tag,
    or truncated markup so the caller safely falls back to `_JavDBHTMLParser`.
    """
    depth = 0
    mc_end = -1
    item_ranges: list[tuple[int, int]] = []
    item_start = -1

    for m in _DIV_TOKEN_RE.finditer(mc_slice):
        if not m.group(1):
            attrs_str = m.group(2)
            if depth == 0:
                if not _MC_QUOTED_ID_RE.search(attrs_str):
                    return None
                depth = 1
            else:
                depth += 1
                if depth == 2 and "item" in attrs_str:
                    if (
                        'class="item ' in attrs_str
                        or 'class="item"' in attrs_str
                        or re.search(r'\bclass\s*=\s*(?:"[^"]*\bitem\b[^"]*"|\'[^\']*\bitem\b[^\']*\')', attrs_str)
                    ):
                        item_start = m.start()
        else:
            if depth == 0:
                return None
            if depth == 2 and item_start >= 0:
                item_ranges.append((item_start, m.end()))
                item_start = -1
            depth -= 1
            if depth == 0:
                mc_end = m.end()
                break

    if mc_end < 0 or not item_ranges:
        return None
    mc_body = mc_slice[:mc_end]
    mc_lower = mc_body.lower()
    if "<!--" in mc_body or "<script" in mc_lower or "<style" in mc_lower or "/>" in mc_body:
        return None

    magnets: list[dict] = []
    for start_i, end_i in item_ranges:
        item_html = mc_slice[start_i:end_i]
        if "magnet-name" not in item_html:
            continue
        fast_m = _FAST_ITEM_RE.search(item_html)
        if fast_m is None:
            return None
        href_raw = fast_m.group(1) if fast_m.group(1) is not None else (fast_m.group(2) or "")
        href = html.unescape(href_raw) if "&" in href_raw else href_raw
        tags_block = fast_m.group(5)
        if "tag" in tags_block:
            tags = [_unescape_strip(t) for t in _FAST_SPAN_TAG_RE.findall(tags_block)]
            if tags_block.count("<span") != len(tags):
                return None
        else:
            tags = []
        magnets.append({
            "name": _unescape_strip(fast_m.group(3)),
            "size": _unescape_strip(fast_m.group(4)),
            "tags": tags,
            "date": _unescape_strip(fast_m.group(6)),
            "magnet": href,
        })
    if mc_body.count("magnet-name") != len(magnets):
        return None
    return magnets


def _run_parser(parser: _JavDBHTMLParser, text: str) -> _JavDBHTMLParser:
    try:
        parser.feed(text)
        parser.close()
        parser.finish()
    except _ParseDone:
        pass
    return parser


def parse_javdb_html(html_text: str) -> tuple[str, str, list[dict]]:
    """Extract `(title, code, magnets)` from a JavDB detail page HTML string."""
    if not html_text:
        return "未知", "", []
    start = _find_safe_slice_start(html_text)
    if start is None:
        return "未知", "", []

    mc_start = _find_live_magnets_content_start(html_text, start)
    if mc_start is None and _MC_ANY_RE.search(html_text, start) is None:
        parser = _run_parser(_JavDBHTMLParser(stop_on_header=True), html_text[start:])
        return (parser.title if parser.title is not None else "未知"), (parser.code or ""), []

    if mc_start is not None and mc_start > start:
        header_parser = _run_parser(_JavDBHTMLParser(stop_on_header=True), html_text[start:mc_start])
        if header_parser.title is not None and header_parser.code is not None:
            mc_slice = html_text[mc_start:]
            fast_magnets = _try_fast_parse_magnets(mc_slice)
            if fast_magnets is not None:
                return (
                    header_parser.title if header_parser.title is not None else "未知"
                ), (header_parser.code or ""), fast_magnets
            magnets_parser = _run_parser(
                _JavDBHTMLParser(title=header_parser.title, code=header_parser.code),
                mc_slice,
            )
            return (
                magnets_parser.title if magnets_parser.title is not None else "未知"
            ), (magnets_parser.code or ""), magnets_parser.magnets

    slice_text = html_text[start:] if start > 0 else html_text
    parser = _run_parser(_JavDBHTMLParser(), slice_text)
    title = parser.title if parser.title is not None else "未知"
    code = parser.code or ""
    return title, code, parser.magnets


def _parse_retry_after_header(resp) -> Optional[float]:
    headers = getattr(resp, "headers", None)
    if not headers or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        raw = headers.get("retry-after")
    if raw is None and hasattr(headers, "items"):
        for k, v in headers.items():
            if isinstance(k, str) and k.lower() == "retry-after":
                raw = v
                break
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
        return val if (math.isfinite(val) and val >= 0.0) else None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, delta) if math.isfinite(delta) else None


def _is_loopback_http_url(val: str) -> bool:
    """Strict loopback allowlist for E2E test URL overrides.

    Accepts ONLY ``http://127.0.0.1:<port>...`` or ``http://localhost:<port>...``
    without credentials, backslashes, query/fragment, control characters, or
    ``..`` path traversal segments.
    """
    if not isinstance(val, str):
        return False
    s = val.strip()
    if not s or "\\" in s or any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        return False
    try:
        parsed = urllib.parse.urlparse(s)
    except ValueError:
        return False
    if parsed.scheme != "http":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.params or parsed.query or parsed.fragment:
        return False
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost"):
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is None or not (1 <= port <= 65535):
        return False
    if ".." in parsed.path.split("/"):
        return False
    return True


def _resolve_javdb_transport_url(url: str) -> str:
    override = os.environ.get("JAVDB_TEST_JAVDB_BASE", "").strip()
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


def _decode_html_response(resp) -> str:
    """Decode HTTP response HTML bytes without triggering charset-normalizer.

    Uses `resp.content` directly when it is `bytes`/`bytearray`, honoring a
    valid `Content-Type` charset parameter and otherwise decoding as UTF-8
    with `errors="replace"`. Falls back to `resp.text` for mocks that only
    populate `.text`.
    """
    content = getattr(resp, "content", None)
    if isinstance(content, (bytes, bytearray)):
        charset = "utf-8"
        headers = getattr(resp, "headers", None)
        content_type = None
        if headers and hasattr(headers, "get"):
            content_type = headers.get("Content-Type")
            if content_type is None:
                content_type = headers.get("content-type")
            if content_type is None and hasattr(headers, "items"):
                for k, v in headers.items():
                    if isinstance(k, str) and k.lower() == "content-type":
                        content_type = v
                        break
        if isinstance(content_type, str):
            m = _CHARSET_RE.search(content_type)
            if m:
                charset = m.group(1)
        try:
            return content.decode(charset, errors="replace")
        except LookupError:
            return content.decode("utf-8", errors="replace")
    return resp.text


def fetch_magnets(url: str, session, cookies: dict) -> dict:
    start = time.monotonic()
    transport_url = _resolve_javdb_transport_url(url)
    try:
        resp = session.get(transport_url, cookies=cookies, timeout=30, allow_redirects=False)
    except Exception as e:
        elapsed = time.monotonic() - start
        logger.warning("fetch %s -> %s (%.1fs)", url, type(e).__name__, elapsed)
        raise

    elapsed = time.monotonic() - start
    if resp.status_code != 200:
        headers = getattr(resp, "headers", None)
        raw_loc = headers.get("Location", "") if hasattr(headers, "get") else ""
        location = str(raw_loc or "")[:200]
        logger.warning("fetch %s -> HTTP %d location=%s (%.1fs)", url, resp.status_code, location, elapsed)
        out: dict = {
            "url": url,
            "error": f"HTTP {resp.status_code}",
            "code": "",
            "title": "",
            "magnets": [],
        }
        if resp.status_code in _RETRY_AFTER_STATUS_CODES:
            retry_after = _parse_retry_after_header(resp)
            if retry_after is not None:
                out["retry_after"] = retry_after
        return out

    title, code, magnets = parse_javdb_html(_decode_html_response(resp))

    logger.info("fetch %s -> HTTP 200 code=%s magnets=%d (%.1fs)", url, code, len(magnets), elapsed)
    return {"url": url, "code": code, "title": title, "magnets": magnets, "error": ""}
