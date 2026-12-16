import { describe, expect, it } from "vitest";
import type { DownloadErrorCode, DownloadItem, DownloadProgressEvent } from "./downloadTypes";
import {
  applyProgressEvent,
  calcProgressPercent,
  collectAllDownloadUrls,
  downloadErrorMessage,
  downloadStatusLabel,
  formatDownloadsBadge,
  formatEta,
  formatFileSize,
  formatSpeed,
  summarizeDownloads,
  validateDownloadConcurrency,
} from "./downloadUtils";

const makeItem = (over: Partial<DownloadItem> = {}): DownloadItem => ({
  task_id: "dl_1_1",
  dedupe_key: "https://real-debrid.com/d/abc",
  torrent_id: "t-1",
  code: "SNOS-192",
  filename: "SNOS-192.mp4",
  resolved_filename: "SNOS-192.mp4",
  target_dir: String.raw`D:\Downloads`,
  total_bytes: 1_000_000,
  downloaded_bytes: 0,
  speed_bps: 0,
  eta_secs: null,
  status: "ready",
  original_url: "https://real-debrid.com/d/abc",
  download_url: "https://download.real-debrid.com/d/abc/SNOS-192.mp4",
  etag: null,
  last_modified: null,
  error_code: null,
  error_message: null,
  added_at: "2026-12-16T00:00:00Z",
  completed_at: null,
  ...over,
});

describe("downloadUtils", () => {
  it("formatFileSize handles bytes, MB, GB and >4GB 64-bit sizes without overflow", () => {
    expect(formatFileSize(0)).toBe("0 B");
    expect(formatFileSize(512)).toBe("512 B");
    expect(formatFileSize(1536)).toBe("1.5 KB");
    expect(formatFileSize(50 * 1024 * 1024)).toBe("50.0 MB");
    expect(formatFileSize(15_000_000_000)).toBe("13.97 GB");
    expect(formatFileSize(100_000_000_000)).toBe("93.13 GB");
    expect(formatFileSize(-1)).toBe("—");
    expect(formatFileSize(Number.NaN)).toBe("—");
  });

  it("formatSpeed and formatEta handle zero, seconds, minutes, hours and null", () => {
    expect(formatSpeed(0)).toBe("—");
    expect(formatSpeed(-10)).toBe("—");
    expect(formatSpeed(Number.NaN)).toBe("—");
    expect(formatSpeed(512)).toBe("512 B/s");
    expect(formatSpeed(512 * 1024)).toBe("512.0 KB/s");
    expect(formatSpeed(42.5 * 1024 * 1024)).toBe("42.5 MB/s");
    expect(formatSpeed(1.5 * 1024 * 1024 * 1024)).toBe("1.50 GB/s");

    expect(formatEta(null)).toBe("—");
    expect(formatEta(undefined)).toBe("—");
    expect(formatEta(-5)).toBe("—");
    expect(formatEta(Number.NaN)).toBe("—");
    expect(formatEta(0)).toBe("00:00");
    expect(formatEta(135)).toBe("02:15");
    expect(formatEta(3900)).toBe("1h 05m");
  });

  it("calcProgressPercent clamps to 0..100 and handles zero total", () => {
    expect(calcProgressPercent(500, 0)).toBe(0);
    expect(calcProgressPercent(500, -100)).toBe(0);
    expect(calcProgressPercent(-10, 100)).toBe(0);
    expect(calcProgressPercent(50, 100)).toBe(50);
    expect(calcProgressPercent(150, 100)).toBe(100);
    expect(calcProgressPercent(Number.NaN, 100)).toBe(0);
  });

  it("applyProgressEvent updates only matching task_ids immutably", () => {
    const a = makeItem({
      task_id: "dl_1",
      status: "downloading",
      total_bytes: 1000,
      downloaded_bytes: 100,
      speed_bps: 50,
      eta_secs: 18,
    });
    const b = makeItem({
      task_id: "dl_2",
      status: "paused",
      total_bytes: 2000,
      downloaded_bytes: 400,
      speed_bps: 0,
      eta_secs: null,
    });
    const original = [a, b];
    const event: DownloadProgressEvent = {
      items: [
        {
          task_id: "dl_1",
          downloaded_bytes: 600,
          total_bytes: 1000,
          speed_bps: 200,
          eta_secs: 2,
        },
        {
          task_id: "dl_missing",
          downloaded_bytes: 999,
          total_bytes: 999,
          speed_bps: 999,
          eta_secs: 0,
        },
      ],
    };

    const next = applyProgressEvent(original, event);
    expect(next).not.toBe(original);
    expect(next).toHaveLength(2);
    expect(next[0]).not.toBe(a);
    expect(next[0].downloaded_bytes).toBe(600);
    expect(next[0].speed_bps).toBe(200);
    expect(next[0].eta_secs).toBe(2);
    expect(next[1]).toBe(b);
    expect(a.downloaded_bytes).toBe(100);
  });

  it("formatDownloadsBadge reflects empty, active/total, and idle total states", () => {
    expect(formatDownloadsBadge([])).toBe("");

    const idle = [
      makeItem({ task_id: "1", status: "ready" }),
      makeItem({ task_id: "2", status: "paused" }),
      makeItem({ task_id: "3", status: "completed" }),
    ];
    expect(formatDownloadsBadge(idle)).toBe("3");

    const active = [
      makeItem({ task_id: "1", status: "downloading" }),
      makeItem({ task_id: "2", status: "queued" }),
      makeItem({ task_id: "3", status: "completed" }),
      makeItem({ task_id: "4", status: "failed" }),
    ];
    expect(formatDownloadsBadge(active)).toBe("2/4");
  });

  it("downloadErrorMessage covers every DownloadErrorCode", () => {
    const codes: DownloadErrorCode[] = [
      "host_not_allowed",
      "redirect_not_allowed",
      "invalid_url",
      "no_download_dir",
      "dir_not_writable",
      "disk_full",
      "link_expired",
      "rate_limited",
      "network_interrupted",
      "range_mismatch",
      "rename_failed",
      "io_error",
      "unrestrict_failed",
      "http_error",
    ];
    for (const code of codes) {
      const msg = downloadErrorMessage(code);
      expect(msg.length).toBeGreaterThan(0);
      expect(msg).not.toContain("未知錯誤");
    }
    expect(downloadErrorMessage("disk_full", "剩餘 100 MB")).toContain("剩餘 100 MB");
    expect(downloadErrorMessage("custom_unknown")).toContain("custom_unknown");
    expect(downloadErrorMessage(null)).toBe("發生未知錯誤");
  });

  it("validateDownloadConcurrency enforces integer 1..=5", () => {
    expect(validateDownloadConcurrency(1)).toBeNull();
    expect(validateDownloadConcurrency(2)).toBeNull();
    expect(validateDownloadConcurrency(5)).toBeNull();
    expect(validateDownloadConcurrency(0)).not.toBeNull();
    expect(validateDownloadConcurrency(6)).not.toBeNull();
    expect(validateDownloadConcurrency(2.5)).not.toBeNull();
    expect(validateDownloadConcurrency(Number.NaN)).not.toBeNull();
    expect(validateDownloadConcurrency(Number.POSITIVE_INFINITY)).not.toBeNull();
  });

  it("downloadStatusLabel, summarizeDownloads and collectAllDownloadUrls work accurately", () => {
    expect(downloadStatusLabel("ready")).toBe("待下載");
    expect(downloadStatusLabel("queued")).toBe("排隊中");
    expect(downloadStatusLabel("downloading")).toBe("下載中");
    expect(downloadStatusLabel("paused")).toBe("已暫停");
    expect(downloadStatusLabel("completed")).toBe("已完成");
    expect(downloadStatusLabel("failed")).toBe("失敗");
    expect(downloadStatusLabel("cancelled")).toBe("已取消");

    const list = [
      makeItem({ task_id: "1", status: "downloading", speed_bps: 1000, download_url: "https://download.real-debrid.com/d/1" }),
      makeItem({ task_id: "2", status: "queued", speed_bps: 0, download_url: "https://download.real-debrid.com/d/2" }),
      makeItem({ task_id: "3", status: "completed", speed_bps: 0, download_url: "https://download.real-debrid.com/d/3" }),
      makeItem({ task_id: "4", status: "failed", speed_bps: 500, download_url: "" }),
    ];
    expect(summarizeDownloads(list)).toEqual({
      total: 4,
      active: 2,
      completed: 1,
      failed: 1,
      totalSpeedBps: 1000,
    });
    expect(collectAllDownloadUrls(list)).toEqual([
      "https://download.real-debrid.com/d/1",
      "https://download.real-debrid.com/d/2",
      "https://download.real-debrid.com/d/3",
    ]);
  });
});
