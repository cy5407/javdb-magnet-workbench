<script lang="ts">
  import { onDestroy, onMount, tick } from "svelte";
  import { invoke } from "@tauri-apps/api/core";
  import { listen, type UnlistenFn } from "@tauri-apps/api/event";
  import { createFlashController } from "./lib/flashAction";
  import {
    DEFAULT_DOWNLOAD_CONCURRENCY,
    type DownloadItem,
    type DownloadProgressEvent,
    type DownloadStateEvent,
  } from "./lib/downloadTypes";
  import {
    applyProgressEvent,
    collectAllDownloadUrls,
    formatDownloadsBadge,
  } from "./lib/downloadUtils";
  import {
    CONCURRENT_DELAY_RANGE_MS,
    CONCURRENT_RETRY_WAIT_RANGE_MS,
    DEFAULT_CONCURRENT_SCRAPE_WORKERS,
    parseUrlBatch,
    scrapeBatch,
    type ScrapeProgressEvent,
  } from "./lib/scraper";
  import { errText } from "./lib/errText";
  import {
    dedupeByHandleId,
    isManualGroup,
    pickRdReadyRow,
    processGroupRows,
  } from "./lib/magnetUtils";
  import {
    classifyRow,
    summarizeRdLikelihood,
    type RdCandidate,
    type RdPickTier,
    type RdRowClass,
  } from "./lib/rdPriority";
  import {
    DEFAULT_P115_QR_APP,
    validateP115WpPathId,
    validateSettingsDraft,
  } from "./lib/settingsValidation";
  import { parseMixedLinks } from "./lib/ed2k";
  import { encodeQrSvgData, type QrSvgData } from "./lib/qrSvg";
  import {
    MAX_P115_FRONTEND_BATCH,
    p115ErrorMessage,
    sendP115OfflineBatch,
    type P115BatchProgressEvent,
  } from "./lib/p115Sender";
  import {
    applyRetryEventToProgressRows,
    buildRdDisplayRows,
    collectDownloadLinksFromRow,
    DEFAULT_RD_RETRY_CONCURRENCY,
    DEFAULT_RD_SEND_CONCURRENCY,
    rdErrorMessage,
    retryPending,
    sendBatch,
    sortCompletedRowsByCompletionTime,
    type RdRetryEvent,
    type RdSendBatchEvent,
    type RdSendItem,
  } from "./lib/rdSender";
  import {
    defaultFilterState,
    type CookiesStatus,
    type CopyBulkResult,
    type CopyRdLinksBulkResult,
    type Ed2kRow,
    type FilterState,
    type GroupPick,
    type LegacyImportPreview,
    type LegacyImportReport,
    type MagnetRow,
    type P115CircuitBreakCode,
    type P115HasCookiesResult,
    type P115LoginResult,
    type P115OfflineItemResult,
    type P115QrApp,
    type P115QrPollResult,
    type P115QrStartResult,
    type P115SessionStatus,
    type P115TaskListResult,
    type PathInfo,
    type PendingEntry,
    type PingResponse,
    type RdSendProgress,
    type RdUserInfo,
    type RegisterEd2kResult,
    type ScrapedGroup,
    type SehuatangCookiesStatus,
    type Settings,
    type SortColumn,
    type SortDirection,
    type Theme,
  } from "./lib/types";
  import Sidebar, { type NavId } from "./components/Sidebar.svelte";
  import StatusBar from "./components/StatusBar.svelte";
  import ToastHost, { type ToastItem } from "./components/ToastHost.svelte";
  import QuickPasteModal from "./components/QuickPasteModal.svelte";
  import JavdbWorkspace from "./components/JavdbWorkspace.svelte";
  import RdTasksView from "./components/RdTasksView.svelte";
  import DownloadsView from "./components/DownloadsView.svelte";
  import P115View from "./components/P115View.svelte";
  import SettingsView, { type SettingsSection } from "./components/SettingsView.svelte";

  // ---- Shell & navigation state --------------------------------------
  let activeNav = $state<NavId>("workspace");
  let settingsSection = $state<SettingsSection>("accounts");
  let sidebarCollapsed = $state(false);
  let quickPasteOpen = $state(false);
  let quickPasteBusy = $state(false);
  let quickPasteError = $state("");

  // Toast notifications
  let toasts = $state<ToastItem[]>([]);
  let nextToastId = 1;
  const toastTimers = new Map<number, ReturnType<typeof setTimeout>>();

  function dismissToast(id: number) {
    const t = toastTimers.get(id);
    if (t) {
      clearTimeout(t);
      toastTimers.delete(id);
    }
    toasts = toasts.filter((item) => item.id !== id);
  }

  function pushToast(
    kind: ToastItem["kind"],
    text: string,
    action?: { label: string; onAction: () => void },
  ) {
    const id = nextToastId++;
    toasts = [
      ...toasts.slice(-3),
      { id, kind, text, actionLabel: action?.label, onAction: action?.onAction },
    ];
    const timer = setTimeout(() => dismissToast(id), 4500);
    toastTimers.set(id, timer);
  }

  function switchNav(next: NavId) {
    if (activeNav === "settings" && next !== "settings") {
      if (p115QrAbort) cancelP115Qr();
      cookiesClearArmed = false;
      sehuatangCookiesClearArmed = false;
    }
    activeNav = next;
  }

  function selectSettingsSection(sec: SettingsSection) {
    if (settingsSection === "accounts" && sec !== "accounts") {
      if (p115QrAbort) cancelP115Qr();
      cookiesClearArmed = false;
      sehuatangCookiesClearArmed = false;
    }
    settingsSection = sec;
  }

  function jumpToSettings(sec: SettingsSection) {
    switchNav("settings");
    selectSettingsSection(sec);
  }

  // ---- App paths, theme, settings ------------------------------------
  let dataDir = $state("（載入中）");
  let logDir = $state("（載入中）");
  let theme = $state<Theme>("light");
  let settings = $state<Settings | null>(null);
  let settingsDraft = $state<Settings | null>(null);
  let settingsSaving = $state(false);
  let isThemeSaving = $state(false);
  let settingsMessage = $state("");
  let settingsMessageKind = $state<"ok" | "error" | "info">("info");
  let pingMessage = $state("");
  let sidecarLabel = $state("Sidecar 待命");

  // ---- Scrape / selection state --------------------------------------
  let urlBatch = $state("");
  let groups = $state<ScrapedGroup[]>([]);
  let scrapeProgress = $state<{ done: number; total: number }>({ done: 0, total: 0 });
  let isScraping = $state(false);
  let scrapeAbort: AbortController | null = null;
  let scrapeRunId = 0;

  let filter = $state<FilterState>(defaultFilterState());
  let minSizeInput = $state("");
  let maxSizeInput = $state("");
  let sortColumn = $state<SortColumn | null>(null);
  let sortDirection = $state<SortDirection>("asc");
  let collapsed = $state<Record<string, boolean>>({});
  let selectedHandles = $state<Record<string, boolean>>({});

  // ---- Real-Debrid state ---------------------------------------------
  let rdHasToken = $state(false);
  let rdUser = $state<RdUserInfo | null>(null);
  let rdTokenInput = $state("");
  let rdShowToken = $state(false);
  let rdMessage = $state("");
  let rdSendProgress = $state<RdSendProgress[]>([]);
  let rdSendDone = $state<{ done: number; total: number }>({ done: 0, total: 0 });
  let isRdSending = $state(false);
  let isCancelingSend = $state(false);
  let rdSendAbort: AbortController | null = null;
  let sendPlanOpen = $state(false);
  let pendingEntries = $state<PendingEntry[]>([]);
  let isRetryingPending = $state(false);
  let isMutatingPending = $state(false);
  let lastBatchStartAt = $state(new Date().toISOString());
  let retryAbort: AbortController | null = null;
  let pendingMessage = $state<{ kind: "ok" | "info" | "error"; text: string } | null>(null);

  // ---- Local Downloads state -----------------------------------------
  let downloadItems = $state<DownloadItem[]>([]);
  let downloadBusy = $state(false);
  let downloadStatusMessage = $state<{ kind: "ok" | "info" | "error"; text: string } | null>(null);
  let disposed = false;
  let unlistenDownloadProgress: UnlistenFn | null = null;
  let unlistenDownloadState: UnlistenFn | null = null;

  let downloadDir = $derived(settings?.download?.download_dir ?? "");
  let downloadMaxConcurrency = $derived(
    settings?.download?.max_concurrency ?? DEFAULT_DOWNLOAD_CONCURRENCY,
  );
  let downloadsBadgeText = $derived(formatDownloadsBadge(downloadItems));

  // ---- Legacy import & JavDB cookies state ---------------------------
  let legacyPath = $state("");
  let legacyPreview = $state<LegacyImportPreview | null>(null);
  let legacyReport = $state<LegacyImportReport | null>(null);
  let legacyBusy = $state(false);
  let legacyError = $state("");

  let cookiesStatus = $state<CookiesStatus | null>(null);
  let cookiesError = $state("");
  let cookiesMessage = $state<{ kind: "ok" | "info" | "error"; text: string } | null>(null);
  let cookiesPasteOpen = $state(false);
  let cookiesPasteInput = $state("");
  let cookiesSaving = $state(false);
  let cookiesClearArmed = $state(false);
  let cookiesClearing = $state(false);

  let sehuatangCookiesStatus = $state<SehuatangCookiesStatus | null>(null);
  let sehuatangCookiesError = $state("");
  let sehuatangCookiesMessage = $state<{ kind: "ok" | "info" | "error"; text: string } | null>(null);
  let sehuatangCookiesPasteOpen = $state(false);
  let sehuatangCookiesPasteInput = $state("");
  let sehuatangCookiesSaving = $state(false);
  let sehuatangCookiesClearArmed = $state(false);
  let sehuatangCookiesClearing = $state(false);

  // ---- 115 Cloud Offline state ---------------------------------------
  let p115HasCookies = $state(false);
  let p115UidMasked = $state("");
  let p115QrApp = $state<P115QrApp>(DEFAULT_P115_QR_APP);
  let p115QrState = $state<
    | "idle"
    | "requesting_token"
    | "waiting_scan"
    | "scanned_pending_confirm"
    | "exchanging_cookie"
    | "logged_in"
    | "cancelled"
    | "expired"
    | "error"
  >("idle");
  let p115QrSvg = $state<QrSvgData | null>(null);
  let p115QrMessage = $state("");
  let isP115QrActive = $state(false);
  let p115QrAbort: AbortController | null = null;
  let p115BusyAuth = $state(false);
  let p115CookieInput = $state("");
  let p115SettingsMessage = $state<{ kind: "ok" | "info" | "error"; text: string } | null>(null);

  let ed2kRows = $state<Ed2kRow[]>([]);
  let selectedEd2kHandles = $state<Record<string, boolean>>({});
  let p115ItemStatus = $state<Record<string, P115OfflineItemResult | { status: "unknown" }>>({});
  let isP115Sending = $state(false);
  let isCancelingP15Send = $state(false);
  let p115SendAbort: AbortController | null = null;
  let p115SendMessage = $state<{ kind: "ok" | "info" | "error"; text: string } | null>(null);
  let p115CircuitBreak = $state<P115CircuitBreakCode | null>(null);
  let p115TaskList = $state<P115TaskListResult | null>(null);
  let p115TaskPage = $state(1);
  let p115TasksLoading = $state(false);
  let p115TasksMessage = $state<{ kind: "ok" | "info" | "error"; text: string } | null>(null);
  let p115WpPathIdInput = $state("");
  let p115WpPathIdMessage = $state<{ kind: "ok" | "info" | "error"; text: string } | null>(null);

  let settingsWriteBusy = $derived(isThemeSaving || settingsSaving || legacyBusy);
  let settingsErrors = $derived<Record<string, string>>(
    settingsDraft ? validateSettingsDraft(settingsDraft) : {},
  );
  let settingsValid = $derived(Object.keys(settingsErrors).length === 0);
  let p115WpPathIdError = $derived(validateP115WpPathId(p115WpPathIdInput.trim()));

  let ed2kSelectedCount = $derived.by(() => {
    let count = 0;
    for (const r of ed2kRows) {
      if (selectedEd2kHandles[r.handle_id]) count += 1;
    }
    return count;
  });

  const flash = createFlashController();
  onDestroy(() => {
    disposed = true;
    unlistenDownloadProgress?.();
    unlistenDownloadState?.();
    unlistenDownloadProgress = null;
    unlistenDownloadState = null;
    flash.dispose();
    p115QrAbort?.abort();
    p115SendAbort?.abort();
    scrapeAbort?.abort();
    scrapeRunId += 1;
    rdSendAbort?.abort();
    retryAbort?.abort();
    for (const t of toastTimers.values()) clearTimeout(t);
    toastTimers.clear();
  });

  // ---- Helpers -------------------------------------------------------
  function applyTheme(t: Theme) {
    document.documentElement.dataset.theme = t;
  }

  function applyScale(raw: string) {
    let scale = 1;
    if (raw && raw.toLowerCase() !== "auto") {
      const v = parseFloat(raw);
      if (isFinite(v) && v >= 0.5 && v <= 3.0) scale = v;
    }
    document.documentElement.style.setProperty("--ui-scale", String(scale));
    document.documentElement.style.fontSize = `${scale * 16}px`;
  }

  function freshSettingsDraft(s: Settings): Settings {
    return {
      version: s.version,
      ui: { ...s.ui },
      rd: { ...s.rd, api_token: "" },
      p115: {
        qr_app: s.p115?.qr_app ?? DEFAULT_P115_QR_APP,
        wp_path_id: s.p115?.wp_path_id ?? "",
      },
      download: {
        download_dir: s.download?.download_dir ?? "",
        max_concurrency: s.download?.max_concurrency ?? DEFAULT_DOWNLOAD_CONCURRENCY,
      },
    };
  }

  async function loadAndApplySettings(): Promise<Settings> {
    const raw = await invoke<Settings>("read_settings");
    const s: Settings = {
      ...raw,
      p115: {
        qr_app: raw.p115?.qr_app ?? DEFAULT_P115_QR_APP,
        wp_path_id: raw.p115?.wp_path_id ?? "",
      },
      download: {
        download_dir: raw.download?.download_dir ?? "",
        max_concurrency: raw.download?.max_concurrency ?? DEFAULT_DOWNLOAD_CONCURRENCY,
      },
    };
    settings = s;
    settingsDraft = freshSettingsDraft(s);
    p115QrApp = s.p115.qr_app;
    p115WpPathIdInput = s.p115.wp_path_id;
    theme = s.ui.theme as Theme;
    applyTheme(theme);
    applyScale(s.ui.scale);
    return s;
  }

  async function reloadPendingSilently(context = "pending_list") {
    try {
      pendingEntries = await invoke<PendingEntry[]>("pending_list");
    } catch (e) {
      console.warn(`${context} failed:`, e);
    }
  }

  function formatBytes(n: number): string {
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1024 / 1024).toFixed(1)} MB`;
  }

  onMount(async () => {
    try {
      const paths = await invoke<PathInfo>("get_paths");
      dataDir = paths.data_dir;
      logDir = paths.log_dir;
    } catch (e) {
      dataDir = `錯誤：${e}`;
      logDir = `錯誤：${e}`;
    }

    try {
      await loadAndApplySettings();
    } catch (e) {
      console.error("read_settings failed:", e);
      pushToast("error", `讀取設定失敗：${e}`);
    }

    try {
      const r = await invoke<{ present: boolean }>("rd_has_token");
      rdHasToken = r.present;
    } catch (e) {
      console.warn("rd_has_token failed:", e);
    }
    await reloadPendingSilently();

    try {
      const r115 = await invoke<P115HasCookiesResult>("p115_has_cookies");
      p115HasCookies = r115.present;
    } catch (e) {
      console.warn("p115_has_cookies failed:", e);
    }

    try {
      const def = await invoke<string>("get_legacy_default_dir");
      if (def && def.trim().length > 0) {
        legacyPath = def;
      }
    } catch (e) {
      console.warn("get_legacy_default_dir failed:", e);
    }

    try {
      const uProgress = await listen<DownloadProgressEvent>("download://progress", (event) => {
        downloadItems = applyProgressEvent(downloadItems, event.payload);
      });
      if (disposed) {
        uProgress();
      } else {
        unlistenDownloadProgress = uProgress;
      }

      const uState = await listen<DownloadStateEvent>("download://state", (event) => {
        downloadItems = event.payload.items;
        if (event.payload.reason === "disk_full_circuit_break") {
          pushToast("error", "磁碟空間不足，已自動暫停其餘排隊下載任務。");
        }
      });
      if (disposed) {
        uState();
      } else {
        unlistenDownloadState = uState;
      }
    } catch (e) {
      console.warn("download event listen failed:", e);
    }

    try {
      downloadItems = await invoke<DownloadItem[]>("download_list");
    } catch (e) {
      console.warn("download_list failed:", e);
    }

    await refreshCookiesStatus();
    await refreshSehuatangCookiesStatus();
  });

  // ---- Theme & Sidecar -----------------------------------------------
  async function toggleTheme() {
    if (settingsWriteBusy) return;
    if (settings === null) {
      pushToast("error", "設定尚未載入");
      return;
    }
    const oldTheme = theme;
    const oldSettingsTheme = settings.ui.theme;
    const oldDraftTheme = settingsDraft ? settingsDraft.ui.theme : undefined;
    const newTheme: Theme = theme === "light" ? "dark" : "light";
    const settingsRef = settings;

    isThemeSaving = true;
    theme = newTheme;
    applyTheme(newTheme);
    settings.ui.theme = newTheme;

    try {
      await invoke("write_settings", { settings });
      if (settingsDraft) {
        settingsDraft.ui.theme = newTheme;
      }
      pushToast("ok", `主題已切換為 ${newTheme}`);
    } catch (e) {
      theme = oldTheme;
      if (settings === settingsRef) {
        settings.ui.theme = oldSettingsTheme;
      }
      if (settingsDraft && oldDraftTheme !== undefined) {
        settingsDraft.ui.theme = oldDraftTheme;
      }
      applyTheme(oldTheme);
      console.error("write_settings failed:", e);
      pushToast("error", `儲存設定失敗：${e}`);
    } finally {
      isThemeSaving = false;
    }
  }

  async function pingSidecar() {
    pingMessage = "（ping 中…）";
    try {
      const resp = await invoke<PingResponse>("sidecar_ping");
      pingMessage = `回應正常 — 已執行 ${resp.uptime_seconds} 秒，request_id ${resp.request_id}`;
      sidecarLabel = `Sidecar 正常（${resp.uptime_seconds}s）`;
      flash.flash("ping-sidecar");
    } catch (e) {
      pingMessage = `錯誤：${e}`;
      sidecarLabel = "Sidecar 異常";
    }
  }

  // ---- Quick Paste & registration ------------------------------------
  let manualGroupSeq = 0;

  async function registerMagnetsIntoGroups(magnets: string[]): Promise<{
    added: number;
    skippedExisting: number;
    invalidCount: number;
  }> {
    const resp = await invoke<{
      registered: { handle_id: string; magnet_redacted: string; name: string; deduped: boolean }[];
      invalid: string[];
    }>("register_magnets", { magnets });

    const manualIds = new Set<string>();
    for (const g of groups) {
      if (!isManualGroup(g) || !g.result) continue;
      for (const m of g.result.magnets) manualIds.add(m.handle_id);
    }

    const newRows: MagnetRow[] = [];
    let skippedExisting = 0;
    for (const r of resp.registered) {
      selectedHandles[r.handle_id] = true;
      if (manualIds.has(r.handle_id)) {
        skippedExisting += 1;
        continue;
      }
      manualIds.add(r.handle_id);
      newRows.push({
        handle_id: r.handle_id,
        name: r.name,
        size: "",
        tags: [],
        date: "",
        magnet_redacted: r.magnet_redacted,
      });
    }

    if (newRows.length > 0) {
      rememberSelectableRows(newRows);
      const syntheticUrl = `manual://${Date.now()}-${++manualGroupSeq}`;
      groups = [
        ...groups,
        {
          url: syntheticUrl,
          status: "ok" as const,
          finished_at: new Date().toISOString(),
          error: null,
          result: {
            engine: "manual",
            url: syntheticUrl,
            code: `(直接貼上 ${newRows.length})`,
            title: "",
            magnet_count: newRows.length,
            magnets: newRows,
          },
        },
      ];
    }

    return {
      added: newRows.length,
      skippedExisting,
      invalidCount: resp.invalid.length,
    };
  }

  async function registerEd2kLinks(links: string[]): Promise<{
    added: number;
    skippedExisting: number;
    invalidCount: number;
  }> {
    const resp = await invoke<RegisterEd2kResult>("p115_register_ed2k", { links });
    const existingIds = new Set(ed2kRows.map((r) => r.handle_id));
    const newRows: Ed2kRow[] = [];
    let skippedExisting = 0;
    for (const r of resp.registered) {
      selectedEd2kHandles[r.handle_id] = true;
      if (existingIds.has(r.handle_id)) {
        skippedExisting += 1;
        continue;
      }
      existingIds.add(r.handle_id);
      newRows.push(r);
    }
    if (newRows.length > 0) {
      ed2kRows = [...ed2kRows, ...newRows];
    }
    return {
      added: newRows.length,
      skippedExisting,
      invalidCount: resp.invalid.length,
    };
  }

  async function handleQuickPasteSubmit(rawText: string): Promise<boolean> {
    quickPasteError = "";
    const urls = parseUrlBatch(rawText);
    const mixed = parseMixedLinks(rawText);

    if (urls.length === 0 && mixed.magnets.length === 0 && mixed.ed2k.length === 0) {
      quickPasteError =
        mixed.invalidEd2k.length > 0
          ? `偵測到 ${mixed.invalidEd2k.length} 筆格式無效的 ed2k:// 連結。`
          : "未偵測到有效的 JavDB / 色花堂網址、magnet: 或 ed2k:// 連結。";
      return false;
    }

    quickPasteBusy = true;
    try {
      let magRes = { added: 0, skippedExisting: 0, invalidCount: 0 };
      let ed2kRes = { added: 0, skippedExisting: 0, invalidCount: 0 };

      if (urls.length > 0) {
        const prefix = urlBatch.trim().length > 0 ? `${urlBatch.trimEnd()}\n` : "";
        urlBatch = `${prefix}${urls.join("\n")}\n`;
      }
      if (mixed.magnets.length > 0) {
        magRes = await registerMagnetsIntoGroups(mixed.magnets);
      }
      if (mixed.ed2k.length > 0) {
        ed2kRes = await registerEd2kLinks(mixed.ed2k);
      }

      const parts: string[] = [];
      if (urls.length > 0) parts.push(`${urls.length} 筆 JavDB / 色花堂網址`);
      if (magRes.added > 0) parts.push(`${magRes.added} 筆 Magnet（RD）`);
      if (ed2kRes.added > 0) parts.push(`${ed2kRes.added} 筆 ed2k（115）`);
      if (magRes.skippedExisting + ed2kRes.skippedExisting > 0) {
        parts.push(`略過 ${magRes.skippedExisting + ed2kRes.skippedExisting} 筆重複`);
      }
      const invalidTotal = magRes.invalidCount + ed2kRes.invalidCount + mixed.invalidEd2k.length;
      if (
        urls.length === 0 &&
        magRes.added === 0 &&
        magRes.skippedExisting === 0 &&
        ed2kRes.added === 0 &&
        ed2kRes.skippedExisting === 0 &&
        invalidTotal > 0
      ) {
        quickPasteError = `偵測到 ${invalidTotal} 筆格式無效或超過上限的連結，未匯入任何項目。`;
        return false;
      }
      if (invalidTotal > 0) parts.push(`忽略 ${invalidTotal} 筆無效`);

      let action: { label: string; onAction: () => void } | undefined;
      if (ed2kRes.added > 0 && activeNav !== "p115") {
        action = { label: "前往 115 離線", onAction: () => switchNav("p115") };
      } else if ((magRes.added > 0 || urls.length > 0) && activeNav !== "workspace") {
        action = { label: "前往擷取與挑選", onAction: () => switchNav("workspace") };
      }

      pushToast("ok", `已匯入：${parts.join("、")}`, action);
      return true;
    } catch (e) {
      quickPasteError = `加入失敗：${e}`;
      return false;
    } finally {
      quickPasteBusy = false;
    }
  }

  // ---- Scrape & selection --------------------------------------------
  async function startScrape() {
    if (isScraping) return;
    const urls = parseUrlBatch(urlBatch);
    if (urls.length === 0) {
      pushToast("error", "批次中沒有有效的 JavDB 網址");
      return;
    }

    const prevManualGroups = manualGroups;
    const survivingManualIds = manualHandleIds;
    const staleIds: string[] = [];
    for (const g of webGroups) {
      if (g.result) {
        for (const m of g.result.magnets) {
          if (!survivingManualIds.has(m.handle_id)) staleIds.push(m.handle_id);
        }
      }
    }

    groups = [
      ...urls.map((url) => ({
        url,
        status: "pending" as const,
        result: null,
        error: null,
        finished_at: null,
      })),
      ...prevManualGroups,
    ];
    sendPlanOpen = false;
    if (staleIds.length > 0) {
      try {
        await invoke("forget_magnets", { handleIds: staleIds });
      } catch (e) {
        console.warn("forget_magnets (stale scrape handles) failed:", e);
      }
    }

    scrapeProgress = { done: 0, total: urls.length };
    isScraping = true;
    const runId = ++scrapeRunId;
    const controller = new AbortController();
    scrapeAbort = controller;

    // Batch rapid onProgress events (50ms window) to avoid O(N^2) reactive
    // recomputation on every single URL completion, then flush synchronously on finish.
    const pendingScrapeEvents: ScrapeProgressEvent[] = [];
    let scrapeFlushTimer: ReturnType<typeof setTimeout> | null = null;

    const flushScrapeEvents = () => {
      if (scrapeFlushTimer !== null) {
        clearTimeout(scrapeFlushTimer);
        scrapeFlushTimer = null;
      }
      if (pendingScrapeEvents.length === 0) return;
      const batch = pendingScrapeEvents.splice(0, pendingScrapeEvents.length);
      if (scrapeRunId !== runId) return;

      const nextGroups = groups.slice();
      let nextProgress = scrapeProgress;
      const newMagnets: MagnetRow[] = [];
      for (const ev of batch) {
        nextGroups[ev.index - 1] = ev.group;
        nextProgress = { done: ev.done ?? ev.index, total: ev.total };
        if (ev.group.result) {
          for (const m of ev.group.result.magnets) {
            newMagnets.push(m);
          }
        }
      }
      groups = nextGroups;
      scrapeProgress = nextProgress;
      if (newMagnets.length > 0) {
        rememberSelectableRows(newMagnets);
      }
    };

    try {
      await scrapeBatch(
        urls,
        (ev: ScrapeProgressEvent) => {
          if (scrapeRunId !== runId) return;
          pendingScrapeEvents.push(ev);
          if (scrapeFlushTimer === null) {
            scrapeFlushTimer = setTimeout(flushScrapeEvents, 50);
          }
        },
        {
          signal: controller.signal,
          concurrency: DEFAULT_CONCURRENT_SCRAPE_WORKERS,
          delayRange: CONCURRENT_DELAY_RANGE_MS,
          retryWaitRange: CONCURRENT_RETRY_WAIT_RANGE_MS,
        },
      );
    } finally {
      flushScrapeEvents();
      if (scrapeRunId === runId) {
        isScraping = false;
        scrapeAbort = null;
      }
    }
  }

  function cancelScrape() {
    scrapeAbort?.abort();
    scrapeRunId += 1;
    isScraping = false;
    scrapeAbort = null;
  }

  async function clearResults() {
    if (isRdSending || isRetryingPending || isMutatingPending) return;
    if (isScraping) {
      scrapeAbort?.abort();
    }
    scrapeRunId += 1;
    isScraping = false;
    scrapeAbort = null;
    const ids: string[] = [];
    for (const g of groups) {
      if (g.result) {
        for (const m of g.result.magnets) ids.push(m.handle_id);
      }
    }
    groups = [];
    scrapeProgress = { done: 0, total: 0 };
    collapsed = {};
    selectedHandles = {};
    sendPlanOpen = false;
    if (ids.length > 0) {
      try {
        const forgotten = await invoke<number>("forget_magnets", { handleIds: ids });
        pushToast("info", `已清空 ${forgotten} 筆磁力 handle`);
      } catch (e) {
        console.warn("forget_magnets failed:", e);
        pushToast("info", "結果已清空");
      }
    } else {
      pushToast("info", "結果已清空");
    }
    flash.flash("scrape-clear");
  }

  async function copyOne(handle_id: string, label: string) {
    try {
      await invoke("copy_magnet", { handleId: handle_id });
      pushToast("ok", `已複製 ${label} 的磁力連結`);
      flash.flash(`magnet-copy-${handle_id}`);
    } catch (e) {
      pushToast("error", `複製失敗：${e}`);
    }
  }

  async function copySelected() {
    const ids: string[] = [];
    for (const m of uniqueSelectableRows) {
      if (selectedHandles[m.handle_id]) ids.push(m.handle_id);
    }
    if (ids.length === 0) return;
    try {
      const result = await invoke<CopyBulkResult>("copy_magnets_bulk", { handleIds: ids });
      pushToast(
        "ok",
        result.unknown > 0
          ? `已複製 ${result.copied} 個，另有 ${result.unknown} 個過期`
          : `已複製 ${result.copied} 個磁力連結`,
      );
      flash.flash("magnet-copy-selected");
    } catch (e) {
      pushToast("error", `批次複製失敗：${e}`);
    }
  }

  // ---- Derived filter / sort / selection -----------------------------
  interface GroupProcessCacheEntry {
    key: string;
    rows: MagnetRow[];
    rdCandidate: RdCandidate | null;
  }

  const groupProcessCache = new WeakMap<ScrapedGroup, GroupProcessCacheEntry>();

  function getGroupProcessKey(): string {
    return `${filter.keyword}\0${filter.hd_only ? 1 : 0}\0${filter.min_size_gb ?? ""}\0${filter.max_size_gb ?? ""}\0${filter.group_pick}\0${sortColumn ?? ""}\0${sortDirection}`;
  }

  function getOrComputeGroupEntry(g: ScrapedGroup, key: string): GroupProcessCacheEntry {
    const cached = groupProcessCache.get(g);
    if (cached && cached.key === key) return cached;
    const rows = processGroupRows(g, filter, sortColumn, sortDirection);
    const rdCandidate = pickRdReadyRow(rows);
    const entry: GroupProcessCacheEntry = { key, rows, rdCandidate };
    groupProcessCache.set(g, entry);
    return entry;
  }

  let groupProcessedCacheMap = $derived.by(() => {
    const key = getGroupProcessKey();
    const map = new Map<string, GroupProcessCacheEntry>();
    for (const g of groups) {
      map.set(g.url, getOrComputeGroupEntry(g, key));
    }
    return map;
  });

  function processedRows(g: ScrapedGroup): MagnetRow[] {
    return (
      groupProcessedCacheMap.get(g.url)?.rows ??
      processGroupRows(g, filter, sortColumn, sortDirection)
    );
  }

  function rememberSelectableRows(rows: MagnetRow[]) {
    for (const m of rows) {
      if (!(m.handle_id in selectedHandles)) {
        selectedHandles[m.handle_id] = true;
      }
    }
  }

  function setRowSelected(handleId: string, selected: boolean) {
    selectedHandles[handleId] = selected;
  }

  function setRowsSelected(rows: MagnetRow[], selected: boolean) {
    for (const m of rows) {
      selectedHandles[m.handle_id] = selected;
    }
  }

  function selectOnlyRows(rows: MagnetRow[]) {
    setRowsSelected(allSelectableRows, false);
    setRowsSelected(rows, true);
  }

  function clearSelection() {
    setRowsSelected(allSelectableRows, false);
    sendPlanOpen = false;
  }

  function selectRdCandidatesOnly() {
    for (const g of webGroups) {
      for (const m of g.result?.magnets ?? []) {
        if (!manualHandleIds.has(m.handle_id)) {
          selectedHandles[m.handle_id] = false;
        }
      }
    }
    for (const handleId of rdPickedHandles) setRowSelected(handleId, true);

    const skipped = rdCandidates.filter(
      (c) => !isManualGroup(c.group) && c.candidate.tier === "no_hd_fallback",
    ).length;
    const manualCount = manualHandleIds.size;
    const fragments = [`已勾選 ${rdPickedHandles.size} 筆 RD 優先候選`];
    if (skipped > 0) fragments.push(`${skipped} 組因無高清候選被跳過`);
    if (manualCount > 0) fragments.push(`手貼 ${manualCount} 筆維持原狀`);
    pushToast("info", fragments.join("；") + "。");
  }

  function selectedInRows(rows: MagnetRow[]): number {
    const seen = new Set<string>();
    let count = 0;
    for (const m of rows) {
      if (seen.has(m.handle_id)) continue;
      seen.add(m.handle_id);
      if (selectedHandles[m.handle_id]) count += 1;
    }
    return count;
  }

  function toggleSort(col: SortColumn) {
    if (sortColumn === col) {
      sortDirection = sortDirection === "asc" ? "desc" : "asc";
    } else {
      sortColumn = col;
      sortDirection = "asc";
    }
  }

  function commitMinSize(v: string) {
    minSizeInput = v;
    const parsed = parseFloat(v);
    filter.min_size_gb = isFinite(parsed) && parsed > 0 ? parsed : null;
  }

  function commitMaxSize(v: string) {
    maxSizeInput = v;
    const parsed = parseFloat(v);
    filter.max_size_gb = isFinite(parsed) && parsed > 0 ? parsed : null;
  }

  function setGroupPick(p: GroupPick) {
    filter.group_pick = p;
  }

  function resetFilter() {
    filter = defaultFilterState();
    minSizeInput = "";
    maxSizeInput = "";
    sortColumn = null;
    sortDirection = "asc";
  }

  function toggleCollapsed(url: string) {
    collapsed[url] = !collapsed[url];
  }

  function countSelectedIds(ids: Iterable<string>): number {
    let count = 0;
    for (const id of ids) {
      if (selectedHandles[id]) count += 1;
    }
    return count;
  }

  let webGroups = $derived(groups.filter((g) => !isManualGroup(g)));
  let manualGroups = $derived(groups.filter(isManualGroup));
  let okCount = $derived(webGroups.filter((g) => g.status === "ok").length);
  let errCount = $derived(webGroups.filter((g) => g.status === "error").length);
  let totalRawMagnets = $derived(
    webGroups.reduce((acc, g) => acc + (g.result?.magnet_count ?? 0), 0),
  );
  let webVisibleRows = $derived(webGroups.flatMap((g) => processedRows(g)));
  let manualVisibleRows = $derived(manualGroups.flatMap((g) => processedRows(g)));
  let allVisibleRows = $derived([...webVisibleRows, ...manualVisibleRows]);
  let webVisibleMagnets = $derived.by(() => {
    const seen = new Set<string>();
    for (const m of webVisibleRows) seen.add(m.handle_id);
    return seen.size;
  });
  let allSelectableRows = $derived(groups.flatMap((g) => g.result?.magnets ?? []));
  let uniqueSelectableRows = $derived(dedupeByHandleId(allSelectableRows));
  let webHandleIds = $derived(
    new Set(webGroups.flatMap((g) => g.result?.magnets.map((m) => m.handle_id) ?? [])),
  );
  let manualHandleIds = $derived(
    new Set(manualGroups.flatMap((g) => g.result?.magnets.map((m) => m.handle_id) ?? [])),
  );
  let selectableMagnets = $derived(uniqueSelectableRows.length);
  let selectedMagnets = $derived.by(() => {
    let count = 0;
    for (const m of uniqueSelectableRows) {
      if (selectedHandles[m.handle_id]) count += 1;
    }
    return count;
  });

  let sendButtonLabel = $derived.by(() => {
    if (manualVisibleRows.length === 0) {
      return `送至 RD（${selectedMagnets}）▸`;
    }
    const selectedWeb = countSelectedIds(webHandleIds);
    const selectedManual = countSelectedIds(manualHandleIds);
    const dup = selectedWeb + selectedManual - selectedMagnets;
    const dupPart = dup > 0 ? `，重複 ${dup} 已合併` : "";
    return `送至 RD（${selectedMagnets}：網頁 ${selectedWeb}＋手貼 ${selectedManual}${dupPart}）▸`;
  });

  let rdCandidates = $derived.by(() => {
    const out: { group: ScrapedGroup; candidate: RdCandidate }[] = [];
    for (const g of groups) {
      const candidate =
        groupProcessedCacheMap.get(g.url)?.rdCandidate ?? pickRdReadyRow(processedRows(g));
      if (candidate) out.push({ group: g, candidate });
    }
    return out;
  });
  let rdPickByGroup = $derived(new Map(rdCandidates.map((c) => [c.group.url, c.candidate] as const)));
  let rdPickedHandles = $derived(
    new Set(
      rdCandidates
        .filter((c) => !isManualGroup(c.group) && c.candidate.tier !== "no_hd_fallback")
        .map((c) => c.candidate.row.handle_id),
    ),
  );
  let rowClassByHandle = $derived.by(() => {
    const map = new Map<string, RdRowClass>();
    for (const g of groups) {
      for (const m of g.result?.magnets ?? []) {
        if (!map.has(m.handle_id)) map.set(m.handle_id, classifyRow(m));
      }
    }
    return map;
  });

  function buildSelectedSendItems(): RdSendItem[] {
    const seen = new Set<string>();
    const out: RdSendItem[] = [];
    for (const g of groups) {
      const rows = g.result?.magnets ?? [];
      const groupCode = g.result?.code ?? "";
      const isPasteGroup = isManualGroup(g);
      for (const m of rows) {
        if (!selectedHandles[m.handle_id] || seen.has(m.handle_id)) continue;
        seen.add(m.handle_id);
        const code = isPasteGroup
          ? m.name || groupCode || "(unknown)"
          : groupCode || m.name || "(unknown)";
        out.push({ handle_id: m.handle_id, code, size_label: m.size });
      }
    }
    return out;
  }

  let rdSendTriage = $derived.by(() => {
    const items = buildSelectedSendItems();
    const classes = items.map((it) => rowClassByHandle.get(it.handle_id) ?? "unknown");
    const { low, unrated } = summarizeRdLikelihood(classes);
    const highItems = items.filter((_, i) => classes[i] === "prefix_hd" || classes[i] === "hd");
    return { items, highItems, low, unrated };
  });

  function rdPickTitle(tier: RdPickTier): string {
    if (tier === "prefix_hd") return "本組首選：常見轉載站的高清版本，RD 最可能已有快取";
    if (tier === "hd_earliest") return "本組首選：最早上傳的高清版本，較久的檔案較可能已被快取";
    return "本組首選（⚠ 全組皆非高清）：只能以轉載站前綴與上傳日期推測，命中率低";
  }

  // ---- Real-Debrid handlers ------------------------------------------
  async function rdTestToken() {
    rdMessage = "（測試中…）";
    try {
      const u = await invoke<RdUserInfo>("rd_test_token", { token: rdTokenInput.trim() });
      rdUser = u;
      rdMessage = `測試成功：${u.username || "(無 username)"} / ${u.type} / 點數 ${u.points}`;
      flash.flash("rd-test-token");
    } catch (e) {
      rdUser = null;
      rdMessage = `測試失敗：${rdErrorMessage(errText(e))}`;
    }
  }

  async function rdSaveToken() {
    if (!rdTokenInput.trim()) {
      rdMessage = "請先輸入 Token";
      return;
    }
    try {
      await invoke("rd_save_token", { token: rdTokenInput.trim() });
      rdHasToken = true;
      rdTokenInput = "";
      rdShowToken = false;
      rdMessage = "Token 已儲存到系統憑證管理員";
      flash.flash("rd-save-token");
      try {
        rdUser = await invoke<RdUserInfo>("rd_check_user");
      } catch (e) {
        rdMessage = `Token 已儲存，但驗證失敗：${rdErrorMessage(errText(e))}`;
      }
    } catch (e) {
      rdMessage = `儲存失敗：${rdErrorMessage(errText(e))}`;
    }
  }

  async function rdClearToken() {
    try {
      await invoke("rd_clear_token");
      rdHasToken = false;
      rdUser = null;
      rdTokenInput = "";
      rdMessage = "Token 已清除";
      flash.flash("rd-clear-token");
    } catch (e) {
      rdMessage = `清除失敗：${rdErrorMessage(errText(e))}`;
    }
  }

  async function rdRefreshUser() {
    if (!rdHasToken) {
      rdMessage = "尚未設定 Token";
      return;
    }
    rdMessage = "（查詢中…）";
    try {
      rdUser = await invoke<RdUserInfo>("rd_check_user");
      rdMessage = `已連線：${rdUser.username || "(無 username)"} / ${rdUser.type}`;
      flash.flash("rd-refresh-user");
    } catch (e) {
      rdMessage = `查詢失敗：${rdErrorMessage(errText(e))}`;
    }
  }

  async function sendSelectedToRd() {
    if (isRdSending || isRetryingPending || isMutatingPending) return;
    if (!rdHasToken) {
      pushToast("error", "請先設定 RD Token", {
        label: "前往設定",
        onAction: () => jumpToSettings("accounts"),
      });
      return;
    }
    if (rdSendTriage.items.length === 0) {
      pushToast("info", "目前沒有已勾選的磁力");
      return;
    }
    if (rdSendTriage.low > 0) {
      sendPlanOpen = true;
      return;
    }
    await runSendBatch(rdSendTriage.items);
  }

  async function confirmSend(scope: "all" | "high") {
    if (!sendPlanOpen) return;
    if (isRdSending || isRetryingPending || isMutatingPending) return;
    if (!rdHasToken) {
      sendPlanOpen = false;
      pushToast("error", "請先設定 RD Token", {
        label: "前往設定",
        onAction: () => jumpToSettings("accounts"),
      });
      return;
    }
    const items = scope === "high" ? rdSendTriage.highItems : rdSendTriage.items;
    if (items.length === 0) {
      sendPlanOpen = false;
      pushToast("info", "目前沒有已勾選的磁力");
      return;
    }
    await runSendBatch(items);
  }

  function cancelSendPlan() {
    sendPlanOpen = false;
    pushToast("info", "已取消送出，勾選狀態未變更");
  }

  async function runSendBatch(items: RdSendItem[]) {
    sendPlanOpen = false;
    lastBatchStartAt = new Date().toISOString();
    isRdSending = true;
    rdSendProgress = items.map((it) => ({
      handle_id: it.handle_id,
      code: it.code,
      size_label: it.size_label,
      status: "pending",
      links: [],
      error_code: null,
    }));
    rdSendDone = { done: 0, total: items.length };
    rdSendAbort = new AbortController();
    pushToast("info", `已派發 ${items.length} 筆至 RD 任務`, {
      label: "前往 RD 任務",
      onAction: () => switchNav("rd"),
    });

    const settledIds = new Set<string>();
    try {
      await sendBatch(
        items,
        (ev: RdSendBatchEvent) => {
          rdSendProgress[ev.index - 1] = ev.item;
          if (ev.item.status !== "sending" && ev.item.status !== "pending") {
            settledIds.add(ev.item.handle_id);
            rdSendDone = { done: settledIds.size, total: ev.total };
          }
        },
        {
          signal: rdSendAbort.signal,
          concurrency: DEFAULT_RD_SEND_CONCURRENCY,
          defaults: settings
            ? {
                strategy: settings.rd.file_pick,
                min_size_mb: settings.rd.min_size_mb,
                cache_wait: settings.rd.cache_wait_seconds,
              }
            : {},
        },
      );
    } finally {
      isRdSending = false;
      isCancelingSend = false;
      rdSendAbort = null;
      await reloadPendingSilently();
    }
  }

  function cancelRdSend() {
    isCancelingSend = true;
    rdSendAbort?.abort();
  }

  function countSettledRdRows(): number {
    let settled = 0;
    for (const r of rdSendProgress) {
      if (r.status !== "sending" && r.status !== "pending") settled += 1;
    }
    return settled;
  }

  async function retryFailedRdRows(targetHandleIds?: string[]) {
    if (isRdSending || isRetryingPending || isMutatingPending) return;
    if (!rdHasToken) {
      pushToast("error", "請先至設定頁設定 Real-Debrid Token");
      return;
    }
    const targetSet = targetHandleIds ? new Set(targetHandleIds) : null;
    const retryRows = rdSendProgress.filter(
      (r) =>
        r.status === "error" &&
        r.error_code !== "unknown_handle" &&
        (!targetSet || targetSet.has(r.handle_id)),
    );
    if (retryRows.length === 0) {
      pushToast("info", "沒有可重試的失敗項目");
      return;
    }

    const indexByHandle = new Map<string, number>();
    for (let i = 0; i < rdSendProgress.length; i++) {
      indexByHandle.set(rdSendProgress[i].handle_id, i);
    }
    // Original error rows, restored for any slot the batch never starts (cancel).
    const prevByHandle = new Map<string, RdSendProgress>(retryRows.map((r) => [r.handle_id, r]));

    const items: RdSendItem[] = retryRows.map((r) => ({
      handle_id: r.handle_id,
      code: r.code,
      size_label: r.size_label,
    }));

    // Reset retried slots to "pending" BEFORE the first counter so rdSendDone only
    // counts truly settled rows and queued rows (> concurrency) stop showing 失敗.
    rdSendProgress = rdSendProgress.map(
      (r): RdSendProgress =>
        prevByHandle.has(r.handle_id)
          ? {
              handle_id: r.handle_id,
              code: r.code,
              size_label: r.size_label,
              status: "pending",
              links: [],
              error_code: null,
            }
          : r,
    );

    lastBatchStartAt = new Date().toISOString();
    isRdSending = true;
    rdSendAbort = new AbortController();
    rdSendDone = { done: countSettledRdRows(), total: rdSendProgress.length };
    pushToast("info", `已重新送出 ${items.length} 筆失敗項目至 RD`);

    try {
      await sendBatch(
        items,
        (ev: RdSendBatchEvent) => {
          const origIdx = indexByHandle.get(ev.item.handle_id);
          if (origIdx !== undefined) {
            rdSendProgress[origIdx] = ev.item;
          }
          if (ev.item.status !== "sending" && ev.item.status !== "pending") {
            rdSendDone = { done: countSettledRdRows(), total: rdSendProgress.length };
          }
        },
        {
          signal: rdSendAbort.signal,
          concurrency: DEFAULT_RD_SEND_CONCURRENCY,
          defaults: settings
            ? {
                strategy: settings.rd.file_pick,
                min_size_mb: settings.rd.min_size_mb,
                cache_wait: settings.rd.cache_wait_seconds,
              }
            : {},
        },
      );
    } finally {
      // Slots still "pending" were never started (cancelled): put the original error
      // row back so they remain retryable. In-flight rows always emit a terminal event.
      let restored = false;
      const next = rdSendProgress.map((r): RdSendProgress => {
        const prev = prevByHandle.get(r.handle_id);
        if (prev && r.status === "pending") {
          restored = true;
          return prev;
        }
        return r;
      });
      if (restored) rdSendProgress = next;
      rdSendDone = { done: countSettledRdRows(), total: rdSendProgress.length };
      isRdSending = false;
      isCancelingSend = false;
      rdSendAbort = null;
      await reloadPendingSilently();
    }
  }

  async function copyRdDownloads() {
    const lines: string[] = [];
    const completedRows = sortCompletedRowsByCompletionTime(
      rdSendProgress.filter((row) => row.status === "completed"),
      lastBatchStartAt,
    );
    for (const row of completedRows) {
      lines.push(...collectDownloadLinksFromRow(row));
    }
    if (lines.length === 0) {
      pushToast("info", "目前沒有可複製的下載連結");
      return;
    }
    try {
      const result = await invoke<CopyRdLinksBulkResult>("copy_rd_links_bulk", { links: lines });
      pushToast("ok", `已複製 ${result.copied} 條 RD 下載連結`);
      flash.flash("rd-bulk");
    } catch (e) {
      pushToast("error", `複製失敗：${e}`);
    }
  }

  async function copyRdRow(row: RdSendProgress) {
    const lines = collectDownloadLinksFromRow(row);
    if (lines.length === 0) return;
    try {
      const result = await invoke<CopyRdLinksBulkResult>("copy_rd_links_bulk", { links: lines });
      pushToast("ok", `已複製 ${row.code} 的 ${result.copied} 條下載連結`);
      flash.flash(`rd-row-${row.handle_id}`);
    } catch (e) {
      pushToast("error", `複製失敗：${e}`);
    }
  }

  async function copyRdSingleLink(rowKey: string, link: string, linkIndex: number) {
    if (!link || !link.trim()) return;
    try {
      const result = await invoke<CopyRdLinksBulkResult>("copy_rd_links_bulk", { links: [link] });
      if (result.copied > 0) {
        pushToast("ok", "已複製 1 條下載連結");
        flash.flash(`rd-link-${rowKey}-${linkIndex}`);
      }
    } catch (e) {
      pushToast("error", `複製失敗：${e}`);
    }
  }

  async function refreshPending() {
    if (isRdSending || isRetryingPending || isMutatingPending) return;
    isMutatingPending = true;
    try {
      pendingEntries = await invoke<PendingEntry[]>("pending_list");
      pendingMessage = {
        kind: "info",
        text: `已重新載入本機紀錄（${pendingEntries.length} 筆）。`,
      };
      flash.flash("pending-refresh");
    } catch (e) {
      pendingMessage = { kind: "error", text: `讀取待處理清單失敗：${e}` };
    } finally {
      isMutatingPending = false;
    }
  }

  async function retryAllPending() {
    if (isRdSending || isRetryingPending || isMutatingPending || pendingEntries.length === 0) return;
    lastBatchStartAt = new Date().toISOString();
    isRetryingPending = true;
    retryAbort = new AbortController();
    const abortSignal = retryAbort.signal;
    pendingMessage = { kind: "info", text: `重試中 0/${pendingEntries.length}…` };

    const completedLinks: string[] = [];
    let completedCount = 0;
    let stillPendingCount = 0;
    let missingCount = 0;
    let errorCount = 0;
    const errorCodes: string[] = [];
    const batchTotal = pendingEntries.length;
    let doneCount = 0;

    // Flush reactive state so the Cancel button and initial progress render before workers start.
    await tick();

    try {
      await retryPending(
        pendingEntries,
        (ev: RdRetryEvent) => {
          doneCount += 1;
          if (ev.result.kind === "completed") {
            completedCount += 1;
            for (const l of ev.result.links) {
              if (l.download) completedLinks.push(l.download);
            }
            rdSendProgress = applyRetryEventToProgressRows(rdSendProgress, ev);
          } else if (ev.result.kind === "pending") {
            stillPendingCount += 1;
          } else if (ev.result.kind === "missing") {
            missingCount += 1;
            rdSendProgress = applyRetryEventToProgressRows(rdSendProgress, ev);
          } else {
            errorCount += 1;
            errorCodes.push(ev.result.error_code);
          }
          pendingMessage = { kind: "info", text: `重試中 ${doneCount}/${ev.total}…` };
        },
        { signal: retryAbort.signal, concurrency: DEFAULT_RD_RETRY_CONCURRENCY },
      );
    } finally {
      isRetryingPending = false;
      retryAbort = null;
      await reloadPendingSilently("pending_list after retry");
    }

    const parts: string[] = [];
    if (completedCount > 0) parts.push(`${completedCount} 個完成`);
    if (stillPendingCount > 0) parts.push(`${stillPendingCount} 個仍在 RD 處理中`);
    if (missingCount > 0) parts.push(`${missingCount} 個已從 RD 消失（已移除）`);
    if (errorCount > 0) parts.push(`${errorCount} 個查詢失敗`);

    let summary = abortSignal.aborted
      ? `已取消：完成 ${doneCount}/${batchTotal}`
      : parts.length > 0
        ? `重試完成：${parts.join("、")}`
        : "重試完成";

    if (completedLinks.length > 0) {
      try {
        const result = await invoke<CopyRdLinksBulkResult>("copy_rd_links_bulk", {
          links: completedLinks,
        });
        summary += `；已複製 ${result.copied} 條 RD 下載連結到剪貼簿`;
      } catch (e) {
        summary += `；剪貼簿寫入失敗：${e}`;
      }
    }
    if (errorCount > 0 && errorCodes.length > 0) {
      summary += `\n第一個失敗原因：${rdErrorMessage(errorCodes[0])}（code: ${errorCodes[0]}）`;
    }

    pendingMessage = {
      kind: errorCount > 0 ? "error" : completedCount > 0 ? "ok" : "info",
      text: summary,
    };
  }

  function cancelRetry() {
    retryAbort?.abort();
  }

  async function retrySinglePending(entry: PendingEntry) {
    if (isRdSending || isRetryingPending || isMutatingPending) return;
    lastBatchStartAt = new Date().toISOString();
    isRetryingPending = true;
    retryAbort = new AbortController();
    pendingMessage = { kind: "info", text: `重查中：${entry.code || entry.torrent_id}…` };

    let singleEvent: RdRetryEvent | null = null;
    try {
      await retryPending(
        [entry],
        (ev: RdRetryEvent) => {
          singleEvent = ev;
          if (ev.result.kind === "completed" || ev.result.kind === "missing") {
            rdSendProgress = applyRetryEventToProgressRows(rdSendProgress, ev);
          }
        },
        { signal: retryAbort.signal },
      );
    } finally {
      isRetryingPending = false;
      retryAbort = null;
      await reloadPendingSilently("pending_list after single retry");
    }

    const ev = singleEvent as RdRetryEvent | null;
    if (!ev) return;
    const label = entry.code || entry.torrent_id;
    if (ev.result.kind === "completed") {
      const links = ev.result.links
        .map((l) => l.download)
        .filter((d): d is string => typeof d === "string" && d.trim().length > 0);
      let msg = `${label} 已完成`;
      if (links.length > 0) {
        try {
          const result = await invoke<CopyRdLinksBulkResult>("copy_rd_links_bulk", { links });
          msg += `；已複製 ${result.copied} 條 RD 下載連結到剪貼簿`;
        } catch (e) {
          msg += `；剪貼簿寫入失敗：${e}`;
        }
      }
      pendingMessage = { kind: "ok", text: msg };
    } else if (ev.result.kind === "pending") {
      pendingMessage = {
        kind: "info",
        text: `${label} 仍在 RD 處理中（${ev.result.rd_status}，${ev.result.progress.toFixed(0)}%）`,
      };
    } else if (ev.result.kind === "missing") {
      pendingMessage = { kind: "info", text: `${label} 已從 RD 消失（已移除）` };
    } else {
      pendingMessage = {
        kind: "error",
        text: `${label} 重查失敗：${rdErrorMessage(ev.result.error_code)}（code: ${ev.result.error_code}）`,
      };
    }
  }

  async function clearErrorPending() {
    if (isRdSending || isRetryingPending || isMutatingPending) return;
    const errItems = pendingEntries.filter((e) => e.last_rd_status === "error");
    if (errItems.length === 0) return;

    isMutatingPending = true;
    try {
      let removed = 0;
      let latest = pendingEntries;
      for (const item of errItems) {
        try {
          latest = await invoke<PendingEntry[]>("pending_remove", { torrentId: item.torrent_id });
          removed += 1;
        } catch (e) {
          pendingEntries = latest;
          pendingMessage = {
            kind: "error",
            text: `清除錯誤項失敗（已移除 ${removed}/${errItems.length}）：${e}`,
          };
          return;
        }
      }
      pendingEntries = latest;
      pendingMessage = {
        kind: "ok",
        text: `已清除 ${removed} 筆錯誤項，剩 ${pendingEntries.length} 筆`,
      };
    } finally {
      isMutatingPending = false;
    }
  }

  async function removePending(torrent_id: string) {
    if (isRdSending || isRetryingPending || isMutatingPending) return;
    isMutatingPending = true;
    try {
      pendingEntries = await invoke<PendingEntry[]>("pending_remove", { torrentId: torrent_id });
      pendingMessage = { kind: "ok", text: `已移除 1 筆，剩 ${pendingEntries.length} 筆` };
    } catch (e) {
      pendingMessage = { kind: "error", text: `移除失敗：${e}` };
    } finally {
      isMutatingPending = false;
    }
  }

  async function clearAllPending() {
    if (isRdSending || isRetryingPending || isMutatingPending) return;
    isMutatingPending = true;
    try {
      await invoke("pending_clear");
      pendingEntries = [];
      pendingMessage = { kind: "ok", text: "待處理清單已清空" };
      flash.flash("pending-clear");
    } catch (e) {
      pendingMessage = { kind: "error", text: `清空失敗：${e}` };
    } finally {
      isMutatingPending = false;
    }
  }

  // ---- Local Downloads handlers --------------------------------------
  function upsertDownloadItem(updated: DownloadItem) {
    const idx = downloadItems.findIndex((it) => it.task_id === updated.task_id);
    if (idx === -1) {
      downloadItems = [...downloadItems, updated];
    } else {
      downloadItems = downloadItems.map((it) => (it.task_id === updated.task_id ? updated : it));
    }
  }

  function syncLocalDownloadSettings(patch: Partial<{ download_dir: string; max_concurrency: number }>) {
    if (settings) {
      settings = {
        ...settings,
        download: {
          download_dir: patch.download_dir ?? settings.download?.download_dir ?? "",
          max_concurrency:
            patch.max_concurrency ??
            settings.download?.max_concurrency ??
            DEFAULT_DOWNLOAD_CONCURRENCY,
        },
      };
    }
    if (settingsDraft) {
      settingsDraft = {
        ...settingsDraft,
        download: {
          download_dir: patch.download_dir ?? settingsDraft.download?.download_dir ?? "",
          max_concurrency:
            patch.max_concurrency ??
            settingsDraft.download?.max_concurrency ??
            DEFAULT_DOWNLOAD_CONCURRENCY,
        },
      };
    }
  }

  async function pickDownloadDir() {
    if (downloadBusy) return;
    downloadBusy = true;
    downloadStatusMessage = null;
    try {
      const picked = await invoke<string | null>("download_pick_dir");
      if (picked) {
        syncLocalDownloadSettings({ download_dir: picked });
        downloadStatusMessage = { kind: "ok", text: `已設定下載資料夾：${picked}` };
      }
    } catch (e) {
      downloadStatusMessage = { kind: "error", text: `選擇資料夾失敗：${errText(e)}` };
    } finally {
      downloadBusy = false;
    }
  }

  async function openDownloadDir() {
    try {
      await invoke("download_open_dir");
    } catch (e) {
      const msg = errText(e);
      downloadStatusMessage = { kind: "error", text: `開啟資料夾失敗：${msg}` };
      pushToast("error", `開啟資料夾失敗：${msg}`);
    }
  }

  async function changeDownloadConcurrency(n: number) {
    if (downloadBusy) return;
    downloadBusy = true;
    downloadStatusMessage = null;
    try {
      const clamped = await invoke<number>("download_set_concurrency", { maxConcurrency: n });
      syncLocalDownloadSettings({ max_concurrency: clamped });
      downloadStatusMessage = { kind: "ok", text: `最大並行下載數已更新為 ${clamped}` };
    } catch (e) {
      downloadStatusMessage = { kind: "error", text: `更新並行數失敗：${errText(e)}` };
    } finally {
      downloadBusy = false;
    }
  }

  async function startAllDownloads() {
    if (downloadBusy) return;
    downloadBusy = true;
    downloadStatusMessage = null;
    try {
      downloadItems = await invoke<DownloadItem[]>("download_start_all");
    } catch (e) {
      const msg = errText(e);
      downloadStatusMessage = { kind: "error", text: `全部開始失敗：${msg}` };
      pushToast("error", `全部開始失敗：${msg}`);
    } finally {
      downloadBusy = false;
    }
  }

  async function pauseAllDownloads() {
    if (downloadBusy) return;
    downloadBusy = true;
    downloadStatusMessage = null;
    try {
      downloadItems = await invoke<DownloadItem[]>("download_pause_all");
    } catch (e) {
      downloadStatusMessage = { kind: "error", text: `全部暫停失敗：${errText(e)}` };
    } finally {
      downloadBusy = false;
    }
  }

  async function retryFailedDownloads() {
    if (downloadBusy) return;
    downloadBusy = true;
    downloadStatusMessage = null;
    try {
      downloadItems = await invoke<DownloadItem[]>("download_retry_failed");
    } catch (e) {
      const msg = errText(e);
      downloadStatusMessage = { kind: "error", text: `重試失敗項失敗：${msg}` };
      pushToast("error", `重試失敗項失敗：${msg}`);
    } finally {
      downloadBusy = false;
    }
  }

  async function copyAllDownloadLinks() {
    const links = collectAllDownloadUrls(downloadItems);
    if (links.length === 0) {
      pushToast("info", "目前沒有可複製的下載連結");
      return;
    }
    try {
      const res = await invoke<CopyRdLinksBulkResult>("copy_rd_links_bulk", { links });
      pushToast("ok", `已複製 ${res.copied} 條下載連結`);
      flash.flash("dl-copy-all");
    } catch (e) {
      pushToast("error", `複製失敗：${errText(e)}`);
    }
  }

  async function clearCompletedDownloads() {
    if (downloadBusy) return;
    downloadBusy = true;
    downloadStatusMessage = null;
    try {
      downloadItems = await invoke<DownloadItem[]>("download_clear_completed");
      downloadStatusMessage = { kind: "info", text: "已清除已完成紀錄（本機檔案仍保留）" };
    } catch (e) {
      downloadStatusMessage = { kind: "error", text: `清除失敗：${errText(e)}` };
    } finally {
      downloadBusy = false;
    }
  }

  async function startOneDownload(taskId: string) {
    if (downloadBusy) return;
    downloadBusy = true;
    downloadStatusMessage = null;
    try {
      const updated = await invoke<DownloadItem>("download_start", { taskId });
      upsertDownloadItem(updated);
    } catch (e) {
      const msg = errText(e);
      downloadStatusMessage = { kind: "error", text: `啟動下載失敗：${msg}` };
      pushToast("error", `啟動下載失敗：${msg}`);
    } finally {
      downloadBusy = false;
    }
  }

  async function pauseOneDownload(taskId: string) {
    if (downloadBusy) return;
    downloadBusy = true;
    downloadStatusMessage = null;
    try {
      const updated = await invoke<DownloadItem>("download_pause", { taskId });
      upsertDownloadItem(updated);
    } catch (e) {
      downloadStatusMessage = { kind: "error", text: `暫停下載失敗：${errText(e)}` };
    } finally {
      downloadBusy = false;
    }
  }

  async function cancelOneDownload(taskId: string, deletePart: boolean) {
    if (downloadBusy) return;
    downloadBusy = true;
    downloadStatusMessage = null;
    try {
      const updated = await invoke<DownloadItem>("download_cancel", { taskId, deletePart });
      upsertDownloadItem(updated);
    } catch (e) {
      downloadStatusMessage = { kind: "error", text: `取消下載失敗：${errText(e)}` };
    } finally {
      downloadBusy = false;
    }
  }

  async function retryOneDownload(taskId: string) {
    if (downloadBusy) return;
    downloadBusy = true;
    downloadStatusMessage = null;
    try {
      const updated = await invoke<DownloadItem>("download_retry", { taskId });
      upsertDownloadItem(updated);
    } catch (e) {
      const msg = errText(e);
      downloadStatusMessage = { kind: "error", text: `重試失敗：${msg}` };
      pushToast("error", `重試失敗：${msg}`);
    } finally {
      downloadBusy = false;
    }
  }

  async function removeOneDownload(taskId: string) {
    if (downloadBusy) return;
    downloadBusy = true;
    downloadStatusMessage = null;
    try {
      downloadItems = await invoke<DownloadItem[]>("download_remove", { taskId, deletePart: false });
    } catch (e) {
      downloadStatusMessage = { kind: "error", text: `移除任務失敗：${errText(e)}` };
    } finally {
      downloadBusy = false;
    }
  }

  async function copyOneDownloadLink(taskId: string, url: string) {
    if (!url || !url.trim()) return;
    try {
      const res = await invoke<CopyRdLinksBulkResult>("copy_rd_links_bulk", { links: [url] });
      if (res.copied > 0) {
        pushToast("ok", "已複製 1 條下載連結");
        flash.flash(`dl-link-${taskId}`);
      }
    } catch (e) {
      pushToast("error", `複製失敗：${errText(e)}`);
    }
  }

  // ---- Cookies & Legacy import & Settings ----------------------------
  async function refreshCookiesStatus() {
    cookiesError = "";
    try {
      cookiesStatus = await invoke<CookiesStatus>("migrate_cookies_now");
      flash.flash("cookies-refresh");
    } catch (e) {
      cookiesError = `更新 cookies 狀態失敗：${e}`;
      try {
        cookiesStatus = await invoke<CookiesStatus>("get_cookies_status");
      } catch {
        cookiesStatus = null;
      }
    }
  }

  function toggleCookiesPaste() {
    cookiesPasteOpen = !cookiesPasteOpen;
    cookiesMessage = null;
    cookiesError = "";
    cookiesClearArmed = false;
    if (!cookiesPasteOpen) cookiesPasteInput = "";
  }

  async function clearCookies() {
    cookiesError = "";
    cookiesMessage = null;
    cookiesClearing = true;
    try {
      cookiesStatus = await invoke<CookiesStatus>("clear_cookies");
      cookiesClearArmed = false;
      cookiesPasteOpen = false;
      cookiesPasteInput = "";
      cookiesMessage = {
        kind: "ok",
        text: "cookies 已清除：系統憑證管理員與 cookies.txt 都已刪除，執行中 sidecar 也已清空。",
      };
      flash.flash("cookies-clear");
    } catch (e) {
      const raw = errText(e);
      if (raw.startsWith("cookies_cleared_sidecar_stale")) {
        cookiesClearArmed = false;
        cookiesPasteOpen = false;
        cookiesPasteInput = "";
        try {
          cookiesStatus = await invoke<CookiesStatus>("get_cookies_status");
        } catch {
          cookiesStatus = null;
        }
        cookiesMessage = {
          kind: "info",
          text: "已清除儲存的 cookies（Credential Manager 與 cookies.txt），但執行中的 sidecar 未能同步，重新啟動 app 後才會完全生效。",
        };
      } else {
        cookiesMessage = { kind: "error", text: `清除失敗：${raw}` };
      }
    } finally {
      cookiesClearing = false;
    }
  }

  async function saveCookies() {
    const value = cookiesPasteInput.trim();
    if (!value) {
      cookiesMessage = { kind: "error", text: "請貼上 cookie 字串再儲存。" };
      return;
    }
    cookiesSaving = true;
    cookiesError = "";
    cookiesMessage = null;
    try {
      cookiesStatus = await invoke<CookiesStatus>("save_cookies", { cookies: value });
      cookiesPasteInput = "";
      cookiesPasteOpen = false;
      cookiesMessage = {
        kind: "ok",
        text: "cookies 已加密儲存到憑證管理員，sidecar 已即時更新（免重啟）。",
      };
      flash.flash("cookies-save");
    } catch (e) {
      const code = errText(e);
      const friendly =
        code === "cookies_empty"
          ? "cookies 為空"
          : code === "cookies_too_large"
            ? "cookies 字串超過 64 KiB 上限"
            : code;
      cookiesMessage = { kind: "error", text: `儲存失敗：${friendly}` };
    } finally {
      cookiesSaving = false;
    }
  }

  async function refreshSehuatangCookiesStatus() {
    sehuatangCookiesError = "";
    try {
      sehuatangCookiesStatus = await invoke<SehuatangCookiesStatus>("get_sehuatang_cookies_status");
    } catch (e) {
      sehuatangCookiesError = `更新色花堂 cookies 狀態失敗：${e}`;
      sehuatangCookiesStatus = null;
    }
  }

  function toggleSehuatangCookiesPaste() {
    sehuatangCookiesPasteOpen = !sehuatangCookiesPasteOpen;
    sehuatangCookiesMessage = null;
    sehuatangCookiesError = "";
    sehuatangCookiesClearArmed = false;
    if (!sehuatangCookiesPasteOpen) sehuatangCookiesPasteInput = "";
  }

  async function clearSehuatangCookies() {
    sehuatangCookiesError = "";
    sehuatangCookiesMessage = null;
    sehuatangCookiesClearing = true;
    try {
      sehuatangCookiesStatus = await invoke<SehuatangCookiesStatus>("clear_sehuatang_cookies");
      sehuatangCookiesClearArmed = false;
      sehuatangCookiesPasteOpen = false;
      sehuatangCookiesPasteInput = "";
      sehuatangCookiesMessage = {
        kind: "ok",
        text: "色花堂 cookies 已清除：系統憑證管理員已刪除，執行中 sidecar 也已清空。",
      };
      flash.flash("sehuatang-cookies-clear");
    } catch (e) {
      const raw = errText(e);
      if (raw.startsWith("sehuatang_cookies_cleared_sidecar_stale")) {
        sehuatangCookiesClearArmed = false;
        sehuatangCookiesPasteOpen = false;
        sehuatangCookiesPasteInput = "";
        try {
          sehuatangCookiesStatus = await invoke<SehuatangCookiesStatus>("get_sehuatang_cookies_status");
        } catch {
          sehuatangCookiesStatus = null;
        }
        sehuatangCookiesMessage = {
          kind: "info",
          text: "已清除儲存的色花堂 cookies（Credential Manager），但執行中的 sidecar 未能同步，重新啟動 app 後才會完全生效。",
        };
      } else {
        sehuatangCookiesMessage = { kind: "error", text: `清除失敗：${raw}` };
      }
    } finally {
      sehuatangCookiesClearing = false;
    }
  }

  async function saveSehuatangCookies() {
    const value = sehuatangCookiesPasteInput.trim();
    if (!value) {
      sehuatangCookiesMessage = { kind: "error", text: "請貼上 cookie 字串再儲存。" };
      return;
    }
    sehuatangCookiesSaving = true;
    sehuatangCookiesError = "";
    sehuatangCookiesMessage = null;
    try {
      sehuatangCookiesStatus = await invoke<SehuatangCookiesStatus>("save_sehuatang_cookies", {
        cookies: value,
      });
      sehuatangCookiesPasteInput = "";
      sehuatangCookiesPasteOpen = false;
      sehuatangCookiesMessage = {
        kind: "ok",
        text: "色花堂 cookies 已加密儲存到憑證管理員，sidecar 已即時更新（免重啟）。",
      };
      flash.flash("sehuatang-cookies-save");
    } catch (e) {
      const code = errText(e);
      const friendly =
        code === "sehuatang_cookies_empty"
          ? "cookies 為空"
          : code === "sehuatang_cookies_too_large"
            ? "cookies 字串超過 64 KiB 上限"
            : code === "sehuatang_cookies_invalid"
              ? "cookies 格式無效（請確認含 key=value 且不含換行或控制字元）"
              : code;
      sehuatangCookiesMessage = { kind: "error", text: `儲存失敗：${friendly}` };
    } finally {
      sehuatangCookiesSaving = false;
    }
  }

  async function openDataDir() {
    try {
      await invoke("open_data_dir");
    } catch (e) {
      pushToast("error", `打開資料目錄失敗：${e}`);
    }
  }

  async function openLogsDir() {
    try {
      await invoke("open_logs_dir");
    } catch (e) {
      pushToast("error", `打開 logs 目錄失敗：${e}`);
    }
  }

  async function createCookiesTemplate() {
    cookiesError = "";
    cookiesMessage = null;
    try {
      await invoke("create_cookies_template");
      await refreshCookiesStatus();
      cookiesMessage = {
        kind: "ok",
        text: "已建立 cookies.txt 範本（或可直接點「貼上新 cookies」免重啟更新）。",
      };
      flash.flash("cookies-template");
    } catch (e) {
      cookiesMessage = { kind: "error", text: `建立範本失敗：${e}` };
    }
  }

  async function saveSettings() {
    if (settingsWriteBusy || !settingsDraft) return;
    if (!settingsValid) {
      settingsMessage = "請先修正紅字欄位";
      settingsMessageKind = "error";
      return;
    }
    settingsSaving = true;
    settingsMessage = "";
    try {
      const toSave: Settings = {
        ...settingsDraft,
        rd: { ...settingsDraft.rd, api_token: "" },
      };
      await invoke("write_settings", { settings: toSave });
      try {
        await invoke("update_sidecar_settings", { settings: toSave });
      } catch (e) {
        console.warn("update_sidecar_settings failed:", e);
      }
      await loadAndApplySettings();
      settingsMessage = "設定已儲存";
      settingsMessageKind = "ok";
      flash.flash("settings-save");
    } catch (e) {
      settingsMessage = `儲存失敗：${e}`;
      settingsMessageKind = "error";
    } finally {
      settingsSaving = false;
    }
  }

  function revertSettingsDraft() {
    if (!settings) return;
    settingsDraft = freshSettingsDraft(settings);
    settingsMessage = "已還原為已儲存值";
    settingsMessageKind = "info";
  }

  async function previewLegacyImport() {
    legacyError = "";
    legacyReport = null;
    legacyPreview = null;
    const dir = legacyPath.trim();
    if (!dir) {
      legacyError = "請先輸入 legacy 資料夾路徑";
      return;
    }
    legacyBusy = true;
    try {
      legacyPreview = await invoke<LegacyImportPreview>("preview_legacy_import", { sourceDir: dir });
      flash.flash("legacy-preview");
    } catch (e) {
      legacyError = `預覽失敗：${e}`;
    } finally {
      legacyBusy = false;
    }
  }

  async function applyLegacyImportConfirmed() {
    if (settingsWriteBusy) return;
    legacyError = "";
    legacyReport = null;
    const dir = legacyPath.trim();
    if (!dir) return;
    legacyBusy = true;
    try {
      legacyReport = await invoke<LegacyImportReport>("apply_legacy_import", { sourceDir: dir });
      if (legacyReport.rd_token_imported) rdHasToken = true;
      if (legacyReport.env_imported) {
        try {
          await loadAndApplySettings();
        } catch (e) {
          console.warn("read_settings after import failed:", e);
        }
      }
      if (legacyReport.pending_imported > 0) await reloadPendingSilently("pending_list after import");
      if (legacyReport.cookies_imported) await refreshCookiesStatus();
      flash.flash("legacy-apply");
    } catch (e) {
      legacyError = `匯入失敗：${e}`;
    } finally {
      legacyBusy = false;
    }
  }

  // ---- 115 Cloud Offline handlers ------------------------------------
  function sleepWithSignal(ms: number, signal: AbortSignal): Promise<void> {
    if (signal.aborted) return Promise.resolve();
    return new Promise((resolve) => {
      const onAbort = () => {
        clearTimeout(t);
        resolve();
      };
      const t = setTimeout(() => {
        signal.removeEventListener("abort", onAbort);
        resolve();
      }, ms);
      signal.addEventListener("abort", onAbort, { once: true });
    });
  }

  function cancelP115Qr() {
    p115QrAbort?.abort();
    p115QrAbort = null;
    isP115QrActive = false;
    p115QrSvg = null;
    p115QrState = "idle";
    p115QrMessage = "";
  }

  async function startP115QrLogin() {
    if (p115QrAbort) p115QrAbort.abort();
    const controller = new AbortController();
    p115QrAbort = controller;
    isP115QrActive = true;
    p115QrState = "requesting_token";
    p115QrSvg = null;
    p115QrMessage = "正在向 115 取得 QR Code…";
    p115SettingsMessage = null;

    const app = settings?.p115?.qr_app ?? p115QrApp;
    const deadlineMs = Date.now() + 180_000;

    try {
      const qr = await invoke<P115QrStartResult>("p115_qr_start");
      if (controller.signal.aborted) return;
      p115QrSvg = encodeQrSvgData(qr.qrcode);
      p115QrState = "waiting_scan";
      p115QrMessage = `請使用 115 App 掃描下方 QR Code（終端槽位：${app}）`;

      while (!controller.signal.aborted) {
        if (Date.now() >= deadlineMs) {
          p115QrState = "expired";
          p115QrSvg = null;
          p115QrMessage = "QR Code 已逾時（超過 180 秒），請重新產生。";
          return;
        }
        const poll = await invoke<P115QrPollResult>("p115_qr_poll", {
          uid: qr.uid,
          time: qr.time,
          sign: qr.sign,
        });
        if (controller.signal.aborted) return;

        if (poll.status === "waiting") {
          p115QrState = "waiting_scan";
          await sleepWithSignal(1500, controller.signal);
        } else if (poll.status === "scanned") {
          p115QrState = "scanned_pending_confirm";
          p115QrMessage = "已掃描，請在手機 115 App 點選確認登入…";
          await sleepWithSignal(1500, controller.signal);
        } else if (poll.status === "confirmed") {
          p115QrState = "exchanging_cookie";
          p115QrMessage = "已確認，正在換取登入憑證並安全存入系統憑證管理員…";
          const login = await invoke<P115LoginResult>("p115_qr_complete", { uid: qr.uid, app });
          p115HasCookies = login.logged_in;
          p115UidMasked = login.uid_masked;
          p115CircuitBreak = null;
          if (controller.signal.aborted) return;
          p115QrState = "logged_in";
          p115QrSvg = null;
          p115QrMessage = `115 登入成功（帳號 ${login.uid_masked}，終端 ${login.app}）。`;
          p115SettingsMessage = {
            kind: "ok",
            text: `115 已登入（${login.uid_masked}／${login.app}），憑證已存於系統憑證管理員。`,
          };
          flash.flash("p115-login");
          return;
        } else if (poll.status === "cancelled") {
          p115QrState = "cancelled";
          p115QrSvg = null;
          p115QrMessage = "手機端已取消登入，可重新產生 QR Code。";
          return;
        } else if (poll.status === "expired") {
          p115QrState = "expired";
          p115QrSvg = null;
          p115QrMessage = "QR Code 已過期，請重新產生。";
          return;
        }
      }
    } catch (e) {
      if (controller.signal.aborted) return;
      p115QrState = "error";
      p115QrSvg = null;
      p115QrMessage = `掃碼登入失敗：${p115ErrorMessage(errText(e))}`;
    } finally {
      if (p115QrAbort === controller) {
        p115QrAbort = null;
        isP115QrActive = false;
      }
    }
  }

  async function p115CheckSession() {
    if (p115BusyAuth) return;
    p115BusyAuth = true;
    p115SettingsMessage = { kind: "info", text: "正在驗證 115 連線狀態…" };
    try {
      const s = await invoke<P115SessionStatus>("p115_check_session");
      p115UidMasked = s.uid_masked;
      p115HasCookies = s.valid;
      p115SettingsMessage = {
        kind: s.valid ? "ok" : "error",
        text: s.valid
          ? `連線正常：帳號 ${s.uid_masked}（離線簽名：${s.has_sign ? "可用" : "不可用"}）`
          : "115 登入狀態無效，請重新掃碼登入。",
      };
      if (s.valid) {
        p115CircuitBreak = null;
        flash.flash("p115-check");
      }
    } catch (e) {
      const code = errText(e);
      if (code === "p115_auth_expired") {
        p115CircuitBreak = "p115_auth_expired";
      }
      p115SettingsMessage = { kind: "error", text: `測試連線失敗：${p115ErrorMessage(code)}` };
    } finally {
      p115BusyAuth = false;
    }
  }

  async function saveP115Cookies() {
    if (p115BusyAuth) return;
    const trimmed = p115CookieInput.trim();
    if (!trimmed) {
      p115SettingsMessage = {
        kind: "error",
        text: "請先貼上 115 Cookie（需包含 UID、CID、SEID、KID）。",
      };
      return;
    }
    p115BusyAuth = true;
    p115SettingsMessage = { kind: "info", text: "正在儲存 115 Cookie 到系統金鑰圈…" };
    try {
      await invoke("p115_save_cookies", { cookies: trimmed });
      p115CookieInput = "";
      p115HasCookies = true;
      p115CircuitBreak = null;
      flash.flash("p115-save-cookies");
      try {
        const s = await invoke<P115SessionStatus>("p115_check_session");
        p115UidMasked = s.uid_masked;
        p115HasCookies = s.valid;
        p115SettingsMessage = {
          kind: s.valid ? "ok" : "error",
          text: s.valid
            ? `115 Cookie 已存進系統金鑰圈並驗證成功（帳號 ${s.uid_masked}）。`
            : "115 Cookie 已儲存，但連線驗證未通過，請確認 Cookie 未過期。",
        };
      } catch (e) {
        const checkCode = errText(e);
        if (checkCode === "p115_auth_expired") {
          p115CircuitBreak = "p115_auth_expired";
        }
        p115SettingsMessage = {
          kind: "error",
          text: `115 Cookie 已存進系統金鑰圈，但連線驗證失敗：${p115ErrorMessage(checkCode)}`,
        };
      }
    } catch (e) {
      const code = errText(e);
      p115SettingsMessage = {
        kind: "error",
        text:
          code === "p115_cookies_invalid"
            ? "儲存失敗：115 Cookie 格式無效，請確認包含 UID、CID、SEID、KID 四個欄位且不含換行字元。"
            : `儲存失敗：${p115ErrorMessage(code)}`,
      };
    } finally {
      p115BusyAuth = false;
    }
  }

  async function p115Logout() {
    if (p115BusyAuth || isP115Sending) {
      if (isP115Sending) {
        p115SettingsMessage = {
          kind: "info",
          text: "115 批次送出進行中，請先取消或等待完成後再登出。",
        };
      }
      return;
    }
    p115BusyAuth = true;
    try {
      await invoke("p115_clear_cookies");
      p115HasCookies = false;
      p115UidMasked = "";
      p115CircuitBreak = null;
      cancelP115Qr();
      p115SettingsMessage = { kind: "ok", text: "已登出 115 並清除系統憑證管理員中的 115 Cookie。" };
      flash.flash("p115-logout");
    } catch (e) {
      p115SettingsMessage = { kind: "error", text: `登出失敗：${p115ErrorMessage(errText(e))}` };
    } finally {
      p115BusyAuth = false;
    }
  }

  async function saveP115DefaultWpPathId() {
    if (settingsWriteBusy || isP115Sending) return;
    if (!settings) {
      p115WpPathIdMessage = { kind: "error", text: "設定尚未載入。" };
      return;
    }
    const trimmed = p115WpPathIdInput.trim();
    const err = validateP115WpPathId(trimmed);
    if (err) {
      p115WpPathIdMessage = { kind: "error", text: err };
      return;
    }
    settingsSaving = true;
    p115WpPathIdMessage = null;
    try {
      const toSave: Settings = {
        ...settings,
        rd: { ...settings.rd, api_token: "" },
        p115: {
          qr_app: settings.p115?.qr_app ?? DEFAULT_P115_QR_APP,
          wp_path_id: trimmed,
        },
      };
      await invoke("write_settings", { settings: toSave });
      try {
        await invoke("update_sidecar_settings", { settings: toSave });
      } catch (e) {
        console.warn("update_sidecar_settings failed:", e);
      }
      await loadAndApplySettings();
      p115WpPathIdMessage = {
        kind: "ok",
        text: trimmed
          ? `已將目標資料夾 ID「${trimmed}」存為預設。`
          : "已重設為 115 預設雲下載目錄。",
      };
      flash.flash("p115-wp-save");
    } catch (e) {
      p115WpPathIdMessage = { kind: "error", text: `儲存預設失敗：${e}` };
    } finally {
      settingsSaving = false;
    }
  }

  function toggleSelectAllEd2k(checked: boolean) {
    const next = { ...selectedEd2kHandles };
    for (const r of ed2kRows) {
      next[r.handle_id] = checked;
    }
    selectedEd2kHandles = next;
  }

  async function removeP115Row(handleId: string) {
    if (isP115Sending) return;
    try {
      await invoke<number>("p115_forget_ed2k", { handleIds: [handleId] });
    } catch (e) {
      console.warn("p115_forget_ed2k (single) failed:", e);
    }
    ed2kRows = ed2kRows.filter((r) => r.handle_id !== handleId);
    const nextSel = { ...selectedEd2kHandles };
    delete nextSel[handleId];
    selectedEd2kHandles = nextSel;
    const nextSt = { ...p115ItemStatus };
    delete nextSt[handleId];
    p115ItemStatus = nextSt;
  }

  async function sendSelectedToP115() {
    if (isP115Sending) return;
    if (!p115HasCookies) {
      p115SendMessage = { kind: "error", text: "尚未登入 115 帳號，請先至設定頁登入。" };
      return;
    }
    const trimmedWp = p115WpPathIdInput.trim();
    const wpErr = validateP115WpPathId(trimmedWp);
    if (wpErr) {
      p115SendMessage = { kind: "error", text: `目標資料夾 ID 格式錯誤：${wpErr}` };
      return;
    }
    const handleIds = ed2kRows
      .filter((r) => selectedEd2kHandles[r.handle_id])
      .map((r) => r.handle_id);
    if (handleIds.length === 0) {
      p115SendMessage = { kind: "info", text: "目前沒有已勾選的 ed2k 連結。" };
      return;
    }
    if (handleIds.length > MAX_P115_FRONTEND_BATCH) {
      p115SendMessage = {
        kind: "error",
        text: `單次最多送出 ${MAX_P115_FRONTEND_BATCH} 筆（目前勾選 ${handleIds.length} 筆），請分批送出。`,
      };
      return;
    }

    isP115Sending = true;
    p115CircuitBreak = null;
    p115SendAbort = new AbortController();
    p115SendMessage = { kind: "info", text: `準備送出 ${handleIds.length} 筆至 115 離線…` };

    try {
      const summary = await sendP115OfflineBatch(
        handleIds,
        (ev: P115BatchProgressEvent) => {
          const nextStatus = { ...p115ItemStatus };
          for (const item of ev.chunkResults) {
            nextStatus[item.handle_id] = item;
            if (item.status === "added" || item.status === "already_exists") {
              selectedEd2kHandles[item.handle_id] = false;
            }
          }
          for (const uh of ev.unknownHandles) {
            nextStatus[uh] = { status: "unknown" };
          }
          p115ItemStatus = nextStatus;
          p115SendMessage = {
            kind: "info",
            text: `送出中：第 ${ev.chunkIndex}/${ev.chunkTotal} 批（已處理 ${ev.processedCount}/${ev.totalCount}）…`,
          };
        },
        {
          wpPathId: trimmedWp,
          signal: p115SendAbort.signal,
        },
      );

      const added = summary.results.filter((r) => r.status === "added").length;
      const exists = summary.results.filter((r) => r.status === "already_exists").length;
      const failed = summary.results.filter((r) => r.status === "failed").length;

      if (summary.circuitBreak) {
        p115CircuitBreak = summary.circuitBreak;
        p115SendMessage = {
          kind: "error",
          text: `已觸發熔斷中止（${p115ErrorMessage(summary.circuitBreak)}）。已完成：新增 ${added}、已存在 ${exists}、失敗 ${failed}，剩餘 ${summary.remainingHandles.length} 筆保留未送。`,
        };
      } else if (summary.aborted) {
        p115SendMessage = {
          kind: "info",
          text: `已取消送出：新增 ${added}、已存在 ${exists}、失敗 ${failed}，剩餘 ${summary.remainingHandles.length} 筆未送。`,
        };
      } else if (summary.errorCode === "p115_not_logged_in") {
        p115SendMessage = { kind: "error", text: p115ErrorMessage(summary.errorCode) };
      } else {
        p115SendMessage = {
          kind: failed > 0 ? "error" : "ok",
          text: `批次送出完成：新增 ${added}、已存在 ${exists}、失敗 ${failed}${summary.unknownHandles.length > 0 ? `、過期 handle ${summary.unknownHandles.length}` : ""}。`,
        };
      }
    } finally {
      isP115Sending = false;
      isCancelingP15Send = false;
      p115SendAbort = null;
    }
  }

  function cancelP115Send() {
    isCancelingP15Send = true;
    p115SendAbort?.abort();
  }

  async function clearP115Queue() {
    if (isP115Sending) return;
    try {
      await invoke<number>("p115_forget_ed2k", { handleIds: null });
    } catch (e) {
      console.warn("p115_forget_ed2k failed:", e);
    }
    ed2kRows = [];
    selectedEd2kHandles = {};
    p115ItemStatus = {};
    p115CircuitBreak = null;
    p115SendMessage = { kind: "info", text: "115 待送清單已清空。" };
  }

  async function loadP115Tasks(page = p115TaskPage) {
    if (p115TasksLoading) return;
    if (!p115HasCookies) {
      p115TasksMessage = { kind: "error", text: "尚未登入 115 帳號，無法查詢離線進度。" };
      return;
    }
    p115TasksLoading = true;
    p115TasksMessage = { kind: "info", text: "查詢 115 離線任務中…" };
    try {
      const res = await invoke<P115TaskListResult>("p115_task_list", { page });
      p115TaskList = res;
      p115TaskPage = res.page;
      p115CircuitBreak = null;
      p115TasksMessage = {
        kind: "ok",
        text: `已更新第 ${res.page}/${Math.max(1, res.page_count)} 頁（共 ${res.count} 筆任務）。`,
      };
      flash.flash("p115-tasks");
    } catch (e) {
      const code = errText(e);
      if (code === "p115_auth_expired") {
        p115CircuitBreak = "p115_auth_expired";
      }
      p115TasksMessage = { kind: "error", text: `查詢失敗：${p115ErrorMessage(code)}` };
    } finally {
      p115TasksLoading = false;
    }
  }

  // ---- Derived RD stats & header labels ------------------------------
  let rdProgressStats = $derived.by(() => {
    let completed = 0;
    let pending = 0;
    let error = 0;
    let retryableError = 0;
    let downloadLinks = 0;
    for (const r of rdSendProgress) {
      if (r.status === "completed") {
        completed += 1;
        for (const l of r.links) {
          if (l.download) downloadLinks += 1;
        }
      } else if (r.status === "in_pending") {
        pending += 1;
      } else if (r.status === "error") {
        error += 1;
        if (r.error_code !== "unknown_handle") {
          retryableError += 1;
        }
      }
    }
    return { completed, pending, error, retryableError, downloadLinks };
  });
  let rdCompletedCount = $derived(rdProgressStats.completed);
  let rdPendingCount = $derived(rdProgressStats.pending);
  let rdErrorCount = $derived(rdProgressStats.error);
  let rdRetryableErrorCount = $derived(rdProgressStats.retryableError);
  let rdDownloadLinkCount = $derived(rdProgressStats.downloadLinks);
  let rdDisplayRows = $derived(buildRdDisplayRows(rdSendProgress));

  let workspaceBadge = $derived(selectableMagnets > 0 ? `${selectedMagnets}/${selectableMagnets}` : "");
  let rdBadgeText = $derived(
    rdSendDone.total > 0
      ? `${rdCompletedCount}/${rdSendDone.total}`
      : pendingEntries.length > 0
        ? String(pendingEntries.length)
        : "",
  );

  let headerTitle = $derived.by(() => {
    if (activeNav === "workspace") return "擷取與挑選";
    if (activeNav === "p115") return "115 離線";
    if (activeNav === "rd") return "RD 任務";
    if (activeNav === "downloads") return "本機下載";
    return "設定";
  });
</script>

<div class="app-shell">
  <div class="shell-body">
    <Sidebar
      {activeNav}
      collapsed={sidebarCollapsed}
      {workspaceBadge}
      p115Count={ed2kRows.length}
      rdBadge={rdBadgeText}
      downloadsBadge={downloadsBadgeText}
      onSelect={switchNav}
      onToggleCollapse={() => (sidebarCollapsed = !sidebarCollapsed)}
    />

    <div class="workspace-column">
      <header class="workspace-header">
        <h1>{headerTitle}</h1>
        <button
          type="button"
          class="btn-primary btn-sm"
          onclick={() => {
            quickPasteError = "";
            quickPasteOpen = true;
          }}
        >
          + 快速貼上
        </button>
      </header>

      <main class="workspace-scroll">
        <div hidden={activeNav !== "workspace"}>
          <JavdbWorkspace
            {urlBatch}
            {isScraping}
            {scrapeProgress}
            {groups}
            {webGroups}
            {okCount}
            {errCount}
            {webVisibleMagnets}
            {totalRawMagnets}
            {allVisibleRows}
            {selectableMagnets}
            {selectedMagnets}
            {webHandleIds}
            bind:filter
            {minSizeInput}
            {maxSizeInput}
            {sortColumn}
            {sortDirection}
            {collapsed}
            {selectedHandles}
            {rdPickByGroup}
            {rowClassByHandle}
            {rdHasToken}
            {isRdSending}
            isRetryingPending={isRetryingPending || isMutatingPending}
            {sendPlanOpen}
            {sendButtonLabel}
            {rdSendTriage}
            flashKeys={flash.keys}
            {processedRows}
            {selectedInRows}
            {rdPickTitle}
            onUrlBatchChange={(v) => (urlBatch = v)}
            onStartScrape={startScrape}
            onCancelScrape={cancelScrape}
            onClearResults={clearResults}
            onOpenQuickPaste={() => {
              quickPasteError = "";
              quickPasteOpen = true;
            }}
            onCommitMinSize={commitMinSize}
            onCommitMaxSize={commitMaxSize}
            onSetGroupPick={setGroupPick}
            onResetFilter={resetFilter}
            onToggleSort={toggleSort}
            onToggleCollapsed={toggleCollapsed}
            onSetRowSelected={setRowSelected}
            onSetRowsSelected={setRowsSelected}
            onSelectOnlyRows={selectOnlyRows}
            onSelectRdCandidatesOnly={selectRdCandidatesOnly}
            onClearSelection={clearSelection}
            onCopyOne={copyOne}
            onCopySelected={copySelected}
            onSendSelectedToRd={sendSelectedToRd}
            onConfirmSend={confirmSend}
            onCancelSendPlan={cancelSendPlan}
            onGoToSettings={() => jumpToSettings("accounts")}
          />
        </div>

        <div hidden={activeNav !== "rd"}>
          <RdTasksView
            {rdHasToken}
            {isRdSending}
            {isCancelingSend}
            {rdSendDone}
            {rdCompletedCount}
            {rdPendingCount}
            {rdErrorCount}
            {rdRetryableErrorCount}
            {rdDownloadLinkCount}
            {rdDisplayRows}
            {pendingEntries}
            {isRetryingPending}
            {isMutatingPending}
            {pendingMessage}
            flashKeys={flash.keys}
            downloadCount={downloadItems.length}
            onCancelRdSend={cancelRdSend}
            onCopyRdDownloads={copyRdDownloads}
            onCopyRdRow={copyRdRow}
            onCopyRdSingleLink={copyRdSingleLink}
            onRetryFailedRd={() => retryFailedRdRows()}
            onRetryRdRow={(handleId) => retryFailedRdRows([handleId])}
            onRetryAllPending={retryAllPending}
            onCancelRetry={cancelRetry}
            onRefreshPending={refreshPending}
            onRetrySinglePending={retrySinglePending}
            onRemovePending={removePending}
            onClearErrorPending={clearErrorPending}
            onClearAllPending={clearAllPending}
            onGoToWorkspace={() => switchNav("workspace")}
            onGoToSettings={() => jumpToSettings("accounts")}
            onGoToDownloads={() => switchNav("downloads")}
          />
        </div>

        <div hidden={activeNav !== "downloads"}>
          <DownloadsView
            items={downloadItems}
            {downloadDir}
            maxConcurrency={downloadMaxConcurrency}
            busyAction={downloadBusy}
            statusMessage={downloadStatusMessage}
            flashKeys={flash.keys}
            onPickDir={pickDownloadDir}
            onOpenDir={openDownloadDir}
            onChangeConcurrency={changeDownloadConcurrency}
            onStartAll={startAllDownloads}
            onPauseAll={pauseAllDownloads}
            onRetryFailed={retryFailedDownloads}
            onCopyAllLinks={copyAllDownloadLinks}
            onClearCompleted={clearCompletedDownloads}
            onStartOne={startOneDownload}
            onPauseOne={pauseOneDownload}
            onCancelOne={cancelOneDownload}
            onRetryOne={retryOneDownload}
            onRemoveOne={removeOneDownload}
            onCopyOneLink={copyOneDownloadLink}
            onGoToRdTasks={() => switchNav("rd")}
          />
        </div>

        <div hidden={activeNav !== "p115"}>
          <P115View
            {p115HasCookies}
            {ed2kRows}
            {ed2kSelectedCount}
            {selectedEd2kHandles}
            {p115ItemStatus}
            {isP115Sending}
            {isCancelingP15Send}
            {p115SendMessage}
            {p115CircuitBreak}
            {p115WpPathIdInput}
            {p115WpPathIdError}
            {p115WpPathIdMessage}
            {settingsWriteBusy}
            {p115TaskList}
            {p115TaskPage}
            {p115TasksLoading}
            {p115TasksMessage}
            flashKeys={flash.keys}
            {formatBytes}
            onWpPathIdChange={(v) => (p115WpPathIdInput = v)}
            onSaveDefaultWpPathId={saveP115DefaultWpPathId}
            onOpenQuickPaste={() => {
              quickPasteError = "";
              quickPasteOpen = true;
            }}
            onToggleSelectAll={toggleSelectAllEd2k}
            onSetRowSelected={(id, checked) => {
              selectedEd2kHandles[id] = checked;
            }}
            onRemoveRow={removeP115Row}
            onSendSelected={sendSelectedToP115}
            onCancelSend={cancelP115Send}
            onClearQueue={clearP115Queue}
            onLoadTasks={loadP115Tasks}
            onGoToSettings={() => jumpToSettings("accounts")}
          />
        </div>

        <div hidden={activeNav !== "settings"}>
          <SettingsView
            activeSection={settingsSection}
            {theme}
            {dataDir}
            {logDir}
            {pingMessage}
            bind:settingsDraft
            {settingsErrors}
            {settingsValid}
            {settingsSaving}
            {settingsWriteBusy}
            {settingsMessage}
            {settingsMessageKind}
            {rdHasToken}
            {rdUser}
            {rdTokenInput}
            {rdShowToken}
            {rdMessage}
            {cookiesStatus}
            {cookiesError}
            {cookiesMessage}
            {cookiesPasteOpen}
            {cookiesPasteInput}
            {cookiesSaving}
            {cookiesClearArmed}
            {cookiesClearing}
            {sehuatangCookiesStatus}
            {sehuatangCookiesError}
            {sehuatangCookiesMessage}
            {sehuatangCookiesPasteOpen}
            {sehuatangCookiesPasteInput}
            {sehuatangCookiesSaving}
            {sehuatangCookiesClearArmed}
            {sehuatangCookiesClearing}
            {p115HasCookies}
            {p115UidMasked}
            {p115QrApp}
            {p115QrState}
            {p115QrSvg}
            {p115QrMessage}
            {isP115QrActive}
            {p115BusyAuth}
            {isP115Sending}
            {p115CookieInput}
            {p115SettingsMessage}
            {legacyPath}
            {legacyPreview}
            {legacyReport}
            {legacyBusy}
            {legacyError}
            flashKeys={flash.keys}
            {formatBytes}
            onSelectSection={selectSettingsSection}
            onToggleTheme={toggleTheme}
            onPingSidecar={pingSidecar}
            onOpenDataDir={openDataDir}
            onOpenLogsDir={openLogsDir}
            onRdTokenInputChange={(v) => (rdTokenInput = v)}
            onRdShowTokenChange={(v) => (rdShowToken = v)}
            onRdTestToken={rdTestToken}
            onRdSaveToken={rdSaveToken}
            onRdClearToken={rdClearToken}
            onRdRefreshUser={rdRefreshUser}
            onRefreshCookiesStatus={refreshCookiesStatus}
            onToggleCookiesPaste={toggleCookiesPaste}
            onCookiesPasteInputChange={(v) => (cookiesPasteInput = v)}
            onSaveCookies={saveCookies}
            onArmCookiesClear={() => {
              cookiesClearArmed = true;
              cookiesMessage = null;
              cookiesError = "";
            }}
            onCancelCookiesClear={() => (cookiesClearArmed = false)}
            onClearCookies={clearCookies}
            onCreateCookiesTemplate={createCookiesTemplate}
            onRefreshSehuatangCookiesStatus={async () => {
              await refreshSehuatangCookiesStatus();
              if (!sehuatangCookiesError) flash.flash("sehuatang-cookies-refresh");
            }}
            onToggleSehuatangCookiesPaste={toggleSehuatangCookiesPaste}
            onSehuatangCookiesPasteInputChange={(v) => (sehuatangCookiesPasteInput = v)}
            onSaveSehuatangCookies={saveSehuatangCookies}
            onArmSehuatangCookiesClear={() => {
              sehuatangCookiesClearArmed = true;
              sehuatangCookiesMessage = null;
              sehuatangCookiesError = "";
            }}
            onCancelSehuatangCookiesClear={() => (sehuatangCookiesClearArmed = false)}
            onClearSehuatangCookies={clearSehuatangCookies}
            onStartP115QrLogin={startP115QrLogin}
            onCancelP115Qr={cancelP115Qr}
            onP115CheckSession={p115CheckSession}
            onP115Logout={p115Logout}
            onP115CookieInputChange={(v) => (p115CookieInput = v)}
            onSaveP115Cookies={saveP115Cookies}
            onSaveSettings={saveSettings}
            onRevertSettingsDraft={revertSettingsDraft}
            onLegacyPathChange={(v) => (legacyPath = v)}
            onPreviewLegacyImport={previewLegacyImport}
            onApplyLegacyImportConfirmed={applyLegacyImportConfirmed}
          />
        </div>
      </main>
    </div>
  </div>

  <StatusBar
    {cookiesStatus}
    {rdHasToken}
    {p115HasCookies}
    {sidecarLabel}
    {theme}
    {settingsWriteBusy}
    onJumpAccounts={() => jumpToSettings("accounts")}
    onJumpMaintenance={() => jumpToSettings("maintenance")}
    onToggleTheme={toggleTheme}
  />

  <QuickPasteModal
    open={quickPasteOpen}
    busy={quickPasteBusy}
    errorText={quickPasteError}
    onClose={() => (quickPasteOpen = false)}
    onSubmit={handleQuickPasteSubmit}
  />

  <ToastHost {toasts} onDismiss={dismissToast} />
</div>
