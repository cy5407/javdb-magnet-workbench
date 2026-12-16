# Windows 建置說明

本文件說明 Windows 環境下的建置驗證、打包流程與常見平台注意事項。

## 驗證與打包

先執行完整驗證腳本：

```powershell
pwsh -File scripts\verify-windows-build.ps1
```

全綠之後再執行打包腳本：

```powershell
pwsh -File scripts\build-release.ps1
```

`build-release.ps1` 的 Step 0 會先執行 `scripts/test-release-scan.ps1`（機密掃描紅測套件），失敗即中止且不產出任何 artifact。紅測之後會確認工作樹乾淨（tracked 與 untracked 都算，也拒絕 assume-unchanged／skip-worktree 標記），以確保 `release-manifest.json` 記錄的 `git rev-parse HEAD` 與產物一致；建置結束後會再驗證一次。

`-AuditOnly` / `-AuditBinary` 模式不會跑紅測（紅測本身即是透過這兩個模式呼叫打包腳本）。

`verify-windows-build.ps1` 不打包，僅執行驗證：環境齊全性檢查 → pytest / vitest / svelte-check → `cargo test --no-fail-fast --tests`（lib、bin 與 `tests/` 整合測試，不含 doc tests）→ release-scan 紅測（`powershell` 與 `pwsh` 各跑一次）→ 重建 sidecar 並以 JSON-lines 協定（`hello` / `register_magnets` / `shutdown`）實測對話。`-SkipSlow` 會略過 cargo test 與 sidecar 重建，但不會略過 release-scan 紅測。

---

## Windows 專屬注意事項

### 1. `Cargo.toml` 的 keyring 相依平台拆分

`app/src-tauri/Cargo.toml` 將 `keyring` 依目標平台拆分為獨立的 `[target.'cfg(...)'.dependencies]`（Windows 使用 `windows-native`，macOS 使用 `apple-native`，Linux 使用 `linux-native-sync-persistent` + `crypto-rust`），避免在單一平台拉入其他作業系統的後端依賴。

程式碼僅使用 `Entry::new` / `set_password` / `get_password` / `delete_credential` / `Error::NoEntry` 等 backend 無關的 API。

### 2. `binaries/` 被 gitignore，clone 下來是空的

`app/src-tauri/binaries/` 在 `.gitignore` 內，因此直接執行 Cargo 測試或 Tauri 建置時，build script 會報：
`resource path binaries/sidecar-x86_64-pc-windows-msvc.exe doesn't exist`。

sidecar 需由 `npm run sidecar:build`（PyInstaller）在建置時產生（`build-release.ps1` 與 `verify-windows-build.ps1` 皆會自動建置）。執行前需先安裝 `pip install -r requirements-sidecar.txt`（PyInstaller / curl_cffi / requests / beautifulsoup4，皆已釘版本）。

### 3. 日誌目錄（`JAVDB_LOG_DIR`）與整合測試連結參數

`app_logging.py` 的候選順序為 `%JAVDB_LOG_DIR%` → `%LOCALAPPDATA%\JavDBMagnet\logs` → console-only。`sidecar_manager.rs` 的 `sidecar_command` 會透過 `.envs(sidecar_env(&paths))` 在 spawn 子行程時顯式帶入 `JAVDB_LOG_DIR`（值為 `PathManager.log_dir`）。

守住這條接線的整合測試在 `app/src-tauri/tests/sidecar_command.rs`（`cargo test --test sidecar_command`）。由於測試建構的 mock App 會連結 `comctl32` 的 `TaskDialogIndirect`（需 Common Controls v6），`build.rs` 會透過 `cargo:rustc-link-arg-tests` 只替測試目標嵌入 v6 manifest，正式執行檔不受影響；`build_support.rs` 會檢查 `tests/` 底下是否存在測試檔案才輸出該參數，避免 Cargo 拒絕無測試目標的指令。

### 4. Smart App Control 會擋掉 cargo 的 build script

Windows 11 的「智慧型應用程式控制」（Smart App Control，SAC）逐檔查雲端信譽，會封鎖未簽章且無信譽紀錄的執行檔。cargo 每次編譯產生的 `build-script-build.exe` 可能被攔截：

```
could not execute process `...\target\release\build\icu_normalizer_data-<hash>\build-script-build`
應用程式控制原則已封鎖此檔案。 (os error 4551)
```

**判別方式**（前者為政策狀態，後者為實際封鎖事件）：

```powershell
(Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy').VerifiedAndReputablePolicyState
Get-WinEvent -LogName 'Microsoft-Windows-CodeIntegrity/Operational' -MaxEvents 20
```

`VerifiedAndReputablePolicyState` 為 `1` 代表強制執行、`2` 為評估模式、`0` 為關閉。事件 ID **3118**（Smart App Control Block）與 **3077** 會指名被擋的檔案。因為信譽是逐檔檢查，即使先前建置成功，改動依賴後產生的新執行檔仍可能被擋。

**處理方式**：SAC 沒有例外清單或白名單機制；若本機關閉 SAC（設定 → 隱私權與安全性 → Windows 安全性 → 應用程式與瀏覽器控制 → 智慧型應用程式控制），為單向操作，關閉後除非重灌 Windows 否則無法再開啟，應由機器擁有者自行決定。若不願關閉，可改在未啟用 SAC 的環境（如 CI `windows-latest` runner）建置。

### 5. Windows PowerShell 5.1 讀不懂沒有 BOM 的 UTF-8

`npm run release`／`release:test`／`release:audit` 呼叫的是 `powershell`（Windows PowerShell 5.1），而非 pwsh 7。5.1 讀取**沒有 BOM** 的腳本或用 `Get-Content` 讀檔（未指定 `-Encoding`）時，會採用系統 ANSI 編碼（繁體中文環境下為 cp950），導致中文註解與字串損毀。

規則：含非 ASCII 字元的 `.ps1` 一律存成 **UTF-8 with BOM**（`tests/test_ps1_encoding.py` 會檢查）；`Get-Content` 讀取可能含非 ASCII 的檔案時皆須加上 `-Encoding utf8`。`verify-windows-build.ps1` 會在 `powershell` 與 `pwsh` 兩個 host 各跑一次 release-scan 測試。

---

## 建置產物

`scripts\build-release.ps1` 會在 `release\`（不進 git）產生可攜式壓縮檔 `JavDBMagnet_<version>_portable.zip`、`SHA256SUMS.txt` 與 `release-manifest.json`（內含 `git_commit` 與各產物 SHA256）。詳情見 [`../development.md`](../development.md#建置與發佈)。
