# Linux 支援：需要修正的環節

**狀態**：未實作。本檔只記錄「要移植到 Linux 需要動哪些地方」，不是已完成的支援聲明。
**驗證日期**：2026-08-01，於 Linux（rustc 1.97.1 / cargo 1.97.1、Python 3.12）實測。

專案定位是 Windows-only（`app/src-tauri/src/path_manager.rs:35-36` 註解自陳
「V1 只出 Windows」）。以下每一項都經過實跑驗證，不是靜態推論。

---

## 摘要

| # | 環節 | 現況 | 阻礙等級 |
|---|---|---|---|
| 1 | `Cargo.toml` 的 keyring features | ~~編譯直接失敗~~ **已修（2026-08-01）** | ✅ 完成 |
| 2 | Linux sidecar binary 不存在 | build script 失敗 | **阻斷** |
| 3 | `JAVDB_LOG_DIR` 從未被設定 | ~~所有 Python 日誌靜默消失~~ **已修**（spawn 時由 `sidecar_manager.rs` 注入） | ✅ 完成 |
| 4 | 「打開資料夾」只實作 Windows | 回錯誤訊息，不崩 | 功能退化 |
| 5 | 憑證儲存需要 keyring daemon | 無圖形介面（headless）環境會失敗 | 環境相依 |
| 6 | 打包腳本寫死 Windows | 無法產出 Linux 安裝檔 | 建置流程 |

實測結論：第 1 項已修，正式 build／package 仍須補上 2。若目的只是執行 Rust 測試，
可用 `TAURI_CONFIG='{"bundle":{"externalBin":[]}}' cargo test --lib` 排除打包期
externalBin 檢查；在可用的 D-Bus keyring 環境下 **81 passed / 0 failed**（2026-08-01 實測；目前
`lib` 單元測試共 127 個，加上 `tests/sidecar_command.rs` 整合測試 2 個共 129 個，可改用 `--no-fail-fast --tests` 一次執行）。

---

## 1. `Cargo.toml` 的 keyring features（✅ 已於 2026-08-01 修正）

> **狀態更新**：下述修法已套用並驗證——上述 Linux lib gate 在
> **81 passed / 0 failed**。修正的動機是要驗證另一項 P1（`clamp_rd_settings`
> 未掛到 read_settings），而驗證 Rust 修改的前提就是讓 Rust 編得起來。
> 本節保留原始診斷過程作為紀錄。

**修正前**（`app/src-tauri/Cargo.toml`）：

```toml
keyring = { version = "3", features = ["windows-native", "apple-native", "linux-native-async-persistent"] }
```

一行涵蓋三平台，於是**每個目標平台都被迫拉進所有後端**。其中
`linux-native-async-persistent` 展開後是 `async-secret-service` →
`dep:secret-service` + `dep:zbus`，但沒有啟用 `secret-service` 需要的
crypto／runtime feature。

**實際錯誤**：

```
error: Please enable a feature to pick a runtime (such as rt-async-io-crypto-rust
or rt-tokio-crypto-rust) for the secret-service crate
  --> secret-service-4.0.0/src/session.rs:56:9
error: could not compile `secret-service` (lib) due to 3 previous errors
```

**修法**：按平台拆開，每個目標只拉自己的後端。

```toml
[target.'cfg(windows)'.dependencies]
keyring = { version = "3", features = ["windows-native"] }

[target.'cfg(target_os = "macos")'.dependencies]
keyring = { version = "3", features = ["apple-native"] }

# sync 版（dbus-secret-service）而非 async 版：它不需要 zbus runtime feature，
# 而本專案所有 keyring 呼叫端本來就是同步的。
[target.'cfg(target_os = "linux")'.dependencies]
keyring = { version = "3", features = ["linux-native-sync-persistent", "crypto-rust"] }
```

**驗證**：套用後 `cargo check` 越過此錯誤，`cargo test --lib` 得到 81 passed。
這個修改對 Windows 是純減法（不再拉入 macOS／Linux 後端），2026-08-01 當下尚未在 Windows 上實測；**已於 2026-08-02 在 Windows 實測通過**（見 [`windows-build.md`](windows-build.md) 第 1 節）。

## 2. Linux sidecar binary（阻斷）

**現況**：sidecar 打包腳本只產出 `app/src-tauri/binaries/sidecar-x86_64-pc-windows-msvc.exe`
（`binaries/` 由 `app/src-tauri/.gitignore` 排除，clone 下來是空的）。
Tauri 依 `tauri.conf.json` 的 `externalBin: ["binaries/sidecar"]` 加上目標
triple 尋找，Linux 上找的是 `sidecar-x86_64-unknown-linux-gnu`。

**實際錯誤**：

```
resource path `binaries/sidecar-x86_64-unknown-linux-gnu` doesn't exist
```

**修法**：用 PyInstaller 建一份。實測可行：

```bash
python -m PyInstaller --onefile --name sidecar-x86_64-unknown-linux-gnu \
  --paths . --hidden-import curl_cffi --collect-all curl_cffi \
  sidecar/sidecar.py
```

產出 30.3 MB（Windows 版 30.3 MB），實跑 JSON-lines 協定（`hello` /
`register_magnets` / `shutdown`）回應皆正確。

注意 `spikes/pyinstaller_sidecar/build_sidecar.py` 的 `APP_NAME` 寫死
`sidecar-x86_64-pc-windows-msvc`（建置時產生的 `.spec` 檔名與輸出檔名都跟著它）；
要正式支援得讓 triple 可參數化。

## 3. `JAVDB_LOG_DIR` 從未被設定（✅ 已於 2026-10-14 修正）

> **狀態更新**：`sidecar_manager.rs` 的 `sidecar_command`（`spawn_and_handshake`
> 用它建 command）以 `.envs(sidecar_env(&paths))` 把 `paths.log_dir` 當成
> `JAVDB_LOG_DIR` 傳給 sidecar；`log_dir` 缺漏、非字串或全空白時不設，交回
> sidecar 自己的候選順序。
> 驗證（2026-10-14，WSL Ubuntu，webkit2gtk-4.1 2.52.3）：
> `cargo test --no-fail-fast --lib --test sidecar_command` 中 `sidecar_env_*` 與
> 整合測試 `tests/sidecar_command.rs` 全過；拿掉 `.envs(...)` 時
> `sidecar_command_carries_javdb_log_dir` 變紅。同一環境沒有 Secret Service，
> 12 個 `tests_cookies_e2e` 在 master 與本分支同樣失敗。
> 下方的 sidecar 實測已在同一環境重現（無候選 → console-only；有
> `JAVDB_LOG_DIR` → `debug.log` 與 `rd_outcomes.jsonl`），對應的自動化測試是
> `tests/test_rd_outcome_log_e2e.py`（含 `E2EConsoleOnlyFallback`），Linux 上
> pytest 429 passed。**沒有把 GUI 開起來確認 `debug.log` 落點。**
> 本節以下保留原始診斷，行號是當時的位置。

**這是最容易被忽略、但實際影響最大的一項。**

`app_logging.py:36-51` 的候選目錄順序是
`$JAVDB_LOG_DIR` → `%LOCALAPPDATA%/JavDBMagnet/logs` → console-only。
而 `app/src-tauri/src/sidecar_manager.rs:172-177` 的 spawn **沒有 `.env(...)`**，
全 repo 亦無任何 `.rs` 提及 `JAVDB_LOG_DIR`。

Windows 上靠繼承的 `%LOCALAPPDATA%` 恰好等於 `PathManager.log_dir`，所以「剛好會動」。
Linux 上兩個候選都不存在 → logging 降級 console-only；而
`sidecar_manager.rs:194-198` 又把 sidecar 的 stderr **直接丟棄**。

**後果**：Linux 上 `debug.log` 與 `rd_outcomes.jsonl` 都不會產生，
且使用者看不到任何錯誤——診斷能力歸零。

**實測**：

```
$ env -u LOCALAPPDATA -u JAVDB_LOG_DIR ./sidecar-x86_64-unknown-linux-gnu --daemon
[WARNING] app_logging: All log dir candidates failed; running console-only.

$ env -u LOCALAPPDATA JAVDB_LOG_DIR=/tmp/x ./sidecar-... --daemon
$ ls /tmp/x
debug.log  rd_outcomes.jsonl
```

**修法**：spawn 時明示傳入，Rust 端已經握有 `path_manager.log_dir`。
這在 Windows 上也是改善——目前的正確性是靠環境變數巧合，而非契約。

相關：sidecar 已於 2026-08-01 修正「console-only 時不得在工作目錄自行建檔」
（commit `e77ac4d`），該缺陷正是 Linux 上每次啟動都會觸發的。

## 4. 「打開資料夾」只實作 Windows（功能退化）

`app/src-tauri/src/commands.rs:1344-1368` 的 `open_in_explorer` 只有
`#[cfg(target_os = "windows")]` 分支呼叫 `explorer.exe`，其他平台回
`open_in_explorer not implemented for this OS`。

不會崩潰，但 UI 上「打開資料目錄／打開 logs 目錄」兩顆按鈕在 Linux 失效。
補一個 `xdg-open` 分支即可。

## 5. 憑證儲存需要 keyring daemon（環境相依）

RD token 與 JavDB cookies 存在 OS keyring（`secret_store.rs` / `cookie_store.rs`）。
Linux 走 D-Bus Secret Service，需要 GNOME Keyring 或 KWallet 在跑。
無圖形介面（headless）／容器環境沒有 daemon 時 `keyring::Entry` 會失敗，且**目前沒有降級路徑**。

## 6. 打包與發布腳本（建置流程）

- `scripts/build-release.ps1` 是 PowerShell，Linux 無法直接跑。
- `spikes/pyinstaller_sidecar/build_sidecar.py`（及其產生的 `.spec`）以 Windows triple 為前提。
- `tauri.conf.json` 的 `bundle.targets` 為 `[]`（由平台預設決定），Linux 會嘗試
  產 deb/appimage，需要額外系統相依。

## 系統相依（GUI）

Tauri v2 在 Linux 需要 WebKitGTK。本次驗證機器上皆已具備：

| 套件 | 版本 |
|---|---|
| `webkit2gtk-4.1` | 2.52.3 |
| `javascriptcoregtk-4.1` | 2.52.3 |
| `libsoup-3.0` | 3.6.6 |
| `gtk+-3.0` | 3.24.52 |

---

## 尚未驗證的部分

- **GUI 實際啟動與操作**：只做到 `cargo check` / `cargo test --lib` 與 sidecar
  協定 smoke，**沒有真的把視窗開起來點過**。
- **無 D-Bus／無 Secret Service 的降級行為**：尚未提供或驗證。具備 D-Bus keyring
  的 Linux 環境已由 `commands.rs` 的 `tests_cookies_e2e`（Rust cookies 端對端測試，目前 13 個）
  驗證實際讀寫與還原。
- **打包產出**：未實際產生 Linux 安裝檔。

## 若決定支援 Linux，建議順序

1. 第 1 項已完成；Linux 開發機可用本頁開頭列出的 `TAURI_CONFIG=... cargo test --no-fail-fast --tests`（或 `--lib`）
   執行 Rust 測試。
2. 第 3 項（`JAVDB_LOG_DIR`）已完成；剩下的是在 Linux 上重跑第 3 節的實測。
3. 第 2、4、5、6 項屬於「真的要出 Linux 版」才需要，不必為了開發便利而做。
