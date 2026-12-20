# Function Contracts & Call Traces — Index

**Branch**: `master` · **Generated**: 2026-05-14 · **Last refreshed**: 2026-12-08 (post-Plan-A modular UI, 115/`ed2k://`, and E2E infrastructure updates) — index, inventory, call graph and punch list re-verified against source. **Scope**: every function in the production Tauri/Svelte/Rust/Python sidecar path, plus historical reference for the retired Tk GUI under `legacy/`.

This document is the **entry point** to a per-layer reference set. Each layer file documents every function with: purpose, params/returns, side effects, errors, async behavior, and the **call trace** (which functions it invokes, including cross-language bridges like `invoke()` and sidecar stdio).

---

## How to read this doc

1. Start with the **cross-layer call graph** below — it shows how a user click in the Svelte UI ends up executing a Python function inside `sidecar.exe`.
2. Drill into the relevant **layer file** for full per-function contracts.
3. The **punch list** at the bottom summarizes oddities/bugs identified during analysis — useful as a refactor checklist.

---

## Layers

| # | Layer | File | Functions documented |
|---|---|---|---|
| 1 | Rust Tauri backend | [`contracts/rust-backend.md`](contracts/rust-backend.md) | 56 `#[tauri::command]` exports (53 in `commands.rs`, 3 in `settings.rs`) + all internal helpers across runtime `.rs` files (incl. `p115_store.rs`, `download_guard.rs`, `download_store.rs`, `download_manager.rs`), debug-only `e2e_bridge.rs` (+ `examples/e2e_bridge.rs`), and build-script `build.rs` / `build_support.rs` |
| 2 | Svelte/TS frontend lib | [`contracts/frontend-lib.md`](contracts/frontend-lib.md) | every export + internal helper across `magnetUtils.ts`, `rdPriority.ts`, `rdSender.ts`, `ed2k.ts`, `qrSvg.ts`, `p115Sender.ts`, `scraper.ts`, `settingsValidation.ts`, `errText.ts`, `flashAction.ts`, `downloadTypes.ts`, `downloadUtils.ts`, `types.ts`, `main.ts` |
| 3 | `App.svelte` + Plan A UI shell | [`contracts/app-svelte.md`](contracts/app-svelte.md) | 5 primary nav views (`workspace`/`p115`/`rd`/`downloads`/`settings`) across `App.svelte` + 9 `app/src/components/*.svelte` modules |
| 4 | Sidecar runtime daemon | [`contracts/sidecar-runtime.md`](contracts/sidecar-runtime.md) | live `sidecar/sidecar.py` JSONL daemon (25 `DISPATCH` commands, 15 handshake-guarded), all helpers + command handlers + `p115.py` client |
| 5 | Sidecar build pipeline | [`contracts/sidecar.md`](contracts/sidecar.md) | `build_sidecar.py` (PyInstaller packaging). The argv-style `driver_rust` spike harness was removed in M9 Phase 8-C. |
| 6 | Python live + retired legacy | [`contracts/python-legacy.md`](contracts/python-legacy.md) | `app_logging.py`, `realdebrid.py`, `javdb_scraper.py` (live in sidecar) + retired-overview for `legacy/javdb_magnet_gui.py` |

**Coverage**: production runtime + build-time support + retired legacy references, split across the layer documents above. (Per-file source/doc line counts are not pinned here — they drift on every refactor; check the actual files when an exact number is needed.)

---

## Source inventory and split decision

Files are categorized into **5 explicit buckets** by their role in product execution. The first three buckets (production runtime, build script, legacy Python) own the contracts in this reference. The last two (spike/prototype, tests) are **NOT** product contract owners — they're either scratch space or regression references for the production contracts.

### Bucket 1 — Production runtime (contract owners)

Code that actually executes when an end-user runs `javdbmagnet.exe` and clicks something.

| Layer | Files | Doc |
|---|---|---|
| Rust Tauri backend | `app/src-tauri/src/{main.rs,lib.rs,commands.rs,cookie_store.rs,p115_store.rs,legacy_import.rs,path_manager.rs,pending.rs,secret_store.rs,settings.rs,sidecar_manager.rs}` (+ debug-only `e2e_bridge.rs`) | [`contracts/rust-backend.md`](contracts/rust-backend.md) |
| Frontend lib | `app/src/main.ts`, `app/src/lib/{magnetUtils,rdPriority,rdSender,ed2k,qrSvg,p115Sender,scraper,settingsValidation,errText,flashAction,types}.ts` | [`contracts/frontend-lib.md`](contracts/frontend-lib.md) |
| Frontend UI shell | `app/src/App.svelte`, `app/src/app.css`, `app/src/components/*.svelte` | [`contracts/app-svelte.md`](contracts/app-svelte.md) |
| Sidecar runtime daemon | `sidecar/sidecar.py`, `p115.py` | [`contracts/sidecar-runtime.md`](contracts/sidecar-runtime.md) |
| JavDB scraper library | `javdb_scraper.py` (M9; imported by sidecar daemon + tests; pure HTTP+parse, zero Tk/app_logging deps; stdlib logger `javdb_scraper` only) | [`contracts/python-legacy.md`](contracts/python-legacy.md) §`javdb_scraper.py` |
| RD client + logging helpers | `realdebrid.py`, `app_logging.py` (imported by sidecar daemon) | [`contracts/python-legacy.md`](contracts/python-legacy.md) |
| RD outcome log | `rd_outcome_log.py` (imported by sidecar daemon; appends `rd_outcomes.jsonl` next to `debug.log`) | [`contracts/sidecar-runtime.md`](contracts/sidecar-runtime.md) §1 + [`contracts/python-legacy.md`](contracts/python-legacy.md) §3 |

### Bucket 2 — Build scripts (contract owners, build-time only)

Code that runs at build/packaging time, not at user runtime. Contracts matter because changing them affects what ships.

| Layer | Files | Doc |
|---|---|---|
| Rust build script | `app/src-tauri/build.rs`, `app/src-tauri/build_support.rs` (`has_integration_tests`; also compiled into the lib unit tests via `#[path]` in `lib.rs`) | Documented in [`rust-backend.md`](contracts/rust-backend.md) |
| Sidecar packaging | `spikes/pyinstaller_sidecar/build_sidecar.py` | [`contracts/sidecar.md`](contracts/sidecar.md) |
| Frontend config | `app/vite.config.ts`, `app/svelte.config.js`, `app/src/vite-env.d.ts` | Noted in [`frontend-lib.md`](contracts/frontend-lib.md); no business logic |
| Release pipeline | `scripts/build-release.ps1` (+ `scripts/release-scan-allowlist.txt`, the only path excluded from its source-secret scan), `scripts/test-release-scan.ps1` (executable Red tests for that scan), `scripts/verify-windows-build.ps1` (Windows pre/post-build gate; does not package) | Self-documenting; sequenced in the README of [`contracts/sidecar.md`](contracts/sidecar.md) |
| Outcome-log analysis | `scripts/rd_log_report.py` | Offline only — never imported by the app. This is where the *hypotheses* live: it carries its own copy of the prefix list and resolution regex so alternative rules can be scored against existing logs without a format change. Divergence from `rdPriority.ts` is the intended use, not a defect. |

### Bucket 3 — Retired Python (historical reference only)

Pre-Tauri implementation, fully **retired in M9**. Kept in the repo under `legacy/` so future readers can study the original Tk UX, but no longer bundled into `sidecar.exe` and not imported by any production module.

| Files | Doc |
|---|---|
| `legacy/javdb_magnet_gui.py` (moved from root in M9 Phase 5-B; pre-Tauri Tk desktop app; only `create_session`/`fetch_magnets`/`parse_size_gb`/`parse_file_count` ever mattered to the sidecar and those four have been promoted to `javdb_scraper.py`) | [`contracts/python-legacy.md`](contracts/python-legacy.md) §`legacy/javdb_magnet_gui.py` (overview) |
| `legacy/_legacy_env.py` (`load_env` `.env` parser moved out of `realdebrid.py` for F-06; only caller is `legacy/javdb_magnet_gui.py`, guarded by `tests/test_legacy_env.py`), `legacy/__init__.py` (package docstring: do not import `legacy.*` from production) | — |

**Removed in M9**:
- `javdb_magnet.py` — standalone CLI scraper, never imported by anything; deleted in Phase 2 (M9 phase commits were later squashed into `31a54ca`)
- `build.py` — legacy Tk PyInstaller build script, replaced by `scripts/build-release.ps1` + `spikes/pyinstaller_sidecar/build_sidecar.py`; deleted in Phase 2

**Note**: `app_logging.py` and `realdebrid.py` were originally listed in this bucket as "legacy", but they remain **live** in the sidecar runtime and are now classified under Bucket 1.

### Bucket 4 — Spike / prototype (NOT contract owners)

Exploratory code from earlier milestones. Useful for understanding how decisions were reached, but **not authoritative** for the live runtime. The `pyinstaller_sidecar` spike is the one exception — its `build_sidecar.py` is actively used (see Bucket 2), while the rest is reference material only.

| Path | Status | Notes |
|---|---|---|
| `spikes/pyinstaller_sidecar/driver_rust/` | **Removed in M9 (Phase 8-C)** | Argv-style spike harness from the M3 era (`<exe> fetch-javdb <url>`). Incompatible with the live JSONL daemon protocol and could not smoke-test the M9 sidecar; deleted to stop misleading future debugging. The live protocol contract is in [`sidecar-runtime.md`](contracts/sidecar-runtime.md). |
| `spikes/python_sidecar_protocol/` | **Removed** | Original spike `sidecar.py`, `driver_rust/`, and notes were removed after M9; the live runtime is `sidecar/sidecar.py`. |
| `spikes/rust_fetch_javdb/`, `spikes/rquest_fetch_javdb/` | **Removed** | Native Rust JavDB-fetch experiments closed as not viable (reqwest TLS fingerprint blocked by Cloudflare; rquest Windows build chain issue). |

**Rule for refactors**: when changing sidecar protocol behavior, update `sidecar/sidecar.py` + `sidecar-runtime.md` + the relevant Rust caller. Do NOT treat the spike driver as authoritative.

### Bucket 5 — Tests (NOT contract owners; regression references)

Tests assert behavior; they do not define it. Treat them as guardrails for the contracts in Buckets 1–3.

| Path | Role |
|---|---|
| `tests/test_core_logic.py` | 41 unit tests over `pick_files` (4 strategies), `_extract_code`, `_filename_matches_code` (from `realdebrid.RealDebrid`), `parse_size_gb`, `parse_file_count` (from `javdb_scraper`), plus 2 `TestCiDependencySync` tests pinning `sonarcloud.yml` to the requirements files (43 total). **This is the regression bar** any Rust/JS port of the Python core must clear. |
| `tests/test_*.py` (other 13 files) | Sidecar protocol/settings (`test_sidecar_protocol.py`, `test_sidecar_settings.py`), scraper fetch, RD request/logging, `app_logging`, RD outcome log (+ e2e) and `scripts/rd_log_report.py`, legacy `.env` parser, `.ps1` encoding, third-party notices, wiki-citation checker. |
| `app/src/lib/*.test.ts`, `app/src/App.test.ts` | Vitest specs over the frontend lib modules (incl. `mainEntry.test.ts` for `main.ts`) and `App.svelte` component flows with a mocked `invoke`. Document the "happy path" + edge cases each helper is contracted to handle. |
| `app/e2e/*.spec.ts`, `tests/e2e/mock_upstream.py`, `app/src-tauri/examples/e2e_bridge.rs` | Playwright E2E suite driving the real Vite/Svelte 5 UI against the `#[cfg(debug_assertions)]` `e2e_bridge`, live Python sidecar, sandboxed OS Keyring (`JavDBMagnet-E2E-*`), and loopback-only local mock upstream server. |
| `app/src-tauri/src/**/#[cfg(test)] mod tests`, `app/src-tauri/tests/sidecar_command.rs` | Rust unit tests inside each backend module, plus one integration test that builds the real sidecar `Command` on tauri's `MockRuntime` without spawning. Several modules duplicate a `temp_dir()` helper (see punch list). |

### Out of analysis scope

| Path | Why excluded |
|---|---|
| `build/`, `dist/`, `dist.7z`, `*.spec`, `__pycache__/`, `target/`, `node_modules/` | Generated artifacts / package caches. |
| `release/`, `JavDBMagnet.spec` | Build output. |
| `cookies.txt`, `pending_torrents.json`, `.env`, `magnet.txt`, `logs/` | Runtime user data, not source. |
| `javdbmagnet.exe`, `sidecar.exe` (repo root) | Committed release binaries. |
| `vendor/wayland-scanner-0.31.10/` | Patched third-party crate wired in via `[patch.crates-io]` in `app/src-tauri/Cargo.toml`; not project logic. |

### Why split this way

Work was split by **execution boundary**: each bucket owns code with a homogeneous trust + lifecycle posture. Bucket 1 ships and runs at user-time; Bucket 2 runs at build-time; Bucket 3 is archival only (the live sidecar imports were reclassified into Bucket 1); Bucket 4 is scratch space; Bucket 5 is verification. Keeping the boundaries explicit prevents an agent (or a future refactor) from accidentally treating a spike driver or a test fixture as the source of truth for live behavior.

---

## Architectural shape (one-paragraph)

The app is a **3-tier Windows desktop application**: a Svelte 5 single-page UI (`App.svelte` + 9 `components/*.svelte` views + `lib/*.ts` modules) talks to a Rust Tauri backend (56 `#[tauri::command]` exports + debug-only `e2e_bridge.rs`) via `invoke()`; the Rust backend spawns and owns a long-running **PyInstaller-bundled Python sidecar** process (`sidecar.exe`) that performs all JavDB scraping, Real-Debrid REST traffic, and 115 QR login / `ed2k://` offline submission. Tauri events (`download://state`, `download://progress`) are emitted by `DownloadManager` and subscribed in `App.svelte` via `listen(...)`; progress for batch scrape / RD / 115 operations is driven by **JS-side callbacks** (`onProgress`) that the lib helpers call after each per-item/per-chunk `invoke()` returns. Cancellation is via `AbortSignal` checked at iteration boundaries (in-flight `invoke`s always complete). The sidecar contract is **process-based stdio JSON** (one request line in, one response line out).

---

## Cross-layer call graph

The eight user-visible flows, from UI click down to Python execution. File:line links point into the per-layer docs.

### Flow 1 — App boot

```
main.rs::main                                    (app/src-tauri/src/main.rs:4)
└── lib.rs::run                                  (app/src-tauri/src/lib.rs:422)
    └── Builder::default()
        ├── .plugin(store / shell / clipboard-manager / dialog)
        ├── .setup(|app| ...)
        │   ├── PathManager::new + ensure_dirs   (app/src-tauri/src/path_manager.rs)
        │   ├── load_handshake_inputs            (lib.rs:59)
        │   │   ├── load_cookies → migrate_cookies_from_file (cookies.txt → keyring)
        │   │   │                  else cookie_store::get_cookies
        │   │   ├── p115_store::get_p115_cookies (degrades to None on keyring failure)
        │   │   ├── read <data_dir>/settings.json
        │   │   ├── secret_store::get_rd_token, else migrate_legacy_token
        │   │   └── commands::blank_rd_api_token(settings) — handshake never carries rd.api_token
        │   ├── block_on(SidecarManager::spawn_and_handshake)  (lib.rs:444) ⚠ blocks setup
        │   │   │                                (app/src-tauri/src/sidecar_manager.rs)
        │   │   ├── sidecar_command → app.shell().sidecar("sidecar") + JAVDB_LOG_DIR env (debug E2E: live Python via JAVDB_E2E_PYTHON + JAVDB_E2E_SIDECAR_SCRIPT)
        │   │   ├── spawn child; async_runtime::spawn(stdout line reader → oneshot)
        │   │   ├── request("hello", { protocol_version: 1 })
        │   │   └── request("handshake", { cookies, rd_token, p115_cookies, settings, paths })
        │   └── app.manage(PathManager) / app.manage(PendingStore) / app.manage(SidecarManager)
        └── .invoke_handler(generate_handler![...56 commands])
        ↓ webview opens, App.svelte mounts
App.svelte::onMount                              (app/src/App.svelte:339)
├── invoke('get_paths')              → settings::get_paths
├── loadAndApplySettings
│   └── invoke('read_settings')      → settings::read_settings
├── invoke('rd_has_token')           → commands::rd_has_token
├── invoke('p115_has_cookies')       → commands::p115_has_cookies (App.svelte:365)
├── reloadPendingSilently
│   └── invoke('pending_list')       → commands::pending_list
├── invoke('get_legacy_default_dir') → commands::get_legacy_default_dir
└── refreshCookiesStatus
    └── invoke('migrate_cookies_now') → commands::migrate_cookies_now
        (on error: invoke('get_cookies_status') → commands::get_cookies_status)
```

### Flow 2 — Scrape JavDB URLs

```
App.svelte::startScrape (click "開始擷取")       (app/src/App.svelte)
├── invoke('forget_magnets', { handleIds: staleIds }) — release replaced web-group handles
└── lib/scraper.ts::scrapeBatch                  (app/src/lib/scraper.ts)
    │   AIMD concurrent worker pool (default 16 workers, dynamic 60-180ms stagger scaling down to 10-30ms
    │   on sustained success, shared 403/429/503 cooldown honoring server Retry-After up to 60s,
    │   epoch-coalesced concurrency halving, abort-aware sleep, 429/503 retry, no 403 retry,
    │   sustained 3x consecutive-403 Cloudflare circuit breaker)
    └── concurrently per url via selectFetchCommand(url) (scraper.ts:246):
        ├── isAllowedSehuatangUrl(url) == false:
        │   └── invoke('fetch_javdb', { url, batchId }) → commands::fetch_javdb (commands.rs:48)
        │       └── SidecarManager::request          (sidecar_manager.rs:341)
        │           ├── briefly lock mutex → write JSON line to stdin + register oneshot by request_id
        │           └── await request_id-matched oneshot response without holding mutex
        │           ↓ over the pipe to sidecar.exe
        │           PyInstaller bundle entry:
        │               sidecar/sidecar.py::run_daemon (isolated javdb_executor max_workers=24 + rd_executor max_workers=12)
        │               └── cmd_fetch_javdb          (contracts/sidecar-runtime.md)
        │                   ├── state.javdb_pool (JavDBSessionPool max_size=24 keep-alive reuse; evict on 403/error)
        │                   ├── javdb_scraper::fetch_magnets (curl_cffi Chrome-124 + _decode_html_response + sectioned parse_javdb_html)
        │                   └── intern full magnets under state.lock → handle_id + redacted magnet
        ├── isAllowedSehuatangUrl(url) == true:
        │   └── invoke('fetch_sehuatang', { url, batchId }) → commands::fetch_sehuatang (commands.rs:74)
        │       └── SidecarManager::request → sidecar/sidecar.py::run_daemon (javdb_executor)
        │           └── cmd_fetch_sehuatang          (contracts/sidecar-runtime.md)
        │               ├── state.sehuatang_pool (isolated JavDBSessionPool, sehuatang_cookies)
        │               ├── sehuatang_scraper::fetch_sehuatang_magnets (curl_cffi Chrome-124 + parse_sehuatang_html)
        │               └── intern full magnets under state.lock → handle_id + redacted magnet
        ├── onProgress({ index, done, total, group })
        └── App.svelte: 50ms batched flush (flushScrapeEvents) → per-group WeakMap cache (groupProcessedCacheMap) + O(1) selection sync
```

`batchId` is stable across every URL and rate-limit retry in one `scrapeBatch` call, then
changes for the next call. The sidecar uses it to keep first-occurrence metadata within the
currently visible batch while allowing a shared manual/web handle to be reattributed after
`startScrape` replaces the old web groups.

### Flow 3 — Send batch to Real-Debrid

```
App.svelte::sendSelectedToRd (click "送出已勾選") (app/src/App.svelte:1021)
├── rdSendTriage ($derived) → lib/rdPriority.ts::summarizeRdLikelihood — LOCAL triage, no IPC.
│   RD removed /torrents/instantAvailability in 2024, so the "will this hit
│   cache?" question is answered by heuristics on the row's own metadata.
│   low > 0 → confirmation panel first (全部送出 / 只送高機率 / 取消 → confirmSend);
│   low == 0 → straight through. Either way the send itself is runSendBatch.
└── runSendBatch                                 (app/src/App.svelte)
    └── lib/rdSender.ts::sendBatch               (app/src/lib/rdSender.ts, concurrency=6, rd_rate_limited cooldown)
        └── concurrently per item:
            ├── invoke('rd_send_magnet', { handleId, options: { strategy, min_size_mb, cache_wait, code, size_label } })
            │   → commands::rd_send_magnet       (commands.rs:536)
            │     └── SidecarManager::request("rd_send_magnet", ...)
            │         ↓ sidecar.exe (rd_executor max_workers=12)
            │         sidecar.py::cmd_rd_send_magnet (state.lock snapshot + RealDebridSessionPool)
            │         └── realdebrid.RealDebrid.process_magnet (_RdRateLimiter 2.0 req/s, burst=2 + 0.4/0.8/1.5/2.5s polls)
            │             ├── add_magnet (POST /torrents/addMagnet)
            │             ├── poll torrent_info until cache_wait deadline
            │             ├── on waiting_files_selection → _select_files_during_wait
            │             │   └── pick_files (smart | video | largest | all)
            │             │       └── _extract_code / _filename_matches_code
            │             │   └── select_files (5xx bounded retry: 3x, 1/2/4s; on exhausted → on_bad_torrent + delete_torrent + rebuild once)
            │             └── downloaded → _collect_links → { status: "completed", links }
            │                 else → _build_pending_result → { status: "pending", ... }
            │         └── rd_outcome_log.log_send
            │     └── if completed → best-effort DownloadManager::ingest_rd_links → download_queue.json + emit("download://state")
            │     └── if pending → spawn_blocking → PendingStore::add (unique .tmp + mutex cache)
            └── onProgress({ index, total, item })
```

### Flow 4 — Retry pending queue

```
App.svelte::retryAllPending  (~90 lines)         (app/src/App.svelte)
└── lib/rdSender.ts::retryPending                (app/src/lib/rdSender.ts, concurrency=6)
    └── concurrently per pending entry:
        ├── invoke('rd_check_pending', { torrentId, strategy }) → commands::rd_check_pending (commands.rs:611)
        │   ├── SidecarManager::request("rd_check_pending", ...)
        │   │   ↓ sidecar.exe (rd_executor max_workers=12)
        │   │   sidecar.py::cmd_rd_check_pending (state.lock snapshot + RealDebridSessionPool)
        │   │   └── realdebrid.RealDebrid.check_torrent (select_files 5xx retries; no delete_torrent; rd_select_files_failed blacklists id)
        │   │   → { status: "completed" | "pending" | "missing" }
        │   └── Rust persists via spawn_blocking:
        │       completed → PendingStore::get_code → best-effort DownloadManager::ingest_rd_links → download_queue.json + emit("download://state") → PendingStore::remove;
        │       missing → PendingStore::remove;
        │       pending → PendingStore::update_status
        └── onProgress({ index, total, torrent_id, entry, result })
↑ back to App.svelte:
  - per-event reconciliation via lib/rdSender.ts::applyRetryEventToProgressRows
```

### Flow 4b — Local Streaming Download (`DownloadsView`)

```
RD Completed (rd_send_magnet / rd_check_pending)
└── DownloadManager::ingest_rd_links               (download_manager.rs)
    └── DownloadStore::upsert_items                (download_store.rs → download_queue.json)
        └── emit("download://state", { reason: "enqueued" })
            ↓ App.svelte listen("download://state") → DownloadsView.svelte
User clicks Start / Start All in DownloadsView.svelte
└── invoke("download_start" | "download_start_all")
    └── DownloadManager::start_task / start_all    (tokio::sync::Semaphore, 1..=5)
        └── reqwest HTTP stream (Range / If-Range, .part file, rename_with_retry)
            ├── 250ms ticker → emit("download://progress") → applyProgressEvent
            └── completion / error / disk_full_circuit_break → emit("download://state")
```

### Flow 5 — Quick Paste (`magnet:` / `ed2k://` / JavDB URLs)

```
App.svelte::handleQuickPasteSubmit               (app/src/App.svelte:531)
├── lib/scraper.ts::parseUrlBatch → appends valid JavDB URLs to urlBatch
├── lib/ed2k.ts::parseMixedLinks → splits magnet: / valid ed2k:// (UTF-8 <=4096B) / invalidEd2k
│   └── all-invalid guard: keeps modal open with quickPasteError when 0 items imported/deduped & invalidTotal > 0
├── registerMagnetsIntoGroups                    (app/src/App.svelte:439)
│   └── invoke('register_magnets', { magnets }) → commands::register_magnets → sidecar.py::cmd_register_magnets
│       └── synthesize ScrapedGroup with url = `manual://${Date.now()}-${++manualGroupSeq}`
│           ↑ sentinel recognized everywhere through lib/magnetUtils.ts::isManualGroup
└── registerEd2kLinks                            (app/src/App.svelte:503)
    └── invoke('p115_register_ed2k', { links }) → commands::p115_register_ed2k → sidecar.py::cmd_p115_register_ed2k
```

### Flow 6 — Save settings

```
App.svelte::saveSettings                         (app/src/App.svelte:1560)
├── settingsValid ($derived over lib/settingsValidation.ts::validateSettingsDraft → Record<field, error>)
├── invoke('write_settings', { settings })       → settings::write_settings
│   └── tauri-plugin-store → <data_dir>/settings.json (%APPDATA%\JavDBMagnet on Windows)
└── invoke('update_sidecar_settings', { settings }) → commands::update_sidecar_settings
                                                   └── SidecarManager::request("update_settings", ...)
   ⚠ Rust does NOT chain these — frontend must call both. (See punch list.) The one
     Rust-side update_settings push is the legacy .env import (Flow 7).
```

### Flow 7 — Legacy import (.env / cookies.txt / pending_torrents.json)

```
App.svelte::applyLegacyImportConfirmed (settings panel) (app/src/App.svelte:1608)
└── invoke('apply_legacy_import', { sourceDir })
    → commands::apply_legacy_import              (app/src-tauri/src/commands.rs:685)
      ├── validate_legacy_source (non-empty dir, not the data dir)
      ├── legacy_import::preview                 (app/src-tauri/src/legacy_import.rs)
      ├── import_env_block → read_legacy_env (spawn_blocking) → legacy_import::parse_env
      │   ├── RD_API_TOKEN → secret_store::set_rd_token + sidecar rd_set_token
      │   │                  (sidecar: token change → _close_rd_session)
      │   └── settings patch → import_env_settings_patch (merge_and_clamp_settings_value) → tauri-plugin-store settings.json
      │       └── on save: push_imported_settings → sidecar update_settings
      │           (settings_push_body re-blanks rd.api_token; failure → report.warnings)
      ├── import_cookies_block → copy cookies.txt into data dir (restart warning)
      └── import_pending_block_with_store → legacy_import::merge_legacy_pending → PendingStore::modify_and_save
↑ back to App.svelte: env_imported → loadAndApplySettings; if the settings editor is open,
  settingsDraft = freshSettingsDraft(updated)
```

### Flow 8 — RD token test / save / clear (settings panel)

```
App.svelte::rdTestToken (click "測試連線")        (app/src/App.svelte:898)
└── invoke('rd_test_token', { token })           → commands::rd_test_token (commands.rs:342)
    └── rd_test_token_with                       (commands.rs:357)
        ├── check_candidate_token                (commands.rs:329)
        │   "" → Err("rd_no_token"); fails secret_store::is_valid_rd_token
        │   → Err("rd_token_format_invalid")  — returned before any sidecar RPC
        └── SidecarManager::request("rd_user", { token })
            ↓ sidecar.exe
            sidecar.py::cmd_rd_user — same format gate again (code rd_token_format_invalid,
            │                         before any HTTP), then
            └── _rd_client(token_override).user() → GET /user
↑ errors render via lib/rdSender.ts::rdErrorMessage(code)

App.svelte::rdSaveToken                          (app/src/App.svelte:914)
└── invoke('rd_save_token') → is_valid_rd_token → secret_store::set_rd_token
    → sidecar rd_set_token (token changed → _close_rd_session); then invoke('rd_check_user')
App.svelte::rdClearToken                         (app/src/App.svelte:996)
└── invoke('rd_clear_token') → secret_store::delete_rd_token
    → sidecar rd_set_token { token: null } → _close_rd_session
```

### Flow 9 — 115 Cloud Offline (`QR login`, `ed2k://` submit, `task_list`)

```
SettingsView / App.svelte::startP115QrLogin      (app/src/App.svelte:1528)
├── invoke('p115_qr_start') → sidecar p115_qr_start → lib/qrSvg.ts::encodeQrSvgData (inline CSP-safe <svg>)
├── poll invoke('p115_qr_poll') until status === 'confirmed'
└── invoke('p115_qr_complete', { uid, app }) → sidecar p115_qr_exchange → p115_store::set_p115_cookies → sidecar p115_set_cookies
    (App.svelte always syncs p115HasCookies/uidMasked/circuitBreak even if controller aborted mid-RPC)

P115View / App.svelte::sendSelectedToP115        (app/src/App.svelte:1785)
└── lib/p115Sender.ts::sendP115OfflineBatch      (concurrency=1, <=20 per chunk, 2000-3500ms jitter)
    └── invoke('p115_add_offline', { handleIds, wpPathId }) → commands::p115_add_offline → sidecar cmd_p115_add_offline
        └── p115.py::P115Client.add_offline_urls
            ├── auth_required=True: HTTP 3xx → p115_auth_expired (_close_p115_session + 0-retry circuit break)
            └── top-level errcode=10008 → already_exists results (circuit_break: None)

P115View / App.svelte::loadP115Tasks             (app/src/App.svelte:1892)
└── invoke('p115_task_list', { page }) → sidecar cmd_p115_task_list → p115.py::P115Client.task_list
```

---

## Bridge surfaces

### Tauri command surface (Rust ↔ JS)

56 `#[tauri::command]` exports (53 in `commands.rs`, 3 in `settings.rs`) registered in [`lib.rs::run`](contracts/rust-backend.md). See [rust-backend.md](contracts/rust-backend.md) for the full table.

### Sidecar command surface (Rust ↔ Python via stdio JSON)

Per the live Rust caller, the sidecar accepts a JSON line `{ "cmd": "...", "request_id": "...", ...command_fields }` and replies with `{ "ok": bool, "request_id": "...", ... }`. See [`contracts/sidecar-runtime.md`](contracts/sidecar-runtime.md) for full per-command contracts.

- `hello`, `handshake`, `ping`
- `fetch_javdb`
- `resolve_magnet`, `resolve_magnets`, `forget_magnets`, `register_magnets`
- `update_settings`, `set_cookies`, `cancel`, `shutdown`
- `rd_user`, `rd_set_token`
- `rd_send_magnet`
- `rd_check_pending`
- `p115_qr_start`, `p115_qr_poll`, `p115_qr_exchange`, `p115_set_cookies`, `p115_check_session`, `p115_register_ed2k`, `p115_forget_ed2k`, `p115_add_offline`, `p115_task_list`

The Rust side sends every command above except `cancel` and `shutdown`, which the sidecar accepts but no Rust caller issues. [`contracts/sidecar.md`](contracts/sidecar.md) covers only the PyInstaller build; the argv-style spike driver it used to describe was deleted in M9 Phase 8-C.

### Event surface (Tauri events)

Rust emits `download://state` and `download://progress` from `DownloadManager`, subscribed via `listen(...)` in `App.svelte` for `DownloadsView`. Batch scrape, RD, and 115 operations do not use Tauri events; their progress is driven by JS-side `onProgress` callbacks.

---

## Module dependency graph

```
Rust backend (app/src-tauri/src/):
  main.rs ─→ lib.rs ─→ {commands, cookie_store, p115_store, sidecar_manager, settings,
                        secret_store, path_manager, pending, legacy_import,
                        e2e_bridge (#[cfg(debug_assertions)])}
  commands.rs  ─→ {sidecar_manager, pending, settings, secret_store, cookie_store,
                   p115_store, legacy_import, path_manager,
                   lib::{STORE_FILE, migrate_cookies_from_file}}
  legacy_import.rs ─→ {pending}
  settings.rs ─→ {path_manager, sidecar_manager::{MIN,MAX}_RD_CACHE_WAIT_SECS, lib::STORE_FILE}
  cookie_store.rs, p115_store.rs ─→ secret_store::keyring_service() ─→ (keyring)
  secret_store.rs ─→ (keyring)
  sidecar_manager.rs ─→ (tauri_plugin_shell sidecar Command / debug E2E Python, tokio mpsc)

Frontend (app/src/):
  main.ts ─→ App.svelte
  App.svelte ─→ {components/*,
                 lib/{scraper,rdSender,p115Sender,ed2k,qrSvg,magnetUtils,rdPriority,
                      settingsValidation,errText,flashAction,types},
                 @tauri-apps/api/core::invoke}
  components/SettingsView.svelte ─→ @tauri-apps/plugin-shell::open
  lib/{scraper,rdSender,p115Sender} ─→ {lib/errText, lib/types, @tauri-apps/api/core::invoke}
  lib/{settingsValidation,rdPriority} ─→ lib/types only
  lib/{ed2k,qrSvg,errText,types} ─→ (leaf, zero internal imports)
  lib/flashAction ─→ svelte/reactivity
  lib/magnetUtils ─→ lib/rdPriority ─→ lib/types
  ↑ 2026-08-01: the lib layer is no longer entirely flat. magnetUtils imports
    rdPriority (isHdRow / pickRdCandidate) so "HD" and the RD-cache heuristic
    have ONE definition. rdPriority must stay a leaf — that is why its
    same-date tie-break is an injected comparator instead of a parseSizeGb
    import, which would close a cycle. Apart from scraper/rdSender/p115Sender importing
    errText, every other lib module is still a leaf.

Sidecar (PyInstaller bundle, runtime):
  sidecar/sidecar.py ─→ {app_logging::setup_logging (in main),
                         realdebrid::{RealDebrid, RealDebridError, RealDebridSessionPool,
                                      _RdRateLimiter, _is_loopback_http_url} (lazy local import),
                         p115,
                         rd_outcome_log,
                         javdb_scraper::{JavDBSessionPool, create_session,
                                         fetch_magnets, parse_size_gb}}
  realdebrid.py, p115.py ─→ app_logging::get_logger
  ↑ M9 Phase 5-A: javdb_scraper.py provides the four pure HTTP/parse helpers
    extracted from the retired javdb_magnet_gui.py. The sidecar bundle no
    longer pulls in Tk/tkinter/ttk/messagebox/DPI helpers (-3.02 MiB).

Retired (M9 Phase 5-B; lives under legacy/ for historical reference):
  legacy/javdb_magnet_gui.py — pre-Tauri Tk desktop app; no production importer.
                               Only `tests/test_app_logging.py` still touches it
                               via importlib (lazy-logging contract guard).
```

---

## Punch list — findings flagged during analysis

Refactor-relevant oddities consolidated by layer.

### Rust backend (`rust-backend.md` "Notable Findings")

- ~~**`forget_magnets` skips the `ok` check**~~ **RESOLVED M9 Phase 0-A**: updated `commands.rs` to call `ensure_ok(&resp)?` (now inside `parse_forget_magnets_response`). [`commands.rs:147`](../../app/src-tauri/src/commands.rs#L147)
- **No Rust-side log file.** Sidecar stderr is dropped on the floor ([`sidecar_manager.rs:303`](../../app/src-tauri/src/sidecar_manager.rs#L303)); the sidecar writes its own `debug.log` via `app_logging` (Rust forwards `JAVDB_LOG_DIR`). Rust's only diagnostics are six `eprintln!` calls in `lib.rs` (cookie handshake/migration + legacy-token migration, [`lib.rs:93`](../../app/src-tauri/src/lib.rs#L93)–[`195`](../../app/src-tauri/src/lib.rs#L195)), invisible from the windows-subsystem release exe.
- ~~**`SidecarManager` has no `Drop`**~~ — `SidecarInner` now implements `Drop` (kills the child) ([`sidecar_manager.rs:124`](../../app/src-tauri/src/sidecar_manager.rs#L124)). **Still no respawn-on-crash**: any timeout / closed stdout / parse error / `request_id` mismatch calls `mark_dead`, and every later `request()` fails with `sidecar is dead: …` until the user restarts the app.
- **`block_on` during `.setup`** for the sidecar handshake. Any sidecar slowness delays window open. [`lib.rs:444`](../../app/src-tauri/src/lib.rs#L444)
- ~~**`STORE_FILE` is defined twice**~~ **RESOLVED**: consolidated into `pub(crate) const STORE_FILE` at [`lib.rs:28`](../../app/src-tauri/src/lib.rs#L28) (imported by `commands.rs` and `settings.rs`). Same duplication remains for `pending_torrents.json` (`pending.rs` `FILE_NAME`, `legacy_import.rs` `LEGACY_PENDING_FILE`) and `cookies.txt` (`lib.rs` literal, `commands.rs` `COOKIES_FILE_NAME`, `legacy_import.rs` `LEGACY_COOKIES_FILE`).
- **`update_sidecar_settings` is not chained from `write_settings`** — frontend must call both. Silent footgun if a future caller only calls one. (The legacy `.env` import is the exception: `push_imported_settings` sends `update_settings` from Rust after saving.)
- **`rd_has_token` is gratuitously `async`** — no `await`, no `State<'_, _>`; it only calls the synchronous `secret_store::get_rd_token`.
- **`_err_code` has a leading underscore despite being used** — called by `ensure_ok` (which most commands go through) and directly by `import_rd_token` and `settings_push_warning`. Style inconsistency.
- **Duplicated `temp_dir` test helpers** — `pending.rs`, `legacy_import.rs`, and two separate copies in `commands.rs` (`tests_m7b`, `tests_cookies_e2e`), plus the `temp_data_dir` variant in `lib.rs`.
- **Tests at [`legacy_import.rs:469`](../../app/src-tauri/src/legacy_import.rs#L469)** (also lines 553, 655) build the key as `["RD_API", "TOKEN"].join("_")` to keep the token-assignment line from appearing verbatim in test fixtures (audit hygiene). The parser itself still matches the literal `"RD_API_TOKEN"` at line 151.

### Frontend lib (`frontend-lib.md`)

- ~~**`sortRows(column="code")` actually sorts by `name`**~~ **RESOLVED M9 Phase 3**: `"code"` removed from `SortColumn` union type. [`magnetUtils.ts`](../../app/src/lib/magnetUtils.ts)

### App.svelte (`app-svelte.md` "Refactor hotspots")

- **`retryAllPending` (~90 lines)** — mixes iteration/accumulators, post-loop disk refresh, and a multi-fragment clipboard summary. ~~Duplicates the `for (i; i<rdSendProgress.length; i++)` reconciliation loop body across `completed` and `missing` branches.~~ **RESOLVED**: both branches now call `applyRetryEventToProgressRows` ([`rdSender.ts:270`](../../app/src/lib/rdSender.ts#L270)).
- **Status-message state is fragmented across 8+ variables** (`statusMessage`, `pingMessage`, `rdMessage`, `registerStatus`, `pendingMessage`, `cookiesError`+`cookiesMessage`, `settingsMessage`+`settingsMessageKind`, `legacyError`) in two competing shapes (plain string vs `{kind, text}`). Section rendering is inconsistent and hard to extract.
- **`registerPastedMagnets` (~106 lines)** — packs parse / error-heuristic / invoke / cross-group dedupe / synthetic-group construction inline. ~~The `url.startsWith('manual://')` sentinel is **also** load-bearing in `buildVisibleSendItems`~~ **RESOLVED** for the sentinel: every check now goes through `isManualGroup` ([`magnetUtils.ts:50`](../../app/src/lib/magnetUtils.ts#L50)) and `buildVisibleSendItems` no longer exists. The function length and synthetic-group construction (`buildSyntheticPasteGroup()`) remain open.

### Sidecar runtime (`sidecar-runtime.md`)

- ~~**`cmd_forget_magnets` ignores `handle_ids`**~~ **RESOLVED M9 Phase 0-B**: updated `cmd_forget_magnets` in `sidecar.py` to support optional `handle_ids` subset deletion, reverse index cleanup, and element type validation. [`sidecar.py:720`](../../sidecar/sidecar.py#L720)
- **`cmd_cancel` is an acknowledgement only** — it cannot interrupt in-flight JavDB or RD work because `run_daemon` (dual-pool concurrent daemon loop with `javdb_executor` and `rd_executor`) drains all in-flight `_CONCURRENT_COMMANDS` futures via `_drain_in_flight()` before dispatching barrier commands like `cancel`. User-visible cancellation is batch-boundary cancellation in JS (`AbortSignal`), not Python-level cancellation; no Rust caller sends `cancel` at all. [`sidecar.py:1035`](../../sidecar/sidecar.py#L1035)
- **`main` accepts `--daemon` but always runs daemon mode** — harmless now, but the CLI shape implies a mode switch that no longer exists. [`sidecar.py:2193`](../../sidecar/sidecar.py#L2193)

### Sidecar build/driver (`sidecar.md`)

- ~~**Stale constants in `driver_rust`** — `SIDECAR_NAME = "sidecar.exe"` and the path walker probes `dist/<SIDECAR_NAME>`, but `build_sidecar.py` (post-M3) writes `sidecar-x86_64-pc-windows-msvc.exe` to `app/src-tauri/binaries/`. Auto-discovery is therefore broken in-tree; the driver only works via `SIDECAR_EXE` env var or a manual rename. Drift not flagged anywhere.~~ **RESOLVED M9 Phase 8-C**: entire `driver_rust/` deleted; not replaced (CI smoke-testing of `sidecar.exe` is a separate future workitem).
- **`clean()` is broader than its name suggests** — it wipes the entire `app/src-tauri/binaries/` directory, not just the sidecar artifact. Safe today; latent footgun.

### Python legacy (`python-legacy.md`)

- ~~**`javdb_magnet.py` is orphan/dead code** in the repo — no importer.~~ **RESOLVED M9 Phase 2** (squashed into `31a54ca`): file deleted.
- ~~**~1,300 lines of widget code in `javdb_magnet_gui.py`** is bundled into `sidecar.exe` but never executed at runtime. Only `create_session` and `fetch_magnets` are imported by the sidecar entry. Removing the widget classes (or splitting the file) would shrink the .exe and remove confusion.~~ **RESOLVED M9 Phase 5-A/5-B**: four pure HTTP/parse helpers extracted to `javdb_scraper.py` (squashed into `31a54ca`); sidecar bundle no longer pulls in Tk (-3.02 MiB). The full Tk source moved to `legacy/javdb_magnet_gui.py` (squashed into `31a54ca`) and is no longer in the bundle.
- **The behavioral contract the port must preserve** is captured in `tests/test_core_logic.py` — unit tests over `parse_size_gb`, `parse_file_count` (now imported from `javdb_scraper`), `_extract_code`, `_filename_matches_code`, and `pick_files`'s 4 strategies (from `realdebrid.RealDebrid`). Treat these as the regression bar for any Rust/JS reimplementation.

---

## How to keep this current

When refactoring:

1. If a function moves, update its file:line in the matching layer doc.
2. If an `invoke()` command is added/removed/renamed, update both the Rust layer (command list) and the JS layer (call sites), plus the cross-layer flow that uses it.
3. If a sidecar command changes shape, update `sidecar-runtime.md` AND the relevant Rust caller in `rust-backend.md`; update `sidecar.md` only when the build pipeline changes.
4. Punch-list items: when resolved, strike them with `~~strikethrough~~` rather than deleting — keeps the history of what was once a problem.
5. To regenerate from scratch: re-run the layer analyses for Rust backend, frontend lib, App.svelte, sidecar runtime, sidecar build/driver, and Python legacy; they were designed to be idempotent against a clean working tree.
