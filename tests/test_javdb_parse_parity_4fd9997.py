"""Parity tests between javdb_scraper.parse_javdb_html and frozen 4fd9997 oracle."""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from javdb_scraper import (  # noqa: E402
    _find_live_magnets_content_start,
    _try_fast_parse_magnets,
    parse_javdb_html,
)

_oracle_spec = importlib.util.spec_from_file_location(
    "javdb_parser_4fd9997_oracle",
    ROOT / "tests" / "_javdb_parser_4fd9997_oracle.py",
)
_oracle = importlib.util.module_from_spec(_oracle_spec)
_oracle_spec.loader.exec_module(_oracle)

HEAD = (
    '<html><body><h2 class="title"><strong class="current-title">T-1</strong></h2>'
    '<div class="panel-block"><span class="value"><a href="/v/1">T-001</a></span></div>'
)
ITEM = (
    '<div class="item"><div class="magnet-name"><a href="magnet:?xt=urn:btih:AAAA">'
    '<span class="name">N</span><span class="meta">1GB</span></a></div>'
    '<div class="date"><span class="time">2026-01-01</span></div></div>'
)


class LegacyOracleParity(unittest.TestCase):
    def _assert_parity(self, html: str, expected_pairs: list[tuple[str, str]]):
        actual = parse_javdb_html(html)
        expected = _oracle.parse_javdb_html(html)
        self.assertEqual(actual, expected)
        pairs = [(m["magnet"].split("urn:btih:")[-1], m["date"]) for m in actual[2]]
        self.assertEqual(pairs, expected_pairs)
        return actual

    def test_quoted_id_matches_oracle_and_uses_fast_path(self):
        html = HEAD + '<div id="magnets-content">' + ITEM + "</div></body></html>"
        self._assert_parity(html, [("AAAA", "2026-01-01")])
        mc = _find_live_magnets_content_start(html, 0)
        self.assertIsNotNone(mc)
        self.assertIsNotNone(_try_fast_parse_magnets(html[mc:]))

    def test_unquoted_id_matches_oracle(self):
        html = HEAD + "<div id=magnets-content>" + ITEM + "</div></body></html>"
        self._assert_parity(html, [("AAAA", "2026-01-01")])

    def test_gt_inside_earlier_attribute_matches_oracle(self):
        html = HEAD + '<div data-x="a>b" id="magnets-content">' + ITEM + "</div></body></html>"
        self._assert_parity(html, [("AAAA", "2026-01-01")])

    def test_date_before_magnet_name_keeps_date(self):
        html = (
            HEAD
            + '<div id="magnets-content">'
            '<div class="item"><div class="date"><span class="time">2026-02-02</span></div>'
            '<div class="magnet-name"><a href="magnet:?xt=urn:btih:BBBB"><span class="name">N</span>'
            '<span class="meta">1GB</span></a></div></div></div></body></html>'
        )
        self._assert_parity(html, [("BBBB", "2026-02-02")])

    def test_mixed_depth_items_fall_back_and_keep_all_rows(self):
        html = (
            HEAD
            + '<div id="magnets-content">'
            + ITEM
            + '<div class="wrap">'
            + ITEM.replace("AAAA", "CCCC")
            + "</div></div></body></html>"
        )
        self._assert_parity(html, [("AAAA", "2026-01-01"), ("CCCC", "2026-01-01")])

    def test_data_id_decoy_is_ignored(self):
        html = (
            HEAD
            + '<div data-id="magnets-content">'
            + ITEM.replace("AAAA", "FAKE")
            + "</div>"
            '<div id="magnets-content">'
            + ITEM
            + "</div></body></html>"
        )
        self._assert_parity(html, [("AAAA", "2026-01-01")])

    def test_uppercase_id_value_matches_oracle_empty(self):
        html = HEAD + '<div id="MAGNETS-CONTENT">' + ITEM + "</div></body></html>"
        self._assert_parity(html, [])

    def test_text_mention_and_anchor_before_real_block(self):
        cases = [
            HEAD + "<p>see magnets-content below</p>" + '<div id="magnets-content">' + ITEM + "</div></body></html>",
            HEAD + '<a href="#magnets-content">Jump</a><div id="magnets-content">' + ITEM + "</div></body></html>",
        ]
        for idx, html in enumerate(cases):
            with self.subTest(case=idx):
                self._assert_parity(html, [("AAAA", "2026-01-01")])

    def test_li_item_wrapper_matches_oracle(self):
        html = (
            HEAD
            + '<div id="magnets-content"><ul><li class="item"><div class="magnet-name">'
            '<a href="magnet:?xt=urn:btih:LLLL"><span class="name">L</span><span class="meta">2GB</span></a></div>'
            '<div class="date"><span class="time">2026-03-03</span></div></li></ul></div></body></html>'
        )
        self._assert_parity(html, [("LLLL", "2026-03-03")])

    def test_no_marker_and_style_only_marker_return_no_magnets(self):
        cases = [
            HEAD + "<div>nothing</div></body></html>",
            HEAD + "<style>#magnets-content{}</style></body></html>",
        ]
        for idx, html in enumerate(cases):
            with self.subTest(case=idx):
                actual = self._assert_parity(html, [])
                self.assertEqual(actual[0], "T-1")
                self.assertEqual(actual[1], "T-001")

    def test_single_quoted_and_uppercase_attr_name_use_fast_path(self):
        cases = [
            HEAD + "<div id='magnets-content'>" + ITEM + "</div></body></html>",
            HEAD + '<div ID="magnets-content">' + ITEM + "</div></body></html>",
        ]
        for idx, html in enumerate(cases):
            with self.subTest(case=idx):
                self._assert_parity(html, [("AAAA", "2026-01-01")])
                mc = _find_live_magnets_content_start(html, 0)
                self.assertIsNotNone(mc)
                self.assertIsNotNone(_try_fast_parse_magnets(html[mc:]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
