# `app/src/App.svelte` — Function & State Contract Reference

**Source**: [`app/src/App.svelte`](../../../app/src/App.svelte) (2228 lines, state coordinator & app shell) + 8 modular components under `app/src/components/`
**Last refreshed**: 2026-12-08 (post-Plan-A modular UI redesign + Milestones 1–3 layout/UX/115/`ed2k://` edge-case fixes; `App.svelte` refactored from 4452-line monolith into shell + 8 components, styles moved to `app/src/app.css` and per-component `<style>`).

The file is organized as:

- `<script lang="ts">` — lines [1–1962](../../../app/src/App.svelte#L1)
- `<div class="app-shell">` markup — lines [1964–2229](../../../app/src/App.svelte#L1964)

**Modular UI components (`app/src/components/`)** (all local inline SVG, zero external assets / zero `data:` URIs, strict CSP compliant):
- `Sidebar.svelte` (314 lines) — collapsible left navigation (`工作台`: 擷取與挑選 / 115 離線, `任務佇列`: RD 任務, bottom-pinned `設定`; auto-collapses to 56px Icon Rail at `< 860px`)
- `StatusBar.svelte` (166 lines) — bottom status bar showing local credential/sidecar state (`JavDB Cookies`, `RD Token`, `115 Cookie`, `Sidecar 待命`), right-hand build metadata (`v{appVersion} · {appGitSha} · {appBuildTime}` injected via `vite.config.ts` `define` constants `__APP_VERSION__` / `__APP_GIT_SHA__` / `__APP_BUILD_TIME__`) + theme toggle; zero startup network probes
- `ToastHost.svelte` (88 lines) — unified toast notifications with clickable jump actions
- `QuickPasteModal.svelte` (95 lines) — global `+ 快速貼上` modal accepting mixed `javdb.com` URLs, `magnet:`, and `ed2k://`
- `JavdbWorkspace.svelte` (683 lines) — merged scrape + select workspace (collapsible batch input, sticky filter bar, `.table-wrap` group magnet table, floating Bulk Action Bar + low-likelihood Inline Popover)
- `RdTasksView.svelte` (541 lines) — RD tasks view (sticky summary bar with fixed Primary copy-all button + `批次重試失敗項（N）` button visible/disabled while sending + per-error-row `重試` button + Sub-tabs `本次下載連結` / `待處理佇列` with single-row `重查` and `清除錯誤項（N）`)
- `P115View.svelte` (505 lines) — 115 offline view (inline `wp_path_id` + `存為預設` toolbar, Sub-tabs `待送清單` with select-all/per-row remove/cancel feedback + `雲端離線進度` with unique task key and inner `.progress-cell` wrapper)
- `SettingsView.svelte` (883 lines) — 4-section split settings (`帳號與憑證` / `下載偏好` / `外觀與目錄` / `維護與匯入`; single source of truth for `qr_app`; leaving settings/account triggers `cancelP115Qr()`; disables `"登出 115"` while `isP115Sending`)

Surface at a glance: `activeNav: NavId` (`"workspace" | "p115" | "rd" | "settings"` at [App.svelte:95](../../../app/src/App.svelte#L95)), 50 `invoke()` call sites reaching 38 distinct direct Rust commands (+ 4 indirect in `lib/*` = 42 total).

---

## 1. Component overview

### 1.1 Imports

**Svelte / Tauri APIs**

- `onDestroy`, `onMount`, `tick` from `svelte` ([App.svelte:2](../../../app/src/App.svelte#L2))
- `invoke` from `@tauri-apps/api/core` ([App.svelte:3](../../../app/src/App.svelte#L3))
- Note: `@tauri-apps/plugin-shell` `open` moved into `SettingsView.svelte` (for the external RD API token link).

**Lib modules**

- `./lib/flashAction` — `createFlashController` ([App.svelte:4](../../../app/src/App.svelte#L4))
- `./lib/scraper` — `CONCURRENT_DELAY_RANGE_MS`, `CONCURRENT_RETRY_WAIT_RANGE_MS`, `DEFAULT_CONCURRENT_SCRAPE_WORKERS`, `parseUrlBatch`, `scrapeBatch`, type `ScrapeProgressEvent` ([App.svelte:5–12](../../../app/src/App.svelte#L5))
- `./lib/errText` — `errText` ([App.svelte:14](../../../app/src/App.svelte#L14))
- `./lib/magnetUtils` — `dedupeByHandleId`, `isManualGroup`, `pickRdReadyRow`, `processGroupRows` ([App.svelte:15–20](../../../app/src/App.svelte#L15))
- `./lib/rdPriority` — `classifyRow`, `summarizeRdLikelihood`, types `RdCandidate`, `RdPickTier`, `RdRowClass` ([App.svelte:21–27](../../../app/src/App.svelte#L21))
- `./lib/settingsValidation` — `DEFAULT_P115_QR_APP`, `validateP115WpPathId`, `validateSettingsDraft` ([App.svelte:28–32](../../../app/src/App.svelte#L28))
- `./lib/ed2k` — `parseMixedLinks` ([App.svelte:33](../../../app/src/App.svelte#L33))
- `./lib/qrSvg` — `encodeQrSvgData`, type `QrSvgData` ([App.svelte:34](../../../app/src/App.svelte#L34))
- `./lib/p115Sender` — `MAX_P115_FRONTEND_BATCH`, `p115ErrorMessage`, `sendP115OfflineBatch`, type `P115BatchProgressEvent` ([App.svelte:35–40](../../../app/src/App.svelte#L35))
- `./lib/rdSender` — `applyRetryEventToProgressRows`, `buildRdDisplayRows`, `collectDownloadLinksFromRow`, `DEFAULT_RD_RETRY_CONCURRENCY`, `DEFAULT_RD_SEND_CONCURRENCY`, `rdErrorMessage`, `retryPending`, `sendBatch`, `sortCompletedRowsByCompletionTime`, types `RdRetryEvent`, `RdSendBatchEvent`, `RdSendItem` ([App.svelte:41–54](../../../app/src/App.svelte#L41))

**Types (from `./lib/types`)** ([App.svelte:53–84](../../../app/src/App.svelte#L53))

`defaultFilterState`, `CookiesStatus`, `CopyBulkResult`, `CopyRdLinksBulkResult`, `Ed2kRow`, `FilterState`, `GroupPick`, `LegacyImportPreview`, `LegacyImportReport`, `MagnetRow`, `P115CircuitBreakCode`, `P115HasCookiesResult`, `P115LoginResult`, `P115OfflineItemResult`, `P115QrApp`, `P115QrPollResult`, `P115QrStartResult`, `P115SessionStatus`, `P115TaskListResult`, `PathInfo`, `PendingEntry`, `PingResponse`, `RdSendProgress`, `RdUserInfo`, `RegisterEd2kResult`, `ScrapedGroup`, `Settings`, `SortColumn`, `SortDirection`, `Theme`.

**Svelte 5 runes used**: `$state`, `$derived`, `$derived.by`. Lifecycle: `onMount` ([App.svelte:339–381](../../../app/src/App.svelte#L339)), plus `onDestroy` ([App.svelte:268–277](../../../app/src/App.svelte#L268)) which disposes `flash`, aborts all active `AbortController`s (`p115QrAbort`, `p115SendAbort`, `scrapeAbort`, `rdSendAbort`, `retryAbort`), and clears pending toast timers; no `$effect`.

**Non-reactive module-level bindings**: `nextToastId` / `toastTimers` ([104–105](../../../app/src/App.svelte#L104)), `scrapeAbort` / `scrapeRunId` ([169–170](../../../app/src/App.svelte#L169)), `rdSendAbort` ([190](../../../app/src/App.svelte#L190)), `retryAbort` ([195](../../../app/src/App.svelte#L195)), `p115QrAbort` ([232](../../../app/src/App.svelte#L232)), `p115SendAbort` ([242](../../../app/src/App.svelte#L242)), `manualGroupSeq` ([437](../../../app/src/App.svelte#L437)), `flash` (const `createFlashController()`, [267](../../../app/src/App.svelte#L267)).

### 1.2 Tauri command surface — every `invoke()` call

50 call sites, 38 distinct direct commands (plus 4 indirect commands in `lib/*`, totaling all 42 registered commands; all `invoke()` calls remain centralized in `App.svelte` and `lib/*` — `components/*.svelte` are purely callback-driven):

| Rust command | Caller (App.svelte) | Line |
|---|---|---|
| `read_settings` | `loadAndApplySettings` | [307](../../../app/src/App.svelte#L307) |
| `pending_list` | `reloadPendingSilently`, `refreshPending` | [327](../../../app/src/App.svelte#L327), [1176](../../../app/src/App.svelte#L1176) |
| `get_paths` | `onMount` | [341](../../../app/src/App.svelte#L341) |
| `rd_has_token` | `onMount` | [357](../../../app/src/App.svelte#L357) |
| `p115_has_cookies` | `onMount` | [365](../../../app/src/App.svelte#L365) |
| `get_legacy_default_dir` | `onMount` | [372](../../../app/src/App.svelte#L372) |
| `write_settings` | `toggleTheme`, `saveSettings`, `saveP115DefaultWpPathId` | [402](../../../app/src/App.svelte#L402), [1431](../../../app/src/App.svelte#L1431), [1740](../../../app/src/App.svelte#L1740) |
| `sidecar_ping` | `pingSidecar` | [426](../../../app/src/App.svelte#L426) |
| `register_magnets` | `registerMagnetsIntoGroups` | [444](../../../app/src/App.svelte#L444) |
| `p115_register_ed2k` | `registerEd2kLinks` | [508](../../../app/src/App.svelte#L508) |
| `forget_magnets` | `startScrape`, `clearResults` | [631](../../../app/src/App.svelte#L631), [700](../../../app/src/App.svelte#L700) |
| `copy_magnet` | `copyOne` | [714](../../../app/src/App.svelte#L714) |
| `copy_magnets_bulk` | `copySelected` | [729](../../../app/src/App.svelte#L729) |
| `rd_test_token` | `rdTestToken` | [965](../../../app/src/App.svelte#L965) |
| `rd_save_token` | `rdSaveToken` | [981](../../../app/src/App.svelte#L981) |
| `rd_check_user` | `rdSaveToken`, `rdRefreshUser` | [988](../../../app/src/App.svelte#L988), [1017](../../../app/src/App.svelte#L1017) |
| `rd_clear_token` | `rdClearToken` | [999](../../../app/src/App.svelte#L999) |
| `copy_rd_links_bulk` | `copyRdDownloads`, `copyRdRow`, `copyRdSingleLink`, `retryAllPending` | [1140](../../../app/src/App.svelte#L1140), [1152](../../../app/src/App.svelte#L1152), [1163](../../../app/src/App.svelte#L1163), [1248](../../../app/src/App.svelte#L1248) |
| `pending_remove` | `removePending` | [1273](../../../app/src/App.svelte#L1273) |
| `pending_clear` | `clearAllPending` | [1283](../../../app/src/App.svelte#L1283) |
| `migrate_cookies_now` | `refreshCookiesStatus` | [1296](../../../app/src/App.svelte#L1296) |
| `get_cookies_status` | `refreshCookiesStatus` (fallback), `clearCookies` | [1301](../../../app/src/App.svelte#L1301), [1337](../../../app/src/App.svelte#L1337) |
| `clear_cookies` | `clearCookies` | [1321](../../../app/src/App.svelte#L1321) |
| `save_cookies` | `saveCookies` | [1363](../../../app/src/App.svelte#L1363) |
| `open_data_dir` | `openDataDir` | [1387](../../../app/src/App.svelte#L1387) |
| `open_logs_dir` | `openLogsDir` | [1395](../../../app/src/App.svelte#L1395) |
| `create_cookies_template` | `createCookiesTemplate` | [1405](../../../app/src/App.svelte#L1405) |
| `update_sidecar_settings` | `saveSettings`, `saveP115DefaultWpPathId` | [1433](../../../app/src/App.svelte#L1433), [1742](../../../app/src/App.svelte#L1742) |
| `preview_legacy_import` | `previewLegacyImport` | [1467](../../../app/src/App.svelte#L1467) |
| `apply_legacy_import` | `applyLegacyImportConfirmed` | [1484](../../../app/src/App.svelte#L1484) |
| `p115_qr_start` | `startP115QrLogin` | [1542](../../../app/src/App.svelte#L1542) |
| `p115_qr_poll` | `startP115QrLogin` (polling loop) | [1555](../../../app/src/App.svelte#L1555) |
| `p115_qr_complete` | `startP115QrLogin` (on `confirmed`) | [1572](../../../app/src/App.svelte#L1572) |
| `p115_check_session` | `p115CheckSession`, `saveP115Cookies` | [1616](../../../app/src/App.svelte#L1616), [1659](../../../app/src/App.svelte#L1659) |
| `p115_save_cookies` | `saveP115Cookies` | [1653](../../../app/src/App.svelte#L1653) |
| `p115_clear_cookies` | `p115Logout` | [1704](../../../app/src/App.svelte#L1704) |
| `p115_forget_ed2k` | `removeP115Row`, `clearP115Queue` | [1772](../../../app/src/App.svelte#L1772), [1881](../../../app/src/App.svelte#L1881) |
| `p115_task_list` | `loadP115Tasks` | [1901](../../../app/src/App.svelte#L1901) |

Indirect `invoke` calls also happen inside the lib modules — `scrapeBatch` (`fetch_javdb`, [scraper.ts:197](../../../app/src/lib/scraper.ts#L197)), `sendBatch` (`rd_send_magnet`, [rdSender.ts:138](../../../app/src/lib/rdSender.ts#L138)), `retryPending` (`rd_check_pending`, [rdSender.ts:144](../../../app/src/lib/rdSender.ts#L144)), and `sendP115OfflineBatch` (`p115_add_offline`, [p115Sender.ts:69](../../../app/src/lib/p115Sender.ts#L69)) each issue their own per-item/per-chunk invokes. Together the 38 direct + 4 indirect commands are exactly the 42 registered in `generate_handler!` ([lib.rs:457–500](../../../app/src-tauri/src/lib.rs#L457)).

### 1.3 Event subscription surface

**None.** No `listen(...)` calls anywhere in the file. Progress is streamed via callbacks passed to `scrapeBatch` / `sendBatch` / `retryPending`, not via Tauri events. Cancellation uses `AbortController`s (plus `scrapeRunId` to drop late scrape events from a cancelled run).

### 1.4 Reactive graph (`$derived` dependencies)

| Derived | Depends on | Line |
|---|---|---|
| `settingsWriteBusy` | `isThemeSaving`, `settingsSaving`, `legacyBusy` — every `settings.json` writer excludes the others (`write_settings` is a whole-file overwrite) | [252](../../../app/src/App.svelte#L252) |
| `settingsErrors` | `settingsDraft` | [253](../../../app/src/App.svelte#L253) |
| `settingsValid` | `settingsErrors` | [256](../../../app/src/App.svelte#L256) |
| `p115WpPathIdError` | `p115WpPathIdInput` | [257](../../../app/src/App.svelte#L257) |
| `ed2kSelectedCount` (`$derived.by`) | `ed2kRows`, `selectedEd2kHandles` | [259](../../../app/src/App.svelte#L259) |
| `groupProcessedCacheMap` (`$derived.by`) | `groups`, `filter`, `sortColumn`, `sortDirection` — per-group `WeakMap<ScrapedGroup, GroupProcessCacheEntry>` incremental cache (keyed by serialized `filter` + `sortColumn` + `sortDirection`) so only newly settled/changed groups recompute `processGroupRows` + `pickRdReadyRow` | [797](../../../app/src/App.svelte#L797) |
| `webGroups` | `groups` (non-manual) | [859](../../../app/src/App.svelte#L859) |
| `manualGroups` | `groups` (manual) | [860](../../../app/src/App.svelte#L860) |
| `okCount` | `webGroups[].status` | [861](../../../app/src/App.svelte#L861) |
| `errCount` | `webGroups[].status` | [862](../../../app/src/App.svelte#L862) |
| `totalRawMagnets` | `webGroups[].result.magnet_count` | [863](../../../app/src/App.svelte#L863) |
| `webVisibleRows` | `webGroups`, `processedRows` | [866](../../../app/src/App.svelte#L866) |
| `manualVisibleRows` | `manualGroups`, `processedRows` | [867](../../../app/src/App.svelte#L867) |
| `allVisibleRows` | `webVisibleRows`, `manualVisibleRows` | [868](../../../app/src/App.svelte#L868) |
| `webVisibleMagnets` (`$derived.by`) | `webVisibleRows` (deduped count via `Set`) | [869](../../../app/src/App.svelte#L869) |
| `allSelectableRows` | `groups[].result.magnets`（不看 `filter`） | [874](../../../app/src/App.svelte#L874) |
| `uniqueSelectableRows` | `allSelectableRows` via `dedupeByHandleId` | [875](../../../app/src/App.svelte#L875) |
| `webHandleIds` | `webGroups[].result.magnets` (`Set<string>`) | [876](../../../app/src/App.svelte#L876) |
| `manualHandleIds` | `manualGroups[].result.magnets` (`Set<string>`) | [879](../../../app/src/App.svelte#L879) |
| `selectableMagnets` | `uniqueSelectableRows.length` | [882](../../../app/src/App.svelte#L882) |
| `selectedMagnets` (`$derived.by`) | `uniqueSelectableRows`, `selectedHandles` | [883](../../../app/src/App.svelte#L883) |
| `sendButtonLabel` (`$derived.by`) | `manualVisibleRows`, `selectedMagnets`, `webHandleIds`, `manualHandleIds`, `selectedHandles` (via `countSelectedIds`) | [891](../../../app/src/App.svelte#L891) |
| `rdCandidates` (`$derived.by`) | `groups`, `filter`, `sortColumn`, `sortDirection`（全部經 `rdConsideredRows` → `processedRows`） | [902](../../../app/src/App.svelte#L902) |
| `rdPickByGroup` | `rdCandidates` | [910](../../../app/src/App.svelte#L910) |
| `rdPickedHandles` | `rdCandidates` | [911](../../../app/src/App.svelte#L911) |
| `rowClassByHandle` (`$derived.by`) | `groups[].result.magnets`（不看 `filter`） | [918](../../../app/src/App.svelte#L918) |
| `rdSendTriage` (`$derived.by`) | `groups`, `selectedHandles`（經 `buildSelectedSendItems`）, `rowClassByHandle` — 送出前確認面板與 `confirmSend` 的唯一資料來源 | [947](../../../app/src/App.svelte#L947) |
| `rdProgressStats` (`$derived.by`) | `rdSendProgress` (single-pass `{ completed, pending, error, downloadLinks }`) | [1922](../../../app/src/App.svelte#L1922) |
| `rdCompletedCount` | `rdProgressStats.completed` | [1941](../../../app/src/App.svelte#L1941) |
| `rdPendingCount` | `rdProgressStats.pending` | [1942](../../../app/src/App.svelte#L1942) |
| `rdErrorCount` | `rdProgressStats.error` | [1943](../../../app/src/App.svelte#L1943) |
| `rdRetryableErrorCount` | `rdProgressStats.retryableError` (excludes `unknown_handle`) | [2627](../../../app/src/App.svelte#L2627) |
| `rdDownloadLinkCount` | `rdProgressStats.downloadLinks` | [1944](../../../app/src/App.svelte#L1944) |
| `rdDisplayRows` | `rdSendProgress` via `buildRdDisplayRows` (display-only order; `rdSendProgress` itself is never reordered) | [1945](../../../app/src/App.svelte#L1945) |
| `workspaceBadge` / `rdBadgeText` / `headerTitle` | `selectableMagnets`/`selectedMagnets`, `rdSendDone`/`pendingEntries`, `activeNav` | [1947–1961](../../../app/src/App.svelte#L1947) |

### 1.5 Lifecycle

- `onMount` ([App.svelte:339–381](../../../app/src/App.svelte#L339)) — boot-time IPC to populate paths, settings, RD token presence, pending list, 115 cookie presence (`p115_has_cookies`), legacy default dir, cookies status. Best-effort: every step is wrapped in its own `try/catch` (or a helper that swallows) so a partial failure still allows the rest of the UI to render.
- `onDestroy` ([App.svelte:268–278](../../../app/src/App.svelte#L268)) disposes `flash`, increments `scrapeRunId += 1` (preventing any pending 50ms scrape-flush timer from writing back after unmount), aborts `p115QrAbort`, `p115SendAbort`, `scrapeAbort`, `rdSendAbort`, and `retryAbort`, and clears `toastTimers`. No `$effect`.

---

## 2. State catalog

### 2.1 Paths / theme / boot / tabs

| Var | Type | Initial | Mutated by | Read by |
|---|---|---|---|---|
| `dataDir` | `string` | `"（載入中）"` | `onMount` | markup [1845](../../../app/src/App.svelte#L1845) |
| `logDir` | `string` | `"（載入中）"` | `onMount` | markup [1847](../../../app/src/App.svelte#L1847) |
| `theme` | `Theme` | `"light"` | `loadAndApplySettings`, `toggleTheme` | `toggleTheme`, markup [1854](../../../app/src/App.svelte#L1854) |
| `settings` | `Settings \| null` | `null` | `loadAndApplySettings`, `toggleTheme` (mutates `.ui.theme`) | `toggleTheme`, `runSendBatch` (for defaults), `openSettingsEditor`, `revertSettingsDraft` |
| `statusMessage` | `string` | `""` | `onMount` (catch), `toggleTheme`, `startScrape` (guard), `copyOne`, `copySelected`, `selectRdCandidatesOnly`, `clearResults` | markup [1753](../../../app/src/App.svelte#L1753) |
| `activeTab` | `"search" \| "select" \| "rd" \| "settings"` | `"search"` | `onTabKeydown`, tab buttons [1715–1745](../../../app/src/App.svelte#L1715), `sendSelectedToRd` / `confirmSend` (bounces), in-section 前往 buttons | every `<section hidden={activeTab !== …}>` |
| `isThemeSaving` | `boolean` | `false` | `toggleTheme` (set/finally) | `settingsWriteBusy` |

### 2.2 JavDB scrape / magnet batch

| Var | Type | Initial | Mutated by | Read by |
|---|---|---|---|---|
| `urlBatch` | `string` | `"https://javdb.com/v/RkX3Rp\n"` | `bind:value` textarea [2339](../../../app/src/App.svelte#L2339) | `startScrape` |
| `magnetBatch` | `string` | `""` | `bind:value` textarea [2422](../../../app/src/App.svelte#L2422), cleared in `registerPastedMagnets` | `registerPastedMagnets` |
| `isRegistering` | `boolean` | `false` | `registerPastedMagnets` | button disabled [2431](../../../app/src/App.svelte#L2431) |
| `registerStatus` | `{kind, text} \| null` | `null` | `registerPastedMagnets` | markup [2444](../../../app/src/App.svelte#L2444) |
| `groups` | `ScrapedGroup[]` | `[]` | `startScrape` (placeholders + kept manual groups; `flushScrapeEvents` applies batched `ScrapeProgressEvent`s), `registerPastedMagnets`, `clearResults` | many: `groupProcessedCacheMap`, `buildSelectedSendItems`, `webGroups` / `manualGroups` and the other count/row derived values, `rdCandidates`, `rowClassByHandle`, markup [2546](../../../app/src/App.svelte#L2546) |
| `scrapeProgress` | `{done, total}` | `{0,0}` | `startScrape`, `scrapeBatch` callback, `clearResults` | markup [1719](../../../app/src/App.svelte#L1719), [2367–2368](../../../app/src/App.svelte#L2367) |
| `isScraping` | `boolean` | `false` | `startScrape` (set/finally, current run only), `cancelScrape`, `clearResults` | button disabled [2346–2353](../../../app/src/App.svelte#L2346), status bar [2366](../../../app/src/App.svelte#L2366) |
| `scrapeAbort` (plain `let`) | `AbortController \| null` | `null` | `startScrape`, `cancelScrape`, `clearResults` | `cancelScrape`, `clearResults` |
| `scrapeRunId` (plain `let`) | `number` | `0` | `startScrape` (`++`), `cancelScrape`, `clearResults` (`+= 1`) | `startScrape` callback / finally — late events from a superseded run are dropped |

### 2.3 Filter / sort / collapse / selection

| Var | Type | Initial | Mutated by | Read by |
|---|---|---|---|---|
| `filter` | `FilterState` | `defaultFilterState()` | `bind:value` inputs, `commitMinSize`, `commitMaxSize`, `setGroupPick`, `resetFilter` | `groupProcessedCacheMap` / `processedRows`, `allVisibleRows`（經 `webVisibleRows`/`manualVisibleRows`）, `rdConsideredRows`（經 `rdCandidates`：★ 首選必須與畫面同一組列） |
| `minSizeInput` | `string` | `""` | input bind [2515](../../../app/src/App.svelte#L2515), `resetFilter` | `commitMinSize` |
| `maxSizeInput` | `string` | `""` | input bind [2525](../../../app/src/App.svelte#L2525), `resetFilter` | `commitMaxSize` |
| `sortColumn` | `SortColumn \| null` | `null` | `toggleSort`, `resetFilter` | `processedRows`, `sortIndicator` |
| `sortDirection` | `SortDirection` | `"asc"` | `toggleSort`, `resetFilter` | `processedRows`, `sortIndicator` |
| `collapsed` | `Record<string, boolean>` | `{}` | `toggleCollapsed`, `clearResults` | markup [2548](../../../app/src/App.svelte#L2548) |
| `selectedHandles` | `Record<string, boolean>` | `{}` | `rememberSelectableRows`, `registerPastedMagnets` (re-checks every pasted handle), `setRowSelected`, `setRowsSelected`, `selectOnlyRows`, `selectRdCandidatesOnly`, `clearResults` | `buildSelectedSendItems`, `countSelectedIds`, `selectedMagnets` / `sendButtonLabel` derived, `copySelected`, `selectedInRows`, `rowSelected` (per-row checkbox [2646](../../../app/src/App.svelte#L2646)) |

`selectedHandles` is the send batch's source of truth — filters and sort only decide what is
drawn, never what gets sent. `filter` and `selectedHandles` are therefore independent: a row can
be checked and invisible at the same time. (Row added 2026-08-01; the var predates it.)

`filter.hd_only` (只顯示高清 checkbox [2506](../../../app/src/App.svelte#L2506)) **widened on
2026-08-01** without any change in this file: `magnetUtils.isHd` now means "高清/hd tag **or** a
1080p/2160p/4K/UHD token in the filename", so the checkbox keeps untagged HD releases it used to
hide. Same definition the ⚡/高清 badges use — see `frontend-lib.md` §3.3 `isHd` / §3.4 `isHdRow`.
Manual (pasted) groups are never filtered or group-picked at all — `processGroupRows` only sorts
them.

### 2.4 Ping / sidecar

| Var | Type | Initial | Mutated by | Read by |
|---|---|---|---|---|
| `pingMessage` | `string` | `""` | `pingSidecar` | markup [1867](../../../app/src/App.svelte#L1867) |

### 2.5 Real-Debrid token + user

| Var | Type | Initial | Mutated by | Read by |
|---|---|---|---|---|
| `rdHasToken` | `boolean` | `false` | `onMount`, `rdSaveToken`, `rdClearToken`, `applyLegacyImportConfirmed` | `sendSelectedToRd`, `confirmSend`, `rdRefreshUser`, markup (many gates) |
| `rdUser` | `RdUserInfo \| null` | `null` | `rdTestToken`, `rdSaveToken`, `rdClearToken`, `rdRefreshUser` | markup [1780](../../../app/src/App.svelte#L1780) |
| `rdTokenInput` | `string` | `""` | input bind [1811](../../../app/src/App.svelte#L1811), cleared in `rdSaveToken`/`rdClearToken` | `rdTestToken`, `rdSaveToken` |
| `rdShowToken` | `boolean` | `false` | checkbox bind [1817](../../../app/src/App.svelte#L1817), `rdSaveToken` (resets) | input `type` attr [1810](../../../app/src/App.svelte#L1810) |
| `rdMessage` | `string` | `""` | RD token handlers, `sendSelectedToRd`, `confirmSend`, `cancelSendPlan`, `runSendBatch`, `copyRdDownloads`, `copyRdRow`, `copyRdSingleLink` | markup [1836](../../../app/src/App.svelte#L1836) (settings tab) and [1936](../../../app/src/App.svelte#L1936) (RD tab) — the tabs are exclusive, so only one renders |

### 2.6 Real-Debrid send-batch progress

| Var | Type | Initial | Mutated by | Read by |
|---|---|---|---|---|
| `rdSendProgress` | `RdSendProgress[]` | `[]` | `runSendBatch`, `sendBatch` callback (slot replace), `retryAllPending` (via `applyRetryEventToProgressRows`) | `rdProgressStats` (derived counts), `rdDisplayRows`, `copyRdDownloads`, markup gate [2707](../../../app/src/App.svelte#L2707) |
| `rdSendDone` | `{done,total}` | `{0,0}` | `runSendBatch`, `sendBatch` callback | markup [1739](../../../app/src/App.svelte#L1739), [2711](../../../app/src/App.svelte#L2711) |
| `isRdSending` | `boolean` | `false` | `runSendBatch` (set/finally) | disabled gates, guards in `sendSelectedToRd` / `confirmSend` / `clearResults` / `retryFailedRdRows` / `refreshPending` / `retryAllPending` / `retrySinglePending` / `clearErrorPending` / `removePending` / `clearAllPending` |
| `isCancelingSend` | `boolean` | `false` | `cancelRdSend` (set), `runSendBatch` finally (clear) | 取消 button [2719](../../../app/src/App.svelte#L2719) |
| `rdSendAbort` (plain `let`) | `AbortController \| null` | `null` | `runSendBatch` | `cancelRdSend` |
| `lastBatchStartAt` | `string` (ISO) | `new Date().toISOString()` | `runSendBatch`, `retryAllPending` | `copyRdDownloads` (completion ordering) |
| `sendPlanOpen` | `boolean` | `false` | `sendSelectedToRd` (set when `low > 0`), `runSendBatch` (clears), `confirmSend` (clears on a failed guard), `cancelSendPlan`, `clearResults`, `startScrape` | 確認面板 `{#if}` [1906](../../../app/src/App.svelte#L1906), `confirmSend`, 送出鍵 disabled [1890](../../../app/src/App.svelte#L1890) |

`sendPlanOpen` is deliberately a bare flag, **not** a frozen snapshot of the batch. The
checkboxes stay live behind the panel (回到挑選 is not disabled), so a snapshot would let the
user confirm a batch that no longer matches what is checked — breaking the app's oldest rule,
that the send follows the checkboxes. Everything the panel displays and sends comes from
`rdSendTriage`, which is derived from the current selection. `clearResults` and `startScrape`
both close it: the former empties the selection, the latter replaces the web groups and hands
their stale handles to `forget_magnets`, so an open panel would be describing a batch that no
longer exists.

### 2.7 Pending list (RD waiting)

| Var | Type | Initial | Mutated by | Read by |
|---|---|---|---|---|
| `pendingEntries` | `PendingEntry[]` | `[]` | `reloadPendingSilently` (`onMount`, `runSendBatch` finally, `retryAllPending` finally, `applyLegacyImportConfirmed`), `refreshPending`, `removePending`, `clearAllPending` | `retryAllPending` (input), tab badge [1739](../../../app/src/App.svelte#L1739), markup gate [2840](../../../app/src/App.svelte#L2840) |
| `isRetryingPending` | `boolean` | `false` | `retryAllPending` (set/finally) | disabled gates and reentry guards (same set as `isRdSending`) |
| `isMutatingPending` | `boolean` | `false` | `refreshPending` / `clearErrorPending` / `removePending` / `clearAllPending` (set/finally) | reentry guards in 10 functions (`clearResults`, `sendSelectedToRd`, `confirmSend`, `retryFailedRdRows`, `refreshPending`, `retryAllPending`, `retrySinglePending`, `clearErrorPending`, `removePending`, `clearAllPending`); `RdTasksView` 8 buttons; `JavdbWorkspace` (`isRetryingPending \|\| isMutatingPending`) |
| `retryAbort` (plain `let`) | `AbortController \| null` | `null` | `retryAllPending` | `cancelRetry` |
| `pendingMessage` | `{kind, text} \| null` | `null` | `refreshPending`, `retryAllPending`, `removePending`, `clearAllPending` | markup [2849](../../../app/src/App.svelte#L2849) |

### 2.8 Legacy import (M7a-lite)

| Var | Type | Initial | Mutated by | Read by |
|---|---|---|---|---|
| `legacyPath` | `string` | `""` | `onMount` (env default), input bind [1960](../../../app/src/App.svelte#L1960) | `previewLegacyImport`, `applyLegacyImportConfirmed` |
| `legacyPreview` | `LegacyImportPreview \| null` | `null` | `previewLegacyImport` (set/clear) | markup [1987](../../../app/src/App.svelte#L1987), apply button enable [1978](../../../app/src/App.svelte#L1978) |
| `legacyReport` | `LegacyImportReport \| null` | `null` | `previewLegacyImport` (clear), `applyLegacyImportConfirmed` | markup [2024](../../../app/src/App.svelte#L2024) |
| `legacyBusy` | `boolean` | `false` | both legacy functions (set/finally) | `settingsWriteBusy`, preview button label [1970](../../../app/src/App.svelte#L1970) |
| `legacyError` | `string` | `""` | both legacy functions | markup [1984](../../../app/src/App.svelte#L1984) |
| `legacyShown` | `boolean` | `false` | `onMount` (if env default), toggle button [1946](../../../app/src/App.svelte#L1946) | `{#if}` gate [1950](../../../app/src/App.svelte#L1950) |

### 2.9 Cookies status (M7b / M9)

| Var | Type | Initial | Mutated by | Read by |
|---|---|---|---|---|
| `cookiesStatus` | `CookiesStatus \| null` | `null` | `refreshCookiesStatus` (set/clear), `clearCookies`, `saveCookies` | markup [2193](../../../app/src/App.svelte#L2193), `createCookiesTemplate`, button gates [2276](../../../app/src/App.svelte#L2276), [2282](../../../app/src/App.svelte#L2282) |
| `cookiesShown` | `boolean` | `false` | `toggleCookiesShown` | `{#if}` gate [2188](../../../app/src/App.svelte#L2188) |
| `cookiesError` | `string` | `""` | `refreshCookiesStatus`, `toggleCookiesPaste`, `armCookiesClear`, `clearCookies`, `saveCookies`, `openDataDir`, `openLogsDir`, `createCookiesTemplate` | markup [2232](../../../app/src/App.svelte#L2232) |
| `cookiesMessage` | `{kind, text} \| null` | `null` | `toggleCookiesPaste`, `armCookiesClear`, `clearCookies`, `saveCookies`, `createCookiesTemplate` | markup [2235](../../../app/src/App.svelte#L2235) |
| `cookiesPasteOpen` | `boolean` | `false` | `toggleCookiesPaste`, `clearCookies`, `saveCookies` | `{#if}` gate [2291](../../../app/src/App.svelte#L2291), toggle label [2261](../../../app/src/App.svelte#L2261) |
| `cookiesPasteInput` | `string` | `""` | textarea bind [2305](../../../app/src/App.svelte#L2305), cleared by `toggleCookiesPaste` (on close) / `clearCookies` / `saveCookies` | `saveCookies` |
| `cookiesSaving` | `boolean` | `false` | `saveCookies` (set/finally) | disabled gates |
| `cookiesClearArmed` | `boolean` | `false` | `armCookiesClear` (set), `cancelCookiesClear` / `toggleCookiesShown` (on collapse) / `toggleCookiesPaste` / `clearCookies` (clear) | confirmation block [2238](../../../app/src/App.svelte#L2238), button swap [2263](../../../app/src/App.svelte#L2263) |
| `cookiesClearing` | `boolean` | `false` | `clearCookies` (set/finally) | 確定清除 / 取消清除 disabled |

清除 cookies is a two-click action (`cookiesClearArmed`): unlike 清除 Token, which is
re-pasteable from Real-Debrid's site, the cookie header can only be recovered by walking
DevTools again, so a stray click must not be enough.

### 2.10 Settings editor (M7c)

| Var | Type | Initial | Mutated by | Read by |
|---|---|---|---|---|
| `settingsShown` | `boolean` | `false` | toggle button [2069](../../../app/src/App.svelte#L2069), `openSettingsEditor`; `saveSettings` doesn't auto-close | `{#if}` gate [2076](../../../app/src/App.svelte#L2076) |
| `settingsDraft` | `Settings \| null` | `null` | `openSettingsEditor`, `saveSettings`, `revertSettingsDraft`, `applyLegacyImportConfirmed` (rebuilt after `env_imported` when the editor is open), `toggleTheme` (`.ui.theme` on success / rollback) + `bind:value` in form | `settingsErrors`, `saveSettings`, form binds |
| `settingsSaving` | `boolean` | `false` | `saveSettings` (set/finally) | `settingsWriteBusy`, save label [2165](../../../app/src/App.svelte#L2165) |
| `settingsMessage` | `string` | `""` | `openSettingsEditor`, `saveSettings`, `revertSettingsDraft` | markup [2173](../../../app/src/App.svelte#L2173) |
| `settingsMessageKind` | `"ok"\|"error"\|"info"` | `"info"` | mirrored with `settingsMessage` | `data-kind` attr [2174](../../../app/src/App.svelte#L2174) |

---

## 3. Functions / handlers (source order)

### 3.0 Tab navigation

#### `onTabKeydown(e: KeyboardEvent, index: number): void`  *(App.svelte:[83](../../../app/src/App.svelte#L83))*

**Purpose**: Tablist-style keyboard navigation between the four tab buttons.

**Contract**: ArrowRight / ArrowLeft wrap through `TAB_ORDER`; Home / End jump to first / last; any other key returns untouched. On a handled key: `preventDefault()`, writes `activeTab`, focuses the matching sibling `<button>`. The handler sits on the buttons, not on `<nav>`, because a keydown on a non-interactive landmark trips Svelte's a11y lint.

**Triggered by**: `onkeydown` on each tab button [1716, 1726, 1736, 1746](../../../app/src/App.svelte#L1716).

---

### 3.1 UI helpers — theme, scale, shared loaders

#### `applyTheme(t: Theme): void`  *(App.svelte:[327](../../../app/src/App.svelte#L327))*

**Purpose**: Set `document.documentElement.dataset.theme` so CSS variables switch.

**Contract**:
- Pure DOM side effect on `<html>`.
- No state read/write inside the component graph.

**Calls**: DOM `dataset` property set.

**Triggered by**: `loadAndApplySettings`, `toggleTheme` (apply + rollback).

---

#### `applyScale(raw: string): void`  *(App.svelte:[331](../../../app/src/App.svelte#L331))*

**Purpose**: Translate `settings.ui.scale` ("auto" | "0.5".."3.0") into a `--ui-scale` CSS var + root `font-size`.

**Contract**:
- `"auto"` (case-insensitive) or empty → scale = 1. Numeric strings in `[0.5, 3.0]` are used as-is; anything else (including out-of-range numbers) → 1.
- Side effect: sets CSS variable and inline root font-size (`scale * 16px`).
- No invoke calls.

**Calls**: `parseFloat`, DOM `style.setProperty`.

**Triggered by**: `loadAndApplySettings`.

---

#### `loadAndApplySettings(): Promise<Settings>`  *(App.svelte:[357](../../../app/src/App.svelte#L357))*

**Purpose**: Single "read settings from disk and apply" path shared by boot, save and legacy import.

**Contract**: Writes `settings`, `theme`; calls `applyTheme(theme)` and `applyScale(s.ui.scale)`; returns the fresh `Settings`. Errors propagate — each caller decides how to surface them.

**Calls**: `invoke('read_settings')` → `Settings`.

**Called by**: `onMount`, `saveSettings`, `applyLegacyImportConfirmed` (when `env_imported`).

---

#### `reloadPendingSilently(context = "pending_list"): Promise<void>`  *(App.svelte:[380](../../../app/src/App.svelte#L380))*

**Purpose**: Refresh `pendingEntries` from disk without touching `pendingMessage`.

**Contract**: Errors are swallowed as `console.warn(\`${context} failed:\`, e)`. Deliberately distinct from `refreshPending`, whose "已重新載入" message would overwrite a retry summary.

**Calls**: `invoke('pending_list')` → `PendingEntry[]`.

**Called by**: `onMount`, `runSendBatch` (finally), `retryAllPending` (finally, context `"pending_list after retry"`), `applyLegacyImportConfirmed` (context `"pending_list after import"`).

---

### 3.2 Initialization / boot

#### `onMount(async () => {...})`  *(App.svelte:[233](../../../app/src/App.svelte#L233))*

**Purpose**: Best-effort boot — populate paths, settings (+ apply theme/scale), RD token presence, pending list, legacy default dir, cookies status.

**Contract**:
- Async. Each IPC wrapped in its own `try/catch` (or a swallowing helper) so partial failures don't abort the rest.
- Writes: `dataDir`, `logDir`, `settings`, `theme`, `rdHasToken`, `pendingEntries`, `legacyPath`, `legacyShown`, `cookiesStatus`, plus `statusMessage` on settings failure.
- Errors: `console.error` + `statusMessage = "讀取設定失敗：…"` for settings; `console.warn` for token / pending / legacy-dir; inline `錯誤：…` text in `dataDir`/`logDir` for path failure.
- `get_legacy_default_dir` only pre-fills `legacyPath` and expands the section (`legacyShown = true`) when non-blank; it never triggers an import.

**Calls**:
- `invoke('get_paths')` → `PathInfo`
- `loadAndApplySettings()` → `invoke('read_settings')`
- `invoke('rd_has_token')` → `{present}`
- `reloadPendingSilently()` → `invoke('pending_list')`
- `invoke('get_legacy_default_dir')` → `string`
- `refreshCookiesStatus()`

**Triggered by**: Svelte mount.

---

### 3.3 Theme / sidecar quick handlers

#### `toggleTheme(): Promise<void>`  *(App.svelte:[471](../../../app/src/App.svelte#L471))*

**Purpose**: Flip light/dark, persist via `write_settings`.

**Contract**:
- Guards: returns immediately while `settingsWriteBusy` (theme save, settings save or legacy import in flight — `write_settings` is a whole-file overwrite, so interleaved writers would silently revert each other's fields); `settings === null` → `statusMessage = "設定尚未載入"` and return.
- Optimistic: sets `isThemeSaving`, `theme`, `applyTheme(newTheme)`, `settings.ui.theme` before the invoke. `settingsDraft.ui.theme` is updated only **after** `write_settings` succeeds; `statusMessage = "主題已儲存：…"`.
- Rollback on failure: restores `theme` and re-applies it, restores `settings.ui.theme` only if `settings` is still the same object, restores `settingsDraft.ui.theme` if a draft existed; `statusMessage = "儲存設定失敗：…"`.
- `isThemeSaving` released in `finally`.

**Calls**: `applyTheme`, `invoke('write_settings', { settings })`.

**Triggered by**: Markup button [1853](../../../app/src/App.svelte#L1853) (`disabled={settingsWriteBusy}`).

---

#### `pingSidecar(): Promise<void>`  *(App.svelte:[510](../../../app/src/App.svelte#L510))*

**Purpose**: Health-check sidecar; show uptime + request_id.

**Contract**: Writes `pingMessage` (`（ping 中…）`, then the result or `錯誤：…`). Flashes `ping-sidecar` on success.

**Calls**: `invoke('sidecar_ping')` → `PingResponse`.

**Triggered by**: Markup button [1862](../../../app/src/App.svelte#L1862).

---

### 3.4 JavDB scrape flow

#### `startScrape(): Promise<void>`  *(App.svelte:[686](../../../app/src/App.svelte#L686))*

**Purpose**: Parse URL textarea, release stale web handles, render placeholder slots, invoke batch scraper with abort signal.

**Contract**:
- Guard: returns early if `isScraping`.
- If `parseUrlBatch` returns empty → `statusMessage = "批次中沒有有效網址"`, returns.
- Reads `prevManualGroups = manualGroups` and `survivingManualIds = manualHandleIds` (`Set<string>`). Collects the handle ids of current `webGroups` that are not in `survivingManualIds` (per handle, not per group — the sidecar keys handles by BTIH and `forget_magnets` has no refcount) and releases them via `forget_magnets` (best-effort, `console.warn` on failure).
- `groups` becomes `[...url placeholders (status "pending"), ...prevManualGroups]` — URL slots must occupy the head because results are written by index.
- Clears `sendPlanOpen`.
- Mutates: `scrapeProgress`, `isScraping`, `scrapeAbort`, `scrapeRunId` (`++`, captured as `runId`).
- Per-URL settle: `onProgress` queues events into a pending buffer and schedules `flushScrapeEvents` ([App.svelte:650](../../../app/src/App.svelte#L650)) on a 50ms timer (plus an immediate synchronous `flushScrapeEvents()` in `finally`); events from a superseded run (`scrapeRunId !== runId`) are ignored. On flush, `flushScrapeEvents` updates `groups` / `scrapeProgress` in one batch and calls `rememberSelectableRows` for newly settled groups (O(1) per row; new rows default to checked), avoiding $O(N^2)$ reactive recomputation storms during high-concurrency scrapes.
- `finally`: flushes any remaining queued progress events via `flushScrapeEvents()`, clears `isScraping` / `scrapeAbort` only if `scrapeRunId === runId`.

**Calls**:
- `parseUrlBatch(urlBatch)` → `string[]` ([lib/scraper.ts:246](../../../app/src/lib/scraper.ts#L246))
- `invoke('forget_magnets', { handleIds: staleIds })` (when any)
- `scrapeBatch(urls, callback, { signal, concurrency: DEFAULT_CONCURRENT_SCRAPE_WORKERS, delayRange: CONCURRENT_DELAY_RANGE_MS, retryWaitRange: CONCURRENT_RETRY_WAIT_RANGE_MS })` ([lib/scraper.ts:581](../../../app/src/lib/scraper.ts#L581)) — runs the AIMD high-concurrency worker pool invoking `fetch_javdb` per URL.
- `flushScrapeEvents`, `rememberSelectableRows`.

**Triggered by**: Markup button [2346](../../../app/src/App.svelte#L2346).

---

#### `cancelScrape(): void`  *(App.svelte:[789](../../../app/src/App.svelte#L789))*

**Purpose**: Abort in-flight scrape.

**Contract**: `scrapeAbort?.abort()`, bumps `scrapeRunId` (so late events are dropped), sets `isScraping = false`, `scrapeAbort = null` immediately.

**Triggered by**: Markup button [2349](../../../app/src/App.svelte#L2349).

---

### 3.5 Paste-magnet flow

#### `registerPastedMagnets(): Promise<void>`  *(App.svelte:[436](../../../app/src/App.svelte#L436))*

**Purpose**: Parse pasted magnet text, register via sidecar, append result rows to `groups` as a synthetic `manual://<ts>` group so downstream filter/sort/send-to-RD plumbing applies unchanged.

**Contract**:
- Guard: returns early if `isRegistering`.
- If no valid magnets, detects the JavDB-URL-misuse pattern (`/^\s*https?:\/\//im`) and produces a tailored `registerStatus` error.
- Every registered handle is (re-)checked: `selectedHandles[r.handle_id] = true` — pasting is an explicit re-selection even if the BTIH was previously unchecked.
- Rows are skipped only when the handle already lives in a **manual** group (or repeats within the batch) — counted as `skippedExisting`. A handle that also lives in a web group is NOT skipped: the pasted magnet must stay visible even when filters hide its web twin; `dedupeByHandleId` on the send/copy paths still guarantees one RD invoke per handle.
- Mutates: `isRegistering`, `registerStatus` (fragments: added / skipped / invalid, kind `ok` when rows were added else `info`; `error` on invoke failure), `selectedHandles`, `groups` (append synthetic group when `newRows.length > 0`), `magnetBatch` (cleared after a successful invoke).
- Synthetic group: `engine: "manual"`, code `"(直接貼上 N)"`; per-row `name` comes from sidecar's `dn=` extract (so each row can carry its own JAV code); `size`/`tags`/`date` empty.
- Flashes `magnet-register` when rows were added.

**Calls**:
- `parseMagnetBatch(magnetBatch)` ([lib/scraper.ts:256](../../../app/src/lib/scraper.ts#L256))
- `invoke('register_magnets', { magnets })` → `{ registered[], invalid[] }`
- `rememberSelectableRows(newRows)`, `isManualGroup`.

**Triggered by**: Markup button [2430](../../../app/src/App.svelte#L2430).

---

### 3.6 Clipboard / single-row actions

#### `copyOne(handle_id: string, label: string): Promise<void>`  *(App.svelte:[829](../../../app/src/App.svelte#L829))*

**Purpose**: Copy one magnet via sidecar (handle-id indirection — UI never sees raw magnet).

**Contract**: Writes `statusMessage` (ok or error); flashes `magnet-copy-<handle_id>` on success.

**Calls**: `invoke('copy_magnet', { handleId })`.

**Triggered by**: Per-row `複製` button [2683](../../../app/src/App.svelte#L2683), per-row `ondblclick` [2640](../../../app/src/App.svelte#L2640).

---

#### `copySelected(): Promise<void>`  *(App.svelte:[839](../../../app/src/App.svelte#L839))*

**Purpose**: Bulk-copy every **checked** handle across all groups (web and manual), deduped. (Named `copyVisible` and driven by the visible rows in earlier revisions of this document.)

**Contract**: Iterates `uniqueSelectableRows` (already deduped via `dedupeByHandleId(allSelectableRows)`) and collects handles checked in `selectedHandles`. Early return if nothing is checked. Writes `statusMessage`, reporting `result.copied` and `result.unknown` (stale handles) separately; flashes `magnet-copy-selected`.

**Calls**: `invoke('copy_magnets_bulk', { handleIds })` → `CopyBulkResult`.

**Triggered by**: Markup button 複製已勾選 [2479](../../../app/src/App.svelte#L2479).

---

### 3.7 Filter / sort / selection / collapse helpers

#### `processedRows(g: ScrapedGroup): MagnetRow[]`  *(App.svelte:[891](../../../app/src/App.svelte#L891))*

**Purpose**: Lookup into the memoised `groupProcessedCacheMap` ([App.svelte:797](../../../app/src/App.svelte#L797)); falls back to calling `processGroupRows` ([lib/magnetUtils.ts:232](../../../app/src/lib/magnetUtils.ts#L232)) directly with the current filter/sort state.

**Reads**: `groupProcessedCacheMap`, `filter`, `sortColumn`, `sortDirection`. **Pure** w.r.t. component state.

**Called by**: `webVisibleRows` / `manualVisibleRows` derived [783, 784](../../../app/src/App.svelte#L783)（`allVisibleRows` 由兩者組成，供三個全選/反選按鈕共用）, `rdConsideredRows`, markup `{@const rows = processedRows(g)}` [2547](../../../app/src/App.svelte#L2547). Does not feed the RD send batch (that follows `selectedHandles`) nor the bulk copy (`copySelected` reads `uniqueSelectableRows`).

---

#### `rdConsideredRows(g: ScrapedGroup): MagnetRow[]`  *(App.svelte:[598](../../../app/src/App.svelte#L598))*

**Purpose**: The rows one group's RD candidate (★ 首選) is picked from.

**Contract**:
- Returns `processedRows(g)` — literally the rendered set (filter → group_pick → sort).
- Delegating rather than reproducing the filter half is what makes "the ★ is always on a row
  that is on screen" true by construction. Re-running only `filterRows` diverges the moment
  `group_pick` is `largest` / `smallest` / `fewest_files`, which collapse the group to one row:
  the ★ then vanishes and 只勾選 RD 優先候選 checks a magnet the user can neither see nor
  uncheck in that view.
- Feeding the result back in under `group_pick="rd_ready"` is a fixed point, not a loop:
  `pickRdCandidate` over the single surviving row returns that row with the same tier.

**Reads**: `filter`. **Pure** w.r.t. component state.

**Called by**: `rdCandidates` derived [828](../../../app/src/App.svelte#L828).

---

#### `toggleSort(col: SortColumn): void`  *(App.svelte:[957](../../../app/src/App.svelte#L957))*

**Purpose**: If same column → flip direction; else set new column + `asc`. **Writes** `sortColumn`, `sortDirection`.

**Triggered by**: Table header buttons [2606, 2611, 2616, 2621](../../../app/src/App.svelte#L2606).

---

#### `sortIndicator(col: SortColumn): string`  *(App.svelte:[611](../../../app/src/App.svelte#L611))*

**Purpose**: Returns `" ▲"`, `" ▼"`, or `""` based on whether `col` matches `sortColumn`. Used in header labels.

**Triggered by**: Markup interpolation in table headers.

---

#### Checkbox helpers  *(App.svelte:[616–637](../../../app/src/App.svelte#L616), [676–689](../../../app/src/App.svelte#L676))*

- `rememberSelectableRows(rows)` [616] — sets `selectedHandles[id] = true` only for handles not yet present in the map (new rows default to checked; an explicit uncheck survives a re-scrape). Called by `startScrape` (progress callback) and `registerPastedMagnets`.
- `setRowSelected(handleId, selected)` [624] — per-row checkbox `onchange` [2649](../../../app/src/App.svelte#L2649), `selectRdCandidatesOnly`.
- `setRowsSelected(rows, selected)` [628] — 勾選目前顯示 / 取消目前顯示 [2466, 2475](../../../app/src/App.svelte#L2466), per-group 勾選本組顯示 / 取消本組顯示 [2578, 2581](../../../app/src/App.svelte#L2578), `selectOnlyRows`.
- `selectOnlyRows(rows)` [634] — unchecks every row in `allSelectableRows` (web **and** manual), then checks `rows`. 只勾選目前顯示 [2469](../../../app/src/App.svelte#L2469).
- `selectedInRows(rows): number` [676] — deduped checked count; group header 已勾 N [2575](../../../app/src/App.svelte#L2575).
- `rowSelected(handleId): boolean` [687] — `selectedHandles[handleId] === true`; per-row checkbox `checked` [2646](../../../app/src/App.svelte#L2646).

---

#### `selectRdCandidatesOnly(): void`  *(App.svelte:[926](../../../app/src/App.svelte#L926))*

**Purpose**: Collapse the checkboxes down to one row per group — the one most likely to be
cached on RD already. The button sits next to 只勾選目前顯示.

**Contract**:
- **Scoped to WEB groups on both halves.** The unchecking pass runs over `webGroups` only (not
  `allSelectableRows`, which is what `selectOnlyRows` clears), and additionally skips any web
  row whose handle is in `manualHandleIds` — selection is keyed by handle id, so unchecking a
  web twin would reach through the shared key and drop the pasted instruction. A pasted magnet is
  an explicit user instruction, so this must never silently drop one — same invariant
  `registerPastedMagnets` documents. Manual rows keep whatever checked state they had.
- Then checks every handle in `rdPickedHandles`, i.e. web-group candidates whose tier is NOT
  `no_hd_fallback`. A group whose best row is only a fallback is **skipped entirely** —
  auto-checking a row that is neither HD nor from a re-upload site would be a guess the user did
  not ask for.
- Writes `statusMessage` with three fragments: how many were checked, how many groups were
  skipped for having no HD candidate, and (when `manualHandleIds.size > 0`) that N 手貼 rows
  were left untouched.
- Not gated on `isRdSending` — it only moves checkboxes, and an in-flight batch already has its
  own frozen item list.

**Reads**: `rdPickedHandles`, `rdCandidates`, `webGroups`, `manualHandleIds`. **Writes**:
`selectedHandles` (directly on the uncheck loop + via `setRowSelected`), `statusMessage`.

**Triggered by**: Markup button 只勾選 RD 優先候選 [2472](../../../app/src/App.svelte#L2472).

---

#### `commitMinSize(): void`  *(App.svelte:[966](../../../app/src/App.svelte#L966))*

**Purpose**: Commit `minSizeInput` (string) into `filter.min_size_gb` (number | null). `parseFloat` + finite-and-positive check; otherwise `null`.

**Triggered by**: `onchange` on min-size input [2516](../../../app/src/App.svelte#L2516).

---

#### `commitMaxSize(): void`  *(App.svelte:[972](../../../app/src/App.svelte#L972))*

**Purpose**: Symmetric to `commitMinSize` for `maxSizeInput`/`filter.max_size_gb`.

**Triggered by**: `onchange` on max-size input [2526](../../../app/src/App.svelte#L2526).

---

#### `setGroupPick(p: GroupPick): void`  *(App.svelte:[978](../../../app/src/App.svelte#L978))*

**Purpose**: Writes `filter.group_pick`. Trivial setter (could be inlined; called from the `<select>` `onchange` arrow [2533](../../../app/src/App.svelte#L2533)).

The 每組只留 select carries five options — 全部 (`all`), **RD 命中優先 (`rd_ready`)**, 最大檔
(`largest`), 最小檔 (`smallest`), 檔案最少 (`fewest_files`) [2535–2539](../../../app/src/App.svelte#L2535).
`rd_ready` sits right after 全部 and is resolved by `magnetUtils.applyGroupPick` →
`pickRdReadyRow`; the default stays `all`.

---

#### `resetFilter(): void`  *(App.svelte:[982](../../../app/src/App.svelte#L982))*

**Purpose**: Reset filter+sort+input-strings to defaults.

**Writes**: `filter`, `minSizeInput`, `maxSizeInput`, `sortColumn`, `sortDirection`.

**Triggered by**: Markup button 重置 [2542](../../../app/src/App.svelte#L2542).

---

#### `toggleCollapsed(url: string): void`  *(App.svelte:[990](../../../app/src/App.svelte#L990))*

**Purpose**: Flip `collapsed[url]` boolean (used as group card collapse state).

**Triggered by**: Per-group toggle button [2557](../../../app/src/App.svelte#L2557).

---

#### `clearResults(): Promise<void>`  *(App.svelte:[796](../../../app/src/App.svelte#L796))*

**Purpose**: Wipe `groups` (web **and** manual — the only path that removes pasted groups), abort any in-flight scrape, and tell sidecar to forget the handles.

**Contract**:
- Guard: returns while `isRdSending || isRetryingPending` (the button is disabled on the same condition).
- If `isScraping` → aborts scrape; always bumps `scrapeRunId` and clears `isScraping` / `scrapeAbort`.
- Snapshots all handle_ids before clearing `groups` (so we can pass them to `forget_magnets`).
- Always clears local UI state (`groups = []`, `scrapeProgress`, `collapsed`, `selectedHandles`) — sidecar GC failure is degraded to a `console.warn`, not surfaced as an error.
- Also clears `sendPlanOpen`: nothing is checked any more, so the panel would be reporting on an empty batch.
- `statusMessage`: `已清空 N 筆磁力 handle` on success, else `結果已清空`. Flashes `scrape-clear`.

**Calls**: `scrapeAbort?.abort()`, `invoke('forget_magnets', { handleIds })` → `number`.

**Triggered by**: Markup button 清空全部結果（含手貼） [2358](../../../app/src/App.svelte#L2358).

---

#### `countSelectedIds(ids: Iterable<string>): number`  *(App.svelte:[994](../../../app/src/App.svelte#L994))*

**Purpose**: Count how many handle IDs in `ids` are currently checked (`selectedHandles[id]` truthy).

**Reads**: `selectedHandles`. **Pure** w.r.t. component state.

**Called by**: `sendButtonLabel` derived ([814](../../../app/src/App.svelte#L814)) for `webHandleIds` and `manualHandleIds`.

---

#### `rdPickTitle(tier: RdPickTier): string`  *(App.svelte:[1099](../../../app/src/App.svelte#L1099))*

**Purpose**: The ★ tooltip — spells out *why* a row won its group, per tier.

**Contract**: Pure mapping, total over `RdPickTier`.
- `prefix_hd` → 本組首選：常見轉載站的高清版本，RD 最可能已有快取
- `hd_earliest` → 本組首選：最早上傳的高清版本，較久的檔案較可能已被快取
- `no_hd_fallback` → 本組首選（⚠ 全組皆非高清）：只能以轉載站前綴與上傳日期推測，命中率低

**Triggered by**: `title` attribute of the ★ badge [2673](../../../app/src/App.svelte#L2673).

---

### 3.8 Real-Debrid token management

All four handlers turn a caught error into a code with `errText(e)` ([lib/errText.ts:5](../../../app/src/lib/errText.ts#L5)) and render it through `rdErrorMessage(code)` ([lib/rdSender.ts:359](../../../app/src/lib/rdSender.ts#L359)).

#### `rdTestToken(): Promise<void>`  *(App.svelte:[1106](../../../app/src/App.svelte#L1106))*

**Purpose**: One-shot token test that doesn't persist — calls `rd_test_token` with the trimmed typed-in token. Writes `rdUser` on success (null on failure), `rdMessage` either way; flashes `rd-test-token`. A malformed token is refused by Rust before any sidecar call (`rd_token_format_invalid` → `rdErrorMessage`: 「Real-Debrid Token 格式無效（僅限英數且長度 ≤ 255）」); an empty input yields `rd_no_token`.

**Calls**: `invoke('rd_test_token', { token })` → `RdUserInfo`.

**Triggered by**: Markup button [1821](../../../app/src/App.svelte#L1821).

---

#### `rdSaveToken(): Promise<void>`  *(App.svelte:[1119](../../../app/src/App.svelte#L1119))*

**Purpose**: Persist token to system credential store; immediately re-verify via `rd_check_user` (which reads from store, so the token never crosses IPC again).

**Contract**:
- Guard: empty input → `rdMessage = "請先輸入 Token"` early return.
- Writes: `rdHasToken`, `rdTokenInput` (clears), `rdShowToken` (false), `rdUser`, `rdMessage`. A failed re-verify keeps the saved token and reports `Token 已儲存，但驗證失敗：…`.
- Flashes `rd-save-token`.

**Calls**: `invoke('rd_save_token', { token })`, `invoke('rd_check_user')`.

**Triggered by**: Markup button [1828](../../../app/src/App.svelte#L1828).

---

#### `rdClearToken(): Promise<void>`  *(App.svelte:[1141](../../../app/src/App.svelte#L1141))*

**Purpose**: Remove token from credential store; clear `rdUser`/`rdTokenInput`/`rdHasToken`; flashes `rd-clear-token`.

**Calls**: `invoke('rd_clear_token')`.

**Triggered by**: Markup button [1773](../../../app/src/App.svelte#L1773) (rendered only when `rdHasToken`).

---

#### `rdRefreshUser(): Promise<void>`  *(App.svelte:[1154](../../../app/src/App.svelte#L1154))*

**Purpose**: Re-query the stored token for fresh user info (points, expiration).

**Contract**: Guard if no token (`尚未設定 Token`). Writes `rdUser`, `rdMessage`; flashes `rd-refresh-user`.

**Calls**: `invoke('rd_check_user')` → `RdUserInfo`.

**Triggered by**: Markup button [1767](../../../app/src/App.svelte#L1767) (rendered only when `rdHasToken`).

---

### 3.9 Real-Debrid send-batch flow

#### `buildSelectedSendItems(): RdSendItem[]`  *(App.svelte:[1072](../../../app/src/App.svelte#L1072))*

**Purpose**: Construct the `RdSendItem[]` payload from the explicitly **checked** rows of every group — web and manual alike — deduped by `handle_id`. (Named `buildVisibleSendItems` in earlier revisions of this document; filters and sort only affect what is displayed, they do not mutate a batch the user already checked.)

**Contract**:
- Pure (no state mutation).
- Code-resolution: paste groups (`isManualGroup(g)`) prefer the row's own `name` (sidecar's `dn=` extract) — falls back to group code, then `"(unknown)"`. JavDB groups prefer the group code, then `name`, then `"(unknown)"`. `size_label` is the row's `size`.
- Dedupe via local `seen = new Set<string>()` in a single pass — first occurrence wins, and group order is web-first on purpose (a manual row's metadata is degraded and would be persisted into `pending_torrents.json`).

**Reads**: `groups`, `selectedHandles`.

**Called by**: `rdSendTriage` derived (and through it `sendSelectedToRd` / `confirmSend`).

---

#### `sendSelectedToRd(): Promise<void>`  *(App.svelte:[1169](../../../app/src/App.svelte#L1169))*

**Purpose**: Entry point of the send flow: read the triaged batch, then either send straight through or raise the pre-send confirmation panel. (Named `sendVisibleToRd` in earlier revisions of this document.)

**Contract**:
- Guards: `isRdSending` / `isRetryingPending` reentry; `rdHasToken` (writes `rdMessage = "請先設定 RD Token"`, bounces to the settings tab because the token editor lives there); empty `rdSendTriage.items` (writes `rdMessage = "目前沒有已勾選的磁力"`, bounces to the select tab).
- **Pre-send triage** (2026-08-01): reads `rdSendTriage`, the live derivation of the checked batch.
  - `rdSendTriage.low === 0` → unchanged behavior, `runSendBatch(rdSendTriage.items)` immediately. A batch with nothing to warn about must not grow a confirmation step.
  - `rdSendTriage.low > 0` → sets `sendPlanOpen = true` and **returns without sending**. The panel takes over.
- Every likelihood number is a local guess — RD has had no cache-probe endpoint since 2024 — and the panel copy says so.

**Calls**:
- `rdSendTriage` (derived; itself calls `buildSelectedSendItems` + `summarizeRdLikelihood`)
- `runSendBatch(items)` — only on the `low === 0` path.

**Triggered by**: Markup button [1885](../../../app/src/App.svelte#L1885). That button is additionally `disabled` while `sendPlanOpen` (and while sending/retrying, with nothing checked, or without a token), so the panel is the only way forward once it is up.

---

#### `confirmSend(scope: "all" | "high"): Promise<void>`  *(App.svelte:[1189](../../../app/src/App.svelte#L1189))*

**Purpose**: Run one of the confirmation panel's two actions.

**Contract**:
- Panel closed → no-op.
- Re-checks **both** `isRdSending || isRetryingPending` and `rdHasToken`. Neither guard is inherited from `sendSelectedToRd`: the panel stays on screen while the user is free to start 全部重試 from the pending section below it, or to walk to the settings tab and clear the token. A failed `rdHasToken` closes the panel, writes `rdMessage` and bounces to 設定 — the same handling as the direct path.
- Reads `rdSendTriage` at click time, never a snapshot taken when the panel opened: `scope === "high"` → `rdSendTriage.highItems` (classes `prefix_hd` / `hd`), `"all"` → `rdSendTriage.items`. Whatever the user checked or unchecked while the panel was up is what gets sent. An empty live batch closes the panel and bounces to the select tab instead of running a zero-item send.

**Calls**: `runSendBatch(items)`.

**Triggered by**: Panel buttons 全部送出 [1917](../../../app/src/App.svelte#L1917) and 只送高機率 [1921](../../../app/src/App.svelte#L1921). The latter is `disabled` when `rdSendTriage.highItems` is empty.

---

#### `cancelSendPlan(): void`  *(App.svelte:[1209](../../../app/src/App.svelte#L1209))*

**Purpose**: Dismiss the confirmation panel without sending. Clears `sendPlanOpen` and writes `rdMessage` = 已取消送出，勾選狀態未變更 — the checkboxes are deliberately left alone so the user can adjust and retry.

**Triggered by**: Panel button 取消送出 [1927](../../../app/src/App.svelte#L1927).

---

#### `runSendBatch(items: RdSendItem[]): Promise<void>`  *(App.svelte:[1214](../../../app/src/App.svelte#L1214))*

**Purpose**: The send itself. Split out of `sendSelectedToRd` so the direct path and both confirmation actions drive the exact same lifecycle over their own subset.

**Contract**:
- Clears `sendPlanOpen` first: the panel is one-shot, and leaving it up would let a second click re-send a batch already in flight.
- Sets `lastBatchStartAt` — included here rather than in the caller because `copyRdDownloads` orders completions relative to THIS batch's start, and a stale value would sort the results wrong.
- Sets `isRdSending`; initialises `rdSendProgress` slots (one per item, status `"pending"`), `rdSendDone`, `rdSendAbort`; clears `rdMessage`.
- Per-item callback replaces `rdSendProgress[index-1]`; when the item's status is not `"sending"`, tracks settled `handle_id`s in a local `settledIds = new Set<string>()` to update `rdSendDone.done` in O(1) instead of rescanning `rdSendProgress`.
- `finally`: clears `isRdSending`/`isCancelingSend`/`rdSendAbort`, refreshes `pendingEntries` from disk via `reloadPendingSilently()` (Rust `rd_send_magnet` may have added entries for `in_pending` items).
- Passes `concurrency: DEFAULT_RD_SEND_CONCURRENCY` (`6`) and `defaults: { strategy: settings.rd.file_pick, min_size_mb: settings.rd.min_size_mb, cache_wait: settings.rd.cache_wait_seconds }` when `settings` is loaded; falls back to `{}` if `settings` is null.

**Calls**:
- `sendBatch(items, callback, { signal, concurrency: DEFAULT_RD_SEND_CONCURRENCY, defaults })` ([lib/rdSender.ts](../../../app/src/lib/rdSender.ts)) — runs bounded concurrent `rd_send_magnet` invokes.
- `reloadPendingSilently()` → `invoke('pending_list')` (in `finally`).

**Called by**: `sendSelectedToRd` (low === 0 path), `confirmSend` (both scopes).

---

#### `cancelRdSend(): void`  *(App.svelte:[1264](../../../app/src/App.svelte#L1264))*

**Purpose**: Abort the in-flight send batch. Sets `isCancelingSend = true` (button shows 取消中… and disables) then `rdSendAbort?.abort()`.

**Triggered by**: Markup button [2719](../../../app/src/App.svelte#L2719) (rendered only while `isRdSending`).

---

#### `retryFailedRdRows(targetHandleIds?: string[]): Promise<void>`  *(App.svelte:[1277](../../../app/src/App.svelte#L1277))*

**Purpose**: Re-send only failed RD rows (`status === "error"` and `error_code !== "unknown_handle"`, optionally filtered to `targetHandleIds`) via `sendBatch` with `concurrency: DEFAULT_RD_SEND_CONCURRENCY`. Saves `prevByHandle`, resets target rows to `"pending"` before computing `rdSendDone`, updates matching `rdSendProgress[origIdx]` slots in place while preserving completed/pending rows, and in `finally` restores any row still `"pending"` back to `prevByHandle` and recalculates `rdSendDone`.

**Triggered by**: `RdTasksView` sticky top toolbar `批次重試失敗項（{rdRetryableErrorCount}）` (visible whenever `rdRetryableErrorCount > 0`, disabled while `isRdSending`; hidden when all errors are `unknown_handle`, i.e. `rdRetryableErrorCount === 0`) and per-row `重試` buttons.

---

#### `copyRdDownloads(): Promise<void>`  *(App.svelte:[1375](../../../app/src/App.svelte#L1375))*

**Purpose**: Collect every download URL from `completed` rows and dump to clipboard via Rust bulk-copy.

**Contract**: Completed rows are ordered by `sortCompletedRowsByCompletionTime(rows, lastBatchStartAt)` ([lib/rdSender.ts:77](../../../app/src/lib/rdSender.ts#L77)); links per row via `collectDownloadLinksFromRow` ([lib/rdSender.ts:63](../../../app/src/lib/rdSender.ts#L63)). Empty lines → `rdMessage` + return. Otherwise reports `result.copied`; flashes `rd-bulk`.

**Calls**: `invoke('copy_rd_links_bulk', { links })` → `CopyRdLinksBulkResult`.

**Triggered by**: Markup button [2725](../../../app/src/App.svelte#L2725).

---

#### `copyRdRow(row: RdSendProgress): Promise<void>`  *(App.svelte:[1397](../../../app/src/App.svelte#L1397))*

**Purpose**: Copy all download URLs of one completed row. Empty → `rdMessage` (`<code> 沒有可複製的下載連結`). Writes `rdMessage`; flashes `rd-row-<handle_id>`.

**Calls**: `collectDownloadLinksFromRow(row)`, `invoke('copy_rd_links_bulk', { links })`.

**Triggered by**: Per-row 複製此筆 N 條 button [2783](../../../app/src/App.svelte#L2783) (only when the row has more than one link).

---

#### `copyRdSingleLink(rowKey: string, link: string, linkIndex: number): Promise<void>`  *(App.svelte:[1409](../../../app/src/App.svelte#L1409))*

**Purpose**: Copy one file's download URL. Blank link → `rdMessage` early return. Reports `已複製 1 條下載連結` or `複製失敗：連結為空` when Rust filtered it out; flashes `rd-link-<rowKey>-<linkIndex>` only when `copied > 0`.

**Calls**: `invoke('copy_rd_links_bulk', { links: [link] })`.

**Triggered by**: Per-link 複製 button [2815](../../../app/src/App.svelte#L2815).

---

### 3.10 Pending retry flow

#### `refreshPending(): Promise<void>`  *(App.svelte:[1422](../../../app/src/App.svelte#L1422))*

**Purpose**: Reload `pending_torrents.json` from disk. Does NOT query RD (per the explicit comment).

**Contract**: Guard: returns while `isRdSending || isRetryingPending || isMutatingPending`. Locks `isMutatingPending = true` in `try/finally`. Writes `pendingEntries`, `pendingMessage` (`info` on ok, `error` on failure); flashes `pending-refresh`. The explicit message exists so the button isn't "silent".

**Calls**: `invoke('pending_list')`.

**Triggered by**: Markup button 重讀本機紀錄 [2864](../../../app/src/App.svelte#L2864).

---

#### `retryAllPending(): Promise<void>`  *(App.svelte:[1439](../../../app/src/App.svelte#L1439))*

**Purpose**: Loop every pending entry through `retryPending`, reconcile any matching row in `rdSendProgress`, then auto-copy newly-completed download links to clipboard and produce a summary line.

**Contract**:
- Guards: `isRdSending || isRetryingPending || isMutatingPending` reentry, empty list early return.
- Sets `lastBatchStartAt`, `isRetryingPending`, `retryAbort`, `pendingMessage = 重試中 0/N…`.
- Per-event reconciliation:
  - `completed` → bump `completedCount`; collect download URLs; `rdSendProgress = applyRetryEventToProgressRows(rdSendProgress, ev)` ([lib/rdSender.ts:270](../../../app/src/lib/rdSender.ts#L270)) flips the matching row to `completed` with the fresh links (so the 直連 N counter and row labels update without a manual re-send).
  - `pending` → bump `stillPendingCount`.
  - `missing` → bump `missingCount`; the same helper flips the matching row to `error` with `error_code = "rd_torrent_missing"`.
  - else → bump `errorCount`, capture `error_code`.
  - Each event increments a monotonic `doneCount` and writes `pendingMessage = 重試中 ${doneCount}/${ev.total}…` (safe under concurrent completion order).
- `finally`: clears `isRetryingPending` / `retryAbort`, then `reloadPendingSilently("pending_list after retry")` (Rust deletes completed/missing entries; updates progress on still-pending). Deliberately bypasses `refreshPending()` so the generic "已重新載入" message doesn't overwrite the retry summary.
- After loop: summary is `已取消：完成 ${doneCount}/${total}` if aborted, else `重試完成：…` fragments; appends the `copy_rd_links_bulk` result if links were collected; appends the first error code via `rdErrorMessage`. `pendingMessage.kind` is `error` if any error, else `ok` if any completed, else `info`.

**Calls**:
- `retryPending(entries, callback, { signal: retryAbort.signal, concurrency: DEFAULT_RD_RETRY_CONCURRENCY })` ([lib/rdSender.ts](../../../app/src/lib/rdSender.ts)) — runs bounded concurrent (`6`) `rd_check_pending` invokes.
- `reloadPendingSilently` → `invoke('pending_list')` (in `finally`).
- `invoke('copy_rd_links_bulk', { links })` if completedLinks not empty.
- `rdErrorMessage(code)` ([lib/rdSender.ts:359](../../../app/src/lib/rdSender.ts#L359)).

**Triggered by**: Markup button 全部重試（查 RD） [2855](../../../app/src/App.svelte#L2855).

---

#### `cancelRetry(): void`  *(App.svelte:[1521](../../../app/src/App.svelte#L1521))*

**Purpose**: Abort in-flight retry (`retryAbort?.abort()`). Triggered by markup button [2861](../../../app/src/App.svelte#L2861) (rendered only while `isRetryingPending`).

---

#### `removePending(torrent_id: string): Promise<void>`  *(App.svelte:[1614](../../../app/src/App.svelte#L1614))*

**Purpose**: Remove a single pending entry; Rust returns the new list. Guard: returns while `isRdSending || isRetryingPending || isMutatingPending`. Locks `isMutatingPending = true` in `try/finally`. Writes `pendingEntries`, `pendingMessage`.

**Calls**: `invoke('pending_remove', { torrentId })` → `PendingEntry[]`.

**Triggered by**: Per-row 「移除」 button [2901](../../../app/src/App.svelte#L2901).

---

#### `retrySinglePending(entry: PendingEntry): Promise<void>` & `clearErrorPending(): Promise<void>`  *(App.svelte)*

**Purpose**:
- `retrySinglePending(entry)`: re-polls one pending entry via `retryPending([entry], ...)` (guard: `isRdSending || isRetryingPending || isMutatingPending`, syncing `rdSendProgress` via `applyRetryEventToProgressRows`, auto-copying newly completed links, and refreshing `pendingEntries` in `finally`).
- `clearErrorPending()`: guard: `isRdSending || isRetryingPending || isMutatingPending`; locks `isMutatingPending = true` in `try/finally`; removes all `pendingEntries` where `last_rd_status === "error"` via sequential `invoke('pending_remove', { torrentId })` calls.

**Triggered by**: `RdTasksView` pending queue `重查` and `清除錯誤項（{pendingErrorCount}）` buttons.

---

#### `clearAllPending(): Promise<void>`  *(App.svelte:[1627](../../../app/src/App.svelte#L1627))*

**Purpose**: Wipe all pending entries.

**Contract**: Guard: returns while `isRdSending || isRetryingPending || isMutatingPending`. Locks `isMutatingPending = true` in `try/finally`. Sets `pendingEntries = []`, `pendingMessage`; flashes `pending-clear`.

**Calls**: `invoke('pending_clear')`.

**Triggered by**: Markup button 全部清空 [2871](../../../app/src/App.svelte#L2871).

---

### 3.11 Legacy import (M7a-lite)

#### `previewLegacyImport(): Promise<void>`  *(App.svelte:[2134](../../../app/src/App.svelte#L2134))*

**Purpose**: Read `legacyPath`, ask Rust to inspect files without applying anything. Secret values are NEVER echoed back to WebView.

**Contract**:
- Resets `legacyError`/`legacyReport`/`legacyPreview` first.
- Empty path → `legacyError`, return.
- Writes `legacyPreview` on success (flashes `legacy-preview`); `legacyError` on failure; `legacyBusy` set/finally.

**Calls**: `invoke('preview_legacy_import', { sourceDir })` → `LegacyImportPreview`.

**Triggered by**: Markup button [1966](../../../app/src/App.svelte#L1966).

---

#### `applyLegacyImportConfirmed(): Promise<void>`  *(App.svelte:[2154](../../../app/src/App.svelte#L2154))*

**Purpose**: Apply a previewed legacy import — Rust writes RD token to credential store, applies env-derived settings, copies cookies, imports pending entries. Then this function refreshes ALL dependent UI state.

**Contract**:
- Guard: returns while `settingsWriteBusy` (the import may write `settings.json`).
- Resets `legacyError` / `legacyReport` (keeps `legacyPreview`); empty path → `legacyError`, return; `legacyBusy` set/finally.
- After success, conditionally refreshes:
  - `rd_token_imported` → `rdHasToken = true`
  - `env_imported` → `const updated = await loadAndApplySettings()`; if the settings editor is open (`settingsDraft` non-null), `settingsDraft = freshSettingsDraft(updated)` so the draft shows the imported values instead of stale ones (Rust already pushed them to the sidecar). Failure only `console.warn`.
  - `pending_imported > 0` → `reloadPendingSilently("pending_list after import")`
  - `cookies_imported` → `refreshCookiesStatus()`
- Writes `legacyReport`, `legacyError`, `legacyBusy`, `settingsDraft` (conditional); flashes `legacy-apply`.

**Calls**:
- `invoke('apply_legacy_import', { sourceDir })` → `LegacyImportReport`.
- `loadAndApplySettings()` → `invoke('read_settings')` (conditional).
- `freshSettingsDraft(updated)` (conditional: `env_imported` and editor open).
- `reloadPendingSilently()` → `invoke('pending_list')` (conditional).
- `refreshCookiesStatus()` (conditional).

**Triggered by**: Markup button [1977](../../../app/src/App.svelte#L1977).

---

### 3.12 Cookies / data-dir helpers (M7b / M9)

#### `refreshCookiesStatus(): Promise<void>`  *(App.svelte:[1880](../../../app/src/App.svelte#L1880))*

**Purpose**: "重新整理 / 套用變更" — run the cookies.txt → keyring migration on demand, push any migrated value to the running sidecar, and refresh the cookies snapshot (storage, path, size, mtime — never content). With no file, or only the template scaffold, it is a cheap status read.

**Contract**: Clears `cookiesError`; writes `cookiesStatus` and flashes `cookies-refresh` on success. On failure writes `cookiesError` and falls back to a read-only `get_cookies_status` snapshot (`cookiesStatus = null` if that also fails).

**Calls**: `invoke('migrate_cookies_now')` → `CookiesStatus`; fallback `invoke('get_cookies_status')` → `CookiesStatus`.

**Triggered by**: `onMount`, `createCookiesTemplate`, `applyLegacyImportConfirmed`, markup button [2253](../../../app/src/App.svelte#L2253).

---

#### `toggleCookiesShown(): void`  *(App.svelte:[1379](../../../app/src/App.svelte#L1379))*

**Purpose**: Flip `cookiesShown`; on collapse also disarms `cookiesClearArmed` so a primed destructive button is never left behind a collapsed section.

**Triggered by**: Section toggle [2184](../../../app/src/App.svelte#L2184).

---

#### `toggleCookiesPaste(): void`  *(App.svelte:[1895](../../../app/src/App.svelte#L1895))*

**Purpose**: Open/close the paste box. Clears `cookiesMessage`, `cookiesError`, `cookiesClearArmed`; clears `cookiesPasteInput` when closing.

**Triggered by**: 貼上新 cookies / 取消輸入 [2260](../../../app/src/App.svelte#L2260), paste-box 取消 [2324](../../../app/src/App.svelte#L2324).

---

#### `armCookiesClear(): void` / `cancelCookiesClear(): void`  *(App.svelte:[1395](../../../app/src/App.svelte#L1395), [1401](../../../app/src/App.svelte#L1401))*

**Purpose**: First click of the two-click clear (`cookiesClearArmed = true`, clears `cookiesMessage`/`cookiesError`) and its cancel (`cookiesClearArmed = false`).

**Triggered by**: 清除 cookies [2275](../../../app/src/App.svelte#L2275) (disabled while saving or when `cookiesStatus` is null / `storage === "none"`) and 取消清除 [2267](../../../app/src/App.svelte#L2267).

---

#### `clearCookies(): Promise<void>`  *(App.svelte:[1903](../../../app/src/App.svelte#L1903))*

**Purpose**: Second click — delete the keyring entry and `cookies.txt`, and blank the running sidecar's cookies.

**Contract**:
- Clears `cookiesError` / `cookiesMessage`; `cookiesClearing` set/finally.
- Success: takes the post-clear `CookiesStatus` directly (calling `refreshCookiesStatus` would run `migrate_cookies_now` and could promote a surviving `cookies.txt` straight back); disarms, closes and empties the paste box; `cookiesMessage` ok; flashes `cookies-clear`.
- Error starting with `cookies_cleared_sidecar_stale`: deletion succeeded, only the sidecar push failed — same local resets, re-reads status via `get_cookies_status` (plain read, no re-migration), `cookiesMessage` kind `info` telling the user a restart completes it.
- Any other error: `cookiesMessage = { kind: "error", text: "清除失敗：<raw>" }`.

**Calls**: `invoke('clear_cookies')` → `CookiesStatus`; `invoke('get_cookies_status')` on the stale-sidecar path; `errText`.

**Triggered by**: 確定清除 [2264](../../../app/src/App.svelte#L2264) (rendered only while armed).

---

#### `saveCookies(): Promise<void>`  *(App.svelte:[1940](../../../app/src/App.svelte#L1940))*

**Purpose**: Paste flow (M9) — write the pasted cookie header to the keyring and live-update the running sidecar, no restart needed.

**Contract**: Trimmed empty input → `cookiesMessage` error, return. `cookiesSaving` set/finally. Success: writes `cookiesStatus`, clears and closes the paste box, `cookiesMessage` ok, flashes `cookies-save`. Failure maps `cookies_empty` → `cookies 為空`, `cookies_too_large` → `cookies 字串超過 64 KiB 上限`, anything else shown raw.

**Calls**: `invoke('save_cookies', { cookies })` → `CookiesStatus`; `errText`.

**Triggered by**: 儲存到認證管理員 [2314](../../../app/src/App.svelte#L2314).

---

#### `openDataDir(): Promise<void>`  *(App.svelte:[2063](../../../app/src/App.svelte#L2063))*

**Purpose**: Open the app's data dir in the OS file manager. Clears then writes `cookiesError` on failure.

**Calls**: `invoke('open_data_dir')`.

**Triggered by**: Markup button [2258](../../../app/src/App.svelte#L2258).

---

#### `openLogsDir(): Promise<void>`  *(App.svelte:[2071](../../../app/src/App.svelte#L2071))*

**Purpose**: Symmetric to `openDataDir` for the logs directory.

**Calls**: `invoke('open_logs_dir')`.

**Triggered by**: Markup button [2259](../../../app/src/App.svelte#L2259).

---

#### `createCookiesTemplate(): Promise<void>`  *(App.svelte:[2079](../../../app/src/App.svelte#L2079))*

**Purpose**: Have Rust write a placeholder `cookies.txt` so the user can fill it in. Then auto-refresh status.

**Contract**: Clears `cookiesError` / `cookiesMessage`; captures `wasInKeyring` (`cookiesStatus?.storage === "keyring"`) before creating so the success text can tell a cf_clearance refresh apart from first-time setup. Writes `cookiesMessage` (ok/error); on success calls `refreshCookiesStatus` and flashes `cookies-template`.

**Calls**: `invoke('create_cookies_template')`, `refreshCookiesStatus()`.

**Triggered by**: Markup button [2284](../../../app/src/App.svelte#L2284) (only rendered when `cookiesStatus` is set and `storage !== "file"`).

---

#### `formatBytes(n: number): string`  *(App.svelte:[388](../../../app/src/App.svelte#L388))*

**Purpose**: Format byte count as B / KB / MB string (no GB tier — cookies files are tiny).

**Pure**. Called by markup for `cookiesStatus.size_bytes` formatting [2214](../../../app/src/App.svelte#L2214).

---

### 3.13 Settings editor (M7c)

#### `freshSettingsDraft(s: Settings): Settings`  *(App.svelte:[341](../../../app/src/App.svelte#L341))*

**Purpose**: Single clone helper for the editor draft: copies `version`, shallow-copies `ui` and `rd`, and blanks `rd.api_token` (the editor never displays it).

**Pure**. Called by `openSettingsEditor`, `saveSettings`, `revertSettingsDraft`, `applyLegacyImportConfirmed` (only when `settingsDraft` is non-null).

---

#### `openSettingsEditor(): void`  *(App.svelte:[1549](../../../app/src/App.svelte#L1549))*

**Purpose**: Initialise `settingsDraft = freshSettingsDraft(settings)` and set `settingsShown = true`.

**Contract**:
- Guard: if `settings` is null, writes `settingsMessage = "設定尚未載入"` / Kind = error and returns.
- Writes `settingsDraft`, `settingsShown`, `settingsMessage` (cleared).

**Triggered by**: Toggle button [2069](../../../app/src/App.svelte#L2069) (only opens, never via direct call).

---

#### `saveSettings(): Promise<void>`  *(App.svelte:[2095](../../../app/src/App.svelte#L2095))*

**Purpose**: Persist `settingsDraft` to disk, push to sidecar for the current session, then refresh canonical `settings` + dependent UI (theme/scale).

**Contract**:
- Guards: `settingsWriteBusy` → return; no draft → return; not `settingsValid` → `請先修正紅字欄位` + return.
- Always blanks `api_token` on save (defense in depth — Rust `update_sidecar_settings` also blanks it).
- `update_sidecar_settings` failure is non-fatal (just `console.warn`).
- After save, `loadAndApplySettings()` so canonical state matches disk, then `settingsDraft = freshSettingsDraft(updated)`.
- Writes: `settingsSaving` (set/finally), `settingsMessage`, `settingsMessageKind`, `settings`, `theme`, `settingsDraft`; flashes `settings-save`.

**Calls**:
- `invoke('write_settings', { settings: toSave })`
- `invoke('update_sidecar_settings', { settings: toSave })`
- `loadAndApplySettings()` → `invoke('read_settings')` + `applyTheme` / `applyScale`.

**Triggered by**: Markup button [2161](../../../app/src/App.svelte#L2161).

---

#### `revertSettingsDraft(): void`  *(App.svelte:[2127](../../../app/src/App.svelte#L2127))*

**Purpose**: Reset `settingsDraft` to `freshSettingsDraft(settings)` (un-saved edits discarded); `settingsMessage = "已還原為已儲存值"`, kind `info`. No-op when `settings` is null.

**Triggered by**: Markup button [2171](../../../app/src/App.svelte#L2171).

---

### 3.14 Trivial inline arrow callbacks (summary)

These are inlined in markup rather than declared at the top level; they're listed for completeness:

- `() => (activeTab = "search"|"select"|"rd"|"settings")` — tab buttons [1715, 1725, 1735, 1745](../../../app/src/App.svelte#L1715); 前往挑選 Magnet [2352](../../../app/src/App.svelte#L2352), 回到挑選 [1883](../../../app/src/App.svelte#L1883), 前往「4. 設定」設定 Token [1897](../../../app/src/App.svelte#L1897), 前往 RD 下載連結 [2488](../../../app/src/App.svelte#L2488)
- `() => (legacyShown = !legacyShown)` — toggle button [1946](../../../app/src/App.svelte#L1946)
- `() => { if (!settingsShown) openSettingsEditor(); else settingsShown = false; }` — settings toggle [2069](../../../app/src/App.svelte#L2069)
- `(e) => { e.preventDefault(); openExternal('https://real-debrid.com/apitoken').catch(...) }` — external link [1799](../../../app/src/App.svelte#L1799)
- `() => setRowsSelected(allVisibleRows, true|false)` / `() => selectOnlyRows(allVisibleRows)` — selection summary [2466–2475](../../../app/src/App.svelte#L2466)
- `(e) => setGroupPick((e.currentTarget as HTMLSelectElement).value as GroupPick)` — group-pick select [2533](../../../app/src/App.svelte#L2533)
- `() => confirmSend('all')` / `() => confirmSend('high')` — pre-send confirmation panel [1917, 1921](../../../app/src/App.svelte#L1917)
- `() => toggleCollapsed(g.url)` — per-group toggle [2557](../../../app/src/App.svelte#L2557)
- `() => setRowsSelected(rows, true|false)` — per-group 勾選本組顯示 / 取消本組顯示 [2578, 2581](../../../app/src/App.svelte#L2578)
- `() => toggleSort('name'|'size'|'tags'|'date')` — table header buttons [2606–2621](../../../app/src/App.svelte#L2606)
- `() => copyOne(m.handle_id, m.name || g.result!.code)` — per-row copy [2640, 2683](../../../app/src/App.svelte#L2640)
- `(e) => setRowSelected(m.handle_id, e.currentTarget.checked)` — per-row checkbox [2649](../../../app/src/App.svelte#L2649) (click/dblclick `stopPropagation` so the row's dblclick-copy does not fire)
- `() => copyRdRow(row)` / `() => copyRdSingleLink(row.handle_id, link.download, i)` — progress table [2783, 2815](../../../app/src/App.svelte#L2783)
- `() => removePending(p.torrent_id)` — pending row remove [2901](../../../app/src/App.svelte#L2901)

---

## 4. Call graph — top user flows

### 4.1 Boot

```
Svelte mount
└── onMount [233]
    ├── invoke('get_paths')                 → sets dataDir, logDir
    ├── loadAndApplySettings() [216]
    │   ├── invoke('read_settings')         → settings, theme
    │   ├── applyTheme(theme)               [196] → <html data-theme>
    │   └── applyScale(s.ui.scale)          [206] → CSS var + font-size
    ├── invoke('rd_has_token')              → rdHasToken
    ├── reloadPendingSilently() [225]
    │   └── invoke('pending_list')          → pendingEntries
    ├── invoke('get_legacy_default_dir')    → legacyPath, legacyShown
    └── refreshCookiesStatus()              [1355]
        └── invoke('migrate_cookies_now')   → cookiesStatus
            (on error: invoke('get_cookies_status'))
```

### 4.2 "Scrape" button click

```
button.onclick [2346]
└── startScrape [325]
    ├── parseUrlBatch(urlBatch)             (lib/scraper.ts:246)
    ├── groups = [url placeholders..., ...prevManualGroups]; sendPlanOpen = false
    ├── invoke('forget_magnets', {handleIds: staleIds})   (web handles not in manualHandleIds)
    ├── (init scrapeProgress, isScraping, runId = ++scrapeRunId, scrapeAbort)
    └── scrapeBatch(urls, cb, {signal, concurrency, delayRange, retryWaitRange})  (lib/scraper.ts:581)
        ├── per URL: invoke('fetch_javdb', ...)
        └── cb(ev: ScrapeProgressEvent)
            └── queued → 50ms timer / finally → flushScrapeEvents()  (App.svelte:650)
                → batched groups[ev.index-1] = ev.group; scrapeProgress = {done, ev.total}
                → rememberSelectableRows(...) for every settled group
```

UI re-render path: `groups` mutation → `groupProcessedCacheMap` recomputed (incrementally via per-group `WeakMap`) → derived `webGroups` / `manualGroups` / `okCount` / `errCount` / `totalRawMagnets` / `allVisibleRows` / `uniqueSelectableRows` / `selectableMagnets` update → tab badges, status bar and group lists re-render.

### 4.3 "Send to RD" button click

```
button.onclick [1885]
└── sendSelectedToRd [1021]
    ├── rdSendTriage (derived) [874]
    │   ├── buildSelectedSendItems [998]
    │   │   ├── for each group: checked rows of g.result.magnets (NOT processedRows)
    │   │   └── inline Set dedupe (first occurrence wins; web groups precede manual groups)
    │   └── summarizeRdLikelihood(classes via rowClassByHandle) (lib/rdPriority.ts:221)
    ├── low === 0 → runSendBatch(items)                    ← unchanged one-click path
    └── low  > 0  → sendPlanOpen = true; return
                    └── panel [1906] → confirmSend('all'|'high') [1048] → runSendBatch
                                    → cancelSendPlan [1073]
runSendBatch(items) [1084]
├── (sendPlanOpen = false; lastBatchStartAt; init rdSendProgress, rdSendDone, rdSendAbort)
└── sendBatch(items, cb, {signal, defaults}) (lib/rdSender.ts:150)
    ├── per item: invoke('rd_send_magnet', ...)
    └── cb(ev: RdSendBatchEvent)
        └── rdSendProgress[ev.index-1] = ev.item
            if ev.item.status !== "sending": rdSendDone = {settled-row count, ev.total}
finally:
└── reloadPendingSilently() → invoke('pending_list') → pendingEntries (pick up newly added in_pending)
```

### 4.4 "Paste magnet → register" flow

```
button.onclick [2430]
└── registerPastedMagnets [436]
    ├── parseMagnetBatch(magnetBatch) (lib/scraper.ts:256)
    ├── invoke('register_magnets', { magnets })
    ├── snapshot manualHandleIds from current MANUAL groups only
    ├── for each resp.registered: selectedHandles[id] = true; skip if already in a manual group
    └── (rememberSelectableRows; append synthetic group with url='manual://<ts>' to groups)
```

Downstream: visible-count derived recomputes, filter/sort table picks up new rows, and the send-to-RD button activates (assuming `rdHasToken`).

### 4.5 "Retry all pending" flow

```
button.onclick [2855]
└── retryAllPending [1231]
    ├── (init lastBatchStartAt, isRetryingPending, retryAbort, pendingMessage)
    └── retryPending(pendingEntries, cb, {signal}) (lib/rdSender.ts:312)
        ├── per entry: invoke('rd_check_pending', ...)
        └── cb(ev: RdRetryEvent)
            ├── completed → collect links + applyRetryEventToProgressRows → row "completed"
            ├── pending   → bump stillPending
            ├── missing   → applyRetryEventToProgressRows → row "error/rd_torrent_missing"
            ├── else      → bump errorCount, capture error_code
            └── pendingMessage = "重試中 N/M…"
    finally:
    └── reloadPendingSilently("pending_list after retry") → pendingEntries
    if completedLinks:
    └── invoke('copy_rd_links_bulk', {links})
    pendingMessage = final summary
```

### 4.6 "Save settings" flow

```
button.onclick [2161]
└── saveSettings [1560]
    ├── guard settingsWriteBusy; validate via $derived settingsValid
    ├── invoke('write_settings', { settings: toSave })   (api_token blanked)
    ├── invoke('update_sidecar_settings', { settings })  (non-fatal on failure)
    ├── loadAndApplySettings()                           → settings, theme, applyTheme, applyScale
    └── settingsDraft = freshSettingsDraft(updated)
```

### 4.7 "Apply legacy import" flow

```
button.onclick [1977]
└── applyLegacyImportConfirmed [1608]
    ├── guard settingsWriteBusy
    ├── invoke('apply_legacy_import', { sourceDir })   → LegacyImportReport
    ├── if rd_token_imported: rdHasToken = true
    ├── if env_imported:
    │   ├── loadAndApplySettings()                    → updated
    │   └── if settingsDraft: settingsDraft = freshSettingsDraft(updated)
    ├── if pending_imported > 0:
    │   └── reloadPendingSilently("pending_list after import")
    └── if cookies_imported:
        └── refreshCookiesStatus()
```

---

## 5. Markup-side notes

### 5.1 Top-level structure (Plan A modular shell)

> Note: Sections §2–§4 above retain historical pre-Plan-A line references for legacy RD/Scrape/Cookies helpers; all live markup and styling were extracted in Plan A into `app/src/app.css` and `app/src/components/*.svelte` (rendered inside `<div class="app-shell">` at [`App.svelte:1964–2229`](../../../app/src/App.svelte#L1964)).

`<div class="app-shell">` renders:
- `<Sidebar>` (4 primary nav views: `workspace`, `p115`, `rd`, `settings`, auto-collapsing to 56px Icon Rail below `860px`)
- `.workspace-column` (`header.workspace-header` with `+ 快速貼上` + `<main class="workspace-scroll">` containing `JavdbWorkspace`, `RdTasksView`, `P115View`, and `SettingsView`, hidden via `hidden={activeNav !== ...}`)
- `<StatusBar>`, `<QuickPasteModal>`, and `<ToastHost>`

All global design tokens, buttons, `.table-wrap`, `.data-table`, `.bulk-bar`, `.modal`, and `.app-shell` rules live in [`app/src/app.css`](../../../app/src/app.css); per-view layout rules live in each component's scoped `<style>` block (`App.svelte` has no `<style>` block).

---

## 6. Plan A Layout Invariants & 115 / Quick-Paste Edge-Case Contracts

### 6.1 Layout & Viewport Invariants (`app/src/app.css` + `app/src/components/*.svelte`)

- **Table containment & horizontal-overflow prevention**:
  - Every `<table class="data-table">` (`JavdbWorkspace.svelte:358`, `RdTasksView.svelte:132, 292`, `P115View.svelte:204, 373`) is wrapped in `<div class="table-wrap">` (`width: 100%; max-width: 100%; overflow-x: auto; border: 1px solid var(--color-border); border-radius: 8px;` in `app.css:370-377`).
  - `table.data-table` uses `table-layout: fixed` (`app.css:379-385`) with explicit `<colgroup>` column widths and `td.wrap-cell` (`overflow-wrap: anywhere; word-break: break-all;` at `app.css:395-399`) so long CJK/emoji filenames and redacted URIs wrap cleanly without clipping right-hand `"狀態"` / `"動作"` columns at `1080×760`.
- **Per-component layout rules**:
  - `P115View.svelte`: cloud progress flex container sits inside an inner `<div class="progress-cell">` inside `<td>` (`P115View.svelte:399`) rather than setting `display: flex` on `<td>`; `.wp-group { min-width: 0; max-width: 100%; }` and `.wp-input { flex: 1 1 180px; min-width: 0; max-width: 100%; }` (`:437-446`); cloud tasks `{#each}` uses composite unique key `` `${task.info_hash}:${task.file_id}:${idx}` `` (`:390`) so empty or duplicate `info_hash` values never trigger Svelte 5 `each_key_duplicate`.
  - `RdTasksView.svelte`: `.link-row` sets `min-width: 0` (`:445`) and `.link-row input` sets `min-width: 0; width: 100%;` (`:448-451`) so browser default input width cannot push the RD progress table past `.table-wrap`.
  - `SettingsView.svelte`: `.settings-layout` uses `grid-template-columns: 168px minmax(0, 1fr)` (`:799`, collapsing to `minmax(0, 1fr)` at `@media (max-width: 820px)` `:888-891`), `.settings-content` sets `min-width: 0` (`:804-806`), and `.path-list` uses `5.5rem minmax(0, 1fr)` (`:871-876`).
  - `StatusBar.svelte`: `.statusbar` uses `min-height: 30px; height: auto; flex-wrap: wrap; padding: 0.2rem 0.75rem;` (`:94-108`) so status items, build metadata (`.status-version`, `tabular-nums`), and theme toggle never clip vertically at `ui.scale >= 1.5`.
  - `app/src/app.css`: `body` uses `font-size: 0.875rem` (`:80-82`, scaling proportionally with `--ui-scale` / root `fontSize`), `.card` sets `min-width: 0` (`:268`), `.workspace-scroll` sets `min-width: 0; overflow-x: hidden; overflow-y: auto;` (`:521-528`), and `.workspace-scroll > div` sets `min-width: 0` (`:530-532`).

### 6.2 115 & Quick-Paste State Contracts (`App.svelte`)

- **Monotonic manual group keys (`manualGroupSeq`, `App.svelte:437, 476`)**: `registerMagnetsIntoGroups` generates `` `manual://${Date.now()}-${++manualGroupSeq}` `` so rapid same-millisecond pastes never collide on `g.url`.
- **`handleQuickPasteSubmit` all-invalid guard (`App.svelte:531-596`)**: splits mixed JavDB URLs, `magnet:`, and `ed2k://` links; when `urls.length === 0 && magRes.added === 0 && magRes.skippedExisting === 0 && ed2kRes.added === 0 && ed2kRes.skippedExisting === 0 && invalidTotal > 0`, sets `quickPasteError` and returns `false` (keeps modal open) instead of showing an `ok` toast.
- **`startP115QrLogin` abort state sync (`App.svelte:1572-1576`)**: once `await invoke("p115_qr_complete", ...)` succeeds, ALWAYS updates `p115HasCookies = login.logged_in`, `p115UidMasked = login.uid_masked`, and `p115CircuitBreak = null` even if `controller.signal.aborted` (skipping only QR UI message/flash updates when aborted), keeping frontend state synchronized with the Rust keyring + sidecar write.
- **`saveP115Cookies` verification error surfacing (`App.svelte:1640-1690`)**: after `p115_save_cookies`, runs `p115_check_session`; if verification throws, surfaces `kind: "error"` (`115 Cookie 已存進系統金鑰圈，但連線驗證失敗：...`) and sets `p115CircuitBreak = "p115_auth_expired"` when `errText(e) === "p115_auth_expired"`.
- **`p115Logout` `isP115Sending` guard (`App.svelte:1692-1701`, `SettingsView.svelte:339`)**: disables `"登出 115"` in `SettingsView` while `isP115Sending` is true, and early-returns with an `info` message in `p115Logout` if called during an active batch send.
- **`sendSelectedToP115` / `cancelP115Send` (`App.svelte:1785-1876`)**:
  - Reactive `isCancelingP15Send` (`App.svelte:241`) is set `true` in `cancelP115Send()` (`:1874`) and reset `false` in `sendSelectedToP115()` `finally` (`:1868`), disabling `"取消送出"` and rendering `"取消中…"` in `P115View` (`:297-299`).
  - Passes `wpPathId: trimmedWp` (string, including explicit `""`) to `sendP115OfflineBatch` (`:1838`) so clearing the input overrides any saved default `wp_path_id`.
- **`loadP115Tasks` `p115_auth_expired` surfacing (`App.svelte:1892-1919`)**: sets `p115CircuitBreak = "p115_auth_expired"` when `errText(e) === "p115_auth_expired"` (displaying the `"前往設定重新登入"` banner in `P115View`), and clears `p115CircuitBreak = null` on `p115_task_list` success (as well as `p115CheckSession` when `s.valid`).

---

## Download Manager UI & Event Wiring

- **`Sidebar.svelte`**:
  - `NavId = "workspace" | "p115" | "rd" | "downloads" | "settings"` ([Sidebar.svelte:2](app/src/components/Sidebar.svelte:2)), `NAV_ORDER = ["workspace", "p115", "rd", "downloads", "settings"]` ([Sidebar.svelte:26](app/src/components/Sidebar.svelte:26)).
  - Accepts `downloadsBadge: string` ([Sidebar.svelte:10](app/src/components/Sidebar.svelte:10)) and renders the `"本機下載"` nav button (`data-nav-item="downloads"` at [Sidebar.svelte:140](app/src/components/Sidebar.svelte:140)) under the task queue group.
- **`DownloadsView.svelte`**:
  - Svelte 5 runes component (`app/src/components/DownloadsView.svelte`) rendering target directory controls (`onPickDir`, `onOpenDir`), concurrency selector (`1`–`5`, `onChangeConcurrency`), batch actions (`全部開始`, `全部暫停`, `重試失敗項`, `複製全部連結`, `清除已完成`), summary badges, and per-item progress/speed/ETA/error/action rows.
- **`RdTasksView.svelte`**:
  - Accepts `downloadCount: number` ([RdTasksView.svelte:23](app/src/components/RdTasksView.svelte:23)) and `onGoToDownloads: () => void` ([RdTasksView.svelte:35](app/src/components/RdTasksView.svelte:35)), rendering the `"前往本機下載（{downloadCount}）"` shortcut button ([RdTasksView.svelte:85-86](app/src/components/RdTasksView.svelte:85)).
- **`App.svelte`**:
  - On mount, registers `listen<DownloadProgressEvent>("download://progress", ...)` ([App.svelte:421](app/src/App.svelte:421)) and `listen<DownloadStateEvent>("download://state", ...)` ([App.svelte:430](app/src/App.svelte:430)) **before** invoking `download_list` ([App.svelte:446](app/src/App.svelte:446)) so no initial state events are missed; both unlisten callbacks are cleaned up on destroy.
  - When `download://state` arrives with `reason === "disk_full_circuit_break"` ([App.svelte:432](app/src/App.svelte:432)), triggers `pushToast("error", "磁碟空間不足，已自動暫停其餘排隊下載任務。")`.


---

## Sehuatang Cookies Settings Card (`App.svelte`, `SettingsView.svelte`)

- **`App.svelte`**:
  - Holds reactive state `sehuatangCookiesStatus`, `sehuatangCookiesError`, `sehuatangCookiesMessage`, `sehuatangCookiesPasteOpen`, `sehuatangCookiesPasteInput`, `sehuatangCookiesSaving`, `sehuatangCookiesClearArmed`, `sehuatangCookiesClearing` ([App.svelte:245-252](app/src/App.svelte#L245-L252)).
  - Handlers ([App.svelte:1927-2015](app/src/App.svelte#L1927-L2015)) invoke `get_sehuatang_cookies_status`, `save_sehuatang_cookies`, and `clear_sehuatang_cookies`, mapping `sehuatang_cookies_empty`, `sehuatang_cookies_too_large`, `sehuatang_cookies_invalid`, and `sehuatang_cookies_cleared_sidecar_stale`.
- **`SettingsView.svelte`**:
  - Renders the `色花堂（sehuatang.org）Cookies` card ([SettingsView.svelte:570](app/src/components/SettingsView.svelte#L570)) displaying keyring status (`SEHUATANG_COOKIES.JavDBMagnet`), paste-to-save form, refresh button, and two-step clear confirmation.
