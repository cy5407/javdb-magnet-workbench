# Linux 支援：現況與限制

**狀態**：未實作正式發佈建置。本檔記錄在 Linux 上執行測試的方式，以及若要支援 Linux 正式建置仍需處理的環節。

專案主要目標平台為 Windows（`app/src-tauri/src/path_manager.rs` 亦註記 V1 僅發佈 Windows）。

---

## 摘要

| # | 環節 | 現況 | 阻礙等級 |
|---|---|---|---|
| 1 | Linux sidecar binary 不存在 | Tauri build script 找不到對應執行檔 | **阻斷** |
| 2 | 「打開資料夾」只實作 Windows | 回錯誤訊息，不崩潰 | 功能退化 |
| 3 | 憑證儲存需要 keyring daemon | 無圖形介面（headless）環境會失敗 | 環境相依 |
| 4 | 打包腳本寫死 Windows | 無法產出 Linux 安裝檔 | 建置流程 |

若目的只是在 Linux 上執行測試（pytest、vitest、svelte-check 與 Rust 測試），可使用 `TAURI_CONFIG='{"bundle":{"externalBin":[]}}'` 略過打包期的 `externalBin` 檢查，並搭配可用的 D-Bus Secret Service 環境執行：

```bash
cd app/src-tauri
TAURI_CONFIG='{"bundle":{"externalBin":[]}}' cargo test --no-fail-fast --tests
```

---

## 1. Linux sidecar binary（阻斷）

**現況**：sidecar 打包腳本預設產出 `app/src-tauri/binaries/sidecar-x86_64-pc-windows-msvc.exe`（`binaries/` 由 `app/src-tauri/.gitignore` 排除，clone 下來是空的）。
Tauri 依 `tauri.conf.json` 的 `externalBin: ["binaries/sidecar"]` 加上目標 triple 尋找，Linux 上找的是 `sidecar-x86_64-unknown-linux-gnu`。

**錯誤訊息**：

```
resource path `binaries/sidecar-x86_64-unknown-linux-gnu` doesn't exist
```

**可行建置方式**：用 PyInstaller 建置對應的 Linux binary：

```bash
python -m PyInstaller --onefile --name sidecar-x86_64-unknown-linux-gnu \
  --paths . --hidden-import curl_cffi --collect-all curl_cffi \
  sidecar/sidecar.py
```

注意 `spikes/pyinstaller_sidecar/build_sidecar.py` 的 `APP_NAME` 目前寫死 `sidecar-x86_64-pc-windows-msvc`，若要正式支援 Linux 需將 target triple 參數化。

## 2. 「打開資料夾」只實作 Windows（功能退化）

`app/src-tauri/src/commands.rs` 的 `open_in_explorer` 目前僅實作 `#[cfg(target_os = "windows")]` 分支呼叫 `explorer.exe`，其他平台會回傳 `open_in_explorer not implemented for this OS`。

程式不會崩潰，但 UI 上「打開資料目錄／打開 logs 目錄」按鈕在 Linux 無法開啟檔案管理員；若要支援可補上 `xdg-open` 分支。

## 3. 憑證儲存需要 keyring daemon（環境相依）

RD token 與 JavDB cookies 存在 OS keyring（`secret_store.rs` / `cookie_store.rs`）。Linux 走 D-Bus Secret Service（透過 `keyring` crate 的 `linux-native-sync-persistent` 與 `crypto-rust`），需要 GNOME Keyring 或 KWallet 執行。
無圖形介面（headless）或容器環境沒有 Secret Service daemon 時，`keyring::Entry` 操作與相關的 e2e 測試會失敗，目前沒有降級路徑。

## 4. 打包與發布腳本（建置流程）

- `scripts/build-release.ps1` 是 PowerShell 腳本，僅支援 Windows 打包流程。
- `spikes/pyinstaller_sidecar/build_sidecar.py`（及其產生的 `.spec`）以 Windows triple 為前提。
- `tauri.conf.json` 的 `bundle.targets` 為 `[]`，在 Linux 上若啟用打包需要補齊對應套件格式與系統相依。

## 系統相依（GUI）

Tauri v2 在 Linux 開發或執行 GUI 需要 WebKitGTK 相關系統套件：

- `webkit2gtk-4.1`
- `javascriptcoregtk-4.1`
- `libsoup-3.0`
- `gtk+-3.0`

---

## 尚未驗證的部分

- **GUI 實際啟動與操作**：目前僅驗證過測試與 sidecar JSON-lines 協定，尚未實際啟動 Linux 桌面視窗並完整操作 UI。
- **無 D-Bus／無 Secret Service 的降級行為**：尚未提供或驗證。
- **Linux 打包產出**：尚未實際產生 deb / AppImage 等 Linux 安裝檔。
