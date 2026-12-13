# 方案 1 技術規格書：115 冷門終端 QR Code 登入與 `ed2k://` 批次離線下載

> **狀態**：Approved（兩輪獨立對抗式審查通過，且使用者已拍板所有定案，進入 T2 實作）  
> **目標對象**：後續 T2 實作藍圖（不修改本階段任何程式碼或既有測試）  
> **適用範圍**：`javdb-magnet-workbench`（Python Sidecar + Rust Tauri Backend + Svelte Frontend）  
> **文件生命週期**：依 `CLAUDE.md:31`，本任務規格檔於 T2 實作與驗收通過後刪除，刪除前須將最終契約與決策理由同步至 `docs/architecture/contracts/` 與 `docs/architecture/function-contracts.md`。

---

## 1. 背景、目標與分期範圍

### 1.1 背景與痛點
目前 `javdb-magnet-workbench` 的核心流程為「爬取 JavDB 或直接貼上 `magnet:` → 篩選 → 送往 Real-Debrid（RD）取得直連」。在實務上，部分資源來源僅提供 `ed2k://` 連結（非 BitTorrent 協議，RD 不支援），或使用者希望將 `ed2k://` 批次送入 115 雲端離線下載。

直接要求使用者手動從瀏覽器複製 115 Cookie 不但操作繁瑣，且與日常網頁登入共用 `web` 終端會觸發 115「同端互踢」機制。因此本規格定義**方案 1**：在桌面端內建「115 冷門終端 QR Code 登入」與「`ed2k://` 解析／去重／批次送 115 離線與進度查詢」，並嚴格遵守既有三層安全與跨層契約不變量。

### 1.2 Phase 1 目標（本次實作範圍）
1. **115 冷門終端 QR Code 登入**：透過 115 官方 QR 登入流程取得 `UID`/`CID`/`SEID`/`KID` Cookie，預設採用冷門終端 `tv`（可切換 `linux` / `mac` / `windows`）避免與日常網頁／手機 App 互踢。
2. **本機安全憑證管理**：115 Cookie 僅存於 OS Keyring（`SERVICE="JavDBMagnet"`, `ACCOUNT="P115_COOKIES"`）與 Python Sidecar 記憶體，絕不落盤至 `settings.json` / `pending_torrents.json`，也絕不回傳給前端 WebView。
3. **`ed2k://` 解析、去重與分流**：支援單獨貼上 `ed2k://` 或與 `magnet:` 混貼；兩者分流至獨立 handle 表與佇列，互不污染 RD 流程與 `rd_outcome_log`。
4. **批次送 115 離線與狀態查詢**：以嚴格循序（`concurrency = 1`）、分塊送出（單次 RPC 上限 20 筆）、隨機間隔與熔斷機制送出離線任務，並提供離線任務進度列表查詢。

### 1.3 Phase 2 與 Non-Goals（明確不做）
- **不做** 115 直連取檔（下載連結解析）或整合外部下載器（Aria2 / IDM / 115 瀏覽器）。
- **不做** 將 `magnet:` 改送 115 離線（`magnet:` 維持既有 RD 流程；Phase 2 視需求再擴充）。
- **不做** 115 網盤檔案管理（瀏覽資料夾樹、刪檔、改名、移動）；目標目錄僅於設定提供可選的 `wp_path_id` 數字 ID 字串（留空代表 115 預設離線目錄）。
- **不做** 115 離線任務本機持久化佇列（`pending_torrents.json` 專供 RD，見 `app/src-tauri/src/pending.rs`）；115 離線狀態由 115 雲端維護，前端直接透過 `p115_task_list` 查詢。
- **不做** 引入 `p115client` 第三方套件（詳見 §5.3）。
- **不放寬** Tauri WebView CSP（維持 `app/src-tauri/tauri.conf.json:24` 既有設定）。

---

## 2. 方案 1 認證與防互踢設計

### 2.1 冷門終端槽位（防互踢策略）
115 帳號採取「**同終端互踢、異終端共存**」策略。本系統支援以下冷門終端參數（`qr_app`）：

| `qr_app` 值 | 說明 | 建議等級 |
|---|---|---|
| `tv` | 電視端：極少與日常網頁／手機 App 衝突、長期存活穩定、離線 API 權限完整 | **預設值** |
| `linux` | Linux 桌面端：純系統獨立槽位，若 `tv` 已被其他工具（如 AList / CloudDrive2）佔用時切換 | 次選 |
| `mac` | macOS 桌面端：純系統獨立槽位（適用於非 macOS 客戶端日常環境或額外分流） | 選配 |
| `windows` | Windows 桌面端：純系統獨立槽位（適用於未使用 Windows 115 官方客戶端者） | 選配 |

- **白名單常數**：`ALLOWED_P115_QR_APPS = ("tv", "linux", "mac", "windows")`，Python / Rust / TypeScript 三端必須完全一致。
- **禁止提供** `web` / `android` / `ios` / `qandroid` / `alipaymini` / `wechatmini` 作為選項，確保僅開放純系統／電視代號並避免誤踢日常網頁與手機 App。

### 2.2 115 QR Code 登入狀態機與三步協議

#### 上游協議端點
1. **取 QR Token**：`GET https://qrcodeapi.115.com/api/1.0/web/1.0/token/`
   - 回傳 JSON 含 `data.uid`、`data.time`、`data.sign`、`data.qrcode`（QR 內容字串）。
2. **長輪詢掃碼狀態**：`GET https://qrcodeapi.115.com/get/status/?uid={uid}&time={time}&sign={sign}`
   - `data.status`：`0` 等待掃碼、`1` 已掃碼待手機確認、`2` 已確認可換票、`-2` 已取消／失效。
   - `code == 40199002`：QR Token 過期（`key invalid`）。
3. **換取登入 Cookie**：`POST https://passportapi.115.com/app/1.0/{app}/1.0/login/qrcode/`（Form：`account={uid}&app={app}`）
   - 回傳 `data.cookie` 物件含核心欄位：`UID`、`CID`、`SEID`、`KID`。

#### 前端驅動狀態機
```
idle
  └─(使用者點「產生 QR Code」)─▶ requesting_token
       ├─(失敗)────────────────▶ error
       └─(成功取得 qrcode)─────▶ waiting_scan
            ├─(輪詢 status=0 或 HTTP ReadTimeout)─▶ waiting_scan（間隔 1.5s 再問）
            ├─(輪詢 status=1)─────────────────────▶ scanned_pending_confirm（間隔 1.5s 再問）
            ├─(輪詢 status=2)─────────────────────▶ exchanging_cookie
            │    ├─(成功寫入 Keyring)─────────────▶ logged_in
            │    └─(失敗)─────────────────────────▶ error
            ├─(輪詢 status=-2)────────────────────▶ cancelled
            ├─(code=40199002 或總等待 > 180s)─────▶ expired
            └─(使用者點「取消」/切換分頁 Abort)────▶ idle
```

#### QR Code 渲染與 CSP 相容性
`app/src-tauri/tauri.conf.json:24` 定義嚴格 CSP：
```json
"csp": "default-src 'self'; script-src 'self'; object-src 'none'; frame-src 'none'"
```
WebView 無法載入外部 `https://` 圖片或 `data:image/png;base64,...`。因此：
- Python Sidecar 只回傳 `data.qrcode` 原始字串（無須安裝 `qrcode` 或 `Pillow`）。
- 前端以純 TypeScript QR 編碼器將 `qrcode` 字串轉為 **inline `<svg>`**（或 `<canvas>`）直接渲染，零外部網路請求且不修改 CSP。

#### 防止 Sidecar 同步阻塞的設計（關鍵約束）
`sidecar/sidecar.py:57` 僅將 `fetch_javdb` 列入 `_CONCURRENT_COMMANDS`；`run_daemon`（`sidecar/sidecar.py:1368-1460`）對其他命令會先 `_drain_in_flight()` 再同步執行。此外，`SidecarManager::request`（`app/src-tauri/src/sidecar_manager.rs:388-393`）一旦逾時（預設 60 秒）即呼叫 `mark_dead` 永久終止 sidecar。
- **解法**：`p115_qr_poll` 單次 HTTP 請求強制設定 `timeout = 10.0` 秒、整體 RPC deadline `15.0` 秒。若 115 長輪詢在 10 秒內無狀態變化而觸發 `requests.ReadTimeout`，Python 端**不視為錯誤**，直接回傳 `_ok(req, {"poll": {"status": "waiting", "raw_status": 0}})`，由前端依 `AbortSignal` 排程間隔 1.5 秒再發下一次輪詢。
- 此設計確保單次 RPC 永遠在 15 秒內結束（遠低於 Rust 60 秒上限），且使用者按「取消」時前端可立即中止輪詢而不殘留背景執行緒。

### 2.3 Cookie 儲存於 OS Keyring 與零外洩流程
- **Keyring 位置**：新建 `app/src-tauri/src/p115_store.rs`，比照 `secret_store.rs:17-18` 與 `cookie_store.rs:25-26`，使用 `SERVICE = "JavDBMagnet"`、`ACCOUNT = "P115_COOKIES"`（Windows Credential Manager 目標名稱為 `P115_COOKIES.JavDBMagnet`）。
- **平台大小上限與格式驗證**：`cookie_store.rs:118-122` 記載 Windows Credential Manager 單筆通用憑證上限約 **2.5 KiB**。因此：
  - 僅抽取並組裝 4 個必要鍵值對：`UID=<v>; CID=<v>; SEID=<v>; KID=<v>`。
  - Rust `p115_store::is_valid_p115_cookies` 與 Python `sidecar::_is_valid_p115_cookies` **必須逐字同步**以下規則：
    1. 非空且位元組長度 `<= P115_COOKIES_MAX_BYTES`（`2048` bytes）。
    2. 不含 `\r`、`\n` 或控制字元（防 CWE-93 HTTP Header Injection）。
    3. 解析為 `k=v`（以 `;` 分隔）後，必須同時包含 `UID`、`CID`、`SEID`、`KID` 四個非空鍵值，且 `UID` 以 `_` 分隔的第一段必須為純 ASCII 數字（作為離線 API 的 `uid` 參數）。
    4. 儲存前只保留上述 4 個鍵值對（正規化重組），丟棄任何多餘欄位。
- **Cookie 零進入前端流程**：
  1. 掃碼確認後，前端呼叫 Tauri command `p115_qr_complete(uid, app)`。
  2. Rust 呼叫 sidecar `p115_qr_exchange`；Python **純換票（不修改 `state.p115_cookies`、不拆除舊 session）**，將換回並通過基本檢查的 `cookie_header` 回傳給 Rust。
  3. Rust 驗證並寫入 OS Keyring（`p115_store::set_p115_cookies`）；**唯有 Keyring 寫入成功後**，Rust 才呼叫 sidecar `p115_set_cookies` 將新 Cookie 同步至記憶體並拆除舊 `state.p115_session`（比照 `rd_save_token`, `app/src-tauri/src/commands.rs:265`），避免 Keyring 寫入失敗時造成本機與記憶體狀態分裂。
  4. Rust 隨即 drop 明文 `String`，**僅回傳 `{ logged_in: true, uid_masked, app }` 給前端**。
  5. 下次啟動 App 時，`lib.rs:49-67` (`load_handshake_inputs`) 讀取 `p115_store::get_p115_cookies()`（失敗時降級為 `None`，不阻斷啟動），經由 `handshake` 注入 sidecar。

### 2.4 失效偵測與重掃流程
- **觸發條件**：任何 115 API 呼叫遇到 HTTP 401/405、`state == false` 且 `errcode == 99`（或訊息含 `请重新登录`）、或 `ac=space` 無法取得有效 `sign` 時，Python 端一律歸類為 `p115_auth_expired`。
- **處置動作**：
  1. Python 端立即呼叫 `_close_p115_session(state)` 拆除連線池與 Cookie 標頭（保留 `state.p115_cookies` 不自動刪除 Keyring，避免暫時性上游異常誤刪，或由使用者主動點選「登出／重新掃碼」覆寫）。
  2. 若正在執行批次送出，前端立即**熔斷中止整批**（0 次自動重試），保留未送出的剩餘清單。
  3. UI 顯示「115 登入已失效（可能遭同端互踢或過期），請重新掃描 QR Code；若與其他工具衝突請更換終端槽位」並提供一鍵開啟掃碼面板。

---

## 3. 跨層契約設計

### 3.1 Python Sidecar RPC（`sidecar/sidecar.py` ＋ 新建 `p115.py`）

#### 3.1.1 既有信封與守衛規範
- 成功信封：`_ok(req, extra)`（`sidecar/sidecar.py:231-235`）→ `{"ok": True, "request_id": ..., **extra}`。
- 錯誤信封：`_err(req, code, message, internal="")`（`sidecar/sidecar.py:238-243`）→ `{"ok": False, "request_id": ..., "error": {"code": code, "message": message, "internal": internal}}`。
- **Handshake 守衛**：以下**全部 9 個新增命令**進入點第一件事皆須檢查 `if not state.handshake_done: return _err(req, "bad_request", f"handshake required before {cmd}")`（對齊現有 6 個命令：`fetch_javdb:557`, `set_cookies:798`, `rd_user:1013`, `rd_set_token:1075`, `rd_send_magnet:1110`, `rd_check_pending:1222`）。
- **`DaemonState` 擴充**（`sidecar/sidecar.py:181-224`）：
  - `self.p115_cookies: dict[str, str] = {}`
  - `self.p115_session: Optional[requests.Session] = None`
  - `self.ed2k_links: dict[str, str] = {}`（`handle_id -> full ed2k URI`）
  - `self.ed2k_to_handle: dict[str, str] = {}`（`ed2k:<md4>:<size> -> handle_id`）
- **Session 拆除不變量**：新增 `_close_p115_session(state)`（比照 `_close_rd_session`, `sidecar/sidecar.py:1298-1308`），在 pop `Cookie` header 後呼叫 `session.close()` 並設為 `None`。必須於以下 4 處呼叫：
  1. `cmd_handshake` 發現 `p115_cookies` 變更時
  2. `cmd_p115_set_cookies` 更新或清除憑證時（`cmd_p115_qr_exchange` 為純換票，不異動 state）
  3. `cmd_shutdown`（`sidecar/sidecar.py:1311-1314`）
  4. `run_daemon` `finally` 區塊（`sidecar/sidecar.py:1454-1460`）
- **`_normalize_runtime_settings` 擴充**（`sidecar/sidecar.py:901-933`）：
  - `cmd_handshake`（`:303`）與 `cmd_update_settings`（`:778`）皆會經過 `_normalize_runtime_settings`（且開機 `lib.rs:53-57` 直接把磁碟 `settings.json` 送進 handshake）。必須同步在 Python 端正規化 `settings["p115"]`：
    - `qr_app` 若非字串或不在 `ALLOWED_P115_QR_APPS` 內，回退為 `"tv"`。
    - `wp_path_id` 若非純 ASCII 數字或長度 `> MAX_P115_WP_PATH_ID_LEN (32)`，清空為 `""`。
  - 確保手改 `settings.json` 不會在 `p115_add_offline` 回退讀取 `state.settings["p115"]["wp_path_id"]` 時踩到髒值。
- **`cmd_handshake` 擴充**（`sidecar/sidecar.py:278-310`）：
  - 新增可選請求欄位 `p115_cookies: str | None`。
  - 若為 `None` 或 `""`：設為 `{}`。
  - 若為非空字串且通過 `_is_valid_p115_cookies`：正規化後存入 `state.p115_cookies`。
  - 若型別錯誤或格式非法：丟棄（設為 `{}`）並附加 warning `{"code": "p115_cookies_invalid", "message": "..."}`（絕不回顯非法原文），比照 `_HANDSHAKE_TOKEN_WARNING`（`sidecar/sidecar.py:265-275`）。

#### 3.1.2 邊界常數（Python / Rust / TS 三端同步）

| 常數名稱 | 值 | 說明 |
|---|---|---|
| `P115_COOKIES_MAX_BYTES` | `2048` | Keyring 與 sidecar 接受的 115 Cookie 字串位元組上限（低於 Windows Credential Manager ~2.5 KiB 限制） |
| `ALLOWED_P115_QR_APPS` | `("tv", "linux", "mac", "windows")` | 允許的純系統／電視終端參數白名單 |
| `DEFAULT_P115_QR_APP` | `"tv"` | 預設終端槽位 |
| `MAX_P115_WP_PATH_ID_LEN` | `32` | 目標目錄 ID 最大長度（空字串或純 ASCII 數字） |
| `MAX_REGISTER_ED2K` | `1000` | 單次 `p115_register_ed2k` 接受的連結數上限（對齊 `MAX_REGISTER_MAGNETS = 1000`） |
| `MAX_ED2K_URI_LEN` | `4096` | 單條 `ed2k://` URI 最大長度（對齊 `MAX_MAGNET_URI_LEN = 4096`） |
| `MAX_ED2K_FILE_SIZE` | `9007199254740991` | 單檔大小上限（`2^53 - 1`，同時安全相容 Python `int` / Rust `u64` / JS `Number.MAX_SAFE_INTEGER`） |
| `MAX_P115_BATCH_SIZE` | `20` | 單次 `p115_add_offline` RPC 允許送出的 `handle_ids` 上限 |
| `MAX_P115_FRONTEND_BATCH` | `200` | 前端單次批次操作建議上限（分塊送出，每塊 ≤ 20 筆） |
| `P115_QR_POLL_HTTP_TIMEOUT_SECS` | `10.0` | `p115_qr_poll` 單次 HTTP read timeout |
| `P115_QR_POLL_DEADLINE_SECS` | `15.0` | `p115_qr_poll` 內部 deadline |
| `P115_API_DEADLINE_SECS` | `40.0` | 其他 115 API 命令內部 deadline（嚴格小於 Rust `DEFAULT_REQUEST_TIMEOUT_SECS = 60`，保留 20s 餘裕） |
| `P115_TASK_LIST_MIN_PAGE` / `MAX_PAGE` | `1` / `100` | `p115_task_list` 頁碼邊界 |

#### 3.1.3 新增 9 個 Sidecar RPC 命令契約（不抹平巢狀層）

1. **`p115_qr_start`**
   - 請求：`{"cmd": "p115_qr_start", "request_id": "..."}`
   - 前置守衛：`handshake_done`
   - 成功回傳：
     ```json
     {
       "ok": true,
       "request_id": "r-1",
       "qr": {
         "uid": "<string>",
         "time": 1700000000,
         "sign": "<string>",
         "qrcode": "https://115.com/scan/dg-..."
       }
     }
     ```
   - 錯誤碼：`bad_request`, `p115_network`, `p115_upstream_error`, `internal`

2. **`p115_qr_poll`**
   - 請求：`{"cmd": "p115_qr_poll", "request_id": "...", "uid": "<non-empty str>", "time": <int>, "sign": "<non-empty str>"}`
   - 前置守衛：`handshake_done`；`uid`/`sign` 須為非空字串（≤ 256 字元）、`time` 須為正整數。
   - 成功回傳：
     ```json
     {
       "ok": true,
       "request_id": "r-2",
       "poll": {
         "status": "waiting" | "scanned" | "confirmed" | "cancelled" | "expired",
         "raw_status": 0
       }
     }
     ```
     *註：HTTP `ReadTimeout`（10s）映射為 `{"status": "waiting", "raw_status": 0}`；上游 `code == 40199002` 映射為 `{"status": "expired", "raw_status": null}`。*
   - 錯誤碼：`bad_request`, `p115_network`, `p115_upstream_error`, `internal`

3. **`p115_qr_exchange`**
   - 請求：`{"cmd": "p115_qr_exchange", "request_id": "...", "uid": "<non-empty str>", "app": "tv"}`
   - 前置守衛：`handshake_done`；`uid` 須為非空字串（≤ 256 字元）；`app` 須在 `ALLOWED_P115_QR_APPS` 內。
   - 副作用：**無（純換票）**；不修改 `state.p115_cookies`、不拆除 `state.p115_session`，待 Rust 端成功寫入 Keyring 後再透過 `p115_set_cookies` 同步記憶體狀態。
   - 成功回傳（**僅 Rust `p115_qr_complete` 消費，`cookie_header` 嚴禁外洩至前端**）：
     ```json
     {
       "ok": true,
       "request_id": "r-3",
       "exchange": {
         "cookie_header": "UID=...; CID=...; SEID=...; KID=...",
         "uid_masked": "123***78",
         "app": "tv"
       }
     }
     ```
   - 錯誤碼：`bad_request`, `p115_qr_expired`, `p115_cookies_invalid`, `p115_network`, `p115_upstream_error`, `internal`

4. **`p115_set_cookies`**
   - 請求：`{"cmd": "p115_set_cookies", "request_id": "...", "cookies": "<str | null>"}`
   - 前置守衛：`handshake_done`；`cookies` 為 `None` 或 `""` 時視為清除（呼叫 `_close_p115_session` 並清空 `state.p115_cookies`）；非空字串須通過 `_is_valid_p115_cookies`。
   - 成功回傳：
     ```json
     {
       "ok": true,
       "request_id": "r-4",
       "set": true,
       "uid_masked": "123***78"
     }
     ```
     *清除時：`{"ok": true, "request_id": "...", "set": false, "uid_masked": ""}`。*
   - 錯誤碼：`bad_request`, `p115_cookies_invalid`, `internal`

5. **`p115_check_session`**
   - 請求：`{"cmd": "p115_check_session", "request_id": "..."}`
   - 前置守衛：`handshake_done`；`state.p115_cookies` 非空（否則回 `p115_not_logged_in`）。
   - 行為：呼叫 `GET https://115.com/?ct=offline&ac=space` 驗證登入態與離線簽名可用性。
   - 成功回傳：
     ```json
     {
       "ok": true,
       "request_id": "r-5",
       "session": {
         "valid": true,
         "uid_masked": "123***78",
         "has_sign": true
       }
     }
     ```
   - 錯誤碼：`bad_request`, `p115_not_logged_in`, `p115_auth_expired`, `p115_captcha_required`, `p115_rate_limited`, `p115_network`, `p115_upstream_error`, `internal`

6. **`p115_register_ed2k`**
   - 請求：`{"cmd": "p115_register_ed2k", "request_id": "...", "links": ["ed2k://|file|...|/"]}`
   - 前置守衛：`handshake_done`；`links` 須為 `list` 且 `len(links) <= MAX_REGISTER_ED2K (1000)`。
   - 成功回傳（比照 `cmd_register_magnets`, `sidecar/sidecar.py:706-770`；不回傳完整 `ed2k://` URI）：
     ```json
     {
       "ok": true,
       "request_id": "r-6",
       "registered": [
         {
           "handle_id": "<uuid>",
           "name": "Example.mp4",
           "size_bytes": 1234567890,
           "ed2k_redacted": "ed2k://|file|Example.mp4|1234567890|a1b2c3d4...|/",
           "deduped": false
         }
       ],
       "invalid": ["<truncated <=64 chars>"]
     }
     ```
   - 錯誤碼：`bad_request`, `internal`

7. **`p115_forget_ed2k`**
   - 請求：`{"cmd": "p115_forget_ed2k", "request_id": "...", "handle_ids": ["<uuid>"] | null}`
   - 前置守衛：`handshake_done`；`handle_ids` 若提供須為字串陣列（`null` 表示全清）。
   - 成功回傳：
     ```json
     {
       "ok": true,
       "request_id": "r-7",
       "forgot": 3
     }
     ```
   - 錯誤碼：`bad_request`, `internal`

8. **`p115_add_offline`**
   - 請求：`{"cmd": "p115_add_offline", "request_id": "...", "handle_ids": ["<uuid>", ...], "wp_path_id": ""}`
   - 前置守衛：`handshake_done`；`state.p115_cookies` 非空（否則 `p115_not_logged_in`）；`handle_ids` 須為非空字串陣列且 `1 <= len(handle_ids) <= MAX_P115_BATCH_SIZE (20)`；`wp_path_id` 選填，須為空字串或純 ASCII 數字且長度 `<= 32`（未提供時回退 `state.settings["p115"]["wp_path_id"]`）。
   - 行為：將 `handle_ids` 解析為完整 `ed2k://`（未知 handle 記為 `unknown_handles`）：
     - 若所有 `handle_ids` 皆未知（有效連結數為 0），直接回傳 `_ok(req, {"batch": {"results": [], "unknown_handles": [...], "circuit_break": None}})`，**不發任何上游 HTTP 請求**。
     - 若有效連結數 > 0，先取 `ac=space` 簽名，再呼叫 `ac=add_task_urls`（單筆時亦統一走 `add_task_urls` 簡化契約，T2 實測確認）。
     - 若上游頂層 `state: true` 但 `result[]` 子項出現 `911`（風控）、`99`（Cookie 失效）、429／限流或配額不足，保留所有子項狀態於 `results[]`，同時在 `batch.circuit_break` 填入對應熔斷碼（若為 `p115_auth_expired` 亦立即呼叫 `_close_p115_session(state)`），使前端能保留本批結果並立即中止後續區塊。
   - 成功回傳（即使單筆有 `already_exists`、個別項目失敗或子項觸發 `circuit_break`，頂層仍為 `ok: true` 以保留逐筆狀態）：
     ```json
     {
       "ok": true,
       "request_id": "r-8",
       "batch": {
         "results": [
           {
             "handle_id": "<uuid>",
             "status": "added" | "already_exists" | "failed",
             "info_hash": "<string>",
             "errcode": 0,
             "message": ""
           }
         ],
         "unknown_handles": ["<uuid>"],
         "circuit_break": "p115_auth_expired" | "p115_captcha_required" | "p115_rate_limited" | "p115_quota_exceeded" | null
       }
     }
     ```
   - 錯誤碼（整批層級失敗／熔斷）：`bad_request`, `p115_not_logged_in`, `p115_auth_expired`, `p115_captcha_required`, `p115_rate_limited`, `p115_quota_exceeded`, `p115_invalid_request`, `p115_network`, `p115_upstream_error`, `internal`

9. **`p115_task_list`**
   - 請求：`{"cmd": "p115_task_list", "request_id": "...", "page": 1}`
   - 前置守衛：`handshake_done`；`state.p115_cookies` 非空；`page` 須為整數且 `1 <= page <= 100`（預設 `1`）。
   - 成功回傳：
     ```json
     {
       "ok": true,
       "request_id": "r-9",
       "task_list": {
         "page": 1,
         "page_count": 1,
         "count": 2,
         "tasks": [
           {
             "info_hash": "<string>",
             "name": "Example.mp4",
             "size_bytes": 1234567890,
             "status": "failed" | "queued" | "downloading" | "completed" | "parsing" | "unknown",
             "raw_status": 2,
             "percent_done": 100.0,
             "file_id": "<string>"
           }
         ]
       }
     }
     ```
   - 錯誤碼：`bad_request`, `p115_not_logged_in`, `p115_auth_expired`, `p115_captcha_required`, `p115_rate_limited`, `p115_network`, `p115_upstream_error`, `internal`

#### 3.1.4 窮舉錯誤碼對照表（Python Sidecar）

| 錯誤碼 | 觸發條件 | 是否自動重試 | 前端處置 |
|---|---|---|---|
| `bad_request` | 未完成 handshake、缺欄位、型別錯誤、超限（`> 20` / `> 1000` / 非法 `app`） | 否 | 顯示參數錯誤 |
| `p115_not_logged_in` | `state.p115_cookies` 為空 | 否 | 引導至設定頁掃碼登入 |
| `p115_cookies_invalid` | Cookie 缺四鍵、含 CR/LF、或超過 2048B | 否 | 引導重新掃碼 |
| `p115_qr_expired` | 換票時 QR Token 已過期或失效 | 否 | 提示重新產生 QR Code |
| `p115_auth_expired` | HTTP 401/405、`errcode == 99`、「请重新登录」、`ac=space` 無 `sign` | **0 次（熔斷）** | 中止整批，引導重新掃碼／更換槽位 |
| `p115_captcha_required` | `errcode == 911` / `errno == 911`（需滑塊／安全驗證） | **0 次（熔斷）** | 中止整批，提示使用者至 115 官網／App 驗證 |
| `p115_rate_limited` | HTTP 429 或回傳「已达到当前访问上限」 | **0 次（熔斷）** | 中止整批，建議冷卻後再手動續送 |
| `p115_quota_exceeded` | 配額或網盤空間不足（T2 實測確認對應 `errcode`，如 `10007`/`10009`/`10010`） | **0 次（熔斷）** | 中止整批，提示清理 115 配額／空間 |
| `p115_invalid_request` | `errcode == 10004` 且重刷 `ac=space` 1 次後仍失敗，或連結被拒絕 | 僅 `sign` 過期重試 1 次 | 標記失敗並顯示截斷後上游錯誤碼 |
| `p115_network` | DNS／連線失敗、逾時、5xx（重試耗盡） | 最多 1–2 次（2s → 5s） | 標記失敗，允許使用者手動重試 |
| `p115_upstream_error` | 非預期 JSON 結構或未分類上游錯誤（保留 `errcode`） | 否 | 顯示錯誤碼供排查 |
| `internal` | `dispatch()` 捕獲未預期例外（`f"{type(e).__name__}: <redacted>"`） | 否 | 顯示內部錯誤，不洩漏 traceback |

### 3.2 Rust Tauri Backend（`app/src-tauri/src/`）

#### 3.2.1 新增與擴充模組
1. **新建 `app/src-tauri/src/p115_store.rs`**：
   - `const SERVICE: &str = "JavDBMagnet";`
   - `const ACCOUNT: &str = "P115_COOKIES";`
   - `pub const P115_COOKIES_MAX_BYTES: usize = 2048;`
   - `pub const P115_COOKIES_FORMAT_ERR: &str = "p115_cookies_invalid";`
   - 公開函式：`normalize_and_validate_p115_cookies(&str) -> Result<String, String>`、`set_p115_cookies(&str) -> Result<(), String>`、`get_p115_cookies() -> Result<Option<String>, String>`、`delete_p115_cookies() -> Result<(), String>`。
2. **擴充 `app/src-tauri/src/settings.rs`**（`:55-94`）：
   - 新增 `P115Settings { qr_app: String, wp_path_id: String }`，預設 `qr_app = "tv"`, `wp_path_id = ""`。
   - `Settings` 新增 `#[serde(default)] pub p115: P115Settings`（向後相容既有 `settings.json`）。
   - `clamp_rd_settings`（或擴充為 `normalize_settings`）驗證 `p115.qr_app` 若不在白名單則回退 `"tv"`，`p115.wp_path_id` 若非純數字或超長則清空。
   - `without_secrets` 確認 `P115Settings` 絕不含任何憑證欄位。
3. **擴充 `app/src-tauri/src/lib.rs`**（`:49-67`, `:406-464`）：
   - `load_handshake_inputs` 改為回傳含 `p115_cookies: Option<String>` 的結構體（讀取 `p115_store::get_p115_cookies()`，失敗僅記 stderr 並降級為 `None`）。
   - `SidecarManager::spawn_and_handshake`（`sidecar_manager.rs:258-336`）於 `handshake_body` 附帶 `"p115_cookies": p115_cookies`。
   - `tauri::generate_handler!` 新增 10 個命令（既有 31 個 → 41 個）。
4. **Timeout 預算（`app/src-tauri/src/sidecar_manager.rs:42, 159-189`）**：
   - 所有 115 命令皆使用 `DEFAULT_REQUEST_TIMEOUT_SECS = 60`（無須放寬 `timeout_for`）。
   - Python 端所有 115 命令內部 `deadline <= 40s`（`p115_qr_poll` 為 `15s`），嚴格保留 `>= 20s` 餘裕，絕不觸發 `mark_dead`。

#### 3.2.2 新增 10 個 Tauri Commands（`app/src-tauri/src/commands.rs`）

| Tauri Command | 參數 | 回傳型別（`Result<T, String>`） | 關鍵行為與安全不變量 |
|---|---|---|---|
| `p115_has_cookies` | 無 | `P115HasCookiesResult` | 查詢 `p115_store::get_p115_cookies()` 回 `{ present: bool }`（比照 `rd_has_token`, `commands.rs:314-323`）；絕不回傳 Cookie 內容 |
| `p115_clear_cookies` | 無 | `()` | 先刪 Keyring 再呼叫 sidecar `p115_set_cookies(null)` 拆除記憶體 session |
| `p115_qr_start` | 無 | `P115QrStartResult` | 轉呼叫 sidecar `p115_qr_start`，解包 `resp["qr"]` |
| `p115_qr_poll` | `uid: String, time: i64, sign: String` | `P115QrPollResult` | 轉呼叫 sidecar `p115_qr_poll`，解包 `resp["poll"]` |
| `p115_qr_complete` | `uid: String, app: String` | `P115LoginResult` | 呼叫 `p115_qr_exchange`（純換票）→ 驗證並寫入 Keyring → 成功後呼叫 `p115_set_cookies` 同步至 sidecar → drop `cookie_header` → 僅回 `{ logged_in: true, uid_masked, app }` |
| `p115_check_session` | 無 | `P115SessionStatus` | 轉呼叫 sidecar `p115_check_session`，解包 `resp["session"]` |
| `p115_register_ed2k` | `links: Vec<String>` | `RegisterEd2kResult` | 轉呼叫 sidecar `p115_register_ed2k`，解包 `registered` / `invalid` |
| `p115_forget_ed2k` | `handle_ids: Option<Vec<String>>` | `u64` | 轉呼叫 sidecar `p115_forget_ed2k`，回傳 `forgot` 筆數 |
| `p115_add_offline` | `handle_ids: Vec<String>, wp_path_id: Option<String>` | `P115AddOfflineResult` | Rust 端先驗證 `1..=20` 筆再送 sidecar `p115_add_offline`，解包 `resp["batch"]`（含 `circuit_break`） |
| `p115_task_list` | `page: Option<u32>` | `P115TaskListResult` | 驗證 `page ∈ 1..=100` 後轉呼叫 sidecar `p115_task_list`，解包 `resp["task_list"]` |

*錯誤傳遞慣例*：嚴格對齊既有 `ensure_ok(&resp)`（`app/src-tauri/src/commands.rs:275-293`），當 sidecar 回 `ok: false` 時，Rust **只回傳純 `error.code` 字串**（不拼接 `": {message}"`，避免破壞既有慣例或意外外洩訊息）。前端 `p115Sender.ts` 比照 `app/src/lib/rdSender.ts:9-10` 以精確等於（`===`）比對熔斷錯誤碼（`p115_auth_expired` / `p115_captcha_required` / `p115_rate_limited` / `p115_quota_exceeded`）。

### 3.3 TypeScript Types & Svelte UI（`app/src/`）

#### 3.3.1 `app/src/lib/types.ts` 新增型別
```ts
export type P115QrApp = "tv" | "linux" | "mac" | "windows";

export interface P115Settings {
  qr_app: P115QrApp;
  wp_path_id: string;
}

// Settings 擴充（向後相容）：
export interface Settings {
  version: number;
  ui: UiSettings;
  rd: RdSettings;
  p115: P115Settings;
}

export interface P115HasCookiesResult {
  present: boolean;
}

export interface P115QrStartResult {
  uid: string;
  time: number;
  sign: string;
  qrcode: string;
}

export type P115QrPollStatus = "waiting" | "scanned" | "confirmed" | "cancelled" | "expired";

export interface P115QrPollResult {
  status: P115QrPollStatus;
  raw_status: number | null;
}

export interface P115LoginResult {
  logged_in: boolean;
  uid_masked: string;
  app: P115QrApp;
}

export interface P115SessionStatus {
  valid: boolean;
  uid_masked: string;
  has_sign: boolean;
}

export interface Ed2kRow {
  handle_id: string;
  name: string;
  size_bytes: number;
  ed2k_redacted: string;
  deduped: boolean;
}

export interface RegisterEd2kResult {
  registered: Ed2kRow[];
  invalid: string[];
}

export interface P115OfflineItemResult {
  handle_id: string;
  status: "added" | "already_exists" | "failed";
  info_hash: string;
  errcode: number;
  message: string;
}

export type P115CircuitBreakCode =
  | "p115_auth_expired"
  | "p115_captcha_required"
  | "p115_rate_limited"
  | "p115_quota_exceeded";

export interface P115AddOfflineResult {
  results: P115OfflineItemResult[];
  unknown_handles: string[];
  circuit_break: P115CircuitBreakCode | null;
}

export type P115TaskStatus = "failed" | "queued" | "downloading" | "completed" | "parsing" | "unknown";

export interface P115TaskItem {
  info_hash: string;
  name: string;
  size_bytes: number;
  status: P115TaskStatus;
  raw_status: number;
  percent_done: number;
  file_id: string;
}

export interface P115TaskListResult {
  page: number;
  page_count: number;
  count: number;
  tasks: P115TaskItem[];
}
```

#### 3.3.2 前端模組與 UI 流程
- **`app/src/lib/ed2k.ts`**：純函式實作 `isValidEd2kUri`、`parseEd2kKey`、`parseMixedLinks`（詳見 §4）。
- **`app/src/lib/qrSvg.ts`**：將 `qrcode` 字串轉為 inline `<svg>` 資料結構（零外部請求、符合 CSP）。
- **`app/src/lib/p115Sender.ts`**：比照 `app/src/lib/rdSender.ts` 採 `onProgress` 回呼 ＋ `AbortSignal`（無 Tauri event `emit`/`listen`），實作 `concurrency = 1` 分塊送出、2.0–3.5s 隨機 jitter 間隔與熔斷邏輯。
- **`app/src/lib/settingsValidation.ts`**：`validateSettingsDraft` 新增 `p115.qr_app`（白名單檢查）與 `p115.wp_path_id`（空字串或 `^\d{1,32}$`）。
- **`app/src/App.svelte`**：
  - **新增第 5 分頁 `p115`（「115 離線」）**：於 `activeTab`（`search` / `select` / `rd` / `p115` / `settings`）獨立呈現 115 離線待送清單（檔名、容量、去重狀態）、批次送出與 115 離線任務進度查詢，與 `rd` 分頁清楚分離。
  - **設定頁**：新增「115 雲端離線」卡片，包含終端槽位下拉選單（`tv` / `linux` / `mac` / `windows`，預設 `tv`）、目標目錄 ID 輸入框、「掃碼登入 115」彈出／展開面板（顯示 `qrSvg.ts` 產出的 inline `<svg>` QR Code 與即時狀態）、「測試連線」與「登出 115」按鈕。儲存設定時依既有慣例同時呼叫 `write_settings` 與 `update_sidecar_settings`。
  - **雙入口混貼自動分流**：既有「直接貼上磁力」欄位與新的「115 離線」分頁皆支援 `magnet:` ＋ `ed2k://` 混貼自動分流（`magnet:` 照舊進磁力清單，`ed2k://` 自動註冊進 115 待送清單並提示摘要）。

---

## 4. 連結解析與分流規則

### 4.1 `ed2k://` 格式驗證規範
標準 `ed2k://` 檔案連結格式為：
```
ed2k://|file|<filename>|<filesize>|<md4_32hex>|[optional_segments...|]/
```
Python 端（`sidecar/sidecar.py`）與前端（`app/src/lib/ed2k.ts`）套用一致的線性驗證規則（避免超線性回溯正則）：
1. 去除前後空白後，長度須 `<= MAX_ED2K_URI_LEN (4096)` 且不含 `\r` / `\n`。
2. 前綴不分大小寫為 `ed2k://|file|`。
3. 以 `|` 切分欄位（至少 6 段：`["ed2k://", "file", filename, filesize, md4, ...]`，結尾允許 `/` 或 `|/`）：
   - `filename`：非空字串（URL-decode 後作為顯示名稱 `name`；若檔名含未編碼的 `%` 如 `100%_HD.mp4` 導致 JS `decodeURIComponent` 拋 `URIError`，須捕獲並回退原始字串，絕不拋例外）。
   - `filesize`：純 ASCII 數字且轉整數後滿足 `1 <= size <= MAX_ED2K_FILE_SIZE (9007199254740991)`（`2^53 - 1`，避免 Python `int` 傳至 Rust `u64` 或 JS `number` 溢位／失真）。
   - `md4`：長度恰為 32 且全為十六進位字元（`[0-9a-fA-F]{32}`）。
4. 不符合上述任一條件者一律拒絕，不建立 handle，截斷至 `<= 64` 字元後列入 `invalid`。

### 4.2 去重正規化與遮蔽格式
- **去重 Key**：`ed2k:<md4.lower()>:<int(filesize)>`（`filesize` 必須先轉整數再輸出無前導零十進位字串，確保 `00123` 與 `123` 產生相同 Key）。
  - 同一檔案即使 URL 編碼的檔名不同、大小寫不同，或尾段附帶不同 `h=`/`p=`/`s=` 參數，皆視為同一檔案並映射至同一個 `handle_id`（標記 `deduped: true`）。
- **遮蔽格式（`ed2k_redacted`）**：
  - 回傳前端的 `ed2k_redacted` 格式為 `ed2k://|file|<name_truncated_40>|<filesize>|<md4[:8].lower()>...|/`，避免完整 URI 與完整 hash 在前端 state 或 log 留存。

### 4.3 與 `magnet:` 混貼的分流規則
- 保留 `app/src/lib/scraper.ts:256-258` 的 `parseMagnetBatch` 不變（確保既有 292 項 vitest 測試零破壞）。
- 新增 `parseMixedLinks(raw: string)`，逐行處理（跳過空白行與 `#` 開頭註解行）：
  1. 符合 `/^magnet:/i` → 分流至 `magnets[]`（去重後走既有 `register_magnets` → RD 流程）。
  2. 符合 `/^ed2k:\/\//i` → 經 `isValidEd2kUri` 驗證後分流至 `ed2k[]`（依 `ed2k:<md4>:<size>` 去重，走 `p115_register_ed2k` → 115 流程）；格式畸形的 `ed2k://` 歸入 `invalidEd2k[]`。
  3. 其他非空非註解行 → 歸入 `ignored[]`。
- UI 在混貼時顯示清楚分流摘要（例如：「已匯入 3 筆 Magnet（RD）＋ 5 筆 ed2k（115），略過 1 筆無效連結」），並各自觸發對應註冊，互不覆寫對方清單。

---

## 5. 風控、節流與安全紅線

### 5.1 節流、分塊與熔斷策略
| 參數／規則 | 規格值 | 理由 |
|---|---|---|
| 併發上限 | `concurrency = 1`（嚴格循序） | 2025/2026 115 離線寫入風控嚴格，並發易觸發 429 或 `911` |
| 單次 RPC 批次上限 | `MAX_P115_BATCH_SIZE = 20` 筆 | 避免單批過大觸發風控或超過 40s deadline |
| 前端單次操作上限 | `MAX_P115_FRONTEND_BATCH = 200` 筆 | 超過時提示分批操作，內部分成最多 10 塊循序送出 |
| 相鄰批次間隔 | `2000–3500 ms`（隨機 jitter） | 避開固定節奏觸發反爬／限流 |
| `p115_task_list` 查詢間隔 | 手動刷新為主；若自動輪詢須 `>= 5000 ms` | 避免查詢頻率超過 115 限制 |
| `p115_qr_poll` 間隔 | 每次回傳後間隔 `1500 ms`（總長逾 180s 自動停止） | 配合 10s read timeout 兼顧即時性與低頻 |
| 熔斷錯誤碼（0 重試） | `p115_auth_expired`、`p115_captcha_required`、`p115_rate_limited`、`p115_quota_exceeded` | 立即中止整批，保留剩餘清單供手動續送 |
| 冪等成功（0 重試） | 上游 `errcode == 10008`（`already_exists`） | 視為已存在成功，不重試 |
| `sign` 過期重試 | 上游 `errcode == 10004` | Python 端最多重刷 1 次 `ac=space` 重試 1 次 |
| 網路瞬斷 / 5xx | `ConnectionError` / `Timeout` / HTTP 5xx | Python 端最多重試 2 次（退避 `2s → 5s`，受 `deadline` 嚴格約束） |

### 5.2 敏感資訊零洩漏紅線（5 層防線）
1. **OS Keyring**：115 Cookie 僅存於 `SERVICE="JavDBMagnet", ACCOUNT="P115_COOKIES"`（上限 2048B）。實作完成時須同步更新 `scripts/build-release.ps1` 的解除安裝清除憑證指引（對照既有 `scripts/build-release.ps1:764-775`）。
2. **`settings.json` / `pending_torrents.json`**：只允許存非敏感的 `p115.qr_app` 與 `p115.wp_path_id`；絕不落盤 Cookie 或明文 `ed2k://`。
3. **前端 WebView / IPC**：Cookie 絕不出現於任何 Tauri command 回傳值或 Svelte state；完整 `ed2k://` 亦僅留於 sidecar 記憶體，前端僅持 `handle_id` 與 `ed2k_redacted`。
4. **日誌與 `stderr` 脫敏**：`p115.py` 比照 `realdebrid.py:85-119` 實作 `_redact_log_kwargs`，強制遮蔽：
   - Headers：`Cookie`、`Authorization`、`Proxy-Authorization` → `<redacted>`
   - Form / Query 欄位：`account`、`sign`、`url`、`url[*]` → `<redacted>`
   - 回應 Body：絕不將原始 `data.cookie` 或含 `UID=`/`CID=`/`SEID=`/`KID=` 的字串寫入 `logger` 或 `stderr`；錯誤訊息經過正規表示式遮蔽後截斷至 160 字元。
5. **發布掃描相容性**：測試用假 Cookie／假 `ed2k://` 須符合 `scripts/build-release.ps1` 機密掃描規則（必要時走 `scripts/release-scan-allowlist.txt` 白名單慣例，不弱化掃描閘門）。

### 5.3 PyInstaller Sidecar 依賴策略
- **選型決定**：以既有 `requests==2.34.2`（`requirements-sidecar.txt:21`）直接實作輕量 `p115.py`（約 5–6 個標準 HTTPS Form/JSON 端點），**零新增 Python 依賴**。
- **不引入 `p115client` 的理由**：
  - `p115client` 強制 `python ^3.12` 並拉入 25+ 個高變動個人微套件，違反 `requirements-sidecar.txt` 嚴格精確 pin 與低供應鏈風險紀律，且增加 PyInstaller `--onefile` 打包體積與 hidden-import 故障面。
- **打包設定同步**：
  - `spikes/pyinstaller_sidecar/build_sidecar.py`（`:122-129`）須顯式新增 `"--hidden-import", "p115"`。
  - 維持 `"--exclude-module", "chardet"`（`:132`），避免 LGPL 模組滲入。

---

## 6. 測試與驗收計畫

### 6.1 既有 Gate Baseline（對齊 `CLAUDE.md:14-21`）
實作完成後，4 道 Gate 不得有任何既有測試被刪除、弱化或退化：
- `pytest tests/ -q`：基線 491 passed, 47 subtests ＋ 新增 115 / ed2k 測試全數通過。
- `cd app && npx vitest run`：基線 9 files / 292 tests ＋ 新增前端測試全數通過。
- `cd app && npm run check`：0 errors, 0 warnings。
- `TAURI_CONFIG='{"bundle":{"externalBin":[]}}' cargo test --no-fail-fast --tests`：基線 129 passed ＋ 新增 Rust 測試全數通過。

### 6.2 三層 Red-Green 測試清單（測試先行）

#### A. Python (`tests/test_p115.py`, `tests/test_sidecar_p115.py`)
1. **Handshake 守衛**：未 handshake 時呼叫全部 9 個 `p115_*` 命令皆回 `bad_request`。
2. **Cookie 驗證、正規化與 Runtime Settings**：接受合法 4 鍵並丟棄多餘鍵；拒絕缺任一鍵、非數字 `UID` 前段、含 `\r`/`\n`、或超過 `2048B` 的輸入（`p115_cookies_invalid`）；`handshake` 收到非法 `p115_cookies` 時降級為空並附 warning（不回顯原文）；`_normalize_runtime_settings` 對手改 `settings.json` 中的非法 `p115.qr_app` 回退 `"tv"`、非法 `p115.wp_path_id` 清空為 `""`。
3. **Session 生命週期與純換票**：`p115_qr_exchange` 不修改 `state.p115_cookies` 也不拆除舊 session；憑證變更（`handshake` / `p115_set_cookies`）／清除／`shutdown`／`run_daemon` 結束時均移除 `Cookie` header 並呼叫 `session.close()`。
4. **QR 狀態機與長輪詢逾時**：`p115_qr_poll` 遇到 `requests.ReadTimeout` 回 `status="waiting"` 而非錯誤；`code=40199002` 回 `status="expired"`；`status=-2` 回 `cancelled`；`status=2` 回 `confirmed`。
5. **離線送出與錯誤分類**：`10008` 歸類 `already_exists`；`911` 回 `p115_captcha_required`（0 重試）；`99` / HTTP 401 回 `p115_auth_expired`（0 重試且拆除 session）；HTTP 429 回 `p115_rate_limited`（0 重試）；`10004` 重刷 `ac=space` 最多 1 次；超過 20 筆 `handle_ids` 回 `bad_request`；全部 `handle_ids` 未知時回 `ok: true`（`results: []`, `circuit_break: None`）且不發任何上游 HTTP 請求；上游頂層 `state: true` 但 `result[]` 子項含 `911`/`99`/配額不足時，保留 `results[]` 並於 `batch.circuit_break` 填入對應熔斷碼。
6. **`ed2k://` 解析與隔離**：合法連結去重（同 MD4 + 同 size 不同檔名／尾段／前導零 `00123` vs `123` 回同 `handle_id` 且 `deduped=True`）；畸形連結／超長 4096B／`filesize > MAX_ED2K_FILE_SIZE (2^53 - 1)`／超過 1000 筆拒收；確認 `p115_register_ed2k` 絕不寫入 `state.magnets`。
7. **安全不變量（日誌脫敏）**：以 `caplog` 檢查完整登入與離線流程，確認 `debug`/`info`/`warning`/`error` 輸出中完全不含 `UID=`、`CID=`、`SEID=`、`KID=` 與完整 `ed2k://` 字串。

#### B. Rust (`app/src-tauri/src/p115_store.rs`, `settings.rs`, `commands.rs`)
1. **純函式格式驗證**：`normalize_and_validate_p115_cookies` 測試正常、缺鍵、CRLF、2048B 邊界、2049B 拒絕（不碰真實 OS Keyring）。
2. **Settings 向後相容**：反序列化不含 `p115` 欄位的舊版 `settings.json` 自動補預設值（`qr_app="tv"`, `wp_path_id=""`）；非法 `qr_app` 與非數字 `wp_path_id` 自動正規化。
3. **Command 邊界、狀態一致性與脫敏**：`p115_add_offline` 在 `handle_ids` 為空或 `> 20` 筆時於 Rust 端直接拒絕（使用 `SidecarManager::dead_for_tests` 驗證不觸達 sidecar）；`p115_qr_complete` 在 Keyring 寫入失敗時不呼叫 `p115_set_cookies`（避免狀態分裂），成功回傳結構序列化後不含 `cookie_header` 或 Cookie 值；`p115_has_cookies` 回 `{ present: bool }`；`ensure_ok` 回傳純 `error.code`。
4. **Timeout 預算驗證**：確認全部 115 命令走 `DEFAULT_REQUEST_TIMEOUT_SECS (60)`。

#### C. Frontend (`app/src/lib/ed2k.test.ts`, `p115Sender.test.ts`, `qrSvg.test.ts`, `settingsValidation.test.ts`)
1. **混貼分流與邊界輸入**：混合 `magnet:`、`ed2k://`、畸形 `ed2k://`（含 `filesize > Number.MAX_SAFE_INTEGER`）、前導零 `filesize` 去重、檔名含未編碼 `%`（如 `100%_HD.mp4` 不拋 `URIError`）、註解 `#`、空行與雜訊文字，驗證各清單精確分類且既有 `parseMagnetBatch` 行為不變。
2. **分塊與節流**：45 筆 `ed2k` 分為 `20 + 20 + 5` 三塊循序送出，注入假 timer 驗證相鄰間隔落在 `2000–3500 ms` 且併發始終為 1。
3. **熔斷與取消**：第 1 塊拋出純錯誤碼（`p115_captcha_required` / `p115_auth_expired` / `p115_rate_limited` / `p115_quota_exceeded`）或回傳 `batch.circuit_break != null` 時，均立即中止不發第 2 塊（後者並保留第 1 塊的 `results`）；觸發 `AbortSignal` 時立即停止。
4. **QR SVG 渲染**：產出合法 `<svg>` 結構且不含任何 `http://`、`https://` 或 `data:` URI。
5. **設定驗證**：`validateSettingsDraft` 接受白名單 `qr_app`（`tv` / `linux` / `mac` / `windows`）與純數字 `wp_path_id`，拒絕 `web` / `qandroid` 或非數字 `wp_path_id`。

### 6.3 契約文件與建置腳本同步清單
T2 實作完成時必須同步更新：
- `docs/architecture/contracts/` 六份契約文件（`rust-backend`、`frontend-lib`、`app-svelte`、`sidecar-runtime`、`sidecar`；視需要確認 `python-legacy` 不受影響）。
- `docs/architecture/function-contracts.md`。
- `spikes/pyinstaller_sidecar/build_sidecar.py`（新增 `--hidden-import p115`）。
- `scripts/build-release.ps1`（解除安裝憑證清理說明新增 `P115_COOKIES.JavDBMagnet`）。
- 若實作過程中更新或新增 `.agents/wiki/` 模式，須執行 `.venv/Scripts/python.exe scripts/verify_wiki_citations.py`。

---

## 7. 已知風險與需使用者確認的開放決策

### 7.1 已知技術風險
1. **115 上游端點與配額錯誤碼實測確認**：社群實作中 `115.com/web/lixian/?ct=lixian&ac=...` 與 `lixian.115.com/lixian/?ct=lixian&ac=...` 皆有出現，且配額不足錯誤碼（`10007`/`10009`/`10010`）隨端點略有差異。`p115.py` 須將 Base URL 抽為模組常數，並於 T2 實作前以真實帳號進行一次小規模冒煙驗證（確認回應形狀與配額錯誤碼）。
2. **Windows Credential Manager 容量邊界**：透過嚴格只存 `UID`/`CID`/`SEID`/`KID`（典型值約 150–300 bytes，上限設 `2048B`）可完全避開 ~2.5 KiB 寫入失敗懸崖。
3. **Linux 環境 Keyring 依賴**：比照既有 RD Token / JavDB Cookies，Linux 需可用的 D-Bus Secret Service（見 `CLAUDE.md:10`）。

### 7.2 已定案決策（使用者已拍板）
1. **冷門終端白名單（`qr_app`）**：固定為純系統／電視代號 `["tv", "linux", "mac", "windows"]`，預設 `"tv"`（移除 `qandroid` / `alipaymini` / `wechatmini`）。
2. **UI 擺放方式（已採納選項 A）**：於現有 4 分頁（`search` / `select` / `rd` / `settings`）新增獨立第 5 分頁 `p115`（「115 離線」），與 `rd` 清楚分離。
3. **前端 QR Code 編碼器選型（已採納選項 A）**：在 `app/src/lib/qrSvg.ts` 實作零依賴純 TypeScript QR 編碼器（inline `<svg>`），維持 `app/package.json` 零新增 runtime 依賴且不放寬 `tauri.conf.json:24` CSP。
4. **混貼入口位置（已定案：雙入口皆支援）**：既有「直接貼上磁力」輸入框與新的「115 離線」分頁皆支援 `magnet:` ＋ `ed2k://` 混貼並自動分流至各自清單。
