// Batch driver for the M5 send-to-RD flow.
//
// Frontend calls `rd_send_magnet` once per handle_id (Rust command name).
// Each call may take up to `cache_wait` seconds because the sidecar waits
// for RD to either cache-hit or settle into pending. We update an
// `RdSendProgress[]` array between awaits so the UI shows live progress
// without needing event emit.
//
// Errors come back as Rust-side `String` codes (e.g. "rd_token_invalid",
// "rd_no_token", "rd_premium_required", "rd_rate_limited", "unknown_handle").
// We don't translate them here — the UI does, so unit tests stay
// language-agnostic.

import { invoke } from "@tauri-apps/api/core";
import { errText } from "./errText";
import type {
  PendingEntry,
  RdCheckOutcome,
  RdLink,
  RdSendOutcome,
  RdSendProgress,
} from "./types";

export interface RdSendOptions {
  strategy?: string;
  min_size_mb?: number;
  cache_wait?: number;
  /** Display-only metadata persisted to pending_torrents.json on a pending outcome. */
  code?: string;
  size_label?: string;
}

export interface RdSendItem {
  handle_id: string;
  /** Display label for the progress row; usually the JavDB code. */
  code: string;
  /** Display-only — sidecar doesn't see this. */
  size_label?: string;
}

export interface RdSendBatchEvent {
  index: number;
  total: number;
  item: RdSendProgress;
}

export const DEFAULT_RD_SEND_CONCURRENCY = 6;
export const DEFAULT_RD_RETRY_CONCURRENCY = 6;
export const DEFAULT_RD_RATE_LIMIT_COOLDOWN_MS = 2000;

export interface RdSendBatchOptions {
  signal?: AbortSignal;
  /** Default options applied to every item in the batch. */
  defaults?: RdSendOptions;
  /** Test seam — replace the Tauri invoke for unit tests. */
  fetcher?: (handle_id: string, opts: RdSendOptions) => Promise<RdSendOutcome>;
  /** Concurrency limit (defaults to 1 for sequential; set >= 2 for parallel pool). */
  concurrency?: number;
  /** Cooldown in ms applied to sibling workers after rd_rate_limited (default 2000ms). */
  rateLimitCooldownMs?: number;
  /** Test seam — sleep function for cooldown. */
  sleep?: (ms: number) => Promise<void>;
  /** Test seam — monotonic/wall clock in ms. */
  now?: () => number;
}

/**
 * Pure extractor: given one progress row, return the list of RD direct
 * download URLs that should land on the clipboard for THIS row. Returns
 * `[]` for any non-completed status so callers can wire up a per-row
 * "copy" affordance without having to re-check status at the call site.
 */
export function collectDownloadLinksFromRow(row: RdSendProgress): string[] {
  if (row.status !== "completed") return [];
  return row.links
    .map((l) => l.download)
    .filter((d): d is string => typeof d === "string" && d.trim().length > 0);
}

/**
 * Stable sort by `completed_at` ascending. Rows missing `completed_at` are
 * placed using `missingCompletedAtFallback` as their sort key — caller MUST
 * pass this explicitly so the "missing row" position is always an
 * intentional choice (e.g. `lastBatchStartAt` in the UI; `""` to push them
 * before all timestamped rows).
 */
export function sortCompletedRowsByCompletionTime<T extends { completed_at?: string }>(
  rows: T[],
  missingCompletedAtFallback: string,
): T[] {
  if (rows.length <= 1) return rows.slice();
  return rows
    .map((row, index) => ({
      row,
      index,
      completedAt: row.completed_at ?? missingCompletedAtFallback,
    }))
    .sort((a, b) => {
      if (a.completedAt < b.completedAt) return -1;
      if (a.completedAt > b.completedAt) return 1;
      return a.index - b.index;
    })
    .map((entry) => entry.row);
}

/**
 * Display ordering for the RD progress table. Incomplete rows (pending /
 * sending / in_pending / error) stay on top in their original order;
 * completed rows are grouped below, oldest completion first, so the row
 * that just flipped to completed lands at the bottom. Callers must treat
 * the result as display-only — send order, handle_id/torrent_id mapping
 * and pending reconciliation all keep using the source array.
 */
export function buildRdDisplayRows(rows: RdSendProgress[]): RdSendProgress[] {
  const incomplete: RdSendProgress[] = [];
  const completed: RdSendProgress[] = [];
  for (const row of rows) {
    (row.status === "completed" ? completed : incomplete).push(row);
  }
  // "" sorts before every ISO-8601 string, so rows that completed before
  // completed_at existed stay above the timestamped ones instead of
  // masquerading as the newest completions.
  return [...incomplete, ...sortCompletedRowsByCompletionTime(completed, "")];
}

/**
 * Render `completed_at` for the progress table. Storage is UTC ISO-8601 but
 * the column shows wall-clock time, so this formats in the LOCAL zone.
 * Absent / unparsable values fall back to the same em dash as a row that
 * never completed — legacy rows carrying no timestamp must never surface as
 * "Invalid Date".
 */
export function formatCompletedAt(iso: string | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  const p = (n: number) => String(n).padStart(2, "0");
  return (
    `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ` +
    `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
  );
}

const defaultFetcher = (
  handle_id: string,
  opts: RdSendOptions,
): Promise<RdSendOutcome> =>
  invoke<RdSendOutcome>("rd_send_magnet", { handleId: handle_id, options: opts });

const defaultCheckFetcher = (
  torrent_id: string,
  strategy?: string,
): Promise<RdCheckOutcome> =>
  invoke<RdCheckOutcome>("rd_check_pending", { torrentId: torrent_id, strategy });

function defaultAbortableSleep(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) return Promise.resolve();
  return new Promise<void>((resolve) => {
    const onAbort = () => {
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/**
 * Run a send-to-RD batch. Returns the final progress array; also emits
 * progress events between awaits so the caller can update the UI live.
 */
export async function sendBatch(
  items: RdSendItem[],
  onProgress: (ev: RdSendBatchEvent) => void,
  opts: RdSendBatchOptions = {},
): Promise<RdSendProgress[]> {
  const fetcher = opts.fetcher ?? defaultFetcher;
  const defaults = opts.defaults ?? {};
  const nowFn = opts.now ?? Date.now;
  const sleepFn = opts.sleep ?? ((ms: number) => defaultAbortableSleep(ms, opts.signal));
  const cooldownMs = opts.rateLimitCooldownMs ?? DEFAULT_RD_RATE_LIMIT_COOLDOWN_MS;
  let cooldownUntil = 0;

  const rows: RdSendProgress[] = items.map((it) => ({
    handle_id: it.handle_id,
    code: it.code,
    size_label: it.size_label,
    status: "pending",
    links: [],
    error_code: null,
  }));

  async function processOne(i: number) {
    if (opts.signal?.aborted) return;
    const waitMs = cooldownUntil - nowFn();
    if (waitMs > 0 && cooldownMs > 0) {
      await sleepFn(waitMs);
      if (opts.signal?.aborted) return;
    }
    const item = items[i];

    rows[i] = { ...rows[i], status: "sending" };
    onProgress({ index: i + 1, total: items.length, item: rows[i] });

    const callOpts: RdSendOptions = {
      ...defaults,
      code: item.code,
      size_label: item.size_label,
    };

    let next: RdSendProgress;
    try {
      const outcome = await fetcher(item.handle_id, callOpts);
      if (outcome.status === "completed") {
        next = {
          ...rows[i],
          status: "completed",
          links: outcome.links,
          error_code: null,
          completed_at: new Date().toISOString(),
          torrent_id: outcome.torrent_id,
        };
      } else {
        next = {
          ...rows[i],
          status: "in_pending",
          links: [],
          error_code: null,
          // Capture torrent_id so a later pending-retry can reconcile
          // this row when it transitions to completed / missing.
          torrent_id: outcome.torrent_id,
        };
      }
    } catch (e) {
      const code = errText(e);
      if (code === "rd_rate_limited" && cooldownMs > 0) {
        cooldownUntil = Math.max(cooldownUntil, nowFn() + cooldownMs);
      }
      next = { ...rows[i], status: "error", links: [], error_code: code };
    }

    rows[i] = next;
    onProgress({ index: i + 1, total: items.length, item: next });
  }

  const concurrency = Math.max(1, opts.concurrency ?? 1);
  if (concurrency <= 1) {
    for (let i = 0; i < items.length; i++) {
      if (opts.signal?.aborted) break;
      await processOne(i);
    }
  } else {
    let nextIndex = 0;
    const workerCount = Math.min(concurrency, items.length);
    const workers = Array.from({ length: workerCount }, async () => {
      while (nextIndex < items.length) {
        if (opts.signal?.aborted) break;
        const i = nextIndex++;
        await processOne(i);
      }
    });
    await Promise.all(workers);
  }

  return rows;
}

export interface RdRetryEvent {
  index: number;
  total: number;
  /** Identical fields as the persisted PendingEntry, plus the latest outcome. */
  torrent_id: string;
  entry: PendingEntry;
  result:
    | { kind: "completed"; links: RdLink[]; name: string }
    | { kind: "pending"; rd_status: string; progress: number; name: string }
    | { kind: "missing" }
    | { kind: "error"; error_code: string };
}

export interface RdRetryOptions {
  signal?: AbortSignal;
  fetcher?: (torrent_id: string, strategy?: string) => Promise<RdCheckOutcome>;
  /** Concurrency limit (defaults to 1 for sequential; set >= 2 for bounded pool). */
  concurrency?: number;
}

function findRetryProgressIndex(
  rows: RdSendProgress[],
  ev: RdRetryEvent,
): number {
  const torrentIndex = rows.findIndex((row) => row.torrent_id === ev.torrent_id);
  if (torrentIndex >= 0) return torrentIndex;

  let matchIndex = -1;
  for (let i = 0; i < rows.length; i++) {
    const row = rows[i];
    if (!row.torrent_id && row.status === "in_pending" && row.code === ev.entry.code) {
      if (matchIndex >= 0) return -1;
      matchIndex = i;
    }
  }
  return matchIndex;
}

export function applyRetryEventToProgressRows(
  rows: RdSendProgress[],
  ev: RdRetryEvent,
  completedAt = new Date().toISOString(),
): RdSendProgress[] {
  const index = findRetryProgressIndex(rows, ev);
  if (index < 0) return rows;

  const row = rows[index];
  let next: RdSendProgress | null = null;
  if (ev.result.kind === "completed") {
    next = {
      ...row,
      status: "completed",
      links: ev.result.links,
      error_code: null,
      // A row keeps the moment we FIRST confirmed completion — a repeat retry
      // pass must refresh links without rewriting the timestamp.
      completed_at: row.completed_at ?? completedAt,
      torrent_id: ev.torrent_id,
    };
  } else if (ev.result.kind === "missing") {
    next = {
      ...row,
      status: "error",
      links: [],
      error_code: "rd_torrent_missing",
      torrent_id: ev.torrent_id,
    };
  }
  if (!next) return rows;

  const out = rows.slice();
  out[index] = next;
  return out;
}

/**
 * Re-poll a list of pending entries. Yields one event per item with the
 * up-to-date outcome. Caller can rebuild its in-memory pending list from
 * a separate `pending_list` invoke after the batch finishes.
 */
export async function retryPending(
  entries: PendingEntry[],
  onProgress: (ev: RdRetryEvent) => void,
  opts: RdRetryOptions = {},
): Promise<void> {
  const fetcher = opts.fetcher ?? defaultCheckFetcher;

  async function processOne(i: number) {
    if (opts.signal?.aborted) return;
    const entry = entries[i];
    const base = {
      index: i + 1,
      total: entries.length,
      torrent_id: entry.torrent_id,
      entry,
    };
    let result: RdRetryEvent["result"];
    try {
      const outcome = await fetcher(entry.torrent_id, entry.strategy);
      if (outcome.status === "completed") {
        result = {
          kind: "completed",
          links: outcome.links,
          name: outcome.name,
        };
      } else if (outcome.status === "missing") {
        result = { kind: "missing" };
      } else {
        result = {
          kind: "pending",
          rd_status: outcome.rd_status,
          progress: outcome.progress,
          name: outcome.name,
        };
      }
    } catch (e) {
      const code = errText(e);
      result = { kind: "error", error_code: code };
    }
    onProgress({ ...base, result });
  }

  const concurrency = Math.max(1, opts.concurrency ?? 1);
  if (concurrency <= 1) {
    for (let i = 0; i < entries.length; i++) {
      if (opts.signal?.aborted) break;
      await processOne(i);
    }
  } else {
    let nextIndex = 0;
    const workerCount = Math.min(concurrency, entries.length);
    const workers = Array.from({ length: workerCount }, async () => {
      while (nextIndex < entries.length) {
        if (opts.signal?.aborted) break;
        const i = nextIndex++;
        await processOne(i);
      }
    });
    await Promise.all(workers);
  }
}

/**
 * Map a Rust-side error string to a Traditional Chinese user-facing message.
 * Pure function, easy to unit test. Unknown codes fall through to a generic
 * "(其他錯誤: ...)" message that includes the raw code so support can debug.
 */
export function rdErrorMessage(code: string): string {
  switch (code) {
    case "rd_no_token":
      return "尚未設定 Real-Debrid Token";
    case "rd_token_format_invalid":
      return "Real-Debrid Token 格式無效（僅限英數且長度 ≤ 255）";
    case "rd_token_invalid":
      return "Real-Debrid Token 無效或已過期";
    case "rd_premium_required":
      return "需要 Real-Debrid Premium 帳號";
    case "rd_rate_limited":
      return "Real-Debrid 速率限制，請稍後再試";
    case "rd_magnet_error":
      return "磁力解析失敗（RD 無法處理此磁力）";
    case "rd_download_failed":
      return "Real-Debrid 下載失敗";
    case "rd_select_files_failed":
      return "RD 選檔失敗（伺服器 500，請稍後重試）";
    case "rd_torrent_missing":
      return "RD 上找不到此 torrent（可能已被刪除）";
    case "rd_api_error":
      return "Real-Debrid API 錯誤";
    case "unknown_handle":
      return "磁力 handle 過期，請重新擷取";
    case "rd_internal":
      return "sidecar 內部錯誤";
    default:
      return `（其他錯誤：${code}）`;
  }
}
