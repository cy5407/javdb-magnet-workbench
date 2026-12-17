"""Frozen verbatim copy of javdb_scraper.py lines 166-497 at commit 4fd9997; test oracle only; DO NOT EDIT."""

import re
from html.parser import HTMLParser
from typing import Optional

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
_END_SCRIPT_RE = re.compile(r"</script\s*>", re.IGNORECASE)
_END_STYLE_RE = re.compile(r"</style\s*>", re.IGNORECASE)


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


class _ParseDone(Exception):
    """Sentinel raised once title, code, and #magnets-content have all closed."""


class _JavDBHTMLParser(HTMLParser):
    """Single-pass streaming parser targeting only JavDB's title, code, and magnets.

    Avoids building a full BeautifulSoup DOM tree over ~150KB of navigation,
    scripts, and related-video cards while matching BeautifulSoup's extraction
    semantics (including per-text-node `get_text(strip=True)` and EOF tag
    auto-closing on truncated HTML).
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._stack: list[str] = []
        self.title: Optional[str] = None
        self.code: Optional[str] = None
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

        attr_dict = dict(attrs) if attrs else {}
        cls_raw = attr_dict.get("class")
        classes = cls_raw.split() if cls_raw else ()

        # 1. Title: first h2.title -> first .current-title
        if self.title is None:
            if not self._h2_seen and t == "h2" and "title" in classes:
                self._h2_seen = True
                self._h2_depth = depth
            elif self._h2_depth >= 0 and self._cur_title_depth < 0 and "current-title" in classes:
                self._cur_title_depth = depth
                self._title_parts = []

        # 2. Code: first .panel-block .value a
        if self.code is None:
            if self._panel_depth < 0 and "panel-block" in classes:
                self._panel_depth = depth
            elif self._panel_depth >= 0 and self._value_depth < 0 and "value" in classes:
                self._value_depth = depth
                self._value_frames = [(depth, [])]
                self._code_parent_depth = -1

        # 3. Magnets: #magnets-content -> .item
        if self._mc_depth < 0:
            if attr_dict.get("id") == "magnets-content":
                self._mc_depth = depth
        elif self._item_depth < 0:
            if "item" in classes:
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
            self._handle_magnet_item_tag(t, depth, attr_dict, classes)

    def _handle_magnet_item_tag(
        self, tag: str, depth: int, attr_dict: dict, classes: tuple | list,
    ) -> None:
        item = self._cur_item
        assert item is not None
        if not item["has_mname"] and "magnet-name" in classes:
            item["has_mname"] = True
            self._mname_depth = depth
        elif self._mname_depth >= 0 and not item["has_link"] and tag == "a":
            self._link_depth = depth
            item["has_link"] = True
            item["href"] = attr_dict.get("href", "") or ""
        elif self._link_depth >= 0 and self._field_depth < 0:
            if "name" in classes and not item["has_name"]:
                item["has_name"] = True
                self._start_field("name", depth)
            elif "meta" in classes and not item["has_meta"]:
                item["has_meta"] = True
                self._start_field("meta", depth)
            elif "tag" in classes:
                self._start_field("tag", depth)
        elif not item["has_date"] and "date" in classes:
            item["has_date"] = True
            self._date_depth = depth
        elif self._date_depth >= 0 and self._field_depth < 0 and not item["has_time"] and "time" in classes:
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
        if self._h2_depth == depth:
            self._h2_depth = -1

        if self._value_frames and self._value_frames[-1][0] == depth:
            frame_depth, parts = self._value_frames.pop()
            if self._code_parent_depth == frame_depth and self.code is None:
                self.code = "".join(parts)
                self._code_parent_depth = -1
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


def parse_javdb_html(html_text: str) -> tuple[str, str, list[dict]]:
    """Extract `(title, code, magnets)` from a JavDB detail page HTML string."""
    if not html_text:
        return "未知", "", []
    start = _find_safe_slice_start(html_text)
    if start is None:
        return "未知", "", []
    slice_text = html_text[start:] if start > 0 else html_text

    parser = _JavDBHTMLParser()
    try:
        parser.feed(slice_text)
        parser.close()
        parser.finish()
    except _ParseDone:
        pass
    title = parser.title if parser.title is not None else "未知"
    code = parser.code or ""
    return title, code, parser.magnets
