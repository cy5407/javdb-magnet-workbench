// Pure helpers for the local Real-Debrid download manager UI.
//
// Zero Tauri / DOM dependencies. All size and progress math uses standard
// IEEE-754 floating-point arithmetic without bitwise operators so >4 GiB
// (64-bit) file sizes never truncate or overflow 32-bit signed integers.

import {
  MAX_DOWNLOAD_CONCURRENCY,
  MIN_DOWNLOAD_CONCURRENCY,
  type DownloadItem,
  type DownloadProgressEvent,
  type DownloadProgressItem,
  type DownloadStatus,
} from "./downloadTypes";

const KIB = 1024;
const MIB = 1024 * 1024;
const GIB = 1024 * 1024 * 1024;

export interface DownloadSummary {
  total: number;
  active: number;
  completed: number;
  failed: number;
  totalSpeedBps: number;
}

/**
 * Format byte count into B / KB / MB / GB without bitwise operations
 * (safe for >4 GiB 64-bit file sizes).
 */
export function formatFileSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < KIB) return `${Math.round(bytes)} B`;
  if (bytes < MIB) return `${(bytes / KIB).toFixed(1)} KB`;
  if (bytes < GIB) return `${(bytes / MIB).toFixed(1)} MB`;
  return `${(bytes / GIB).toFixed(2)} GB`;
}

/** Format transfer speed in bytes/sec; 0 or invalid returns "—". */
export function formatSpeed(bps: number): string {
  if (!Number.isFinite(bps) || bps <= 0) return "—";
  if (bps < KIB) return `${Math.round(bps)} B/s`;
  if (bps < MIB) return `${(bps / KIB).toFixed(1)} KB/s`;
  if (bps < GIB) return `${(bps / MIB).toFixed(1)} MB/s`;
  return `${(bps / GIB).toFixed(2)} GB/s`;
}

/** Format remaining seconds as MM:SS or Hh MMm; null/invalid returns "—". */
export function formatEta(secs: number | null | undefined): string {
  if (secs === null || secs === undefined || !Number.isFinite(secs) || secs < 0) {
    return "—";
  }
  const totalSecs = Math.floor(secs);
  if (totalSecs < 3600) {
    const mins = Math.floor(totalSecs / 60);
    const rem = totalSecs % 60;
    return `${String(mins).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
  }
  const hours = Math.floor(totalSecs / 3600);
  const mins = Math.floor((totalSecs % 3600) / 60);
  return `${hours}h ${String(mins).padStart(2, "0")}m`;
}

/** Compute progress percentage clamped to [0, 100]; total <= 0 returns 0. */
export function calcProgressPercent(downloaded: number, total: number): number {
  if (!Number.isFinite(downloaded) || !Number.isFinite(total)) return 0;
  if (total <= 0 || downloaded <= 0) return 0;
  return Math.min(100, Math.max(0, (downloaded / total) * 100));
}

/** Traditional Chinese label for a download item's status. */
export function downloadStatusLabel(status: DownloadStatus): string {
  switch (status) {
    case "ready":
      return "待下載";
    case "queued":
      return "排隊中";
    case "downloading":
      return "下載中";
    case "paused":
      return "已暫停";
    case "completed":
      return "已完成";
    case "failed":
      return "失敗";
    case "cancelled":
      return "已取消";
  }
}

/** Map structured DownloadErrorCode (and optional sanitized detail) to Taiwan Traditional Chinese. */
export function downloadErrorMessage(
  code: string | null | undefined,
  detail?: string | null,
): string {
  const trimmedDetail = typeof detail === "string" ? detail.trim() : "";
  if (!code) {
    return trimmedDetail.length > 0 ? trimmedDetail : "發生未知錯誤";
  }

  let base: string;
  switch (code) {
    case "host_not_allowed":
      base = "下載來源網域不在允許清單中";
      break;
    case "redirect_not_allowed":
      base = "重導次數過多或導向不被允許的位址";
      break;
    case "invalid_url":
      base = "下載連結格式無效";
      break;
    case "no_download_dir":
      base = "尚未設定下載資料夾";
      break;
    case "dir_not_writable":
      base = "目標資料夾不存在或沒有寫入權限";
      break;
    case "disk_full":
      base = "磁碟空間不足，已保留暫存檔並暫停佇列";
      break;
    case "link_expired":
      base = "下載連結已過期或失效，請重新取得連結";
      break;
    case "rate_limited":
      base = "Real-Debrid 速率限制，請稍後再試";
      break;
    case "network_interrupted":
      base = "網路連線中斷或檔案未完整接收（已保留 .part 可續傳）";
      break;
    case "range_mismatch":
      base = "伺服器回傳的續傳範圍與本地暫存不一致（已保留 .part）";
      break;
    case "rename_failed":
      base = "無法將暫存檔重新命名為最終檔案（可能被其他程式鎖定）";
      break;
    case "io_error":
      base = "磁碟讀寫發生錯誤";
      break;
    case "unrestrict_failed":
      base = "Real-Debrid 無法解析此檔案的下載連結";
      break;
    case "http_error":
      base = "伺服器回傳 HTTP 錯誤";
      break;
    default:
      base = `未知錯誤（${code}）`;
      break;
  }

  return trimmedDetail.length > 0 ? `${base}（${trimmedDetail}）` : base;
}

/**
 * Immutably apply a throttled `download://progress` event onto the current
 * queue snapshot, preserving array order and untouched item references.
 */
export function applyProgressEvent(
  items: DownloadItem[],
  event: DownloadProgressEvent,
): DownloadItem[] {
  if (items.length === 0) return items.slice();
  const patchById = new Map<string, DownloadProgressItem>();
  for (const patch of event.items) {
    patchById.set(patch.task_id, patch);
  }
  return items.map((item) => {
    const patch = patchById.get(item.task_id);
    if (!patch) return item;
    return {
      ...item,
      downloaded_bytes: patch.downloaded_bytes,
      total_bytes: patch.total_bytes,
      speed_bps: patch.speed_bps,
      eta_secs: patch.eta_secs ?? null,
    };
  });
}

/** Sidebar badge text per spec §2.4: "", "{active}/{total}", or "{total}". */
export function formatDownloadsBadge(items: DownloadItem[]): string {
  if (items.length === 0) return "";
  let activeCount = 0;
  for (const item of items) {
    if (item.status === "downloading" || item.status === "queued") {
      activeCount += 1;
    }
  }
  if (activeCount > 0) return `${activeCount}/${items.length}`;
  return `${items.length}`;
}

/** Aggregate queue counts and active transfer speed for header summary badges. */
export function summarizeDownloads(items: DownloadItem[]): DownloadSummary {
  let active = 0;
  let completed = 0;
  let failed = 0;
  let totalSpeedBps = 0;

  for (const item of items) {
    if (item.status === "downloading" || item.status === "queued") {
      active += 1;
    }
    if (item.status === "downloading" && Number.isFinite(item.speed_bps) && item.speed_bps > 0) {
      totalSpeedBps += item.speed_bps;
    }
    if (item.status === "completed") {
      completed += 1;
    } else if (item.status === "failed") {
      failed += 1;
    }
  }

  return {
    total: items.length,
    active,
    completed,
    failed,
    totalSpeedBps,
  };
}

/** Collect all non-empty download URLs in display order for bulk copy. */
export function collectAllDownloadUrls(items: DownloadItem[]): string[] {
  const urls: string[] = [];
  for (const item of items) {
    if (typeof item.download_url === "string") {
      const trimmed = item.download_url.trim();
      if (trimmed.length > 0) {
        urls.push(trimmed);
      }
    }
  }
  return urls;
}

/** Validate max_concurrency: integer in [1, 5]. */
export function validateDownloadConcurrency(value: number): string | null {
  if (!Number.isFinite(value)) return "必須是數字";
  if (!Number.isInteger(value)) return "必須是整數";
  if (value < MIN_DOWNLOAD_CONCURRENCY) return `最小為 ${MIN_DOWNLOAD_CONCURRENCY}`;
  if (value > MAX_DOWNLOAD_CONCURRENCY) return `最大為 ${MAX_DOWNLOAD_CONCURRENCY}`;
  return null;
}
