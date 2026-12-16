export const DEFAULT_DOWNLOAD_CONCURRENCY = 2;
export const MIN_DOWNLOAD_CONCURRENCY = 1;
export const MAX_DOWNLOAD_CONCURRENCY = 5;

export interface DownloadSettings {
  download_dir: string;
  max_concurrency: number;
}

export type DownloadStatus =
  | "ready"
  | "queued"
  | "downloading"
  | "paused"
  | "completed"
  | "failed"
  | "cancelled";

export type DownloadErrorCode =
  | "host_not_allowed"
  | "redirect_not_allowed"
  | "invalid_url"
  | "no_download_dir"
  | "dir_not_writable"
  | "disk_full"
  | "link_expired"
  | "rate_limited"
  | "network_interrupted"
  | "range_mismatch"
  | "rename_failed"
  | "io_error"
  | "unrestrict_failed"
  | "http_error";

export interface DownloadItem {
  task_id: string;
  dedupe_key: string;
  torrent_id: string;
  code: string;
  filename: string;
  resolved_filename: string;
  target_dir: string;
  total_bytes: number;
  downloaded_bytes: number;
  speed_bps: number;
  eta_secs?: number | null;
  status: DownloadStatus;
  original_url: string;
  download_url: string;
  etag?: string | null;
  last_modified?: string | null;
  error_code?: DownloadErrorCode | string | null;
  error_message?: string | null;
  added_at: string;
  completed_at?: string | null;
}

export interface DownloadEnqueueInput {
  torrent_id: string;
  code: string;
  original_url: string;
  download_url: string;
  filename: string;
  filesize: number;
  error?: string;
}

export interface DownloadProgressItem {
  task_id: string;
  downloaded_bytes: number;
  total_bytes: number;
  speed_bps: number;
  eta_secs?: number | null;
}

export interface DownloadProgressEvent {
  items: DownloadProgressItem[];
}

export type DownloadStateReason =
  | "enqueued"
  | "started"
  | "paused"
  | "completed"
  | "failed"
  | "cancelled"
  | "removed"
  | "cleared"
  | "disk_full_circuit_break"
  | "resync";

export interface DownloadStateEvent {
  items: DownloadItem[];
  reason: DownloadStateReason | string;
}
