import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, setup, within } from "@testing-library/svelte";
import DownloadsView from "./DownloadsView.svelte";
import type { DownloadItem } from "../lib/downloadTypes";

const makeItem = (over: Partial<DownloadItem> = {}): DownloadItem => ({
  task_id: "dl_1",
  dedupe_key: "https://real-debrid.com/d/abc",
  torrent_id: "t-1",
  code: "SNOS-192",
  filename: "SNOS-192.mp4",
  resolved_filename: "SNOS-192.mp4",
  target_dir: String.raw`D:\Downloads`,
  total_bytes: 2 * 1024 * 1024 * 1024,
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

function baseProps() {
  return {
    items: [] as DownloadItem[],
    downloadDir: String.raw`D:\Downloads`,
    maxConcurrency: 2,
    busyAction: false,
    statusMessage: null as { kind: "ok" | "info" | "error"; text: string } | null,
    flashKeys: new Set<string>(),
    onPickDir: vi.fn(),
    onOpenDir: vi.fn(),
    onChangeConcurrency: vi.fn(),
    onStartAll: vi.fn(),
    onPauseAll: vi.fn(),
    onRetryFailed: vi.fn(),
    onCopyAllLinks: vi.fn(),
    onClearCompleted: vi.fn(),
    onStartOne: vi.fn(),
    onPauseOne: vi.fn(),
    onCancelOne: vi.fn(),
    onRetryOne: vi.fn(),
    onRemoveOne: vi.fn(),
    onCopyOneLink: vi.fn(),
    onGoToRdTasks: vi.fn(),
  };
}

beforeEach(() => {
  setup();
});

afterEach(async () => {
  await act();
  cleanup();
});

describe("DownloadsView", () => {
  it("renders empty state and triggers onGoToRdTasks", async () => {
    const props = baseProps();
    render(DownloadsView, { props });

    expect(screen.getByText(/尚無可下載的檔案/)).toBeTruthy();
    const goBtn = screen.getByRole("button", { name: "前往 RD 任務" });
    await fireEvent.click(goBtn);
    expect(props.onGoToRdTasks).toHaveBeenCalledTimes(1);
  });

  it("disables start actions when downloadDir is empty and triggers onPickDir", async () => {
    const props = baseProps();
    props.downloadDir = "";
    props.items = [makeItem({ task_id: "dl_ready", status: "ready" })];
    render(DownloadsView, { props });

    expect(screen.getByText(/尚未選擇下載資料夾/)).toBeTruthy();
    const startAllBtn = screen.getByRole("button", { name: "全部開始" }) as HTMLButtonElement;
    expect(startAllBtn.disabled).toBe(true);

    const row = screen.getByRole("cell", { name: "SNOS-192" }).closest("tr")!;
    const startOneBtn = within(row).getByRole("button", { name: "下載" }) as HTMLButtonElement;
    expect(startOneBtn.disabled).toBe(true);

    const pickBtn = screen.getByRole("button", { name: "選擇資料夾…" });
    await fireEvent.click(pickBtn);
    expect(props.onPickDir).toHaveBeenCalledTimes(1);
  });

  it("renders downloading row with progress bar, speed, ETA and fires pause/cancel callbacks", async () => {
    const props = baseProps();
    props.items = [
      makeItem({
        task_id: "dl_active",
        code: "ABC-123",
        filename: "ABC-123.mp4",
        resolved_filename: "ABC-123.mp4",
        status: "downloading",
        total_bytes: 100 * 1024 * 1024,
        downloaded_bytes: 50 * 1024 * 1024,
        speed_bps: 42.5 * 1024 * 1024,
        eta_secs: 135,
      }),
    ];
    render(DownloadsView, { props });

    const row = screen.getByRole("cell", { name: "ABC-123" }).closest("tr")!;
    expect(within(row).getByText("下載中")).toBeTruthy();
    expect(within(row).getByText(/42\.5 MB\/s/)).toBeTruthy();
    expect(within(row).getByText(/02:15/)).toBeTruthy();
    expect(within(row).getByRole("progressbar")).toBeTruthy();

    await fireEvent.click(within(row).getByRole("button", { name: "暫停" }));
    expect(props.onPauseOne).toHaveBeenCalledWith("dl_active");

    await fireEvent.click(within(row).getByRole("button", { name: "取消" }));
    expect(props.onCancelOne).toHaveBeenCalledWith("dl_active", false);
  });

  it("renders failed row with localized error message and fires onRetryOne", async () => {
    const props = baseProps();
    props.items = [
      makeItem({
        task_id: "dl_fail",
        code: "XYZ-999",
        status: "failed",
        error_code: "link_expired",
        error_message: "HTTP 410 Gone",
      }),
    ];
    render(DownloadsView, { props });

    const row = screen.getByRole("cell", { name: "XYZ-999" }).closest("tr")!;
    expect(within(row).getByText("失敗")).toBeTruthy();
    expect(within(row).getByText(/連結已過期/)).toBeTruthy();
    expect(within(row).getByText(/HTTP 410 Gone/)).toBeTruthy();

    await fireEvent.click(within(row).getByRole("button", { name: "重試" }));
    expect(props.onRetryOne).toHaveBeenCalledWith("dl_fail");
  });

  it("changing concurrency selector fires onChangeConcurrency with numeric value", async () => {
    const props = baseProps();
    render(DownloadsView, { props });

    const select = screen.getByLabelText("最大並行數") as HTMLSelectElement;
    expect(select.value).toBe("2");
    await fireEvent.change(select, { target: { value: "4" } });
    expect(props.onChangeConcurrency).toHaveBeenCalledWith(4);
  });

  it("falls back to (未知檔名) when filename and resolved_filename are empty", () => {
    const props = baseProps();
    props.items = [
      makeItem({
        task_id: "dl_empty_name",
        code: "NO-NAME",
        filename: "",
        resolved_filename: "",
        download_url: "",
        status: "failed",
        error_code: "unrestrict_failed",
        error_message: "Real-Debrid 未回傳有效下載連結",
      }),
    ];
    render(DownloadsView, { props });

    const row = screen.getByRole("cell", { name: "NO-NAME" }).closest("tr")!;
    expect(within(row).getByText("(未知檔名)")).toBeTruthy();
  });
});
