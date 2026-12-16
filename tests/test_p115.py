"""Unit tests for p115.py (115 QR login, cookie validation, ed2k parsing, offline API)."""

import logging
import unittest
from unittest.mock import MagicMock, patch

import requests

import p115

# Synthetic test fixtures (clearly fake, never real credentials)
VALID_COOKIE_HEADER = "UID=12345678_A1_1700000000; CID=cid-fake-01; SEID=seid-fake-02; KID=kid-fake-03"
VALID_MD4_A = "0123456789abcdef0123456789abcdef"
VALID_MD4_B = "fedcba9876543210fedcba9876543210"
VALID_ED2K_A = f"ed2k://|file|Sample_Video.mp4|1048576|{VALID_MD4_A}|/"
VALID_ED2K_B = f"ed2k://|file|Another%20File.mkv|2097152|{VALID_MD4_B}|h=ABCDEF123456|/"


def _fake_resp(status_code=200, json_data=None, content=b"{}"):
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 300
    resp.content = content if json_data is None else b'{"ok":true}'
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("not json")
    return resp


class TestP115ConstantsAndCookies(unittest.TestCase):
    def test_qr_app_allowlist_and_default(self):
        self.assertEqual(p115.ALLOWED_P115_QR_APPS, ("tv", "linux", "mac", "windows"))
        self.assertEqual(p115.DEFAULT_P115_QR_APP, "tv")
        self.assertEqual(p115.P115_COOKIES_MAX_BYTES, 2048)
        self.assertEqual(p115.MAX_ED2K_FILE_SIZE, (1 << 53) - 1)

    def test_valid_cookies_normalized_and_extra_keys_dropped(self):
        raw = f"EXTRA=dropme; {VALID_COOKIE_HEADER}; FOO=bar"
        parsed = p115.parse_and_validate_p115_cookies(raw)
        self.assertIsNotNone(parsed)
        cookies_dict, header = parsed
        self.assertEqual(set(cookies_dict.keys()), {"UID", "CID", "SEID", "KID"})
        self.assertEqual(
            header,
            "UID=12345678_A1_1700000000; CID=cid-fake-01; SEID=seid-fake-02; KID=kid-fake-03",
        )
        self.assertTrue(p115.is_valid_p115_cookies(raw))

    def test_missing_required_keys_rejected(self):
        for missing in ("UID", "CID", "SEID", "KID"):
            parts = [
                f"{k}=12345678_A1" if k == "UID" else f"{k}=val"
                for k in ("UID", "CID", "SEID", "KID")
                if k != missing
            ]
            raw = "; ".join(parts)
            self.assertFalse(p115.is_valid_p115_cookies(raw), msg=f"should reject missing {missing}")

    def test_non_numeric_uid_prefix_rejected(self):
        bad = "UID=abc_A1_1700; CID=c; SEID=s; KID=k"
        self.assertFalse(p115.is_valid_p115_cookies(bad))

    def test_crlf_and_control_chars_rejected(self):
        self.assertFalse(p115.is_valid_p115_cookies(VALID_COOKIE_HEADER + "\r\nX-Inject: 1"))
        self.assertFalse(p115.is_valid_p115_cookies(VALID_COOKIE_HEADER + "\n"))
        self.assertFalse(p115.is_valid_p115_cookies("UID=12345_A1\x00; CID=c; SEID=s; KID=k"))

    def test_cookie_byte_length_boundary(self):
        prefix = "UID=12345678_A1; CID=c; SEID=s; KID="
        exact_2048 = prefix + ("a" * (2048 - len(prefix)))
        over_2048 = prefix + ("a" * (2049 - len(prefix)))
        padded_2049 = " " + exact_2048
        self.assertEqual(len(exact_2048.encode("utf-8")), 2048)
        self.assertEqual(len(padded_2049.encode("utf-8")), 2049)
        self.assertTrue(p115.is_valid_p115_cookies(exact_2048))
        self.assertFalse(p115.is_valid_p115_cookies(over_2048))
        # Must check raw byte length BEFORE strip(), matching Rust p115_store.rs
        self.assertFalse(p115.is_valid_p115_cookies(padded_2049))

    def test_mask_p115_uid(self):
        self.assertEqual(p115.mask_p115_uid("12345678_A1_1700000000"), "123***78")
        self.assertEqual(p115.mask_p115_uid("1234"), "1***")
        self.assertEqual(p115.mask_p115_uid(""), "")


class TestEd2kParsing(unittest.TestCase):
    def test_parse_valid_ed2k_and_dedupe_key(self):
        parsed = p115.parse_ed2k_uri(VALID_ED2K_A)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["name"], "Sample_Video.mp4")
        self.assertEqual(parsed["size_bytes"], 1048576)
        self.assertEqual(parsed["dedupe_key"], f"ed2k:{VALID_MD4_A}:1048576")
        self.assertEqual(
            parsed["redacted"],
            f"ed2k://|file|Sample_Video.mp4|1048576|{VALID_MD4_A[:8]}...|/",
        )

    def test_leading_zero_size_and_uppercase_md4_dedupe_same_key(self):
        u1 = f"ED2K://|FILE|NameA.mp4|000123|{VALID_MD4_A.upper()}|/"
        u2 = f"ed2k://|file|NameB.mp4|123|{VALID_MD4_A}|h=XYZ|/"
        p1 = p115.parse_ed2k_uri(u1)
        p2 = p115.parse_ed2k_uri(u2)
        self.assertIsNotNone(p1)
        self.assertIsNotNone(p2)
        self.assertEqual(p1["dedupe_key"], p2["dedupe_key"])
        self.assertEqual(p1["size_bytes"], 123)

    def test_unencoded_percent_in_filename_does_not_raise(self):
        u = f"ed2k://|file|100%_HD.mp4|999|{VALID_MD4_A}|/"
        p = p115.parse_ed2k_uri(u)
        self.assertIsNotNone(p)
        self.assertEqual(p["name"], "100%_HD.mp4")

    def test_max_ed2k_file_size_boundary(self):
        ok_uri = f"ed2k://|file|big.mkv|{p115.MAX_ED2K_FILE_SIZE}|{VALID_MD4_A}|/"
        bad_uri = f"ed2k://|file|too_big.mkv|{p115.MAX_ED2K_FILE_SIZE + 1}|{VALID_MD4_A}|/"
        zero_uri = f"ed2k://|file|zero.mkv|0|{VALID_MD4_A}|/"
        self.assertIsNotNone(p115.parse_ed2k_uri(ok_uri))
        self.assertIsNone(p115.parse_ed2k_uri(bad_uri))
        self.assertIsNone(p115.parse_ed2k_uri(zero_uri))

    def test_malformed_and_oversized_ed2k_rejected(self):
        self.assertIsNone(p115.parse_ed2k_uri("magnet:?xt=urn:btih:0123456789abcdef"))
        self.assertIsNone(p115.parse_ed2k_uri(f"ed2k://|file||123|{VALID_MD4_A}|/"))
        self.assertIsNone(p115.parse_ed2k_uri("ed2k://|file|a.mp4|123|not32hex|/"))
        self.assertIsNone(p115.parse_ed2k_uri(f"ed2k://|file|a.mp4|123|{VALID_MD4_A}\n|/"))
        long_name = "a" * (p115.MAX_ED2K_URI_LEN + 10)
        self.assertIsNone(p115.parse_ed2k_uri(f"ed2k://|file|{long_name}|123|{VALID_MD4_A}|/"))
        # Lone UTF-16 surrogate must not raise UnicodeEncodeError
        self.assertIsNone(p115.parse_ed2k_uri(f"ed2k://|file|bad_\ud83d.mp4|123|{VALID_MD4_A}|/"))

    def test_parse_ed2k_with_cjk_and_emoji(self):
        uri = f"ed2k://|file|白豚_👑超プレミア👑.mp4|2581767234|{VALID_MD4_A}|/"
        parsed = p115.parse_ed2k_uri(uri)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["name"], "白豚_👑超プレミア👑.mp4")
        self.assertEqual(parsed["size_bytes"], 2581767234)


class TestP115ClientQRAndOffline(unittest.TestCase):
    def test_client_sets_browser_user_agent_and_referer_headers(self):
        sess = MagicMock()
        sess.headers = {}
        client = p115.P115Client(session=sess)
        ua = client.session.headers.get("User-Agent", "")
        self.assertIn("Mozilla/5.0", ua)
        self.assertNotIn("python-requests", ua)
        self.assertEqual(client.session.headers.get("Referer"), "https://115.com/")

    def test_qr_start_success(self):
        sess = MagicMock()
        sess.headers = {}
        sess.request.return_value = _fake_resp(
            200,
            {
                "state": 1,
                "data": {
                    "uid": "qruid-1",
                    "time": 1700000000,
                    "sign": "qrsign-1",
                    "qrcode": "https://115.com/scan/dg-demo",
                },
            },
        )
        client = p115.P115Client(session=sess)
        res = client.qr_start()
        self.assertEqual(res["uid"], "qruid-1")
        self.assertEqual(res["time"], 1700000000)
        self.assertEqual(res["sign"], "qrsign-1")
        self.assertEqual(res["qrcode"], "https://115.com/scan/dg-demo")

    def test_qr_poll_read_timeout_returns_waiting(self):
        sess = MagicMock()
        sess.headers = {}
        sess.request.side_effect = requests.ReadTimeout("long poll timeout")
        client = p115.P115Client(session=sess)
        res = client.qr_poll("qruid-1", 1700000000, "qrsign-1")
        self.assertEqual(res, {"status": "waiting", "raw_status": 0})
        self.assertEqual(sess.request.call_count, 1)

    def test_qr_poll_statuses(self):
        cases = [
            ({"state": 1, "data": {"status": 0}}, {"status": "waiting", "raw_status": 0}),
            ({"state": 1, "data": {"status": 1}}, {"status": "scanned", "raw_status": 1}),
            ({"state": 1, "data": {"status": 2}}, {"status": "confirmed", "raw_status": 2}),
            ({"state": 1, "data": {"status": -2}}, {"status": "cancelled", "raw_status": -2}),
            ({"state": 0, "code": 40199002, "message": "key invalid"}, {"status": "expired", "raw_status": None}),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                sess = MagicMock()
                sess.headers = {}
                sess.request.return_value = _fake_resp(200, payload)
                client = p115.P115Client(session=sess)
                self.assertEqual(client.qr_poll("u", 1700000000, "s"), expected)

    def test_qr_exchange_success_and_expired(self):
        sess = MagicMock()
        sess.headers = {}
        sess.request.return_value = _fake_resp(
            200,
            {
                "state": 1,
                "data": {
                    "cookie": {
                        "UID": "12345678_A1_1700000000",
                        "CID": "cid-fake-01",
                        "SEID": "seid-fake-02",
                        "KID": "kid-fake-03",
                        "EXTRA": "ignored",
                    }
                },
            },
        )
        client = p115.P115Client(session=sess)
        out = client.qr_exchange("qruid-1", "tv")
        self.assertEqual(out["cookie_header"], VALID_COOKIE_HEADER)
        self.assertEqual(out["uid_masked"], "123***78")
        self.assertEqual(out["app"], "tv")

        sess.request.return_value = _fake_resp(200, {"state": 0, "code": 40199002, "message": "expired"})
        with self.assertRaises(p115.P115Error) as ctx:
            client.qr_exchange("qruid-1", "tv")
        self.assertEqual(ctx.exception.code, "p115_qr_expired")

    def test_add_offline_urls_success_already_exists_and_subitem_circuit_break(self):
        sess = MagicMock()
        sess.headers = {}
        sess.request.side_effect = [
            _fake_resp(200, {"state": True, "sign": "sig-ok", "time": 1700000100}),
            _fake_resp(
                200,
                {
                    "state": True,
                    "result": [
                        {"state": True, "info_hash": "hash1", "errcode": 0},
                        {"state": False, "info_hash": "hash2", "errcode": 10008, "error_msg": "already exists"},
                        {"state": False, "info_hash": "", "errcode": 911, "error_msg": "verify required"},
                    ],
                },
            ),
        ]
        cookies, _ = p115.parse_and_validate_p115_cookies(VALID_COOKIE_HEADER)
        client = p115.P115Client(cookies=cookies, session=sess)
        out = client.add_offline_urls(
            [("e-1", VALID_ED2K_A), ("e-2", VALID_ED2K_B), ("e-3", VALID_ED2K_A)],
            wp_path_id="12345",
        )
        self.assertEqual(out["circuit_break"], "p115_captcha_required")
        self.assertEqual(len(out["results"]), 3)
        self.assertEqual(out["results"][0]["status"], "added")
        self.assertEqual(out["results"][1]["status"], "already_exists")
        self.assertEqual(out["results"][1]["errcode"], 10008)
        self.assertEqual(out["results"][2]["status"], "failed")
        self.assertEqual(out["results"][2]["errcode"], 911)

    def test_add_offline_error_classifications_no_retry_on_circuit_breakers(self):
        cases = [
            (_fake_resp(401, {"state": False}), "p115_auth_expired"),
            (_fake_resp(200, {"state": False, "errcode": 99, "error_msg": "请重新登录"}), "p115_auth_expired"),
            (_fake_resp(200, {"state": False, "errcode": 911, "error_msg": "captcha"}), "p115_captcha_required"),
            (_fake_resp(429, {"state": False}), "p115_rate_limited"),
            (_fake_resp(200, {"state": False, "errcode": 10007, "error_msg": "quota"}), "p115_quota_exceeded"),
        ]
        cookies, _ = p115.parse_and_validate_p115_cookies(VALID_COOKIE_HEADER)
        for add_resp, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                sess = MagicMock()
                sess.headers = {}
                sess.request.side_effect = [
                    _fake_resp(200, {"state": True, "sign": "sig-ok", "time": 1700000100}),
                    add_resp,
                ]
                client = p115.P115Client(cookies=cookies, session=sess)
                with self.assertRaises(p115.P115Error) as ctx:
                    client.add_offline_urls([("e-1", VALID_ED2K_A)])
                self.assertEqual(ctx.exception.code, expected_code)
                # 1 space + 1 add_task_urls = 2 calls (0 retries)
                self.assertEqual(sess.request.call_count, 2)

    def test_add_offline_sign_expired_10004_retries_once(self):
        cookies, _ = p115.parse_and_validate_p115_cookies(VALID_COOKIE_HEADER)
        sess = MagicMock()
        sess.headers = {}
        sess.request.side_effect = [
            _fake_resp(200, {"state": True, "sign": "sig-1", "time": 1700000100}),
            _fake_resp(200, {"state": False, "errcode": 10004, "error_msg": "sign expired"}),
            _fake_resp(200, {"state": True, "sign": "sig-2", "time": 1700000101}),
            _fake_resp(200, {"state": True, "result": [{"state": True, "info_hash": "h1", "errcode": 0}]}),
        ]
        client = p115.P115Client(cookies=cookies, session=sess)
        out = client.add_offline_urls([("e-1", VALID_ED2K_A)])
        self.assertEqual(out["results"][0]["status"], "added")
        self.assertEqual(sess.request.call_count, 4)

        # Second 10004 fails with p115_invalid_request (no infinite loop)
        sess2 = MagicMock()
        sess2.headers = {}
        sess2.request.side_effect = [
            _fake_resp(200, {"state": True, "sign": "sig-1", "time": 1700000100}),
            _fake_resp(200, {"state": False, "errcode": 10004, "error_msg": "sign expired"}),
            _fake_resp(200, {"state": True, "sign": "sig-2", "time": 1700000101}),
            _fake_resp(200, {"state": False, "errcode": 10004, "error_msg": "sign expired again"}),
        ]
        client2 = p115.P115Client(cookies=cookies, session=sess2)
        with self.assertRaises(p115.P115Error) as ctx:
            client2.add_offline_urls([("e-1", VALID_ED2K_A)])
        self.assertEqual(ctx.exception.code, "p115_invalid_request")
        self.assertEqual(sess2.request.call_count, 4)

    def test_network_retry_on_5xx_bounded(self):
        cookies, _ = p115.parse_and_validate_p115_cookies(VALID_COOKIE_HEADER)
        sess = MagicMock()
        sess.headers = {}
        sess.request.side_effect = [
            _fake_resp(502),
            _fake_resp(503),
            _fake_resp(200, {"state": True, "sign": "sig-ok", "time": 1700000100}),
        ]
        with patch("p115.time.sleep"):
            client = p115.P115Client(cookies=cookies, session=sess)
            res = client.check_session()
        self.assertTrue(res["valid"])
        self.assertTrue(res["has_sign"])
        self.assertEqual(sess.request.call_count, 3)

    def test_task_list_maps_statuses(self):
        cookies, _ = p115.parse_and_validate_p115_cookies(VALID_COOKIE_HEADER)
        sess = MagicMock()
        sess.headers = {}
        sess.request.side_effect = [
            _fake_resp(200, {"state": True, "sign": "sig-ok", "time": 1700000100}),
            _fake_resp(
                200,
                {
                    "state": True,
                    "page": 1,
                    "page_count": 2,
                    "count": 12,
                    "tasks": [
                        {"info_hash": "h1", "name": "a.mp4", "size": 100, "status": 2, "percentDone": 100, "file_id": "f1"},
                        {"info_hash": "h2", "name": "b.mp4", "size": 200, "status": -1, "percentDone": 0, "file_id": ""},
                        {"info_hash": "h3", "name": "c.mp4", "size": 300, "status": 4, "percentDone": 10, "file_id": ""},
                    ],
                },
            ),
        ]
        client = p115.P115Client(cookies=cookies, session=sess)
        tl = client.task_list(page=1)
        self.assertEqual(tl["page"], 1)
        self.assertEqual(tl["page_count"], 2)
        self.assertEqual(tl["count"], 12)
        self.assertEqual(tl["tasks"][0]["status"], "completed")
        self.assertEqual(tl["tasks"][1]["status"], "failed")
        self.assertEqual(tl["tasks"][2]["status"], "parsing")

    def test_auth_required_http_302_maps_to_p115_auth_expired_without_retry(self):
        cookies, _ = p115.parse_and_validate_p115_cookies(VALID_COOKIE_HEADER)
        # 1. check_session / _fetch_offline_space 302 -> p115_auth_expired
        sess_check = MagicMock()
        sess_check.headers = {}
        sess_check.request.return_value = _fake_resp(302)
        client_check = p115.P115Client(cookies=cookies, session=sess_check)
        with self.assertRaises(p115.P115Error) as ctx_check:
            client_check.check_session()
        self.assertEqual(ctx_check.exception.code, "p115_auth_expired")
        self.assertEqual(sess_check.request.call_count, 1)

        # 2. add_offline_urls 302 -> p115_auth_expired
        sess_add = MagicMock()
        sess_add.headers = {}
        sess_add.request.side_effect = [
            _fake_resp(200, {"state": True, "sign": "sig-ok", "time": 1700000100}),
            _fake_resp(302),
        ]
        client_add = p115.P115Client(cookies=cookies, session=sess_add)
        with self.assertRaises(p115.P115Error) as ctx_add:
            client_add.add_offline_urls([("e-1", VALID_ED2K_A)])
        self.assertEqual(ctx_add.exception.code, "p115_auth_expired")
        self.assertEqual(sess_add.request.call_count, 2)

        # 3. task_list 302 -> p115_auth_expired
        sess_tl = MagicMock()
        sess_tl.headers = {}
        sess_tl.request.side_effect = [
            _fake_resp(200, {"state": True, "sign": "sig-ok", "time": 1700000100}),
            _fake_resp(302),
        ]
        client_tl = p115.P115Client(cookies=cookies, session=sess_tl)
        with self.assertRaises(p115.P115Error) as ctx_tl:
            client_tl.task_list(page=1)
        self.assertEqual(ctx_tl.exception.code, "p115_auth_expired")
        self.assertEqual(sess_tl.request.call_count, 2)

        # 4. Non-auth endpoint (qr_start) 302 still raises p115_upstream_error
        sess_qr = MagicMock()
        sess_qr.headers = {}
        sess_qr.request.return_value = _fake_resp(302)
        client_qr = p115.P115Client(session=sess_qr)
        with self.assertRaises(p115.P115Error) as ctx_qr:
            client_qr.qr_start()
        self.assertEqual(ctx_qr.exception.code, "p115_upstream_error")

    def test_add_offline_urls_top_level_10008_maps_all_items_already_exists(self):
        cookies, _ = p115.parse_and_validate_p115_cookies(VALID_COOKIE_HEADER)
        sess = MagicMock()
        sess.headers = {}
        sess.request.side_effect = [
            _fake_resp(200, {"state": True, "sign": "sig-ok", "time": 1700000100}),
            _fake_resp(200, {"state": False, "errcode": 10008, "error_msg": "任务已存在"}),
        ]
        client = p115.P115Client(cookies=cookies, session=sess)
        out = client.add_offline_urls([("e-1", VALID_ED2K_A), ("e-2", VALID_ED2K_B)])
        self.assertIsNone(out["circuit_break"])
        self.assertEqual(
            out["results"],
            [
                {"handle_id": "e-1", "status": "already_exists", "info_hash": "", "errcode": 10008, "message": ""},
                {"handle_id": "e-2", "status": "already_exists", "info_hash": "", "errcode": 10008, "message": ""},
            ],
        )

    def test_log_redaction_zero_leak_with_caplog(self):
        cookies, _ = p115.parse_and_validate_p115_cookies(VALID_COOKIE_HEADER)
        sess = MagicMock()
        sess.headers = {}
        sess.request.side_effect = [
            _fake_resp(
                200,
                {
                    "state": 1,
                    "data": {
                        "cookie": {
                            "UID": "12345678_A1_1700000000",
                            "CID": "cid-fake-01",
                            "SEID": "seid-fake-02",
                            "KID": "kid-fake-03",
                        }
                    },
                },
            ),
            _fake_resp(200, {"state": True, "sign": "secret-sign-xyz", "time": 1700000100}),
            _fake_resp(
                200,
                {
                    "state": True,
                    "result": [{"state": True, "info_hash": "h1", "errcode": 0}],
                },
            ),
        ]

        records = []

        class _ListHandler(logging.Handler):
            def emit(self, record):
                records.append(self.format(record))

        handler = _ListHandler()
        p115_logger = logging.getLogger("p115")
        old_level = p115_logger.level
        p115_logger.setLevel(logging.DEBUG)
        p115_logger.addHandler(handler)
        try:
            client = p115.P115Client(cookies=cookies, session=sess)
            client.qr_exchange("secret-qr-account", "tv")
            client.add_offline_urls([("e-1", VALID_ED2K_A)])
        finally:
            p115_logger.removeHandler(handler)
            p115_logger.setLevel(old_level)

        combined = "\n".join(records)
        for forbidden in ("UID=", "CID=", "SEID=", "KID=", "cid-fake-01", "seid-fake-02", "kid-fake-03", VALID_ED2K_A, "secret-qr-account", "secret-sign-xyz"):
            self.assertNotIn(forbidden, combined)


def test_full_flow_caplog_redaction_zero_leak(caplog):
    """Pytest caplog check across QR login + check_session + add_offline + task_list."""
    cookies, _ = p115.parse_and_validate_p115_cookies(VALID_COOKIE_HEADER)
    sess = MagicMock()
    sess.headers = {}
    sess.request.side_effect = [
        _fake_resp(200, {"state": 1, "data": {"uid": "qr-secret-uid", "time": 1700000000, "sign": "qr-secret-sign", "qrcode": "https://115.com/scan/x"}}),
        _fake_resp(200, {"state": 1, "data": {"status": 2}}),
        _fake_resp(200, {"state": 1, "data": {"cookie": {"UID": "12345678_A1_1700000000", "CID": "cid-fake-01", "SEID": "seid-fake-02", "KID": "kid-fake-03"}}}),
        _fake_resp(200, {"state": True, "sign": "offline-secret-sign", "time": 1700000100}),
        _fake_resp(200, {"state": True, "sign": "offline-secret-sign", "time": 1700000101}),
        _fake_resp(200, {"state": True, "result": [{"state": True, "info_hash": "h1", "errcode": 0}]}),
        _fake_resp(200, {"state": True, "sign": "offline-secret-sign", "time": 1700000102}),
        _fake_resp(200, {"state": True, "page": 1, "page_count": 1, "count": 0, "tasks": []}),
    ]
    with caplog.at_level(logging.DEBUG, logger="p115"):
        client = p115.P115Client(cookies=cookies, session=sess)
        client.qr_start()
        client.qr_poll("qr-secret-uid", 1700000000, "qr-secret-sign")
        client.qr_exchange("qr-secret-uid", "tv")
        client.check_session()
        client.add_offline_urls([("e-1", VALID_ED2K_A)])
        client.task_list(page=1)

    text = caplog.text
    for forbidden in (
        "UID=",
        "CID=",
        "SEID=",
        "KID=",
        "cid-fake-01",
        "seid-fake-02",
        "kid-fake-03",
        VALID_ED2K_A,
        "qr-secret-sign",
        "offline-secret-sign",
    ):
        assert forbidden not in text


def test_add_offline_logs_summary_item_failure_and_length_mismatch(caplog):
    cookies, _ = p115.parse_and_validate_p115_cookies(VALID_COOKIE_HEADER)
    sess = MagicMock()
    sess.headers = {}
    sess.request.side_effect = [
        _fake_resp(200, {"state": True, "sign": "offline-secret-sign", "time": 1700000100}),
        _fake_resp(
            200,
            {
                "state": True,
                "result": [
                    {"state": True, "info_hash": "h1", "errcode": 0},
                    {"state": False, "errcode": 10007, "error_msg": "quota limit"},
                ],
            },
        ),
    ]
    with caplog.at_level(logging.INFO, logger="p115"):
        client = p115.P115Client(cookies=cookies, session=sess)
        client.add_offline_urls(
            [("e-1", VALID_ED2K_A), ("e-2", VALID_ED2K_B), ("e-3", VALID_ED2K_A)],
            wp_path_id="12345",
        )

    text = caplog.text
    assert "result length mismatch: sent=3 received=2" in text
    assert "item[1] failed: errcode=10007 msg=quota limit" in text
    assert "batch done: sent=3 added=1 already_exists=0 failed=2 wp_path_id=12345 circuit_break=p115_quota_exceeded" in text
    assert VALID_ED2K_A not in text
    assert VALID_ED2K_B not in text
    assert "cid-fake-01" not in text


def test_add_offline_urls_reuses_cached_sign_within_ttl_and_refreshes_on_10004():
    from unittest import mock

    client = p115.P115Client(cookies={"UID": "123456_A1_1", "CID": "cid", "SEID": "seid"})
    space_calls = 0
    post_signs = []

    def fake_request(method, url, **kwargs):
        nonlocal space_calls
        if "ac=space" in url:
            space_calls += 1
            return {"state": True, "sign": f"sign-{space_calls}", "time": 1700000000 + space_calls}
        if "ac=add_task_urls" in url:
            sign_used = kwargs["data"]["sign"]
            post_signs.append(sign_used)
            # First call with sign-1 succeeds; second call with sign-1 returns 10004 (expired)
            if len(post_signs) == 2 and sign_used == "sign-1":
                return {"state": False, "errcode": 10004, "error": "sign expired"}
            return {
                "state": True,
                "result": [{"state": True, "info_hash": "hash1", "errcode": 0}],
            }
        raise AssertionError(f"unexpected url: {url}")

    with mock.patch.object(client, "_request_json", side_effect=fake_request):
        r1 = client.add_offline_urls([("e-1", VALID_ED2K_A)])
        assert r1["results"][0]["status"] == "added"
        assert space_calls == 1

        # Second call within TTL reuses sign-1 -> hits 10004 -> refreshes to sign-2 -> succeeds
        r2 = client.add_offline_urls([("e-2", VALID_ED2K_B)])
        assert r2["results"][0]["status"] == "added"
        assert space_calls == 2
        assert post_signs == ["sign-1", "sign-1", "sign-2"]

        # Third call within TTL reuses refreshed sign-2 without calling ac=space
        r3 = client.add_offline_urls([("e-3", VALID_ED2K_A)])
        assert r3["results"][0]["status"] == "added"
        assert space_calls == 2
        assert post_signs[-1] == "sign-2"


if __name__ == "__main__":
    unittest.main()
