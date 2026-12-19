// Component tests for the Plan A modular shell:
//   - Left collapsible Sidebar (工作台: 擷取與挑選 / 115 離線; 任務佇列: RD 任務; 底部: 設定)
//   - Global + 快速貼上 modal (mixed javdb URL + magnet + ed2k auto-routing + Toast jump)
//   - Merged JavDB Workspace (collapsible URL batch, sticky filter, sticky bulk action bar + triage popover)
//   - RD Tasks View (sub-tabs: 本次下載連結 / 待處理佇列)
//   - 115 Offline View (wp_path_id toolbar, sub-tabs: 待送清單 with select-all/remove / 雲端離線進度 with Chinese labels)
//   - Settings View (2-column 4 sections: 帳號與憑證 / 下載偏好 / 外觀與目錄 / 維護與匯入)
//   - Persistent StatusBar (truthful local state, zero external API calls on startup)

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  setup,
  waitFor,
  within,
} from "@testing-library/svelte";
import App from "./App.svelte";
import type {
  DownloadItem,
  DownloadProgressEvent,
  DownloadStateEvent,
} from "./lib/downloadTypes";
import type {
  CookiesStatus,
  CopyRdLinksBulkResult,
  MagnetRow,
  PathInfo,
  PendingEntry,
  RdCheckOutcome,
  RdSendOutcome,
  SehuatangCookiesStatus,
  Settings,
} from "./lib/types";

const tauriMocks = vi.hoisted(() => {
  const eventListeners = new Map<string, Array<(event: { payload: unknown }) => void>>();
  return {
    invoke: vi.fn(),
    open: vi.fn(),
    eventListeners,
    listen: vi.fn(async (eventName: string, cb: (event: { payload: unknown }) => void) => {
      const list = eventListeners.get(eventName) ?? [];
      list.push(cb);
      eventListeners.set(eventName, list);
      return () => {
        const cur = eventListeners.get(eventName) ?? [];
        eventListeners.set(
          eventName,
          cur.filter((fn) => fn !== cb),
        );
      };
    }),
  };
});
vi.mock("@tauri-apps/api/core", () => ({ invoke: tauriMocks.invoke }));
vi.mock("@tauri-apps/api/event", () => ({ listen: tauriMocks.listen }));
vi.mock("@tauri-apps/plugin-shell", () => ({ open: tauriMocks.open }));

type InvokeHandler = (args?: Record<string, unknown>) => unknown;

const cookies = (): CookiesStatus => ({
  present: false,
  path: String.raw`C:\test\data\cookies.txt`,
  modified_iso: null,
  size_bytes: 0,
  storage: "none",
});

const keyringCookies = (): CookiesStatus => ({ ...cookies(), present: true, storage: "keyring" });

const baseHandlers = (): Record<string, InvokeHandler> => ({
  get_paths: () =>
    ({ data_dir: String.raw`C:\test\data`, log_dir: String.raw`C:\test\logs` }) satisfies PathInfo,
  read_settings: () =>
    ({
      version: 1,
      ui: { theme: "light", scale: "auto" },
      rd: { api_token: "", file_pick: "smart", min_size_mb: 0, cache_wait_seconds: 5 },
      p115: { qr_app: "tv", wp_path_id: "" },
      download: { download_dir: "", max_concurrency: 2 },
    }) satisfies Settings,
  download_list: () => [] as DownloadItem[],
  rd_has_token: () => ({ present: true }),
  p115_has_cookies: () => ({ present: false }),
  pending_list: () => [] as PendingEntry[],
  get_legacy_default_dir: () => "",
  migrate_cookies_now: cookies,
  get_cookies_status: cookies,
  register_magnets: () => ({
    registered: [
      {
        handle_id: "h-1",
        magnet_redacted: "magnet:?xt=urn:btih:abc\u2026",
        name: "SNOS-192",
        deduped: false,
      },
    ],
    invalid: [] as string[],
  }),
  rd_send_magnet: () =>
    ({
      status: "completed",
      torrent_id: "t-1",
      name: "SNOS-192",
      links: [
        {
          original: "magnet:?xt=urn:btih:abc",
          download: "https://rd.example/one",
          filename: "SNOS-192.mp4",
          filesize: 1,
          streamable: 0,
        },
      ],
    }) satisfies RdSendOutcome,
  copy_rd_links_bulk: (args) =>
    ({ copied: (args?.links as string[]).length }) satisfies CopyRdLinksBulkResult,
  clear_cookies: cookies,
  get_sehuatang_cookies_status: () =>
    ({ present: false, storage: "none" }) satisfies SehuatangCookiesStatus,
});

let handlers: Record<string, InvokeHandler>;

beforeEach(() => {
  setup();
  handlers = baseHandlers();
  tauriMocks.eventListeners.clear();
  tauriMocks.listen.mockClear();
  tauriMocks.invoke.mockReset();
  tauriMocks.invoke.mockImplementation(async (cmd: string, args?: Record<string, unknown>) => {
    const handler = handlers[cmd];
    if (!handler) throw new Error(`unmocked invoke: ${cmd}`);
    return handler(args);
  });
  tauriMocks.open.mockReset();
});

const emitTauriEvent = async <T,>(eventName: string, payload: T): Promise<void> => {
  const listeners = tauriMocks.eventListeners.get(eventName) ?? [];
  for (const cb of listeners) {
    cb({ payload });
  }
  await act();
};

afterEach(async () => {
  await act();
  cleanup();
});

const isShown = (node: Element | null): boolean =>
  node !== null && node.closest("[hidden]") === null;

const heading = (name: string | RegExp): Element | null =>
  screen.queryByRole("heading", { name, hidden: true });

const navBar = (): HTMLElement => screen.getByRole("navigation", { name: "主要流程" });

const navBtn = (label: RegExp): HTMLElement =>
  within(navBar()).getByRole("button", { name: label });

const clickNav = async (label: RegExp): Promise<void> => {
  await fireEvent.click(navBtn(label));
};

const WORKSPACE_NAV = /^擷取與挑選/;
const P115_NAV = /^115 離線/;
const RD_NAV = /^RD 任務/;
const DOWNLOADS_NAV = /^本機下載/;
const SETTINGS_NAV = /^設定$/;

const clickSettingsSection = async (label: string): Promise<void> => {
  const snav = screen.getByRole("navigation", { name: "設定分類" });
  await fireEvent.click(within(snav).getByRole("button", { name: label }));
};

const bulkBar = (): HTMLElement => screen.getByRole("region", { name: "批次送出操作列" });

const showsCell = (name: string): boolean =>
  screen.queryAllByRole("cell", { name, hidden: true }).some(isShown);

const mountApp = async (): Promise<void> => {
  render(App);
  await waitFor(() => {
    expect(tauriMocks.invoke).toHaveBeenCalledWith("migrate_cookies_now");
  });
};

const quickPaste = async (text: string): Promise<void> => {
  await fireEvent.click(screen.getByRole("button", { name: "+ 快速貼上" }));
  const box = document.getElementById("quick-paste-textarea") as HTMLTextAreaElement;
  await fireEvent.input(box, { target: { value: text } });
  await fireEvent.click(screen.getByRole("button", { name: "加入並自動分流" }));
};

const pasteOneMagnet = async (): Promise<void> => {
  await quickPaste("magnet:?xt=urn:btih:abc");
  await waitFor(() => {
    expect(tauriMocks.invoke).toHaveBeenCalledWith("register_magnets", {
      magnets: ["magnet:?xt=urn:btih:abc"],
    });
  });
};

const registerTwo = async (): Promise<void> => {
  handlers.register_magnets = () => ({
    registered: [
      {
        handle_id: "h-1",
        magnet_redacted: "magnet:?xt=urn:btih:aaa…",
        name: "AAA-001",
        deduped: false,
      },
      {
        handle_id: "h-2",
        magnet_redacted: "magnet:?xt=urn:btih:bbb…",
        name: "BBB-002",
        deduped: false,
      },
    ],
    invalid: [] as string[],
  });
  await quickPaste("magnet:?xt=urn:btih:aaa\nmagnet:?xt=urn:btih:bbb");
  await waitFor(() => {
    expect(tauriMocks.invoke).toHaveBeenCalledWith("register_magnets", {
      magnets: ["magnet:?xt=urn:btih:aaa", "magnet:?xt=urn:btih:bbb"],
    });
  });
};

const progressRows = (): HTMLElement[] => {
  const table = heading("送至 Real-Debrid 進度")!.closest("section")!.querySelector("table")!;
  return Array.from(table.querySelectorAll("tbody tr"));
};

const completedAtCell = (row: HTMLElement): HTMLElement =>
  within(row).getAllByRole("cell", { hidden: true })[3];

describe("sidebar shell, status bar, and view ownership", () => {
  it("opens on 擷取與挑選 with empty default urlBatch and no startup external API calls", async () => {
    await mountApp();
    expect(navBtn(WORKSPACE_NAV).getAttribute("aria-current")).toBe("page");
    expect(isShown(heading("批次擷取"))).toBe(true);
    expect(isShown(heading("Real-Debrid 任務佇列"))).toBe(false);
    expect(isShown(heading("儲存位置"))).toBe(false);

    const urlBox = screen.getByPlaceholderText(/javdb\.com\/v\//) as HTMLTextAreaElement;
    expect(urlBox.value).toBe("");

    // Startup StatusBar is purely local: never probes rd_check_user or p115_check_session.
    expect(tauriMocks.invoke).not.toHaveBeenCalledWith("rd_check_user");
    expect(tauriMocks.invoke).not.toHaveBeenCalledWith("p115_check_session");
  });

  it("supports keyboard stepping across the 5 sidebar items and manual collapse toggle", async () => {
    await mountApp();
    const buttons = within(navBar()).getAllByRole("button");
    expect(buttons).toHaveLength(5);
    for (const b of buttons) expect(b.tagName).toBe("BUTTON");
    expect(buttons.filter((b) => b.getAttribute("aria-current") === "page")).toHaveLength(1);

    await fireEvent.keyDown(navBtn(WORKSPACE_NAV), { key: "ArrowDown" });
    expect(navBtn(P115_NAV).getAttribute("aria-current")).toBe("page");

    await fireEvent.keyDown(navBtn(RD_NAV), { key: "ArrowDown" });
    expect(navBtn(DOWNLOADS_NAV).getAttribute("aria-current")).toBe("page");

    await fireEvent.keyDown(navBtn(P115_NAV), { key: "End" });
    expect(navBtn(SETTINGS_NAV).getAttribute("aria-current")).toBe("page");

    await fireEvent.keyDown(navBtn(SETTINGS_NAV), { key: "ArrowDown" });
    expect(navBtn(WORKSPACE_NAV).getAttribute("aria-current")).toBe("page");

    const collapseBtn = screen.getByRole("button", { name: "收合側邊欄" });
    await fireEvent.click(collapseBtn);
    expect(screen.getByRole("button", { name: "展開側邊欄" })).not.toBeNull();
  });

  it("keeps token, cookies, and diagnostics off the RD tasks view and owns them in Settings", async () => {
    await mountApp();
    await clickNav(RD_NAV);
    expect(navBtn(RD_NAV).getAttribute("aria-current")).toBe("page");
    expect(isShown(heading("Real-Debrid 任務佇列"))).toBe(true);
    expect(isShown(document.getElementById("rd-token-input"))).toBe(false);
    expect(isShown(heading("Real-Debrid Token"))).toBe(false);
    expect(isShown(heading("JavDB Cookies"))).toBe(false);
    expect(isShown(heading("儲存位置"))).toBe(false);

    await clickNav(SETTINGS_NAV);
    expect(document.getElementById("rd-token-input")).not.toBeNull();
    expect(isShown(document.getElementById("rd-token-input"))).toBe(true);
    expect(isShown(heading("Real-Debrid Token"))).toBe(true);
    expect(isShown(heading("JavDB Cookies"))).toBe(true);
    expect(isShown(heading("115 雲端離線"))).toBe(true);
    // Single source of truth for qr_app: no duplicate selector in accounts section.
    expect(document.getElementById("p115-qr-app-select")).toBeNull();
  });

  it("disables sending on bulk action bar and offers a route to 設定 when no RD token is stored", async () => {
    handlers.rd_has_token = () => ({ present: false });
    await mountApp();
    await pasteOneMagnet();

    const send = within(bulkBar()).getByRole("button", { name: /送至 RD/ }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    const toSettings = within(bulkBar()).getByRole("button", { name: /前往設定 Token/ });
    expect(isShown(toSettings)).toBe(true);

    await fireEvent.click(toSettings);
    expect(isShown(document.getElementById("rd-token-input"))).toBe(true);
  });

  it("jumps from bottom StatusBar items directly to Settings sections", async () => {
    await mountApp();
    const bar = screen.getByRole("contentinfo", { name: "系統狀態列" });
    await fireEvent.click(within(bar).getByRole("button", { name: /Sidecar/ }));
    expect(navBtn(SETTINGS_NAV).getAttribute("aria-current")).toBe("page");
    expect(isShown(heading("Sidecar 診斷"))).toBe(true);

    await fireEvent.click(within(bar).getByRole("button", { name: /RD Token/ }));
    expect(isShown(heading("Real-Debrid Token"))).toBe(true);
  });
});

describe("state across view switches", () => {
  it("keeps typed URLs, magnet selection, and RD progress across switches", async () => {
    await mountApp();
    const urlBox = screen.getByPlaceholderText(/javdb\.com\/v\//) as HTMLTextAreaElement;
    await fireEvent.input(urlBox, { target: { value: "https://javdb.com/v/ABC\n" } });

    await pasteOneMagnet();
    await fireEvent.click(within(bulkBar()).getByRole("button", { name: /送至 RD/ }));

    await clickNav(RD_NAV);
    await waitFor(() => {
      expect(isShown(heading("送至 Real-Debrid 進度"))).toBe(true);
    });
    expect(showsCell("SNOS-192")).toBe(true);

    await clickNav(SETTINGS_NAV);
    expect(isShown(heading("送至 Real-Debrid 進度"))).toBe(false);
    await clickNav(RD_NAV);
    expect(isShown(heading("送至 Real-Debrid 進度"))).toBe(true);
    expect(showsCell("SNOS-192")).toBe(true);

    await clickNav(WORKSPACE_NAV);
    expect((screen.getByPlaceholderText(/javdb\.com\/v\//) as HTMLTextAreaElement).value).toBe(
      "https://javdb.com/v/ABC\n",
    );
    const row = screen.getByRole("cell", { name: "SNOS-192" }).closest("tr")!;
    expect((within(row).getByRole("checkbox") as HTMLInputElement).checked).toBe(true);
    expect(tauriMocks.invoke.mock.calls.filter((c) => c[0] === "rd_send_magnet")).toHaveLength(1);
  });
});

describe("per-URL scrape outcome on workspace", () => {
  const URL_A = "https://javdb.com/v/AAA";

  const scrapeOneUrl = async (): Promise<void> => {
    const urlBox = screen.getByPlaceholderText(/javdb\.com\/v\//) as HTMLTextAreaElement;
    await fireEvent.input(urlBox, { target: { value: `${URL_A}\n` } });
    await fireEvent.click(screen.getByRole("button", { name: "開始擷取" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("fetch_javdb", {
        url: URL_A,
        batchId: expect.any(String),
      });
    });
  };

  it("names the failing URL and its error inline on the workspace", async () => {
    handlers.fetch_javdb = () => {
      throw new Error("javdb_parse_failed");
    };
    await mountApp();
    await scrapeOneUrl();

    await waitFor(() => {
      expect(screen.getAllByText(/javdb_parse_failed/).some(isShown)).toBe(true);
    });
    expect(screen.getAllByText(URL_A).some(isShown)).toBe(true);
  });

  it("reports the magnet count for a successful URL", async () => {
    handlers.fetch_javdb = () => ({
      engine: "test",
      url: URL_A,
      code: "AAA-001",
      title: "t",
      magnet_count: 2,
      magnets: [],
    });
    await mountApp();
    await scrapeOneUrl();

    await waitFor(() => {
      expect(isShown(screen.getByText("2 個磁力"))).toBe(true);
    });
  });
});

describe("RD progress table completion time and pending retry", () => {
  const pending = (torrent_id: string, code: string): PendingEntry => ({
    torrent_id,
    code,
    name: code,
    size_label: "1.0 GB",
    strategy: "smart",
    added_at: "2026-01-01T00:00:00Z",
    last_progress: 10,
    last_rd_status: "downloading",
    last_checked_at: null,
  });

  it("moves the completed row below the pending one and timestamps only it", async () => {
    handlers.rd_send_magnet = (args) =>
      args?.handleId === "h-1"
        ? ({
            status: "completed",
            torrent_id: "t-1",
            name: "AAA-001",
            links: [
              {
                original: "magnet:?xt=urn:btih:aaa",
                download: "https://rd.example/one",
                filename: "AAA-001.mp4",
                filesize: 1,
                streamable: 0,
              },
            ],
          } satisfies RdSendOutcome)
        : ({
            status: "pending",
            torrent_id: "t-2",
            name: "BBB-002",
            rd_status: "downloading",
            progress: 10,
          } satisfies RdSendOutcome);

    await mountApp();
    await registerTwo();
    await fireEvent.click(within(bulkBar()).getByRole("button", { name: /送至 RD/ }));
    await clickNav(RD_NAV);

    await waitFor(() => {
      expect(progressRows()).toHaveLength(2);
      expect(within(progressRows()[1]).queryByText("已完成")).not.toBeNull();
    });

    const [pendingRow, completedRow] = progressRows();
    expect(within(pendingRow).getAllByRole("cell", { hidden: true })[0].textContent).toBe("BBB-002");
    expect(within(completedRow).getAllByRole("cell", { hidden: true })[0].textContent).toBe("AAA-001");

    const done = completedAtCell(completedRow);
    expect(done.textContent!.trim()).toMatch(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);
    expect(done.getAttribute("title")).toMatch(/^\d{4}-\d{2}-\d{2}T.*Z$/);

    const notDone = completedAtCell(pendingRow);
    expect(notDone.textContent!.trim()).toBe("—");
    expect(notDone.getAttribute("title")).toBeNull();

    const header = screen.getByRole("columnheader", { name: /完成時間/, hidden: true });
    expect(header.textContent).toContain("本程式確認");
    expect(header.getAttribute("title")).toContain("非 Real-Debrid 伺服器");
  });

  it("flips a retried pending row to 已完成, timestamps it, and copies links", async () => {
    handlers.rd_send_magnet = (args) =>
      ({
        status: "pending",
        torrent_id: args?.handleId === "h-1" ? "t-1" : "t-2",
        name: args?.handleId === "h-1" ? "AAA-001" : "BBB-002",
        rd_status: "downloading",
        progress: 10,
      }) satisfies RdSendOutcome;
    handlers.pending_list = () => [pending("t-1", "AAA-001"), pending("t-2", "BBB-002")];

    await mountApp();
    await registerTwo();
    await fireEvent.click(within(bulkBar()).getByRole("button", { name: /送至 RD/ }));
    await clickNav(RD_NAV);
    await waitFor(() => {
      expect(progressRows()).toHaveLength(2);
    });

    handlers.rd_check_pending = (args) =>
      args?.torrentId === "t-1"
        ? ({
            status: "completed",
            torrent_id: "t-1",
            name: "AAA-001",
            links: [
              {
                original: "magnet:?xt=urn:btih:aaa",
                download: "https://rd.example/aaa",
                filename: "AAA-001.mp4",
                filesize: 1,
                streamable: 0,
              },
            ],
          } satisfies RdCheckOutcome)
        : ({
            status: "pending",
            torrent_id: "t-2",
            name: "BBB-002",
            rd_status: "downloading",
            progress: 42,
          } satisfies RdCheckOutcome);
    handlers.pending_list = () => [pending("t-2", "BBB-002")];

    await fireEvent.click(screen.getByRole("tab", { name: /待處理佇列/ }));
    await fireEvent.click(screen.getByRole("button", { name: /全部重試/ }));
    await waitFor(() => {
      expect(screen.getByText(/重試完成/)).not.toBeNull();
    });
    expect(tauriMocks.invoke).toHaveBeenCalledWith("copy_rd_links_bulk", {
      links: ["https://rd.example/aaa"],
    });

    await fireEvent.click(screen.getByRole("tab", { name: /本次下載連結/ }));
    const rows = progressRows();
    expect(rows.map((r) => within(r).getAllByRole("cell", { hidden: true })[0].textContent)).toEqual(
      ["BBB-002", "AAA-001"],
    );
    expect(completedAtCell(rows[1]).textContent!.trim()).toMatch(
      /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/,
    );
  });

  it("retryAllPending displays cancelled summary with original batch count as denominator", async () => {
    handlers.pending_list = () => [
      pending("t-1", "AAA-001"),
      pending("t-2", "BBB-002"),
      pending("t-3", "CCC-003"),
    ];
    await mountApp();
    await clickNav(RD_NAV);
    await fireEvent.click(screen.getByRole("tab", { name: /待處理佇列/ }));

    handlers.rd_check_pending = (args) => {
      const torrentId = String(args?.torrentId ?? "");
      const cancelBtn = screen.queryByRole("button", { name: "取消" });
      if (cancelBtn) fireEvent.click(cancelBtn);
      return {
        status: "completed",
        torrent_id: torrentId,
        name: torrentId,
        links: [{ original: "m", filename: "x.mkv", download: "https://rd.example/x", filesize: 1, streamable: 0 }],
      };
    };
    handlers.pending_list = () => [pending("t-2", "BBB-002"), pending("t-3", "CCC-003")];

    await fireEvent.click(screen.getByRole("button", { name: /全部重試/ }));
    await waitFor(() => {
      expect(screen.getByText(/已取消：完成 \d+\/3/)).not.toBeNull();
    });
  });

  it("retries only failed RD rows via 批次重試失敗項 and single-row 重試 while preserving completed rows", async () => {
    let attemptH2 = 0;
    const sentHandles: string[] = [];
    handlers.rd_send_magnet = (args) => {
      const hid = String(args?.handleId ?? "");
      sentHandles.push(hid);
      if (hid === "h-1") {
        return {
          status: "completed",
          torrent_id: "t-1",
          name: "AAA-001",
          links: [
            {
              original: "magnet:?xt=urn:btih:aaa",
              download: "https://rd.example/aaa",
              filename: "AAA-001.mp4",
              filesize: 1,
              streamable: 0,
            },
          ],
        } satisfies RdSendOutcome;
      }
      attemptH2 += 1;
      if (attemptH2 < 3) {
        throw new Error("rd_api_error");
      }
      return {
        status: "completed",
        torrent_id: "t-2",
        name: "BBB-002",
        links: [
          {
            original: "magnet:?xt=urn:btih:bbb",
            download: "https://rd.example/bbb",
            filename: "BBB-002.mp4",
            filesize: 2,
            streamable: 0,
          },
        ],
      } satisfies RdSendOutcome;
    };

    await mountApp();
    await registerTwo();
    await fireEvent.click(within(bulkBar()).getByRole("button", { name: /送至 RD/ }));
    await clickNav(RD_NAV);

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "批次重試失敗項（1）" })).not.toBeNull();
    });
    expect(sentHandles).toEqual(["h-1", "h-2"]);

    // Batch retry failed rows: only h-2 is re-sent; AAA-001 stays completed
    await fireEvent.click(screen.getByRole("button", { name: "批次重試失敗項（1）" }));
    await waitFor(() => {
      expect(sentHandles).toEqual(["h-1", "h-2", "h-2"]);
      expect(screen.queryByRole("button", { name: "批次重試失敗項（1）" })).not.toBeNull();
    });

    // Single-row retry on the failed row: h-2 succeeds and both rows are completed
    await fireEvent.click(screen.getByRole("button", { name: "重試" }));
    await waitFor(() => {
      expect(sentHandles).toEqual(["h-1", "h-2", "h-2", "h-2"]);
      expect(screen.queryByRole("button", { name: /批次重試失敗項/ })).toBeNull();
      expect(screen.queryByText(/✓ 完成 2/)).not.toBeNull();
    });
  });

  it("supports single-row 重查 and 清除錯誤項 on pending queue", async () => {
    const removedIds: string[] = [];
    const checkedIds: string[] = [];
    const errEntry: PendingEntry = { ...pending("t-2", "BBB-002"), last_rd_status: "error" };
    let currentPending: PendingEntry[] = [pending("t-1", "AAA-001"), errEntry];

    handlers.pending_list = () => currentPending;
    handlers.rd_check_pending = (args) => {
      const tid = String(args?.torrentId ?? "");
      checkedIds.push(tid);
      currentPending = currentPending.filter((p) => p.torrent_id !== tid);
      return {
        status: "completed",
        torrent_id: tid,
        name: "AAA-001",
        links: [
          {
            original: "magnet:?xt=urn:btih:aaa",
            download: "https://rd.example/aaa",
            filename: "AAA-001.mp4",
            filesize: 1,
            streamable: 0,
          },
        ],
      };
    };
    handlers.pending_remove = (args) => {
      const tid = String(args?.torrentId ?? "");
      removedIds.push(tid);
      currentPending = currentPending.filter((p) => p.torrent_id !== tid);
      return currentPending;
    };

    await mountApp();
    await clickNav(RD_NAV);
    await fireEvent.click(screen.getByRole("tab", { name: /待處理佇列/ }));

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "清除錯誤項（1）" })).not.toBeNull();
    });

    const retryBtns = screen.getAllByRole("button", { name: "重查" });
    await fireEvent.click(retryBtns[0]);
    await waitFor(() => {
      expect(checkedIds).toEqual(["t-1"]);
      expect(screen.queryByText(/AAA-001 已完成/)).not.toBeNull();
    });

    await fireEvent.click(screen.getByRole("button", { name: "清除錯誤項（1）" }));
    await waitFor(() => {
      expect(removedIds).toEqual(["t-2"]);
      expect(screen.queryByText(/已清除 1 筆錯誤項/)).not.toBeNull();
    });
  });

  const rdQueueSection = () => heading("Real-Debrid 任務佇列")!.closest("section")!;
  const statusBadges = (label: string) =>
    progressRows().filter((r) => within(r).queryByText(label) !== null).length;

  it("retryFailedRdRows resets retried rows to 待送出 and keeps the done counter at settled rows while in flight", async () => {
    let failSecond = true;
    handlers.rd_send_magnet = async (args) => {
      const { handleId } = args as { handleId: string };
      if (handleId === "h-2" && failSecond) {
        throw new Error("rd_api_error");
      }
      return { status: "completed", links: ["https://dl.example/ok"] };
    };
    render(App);
    await registerTwo();
    await fireEvent.click(screen.getByRole("button", { name: /送至 RD/ }));
    await clickNav(RD_NAV);

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "批次重試失敗項（1）" })).not.toBeNull();
    });

    failSecond = false;
    let resolveRetry!: (val: unknown) => void;
    let retryCalls = 0;
    handlers.rd_send_magnet = async () => {
      retryCalls += 1;
      return new Promise((resolve) => {
        resolveRetry = resolve;
      });
    };

    await fireEvent.click(screen.getByRole("button", { name: "批次重試失敗項（1）" }));
    await waitFor(() => {
      expect(retryCalls).toBe(1);
    });

    expect(within(rdQueueSection()).getByText("1/2")).not.toBeNull();
    expect(within(rdQueueSection()).queryByText("2/2")).toBeNull();
    expect(within(rdQueueSection()).queryByText(/✗ 錯誤/)).toBeNull();

    resolveRetry({ status: "completed", links: ["https://dl.example/ok2"] });
    await waitFor(() => {
      expect(within(rdQueueSection()).getByText("2/2")).not.toBeNull();
      expect(within(rdQueueSection()).queryByText(/✓ 完成 2/)).not.toBeNull();
    });
  });

  it("retryFailedRdRows with more than 6 failed rows queues the overflow as 待送出 and restores unstarted rows to 失敗 on cancel", async () => {
    const eightItems = Array.from({ length: 8 }, (_, i) => ({
      handle_id: `h-${i + 1}`,
      magnet_redacted: `magnet:?dn=M${i + 1}…`,
      name: `CODE-00${i + 1}`,
      deduped: false,
    }));
    handlers.register_magnets = async () => ({ registered: eightItems, invalid: [] });

    let sendCalls = 0;
    handlers.rd_send_magnet = async () => {
      sendCalls += 1;
      throw new Error("rd_api_error");
    };

    render(App);
    await quickPaste(eightItems.map((_, i) => `magnet:?dn=M${i + 1}`).join("\n"));
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /送至 RD/ })).not.toBeNull();
    });
    await fireEvent.click(screen.getByRole("button", { name: /送至 RD/ }));
    await clickNav(RD_NAV);

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "批次重試失敗項（8）" })).not.toBeNull();
    });

    const resolvers: Array<(val: unknown) => void> = [];
    handlers.rd_send_magnet = async () => {
      sendCalls += 1;
      return new Promise((resolve) => {
        resolvers.push(resolve);
      });
    };

    await fireEvent.click(screen.getByRole("button", { name: "批次重試失敗項（8）" }));
    await waitFor(() => {
      expect(resolvers.length).toBe(6);
    });

    expect(statusBadges("送出中…")).toBe(6);
    expect(statusBadges("待送出")).toBe(2);
    expect(statusBadges("失敗")).toBe(0);
    expect(within(rdQueueSection()).getByText("0/8")).not.toBeNull();

    await fireEvent.click(within(rdQueueSection()).getByRole("button", { name: "取消" }));
    for (const r of resolvers) {
      r({ status: "completed", links: [] });
    }

    await waitFor(() => {
      expect(statusBadges("已完成")).toBe(6);
      expect(statusBadges("失敗")).toBe(2);
      expect(screen.queryByRole("button", { name: "批次重試失敗項（2）" })).not.toBeNull();
      expect(sendCalls).toBe(14);
      expect(within(rdQueueSection()).getByText("8/8")).not.toBeNull();
    });
  });

  it("clearErrorPending locks every pending action until the sequential pending_remove loop finishes", async () => {
    let entries: PendingEntry[] = [
      { ...pending("t-1", "AAA-001"), last_rd_status: "downloading" },
      { ...pending("t-2", "BBB-002"), last_rd_status: "error" },
      { ...pending("t-3", "CCC-003"), last_rd_status: "error" },
    ];
    handlers.pending_list = async () => entries;

    const removedIds: string[] = [];
    const resolvers: Array<(val: unknown) => void> = [];
    handlers.pending_remove = async (args) => {
      const { torrentId } = args as { torrentId: string };
      removedIds.push(torrentId);
      return new Promise((resolve) => {
        resolvers.push(resolve);
      });
    };

    render(App);
    await clickNav(RD_NAV);
    await fireEvent.click(screen.getByRole("tab", { name: /待處理佇列/ }));

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "清除錯誤項（2）" })).not.toBeNull();
    });

    const clearBtn = screen.getByRole("button", { name: "清除錯誤項（2）" }) as HTMLButtonElement;
    await fireEvent.click(clearBtn);
    await waitFor(() => {
      expect(removedIds.length).toBe(1);
    });

    expect(clearBtn.disabled).toBe(true);
    expect((screen.getByRole("button", { name: "重讀本機紀錄" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "全部清空" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "全部重試（查 RD）" }) as HTMLButtonElement).disabled).toBe(true);
    for (const btn of screen.getAllByRole("button", { name: "重查" })) {
      expect((btn as HTMLButtonElement).disabled).toBe(true);
    }
    for (const btn of screen.getAllByRole("button", { name: "移除" })) {
      expect((btn as HTMLButtonElement).disabled).toBe(true);
    }

    await fireEvent.click(clearBtn);
    await act(async () => {});
    expect(removedIds.length).toBe(1);

    entries = [entries[0], entries[2]];
    resolvers[0](entries);
    await waitFor(() => {
      expect(removedIds.length).toBe(2);
    });

    entries = [entries[0]];
    resolvers[1](entries);
    await waitFor(() => {
      expect(screen.queryByText(/已清除 2 筆錯誤項/)).not.toBeNull();
      expect((screen.getByRole("button", { name: "重讀本機紀錄" }) as HTMLButtonElement).disabled).toBe(false);
    });
    expect(removedIds).toEqual(["t-2", "t-3"]);
  });

  it("clearErrorPending in flight also disables 送至 RD on the workspace", async () => {
    handlers.pending_list = async () => [
      { ...pending("t-2", "BBB-002"), last_rd_status: "error" },
    ];
    let resolveRemove!: (val: unknown) => void;
    handlers.pending_remove = async () =>
      new Promise((resolve) => {
        resolveRemove = resolve;
      });

    render(App);
    await pasteOneMagnet();
    await clickNav(RD_NAV);
    await fireEvent.click(screen.getByRole("tab", { name: /待處理佇列/ }));

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "清除錯誤項（1）" })).not.toBeNull();
    });
    await fireEvent.click(screen.getByRole("button", { name: "清除錯誤項（1）" }));

    await clickNav(WORKSPACE_NAV);
    const sendBtn = within(bulkBar()).getByRole("button", { name: /送至 RD/ }) as HTMLButtonElement;
    expect(sendBtn.disabled).toBe(true);

    resolveRemove([]);
    await waitFor(() => {
      expect(sendBtn.disabled).toBe(false);
    });
  });

  it("top 批次重試失敗項 count excludes unknown_handle rows", async () => {
    handlers.rd_send_magnet = async (args) => {
      const { handleId } = args as { handleId: string };
      if (handleId === "h-1") {
        throw new Error("unknown_handle");
      }
      throw new Error("rd_api_error");
    };

    render(App);
    await registerTwo();
    await fireEvent.click(screen.getByRole("button", { name: /送至 RD/ }));
    await clickNav(RD_NAV);

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "批次重試失敗項（1）" })).not.toBeNull();
      expect(screen.queryByRole("button", { name: "批次重試失敗項（2）" })).toBeNull();
      expect(within(rdQueueSection()).queryByText(/✗ 錯誤 2/)).not.toBeNull();
    });
  });

  it("hides top 批次重試失敗項 when every failed row is unknown_handle", async () => {
    handlers.rd_send_magnet = async () => {
      throw new Error("unknown_handle");
    };

    render(App);
    await registerTwo();
    await fireEvent.click(screen.getByRole("button", { name: /送至 RD/ }));
    await clickNav(RD_NAV);

    await waitFor(() => {
      expect(within(rdQueueSection()).queryByText(/✗ 錯誤 2/)).not.toBeNull();
    });
    expect(screen.queryByRole("button", { name: /批次重試失敗項/ })).toBeNull();
  });

  it("shows disabled 批次重試失敗項 while batch send is still in flight, then enables and retries all failed rows", async () => {
    const threeItems = [
      { handle_id: "h-1", magnet_redacted: "magnet:?dn=M1…", name: "AAA-001", deduped: false },
      { handle_id: "h-2", magnet_redacted: "magnet:?dn=M2…", name: "BBB-002", deduped: false },
      { handle_id: "h-3", magnet_redacted: "magnet:?dn=M3…", name: "CCC-003", deduped: false },
    ];
    handlers.register_magnets = async () => ({ registered: threeItems, invalid: [] });

    let resolveInFlight!: (val: unknown) => void;
    const sentHandles: string[] = [];
    let isRetryPhase = false;
    handlers.rd_send_magnet = async (args) => {
      const hid = String(args?.handleId ?? "");
      sentHandles.push(hid);
      if (!isRetryPhase) {
        if (hid === "h-1") {
          return new Promise((resolve) => {
            resolveInFlight = resolve;
          });
        }
        throw new Error("rd_api_error");
      }
      return {
        status: "completed",
        torrent_id: `t-${hid}`,
        name: hid,
        links: [
          {
            original: "magnet:?xt=urn:btih:bbb",
            download: `https://rd.example/${hid}`,
            filename: `${hid}.mp4`,
            filesize: 1,
            streamable: 0,
          },
        ],
      } satisfies RdSendOutcome;
    };

    render(App);
    await quickPaste("magnet:?dn=M1\nmagnet:?dn=M2\nmagnet:?dn=M3");
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /送至 RD/ })).not.toBeNull();
    });
    await fireEvent.click(screen.getByRole("button", { name: /送至 RD/ }));
    await clickNav(RD_NAV);

    // While h-1 is still sending, h-2 and h-3 have failed -> button is visible but disabled
    await waitFor(() => {
      const retryBtn = screen.queryByRole("button", {
        name: "批次重試失敗項（2）",
      }) as HTMLButtonElement | null;
      expect(retryBtn).not.toBeNull();
      expect(retryBtn!.disabled).toBe(true);
      expect(retryBtn!.title).toBe("等待本次送出完成後可批次重試");
    });

    // Finish h-1 -> batch send completes, button becomes enabled
    resolveInFlight({
      status: "completed",
      torrent_id: "t-h-1",
      name: "AAA-001",
      links: [
        {
          original: "magnet:?xt=urn:btih:aaa",
          download: "https://rd.example/h-1",
          filename: "AAA-001.mp4",
          filesize: 1,
          streamable: 0,
        },
      ],
    } satisfies RdSendOutcome);

    await waitFor(() => {
      const retryBtn = screen.getByRole("button", {
        name: "批次重試失敗項（2）",
      }) as HTMLButtonElement;
      expect(retryBtn.disabled).toBe(false);
      expect(retryBtn.title).toBe("");
    });

    // Click batch retry -> only h-2 and h-3 are re-sent; h-1 stays completed
    isRetryPhase = true;
    await fireEvent.click(screen.getByRole("button", { name: "批次重試失敗項（2）" }));
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /批次重試失敗項/ })).toBeNull();
      expect(screen.queryByText(/✓ 完成 3/)).not.toBeNull();
    });
    expect(sentHandles.filter((h) => h === "h-1")).toHaveLength(1);
    expect(sentHandles.filter((h) => h === "h-2")).toHaveLength(2);
    expect(sentHandles.filter((h) => h === "h-3")).toHaveLength(2);
  });
});

describe("clearing JavDB cookies from Settings -> 帳號與憑證", () => {
  const cookiesSection = (): HTMLElement => heading("JavDB Cookies")!.closest("section")!;
  const clearButton = (name: RegExp): HTMLButtonElement =>
    within(cookiesSection()).getByRole("button", { name, hidden: true }) as HTMLButtonElement;
  const noClearButton = (name: RegExp): boolean =>
    within(cookiesSection()).queryByRole("button", { name, hidden: true }) === null;

  const mountWithStoredCookies = async (): Promise<void> => {
    handlers.migrate_cookies_now = keyringCookies;
    handlers.get_cookies_status = keyringCookies;
    await mountApp();
    await clickNav(SETTINGS_NAV);
  };

  it("arms instead of clearing on the first click and backs out cleanly", async () => {
    await mountWithStoredCookies();
    await fireEvent.click(clearButton(/^清除 cookies$/));

    expect(tauriMocks.invoke.mock.calls.some((c) => c[0] === "clear_cookies")).toBe(false);
    expect(isShown(screen.getByText(/確定要清除 cookies/))).toBe(true);
    expect(noClearButton(/^清除 cookies$/)).toBe(true);

    await fireEvent.click(clearButton(/^取消清除$/));
    expect(screen.queryByText(/確定要清除 cookies/)).toBeNull();
    expect(clearButton(/^清除 cookies$/).disabled).toBe(false);
  });

  it("clears on the confirming click without re-running migrate_cookies_now", async () => {
    await mountWithStoredCookies();
    const migratesBefore = tauriMocks.invoke.mock.calls.filter(
      (c) => c[0] === "migrate_cookies_now",
    ).length;

    await fireEvent.click(clearButton(/^清除 cookies$/));
    await fireEvent.click(clearButton(/^確定清除$/));

    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("clear_cookies");
    });
    expect(tauriMocks.invoke.mock.calls.filter((c) => c[0] === "migrate_cookies_now")).toHaveLength(
      migratesBefore,
    );
    await waitFor(() => {
      expect(isShown(screen.getByText(/尚未設定 cookies/))).toBe(true);
    });
    expect(clearButton(/已清除/).disabled).toBe(true);
  });

  it("surfaces raw backend error on failed cookie clear", async () => {
    handlers.clear_cookies = () => {
      throw new Error("keyring delete: access denied");
    };
    await mountWithStoredCookies();
    await fireEvent.click(clearButton(/^清除 cookies$/));
    await fireEvent.click(clearButton(/^確定清除$/));
    await waitFor(() => {
      expect(isShown(screen.getByText(/清除失敗：keyring delete: access denied/))).toBe(true);
    });
  });

  it("reports stale sidecar as partial clear rather than failure", async () => {
    handlers.clear_cookies = () => {
      throw new Error("cookies_cleared_sidecar_stale: exited early");
    };
    await mountWithStoredCookies();
    handlers.get_cookies_status = cookies;
    await fireEvent.click(clearButton(/^清除 cookies$/));
    await fireEvent.click(clearButton(/^確定清除$/));
    await waitFor(() => {
      expect(isShown(screen.getByText(/已清除儲存的 cookies/))).toBe(true);
    });
    expect(screen.queryByText(/清除失敗/)).toBeNull();
  });

  it("offers nothing to clear when no cookies are stored", async () => {
    await mountApp();
    await clickNav(SETTINGS_NAV);
    expect(clearButton(/^清除 cookies$/).disabled).toBe(true);
  });
});

describe("Busy Mutual Exclusion, Theme Rollback, and Settings Write Exclusion", () => {
  it("disables clearResults and pending mutations while sending to RD and shows 取消中…", async () => {
    const pEntry: PendingEntry = {
      torrent_id: "t-1",
      code: "SNOS-192",
      name: "SNOS-192",
      size_label: "1.0 GB",
      strategy: "smart",
      added_at: "2026-01-01T00:00:00Z",
      last_progress: 10,
      last_rd_status: "downloading",
      last_checked_at: null,
    };
    handlers.pending_list = () => [pEntry];
    let resolveSend: (val: unknown) => void = () => {};
    handlers.rd_send_magnet = () => new Promise((res) => { resolveSend = res; });

    await mountApp();
    await pasteOneMagnet();
    await fireEvent.click(within(bulkBar()).getByRole("button", { name: /送至 RD/ }));

    const clearBtn = screen.getByRole("button", { name: /清空全部結果/ }) as HTMLButtonElement;
    expect(clearBtn.disabled).toBe(true);

    await clickNav(RD_NAV);
    await fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(screen.getByRole("button", { name: "取消中…" })).not.toBeNull();

    await fireEvent.click(screen.getByRole("tab", { name: /待處理佇列/ }));
    expect((screen.getByRole("button", { name: "重讀本機紀錄" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "全部清空" }) as HTMLButtonElement).disabled).toBe(true);

    resolveSend({ status: "completed", torrent_id: "t-1", name: "SNOS-192", links: [] });
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "取消中…" })).toBeNull();
    });
  });

  it("rolls back theme on write_settings failure and prevents double clicks", async () => {
    handlers.write_settings = () => {
      throw new Error("disk full");
    };
    await mountApp();
    const bar = screen.getByRole("contentinfo", { name: "系統狀態列" });
    await fireEvent.click(within(bar).getByRole("button", { name: /主題：light/ }));
    await waitFor(() => {
      expect(document.documentElement.dataset.theme).toBe("light");
    });

    let resolveWrite: (val: unknown) => void = () => {};
    let writeCount = 0;
    handlers.write_settings = () => {
      writeCount += 1;
      return new Promise((res) => { resolveWrite = res; });
    };
    const btn = within(bar).getByRole("button", { name: /主題：light/ });
    await fireEvent.click(btn);
    await fireEvent.click(btn);
    expect(writeCount).toBe(1);
    resolveWrite(undefined);
    await waitFor(() => {
      expect(document.documentElement.dataset.theme).toBe("dark");
    });
  });

  it("settingsWriteBusy blocks concurrent writers and protects reference replacement", async () => {
    let rejectWrite: (err: Error) => void = () => {};
    handlers.write_settings = () => new Promise((_, rej) => { rejectWrite = rej; });
    await mountApp();
    await clickNav(SETTINGS_NAV);
    await clickSettingsSection("外觀與目錄");

    await fireEvent.click(screen.getByRole("button", { name: /主題：light（點擊切換）/ }));
    await clickSettingsSection("維護與匯入");
    const legacyInput = screen.getByPlaceholderText(/old-javdb-magnet/) as HTMLInputElement;
    expect(legacyInput.disabled).toBe(true);

    const newSettings: Settings = {
      version: 1,
      ui: { theme: "dark", scale: "auto" },
      rd: { api_token: "", file_pick: "smart", min_size_mb: 0, cache_wait_seconds: 5 },
      p115: { qr_app: "tv", wp_path_id: "" },
    };
    handlers.read_settings = () => newSettings;
    rejectWrite(new Error("write failed"));
    await waitFor(() => {
      expect(newSettings.ui.theme).toBe("dark");
    });
  });
});

describe("Stale Handle Forget on Scrape", () => {
  it("forgets ONLY web group handles not aliased by a surviving manual group", async () => {
    const forgotten: string[] = [];
    handlers.forget_magnets = (args) => {
      const ids = (args?.handleIds as string[]) ?? [];
      forgotten.push(...ids);
      return ids.length;
    };
    handlers.register_magnets = () => ({
      registered: [
        { handle_id: "h-shared", magnet_redacted: "m", name: "SHARED-001", deduped: true },
      ],
      invalid: [],
    });
    handlers.fetch_javdb = (args) => ({
      engine: "test",
      url: (args?.url as string) ?? "",
      code: "SHARED-001",
      title: "T",
      magnet_count: 2,
      magnets: [
        { handle_id: "w-only", name: "W.mp4", size: "1 GB", tags: [], date: "2026-01-01", magnet_redacted: "m1" },
        { handle_id: "h-shared", name: "S.mp4", size: "1 GB", tags: [], date: "2026-01-01", magnet_redacted: "m2" },
      ],
    });

    await mountApp();
    const urlBox = screen.getByPlaceholderText(/javdb\.com\/v\//);
    await fireEvent.input(urlBox, { target: { value: "https://javdb.com/v/ABC123" } });
    await fireEvent.click(screen.getByRole("button", { name: "開始擷取" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("fetch_javdb", expect.anything());
    });
    await pasteOneMagnet();

    forgotten.length = 0;
    await fireEvent.input(urlBox, { target: { value: "https://javdb.com/v/XYZ789" } });
    await fireEvent.click(screen.getByRole("button", { name: "開始擷取" }));

    await waitFor(() => {
      expect(forgotten).toEqual(["w-only"]);
    });
    expect(forgotten).not.toContain("h-shared");
  });

  it("proceeds with scrape even if forget_magnets throws", async () => {
    handlers.forget_magnets = () => {
      throw new Error("RPC error");
    };
    let fetchCount = 0;
    handlers.fetch_javdb = (args) => {
      fetchCount += 1;
      return {
        engine: "javdb",
        url: (args?.url as string) || "https://javdb.com/v/ABC123",
        code: "ABC-123",
        title: "T",
        magnet_count: 1,
        magnets: [{ handle_id: "w-1", name: "A", size: "1 GB", tags: [], date: "2026-01-01", magnet_redacted: "m" }],
      };
    };

    await mountApp();
    const urlBox = screen.getByPlaceholderText(/javdb\.com\/v\//);
    await fireEvent.input(urlBox, { target: { value: "https://javdb.com/v/ABC123" } });
    await fireEvent.click(screen.getByRole("button", { name: "開始擷取" }));
    await waitFor(() => expect(fetchCount).toBe(1));

    await fireEvent.input(urlBox, { target: { value: "https://javdb.com/v/XYZ789" } });
    await fireEvent.click(screen.getByRole("button", { name: "開始擷取" }));
    await waitFor(() => expect(fetchCount).toBe(2));
  });
});

describe("RD hit-priority narrowing, pre-send triage popover, and settings editor", () => {
  const RD_URL = "https://javdb.com/v/RD001";
  const webRow = (over: Partial<MagnetRow> & { handle_id: string }): MagnetRow => ({
    name: "RD-001.mp4",
    size: "3.0GB, 1個文件",
    tags: [],
    date: "2026-01-02",
    magnet_redacted: "magnet:?xt=urn:btih:rd…",
    ...over,
  });
  const PREFIX_HD = webRow({ handle_id: "w-prefix", name: "hhd800.com@RD-001-1080p.mp4", date: "2026-01-03" });
  const PLAIN = webRow({ handle_id: "w-plain", name: "RD-001-sd.mp4", tags: ["中文字幕"], date: "2026-01-01" });

  const scrapeRows = async (magnets: MagnetRow[]): Promise<void> => {
    handlers.fetch_javdb = () => ({
      engine: "test",
      url: RD_URL,
      code: "RD-001",
      title: "t",
      magnet_count: magnets.length,
      magnets,
    });
    const urlBox = screen.getByPlaceholderText(/javdb\.com\/v\//) as HTMLTextAreaElement;
    await fireEvent.input(urlBox, { target: { value: `${RD_URL}\n` } });
    await fireEvent.click(screen.getByRole("button", { name: "開始擷取" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("fetch_javdb", {
        url: RD_URL,
        batchId: expect.any(String),
      });
    });
  };

  const sentHandles = (): string[] =>
    tauriMocks.invoke.mock.calls
      .filter((c) => c[0] === "rd_send_magnet")
      .map((c) => (c[1] as { handleId: string }).handleId);

  it("opens inline popover for low-likelihood batch and sends only high-likelihood on confirmation", async () => {
    await mountApp();
    await scrapeRows([PREFIX_HD, PLAIN]);

    await fireEvent.click(within(bulkBar()).getByRole("button", { name: /送至 RD/ }));
    expect(sentHandles()).toEqual([]);
    expect(isShown(screen.getByText(/送出前確認/))).toBe(true);

    await fireEvent.click(within(bulkBar()).getByRole("button", { name: /只送高機率/ }));
    await waitFor(() => {
      expect(sentHandles()).toEqual(["w-prefix"]);
    });
    expect(screen.queryByText(/送出前確認/)).toBeNull();
  });

  it("sends straight through when no checked row is low-likelihood", async () => {
    await mountApp();
    await scrapeRows([PREFIX_HD]);

    await fireEvent.click(within(bulkBar()).getByRole("button", { name: /送至 RD/ }));
    await waitFor(() => {
      expect(sentHandles()).toEqual(["w-prefix"]);
    });
    expect(screen.queryByText(/送出前確認/)).toBeNull();
  });

  it("keeps pasted magnet checked during 只勾選 RD 優先候選 even when sharing a handle", async () => {
    await mountApp();
    await scrapeRows([PREFIX_HD, PLAIN]);
    handlers.register_magnets = () => ({
      registered: [
        { handle_id: "w-plain", magnet_redacted: "m", name: "RD-001-pasted-twin", deduped: true },
      ],
      invalid: [],
    });
    await pasteOneMagnet();

    await fireEvent.click(screen.getByRole("button", { name: "只勾選 RD 優先候選" }));
    const twinCheck = screen.getByRole("checkbox", { name: "選取 RD-001-pasted-twin" }) as HTMLInputElement;
    expect(twinCheck.checked).toBe(true);
    expect(isShown(screen.getByText(/手貼 1 筆維持原狀/))).toBe(true);
  });

  it("dedupes shared web+manual handles in sendButtonLabel and copySelected", async () => {
    handlers.copy_magnets_bulk = () => ({ copied: 2, unknown: 0 });
    await mountApp();
    await scrapeRows([PREFIX_HD, PLAIN]);
    handlers.register_magnets = () => ({
      registered: [
        { handle_id: "w-plain", magnet_redacted: "m", name: "RD-001-pasted", deduped: true },
      ],
      invalid: [],
    });
    await pasteOneMagnet();

    expect(
      isShown(within(bulkBar()).getByRole("button", { name: /送至 RD（2：網頁 2＋手貼 1，重複 1 已合併）▸/ })),
    ).toBe(true);

    await fireEvent.click(within(bulkBar()).getByRole("button", { name: "複製已勾選（2）" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("copy_magnets_bulk", {
        handleIds: ["w-prefix", "w-plain"],
      });
    });
  });

  it("computes rdProgressStats across completed, in_pending, and error outcomes", async () => {
    handlers.register_magnets = () => ({
      registered: [
        { handle_id: "h-ok", magnet_redacted: "m1", name: "OK-01", deduped: false },
        { handle_id: "h-pend", magnet_redacted: "m2", name: "PEND-02", deduped: false },
        { handle_id: "h-err", magnet_redacted: "m3", name: "ERR-03", deduped: false },
      ],
      invalid: [],
    });
    handlers.rd_send_magnet = (args) => {
      const id = args?.handleId as string;
      if (id === "h-ok") {
        return {
          status: "completed",
          torrent_id: "t-ok",
          name: "OK-01",
          links: [
            { original: "m1", download: "https://rd.example/a", filename: "a.mp4", filesize: 100, streamable: 0 },
            { original: "m1", download: "https://rd.example/b", filename: "b.mp4", filesize: 200, streamable: 0 },
          ],
        } satisfies RdSendOutcome;
      }
      if (id === "h-pend") {
        return {
          status: "pending",
          torrent_id: "t-pend",
          name: "PEND-02",
          rd_status: "downloading",
          progress: 50,
        } satisfies RdSendOutcome;
      }
      throw "rd_rate_limited";
    };

    await mountApp();
    await quickPaste("magnet:?xt=urn:btih:1\nmagnet:?xt=urn:btih:2\nmagnet:?xt=urn:btih:3");
    await waitFor(() => expect(tauriMocks.invoke).toHaveBeenCalledWith("register_magnets", expect.anything()));

    await fireEvent.click(within(bulkBar()).getByRole("button", { name: /送至 RD/ }));
    await clickNav(RD_NAV);

    await waitFor(() => {
      expect(isShown(screen.getByText("✓ 完成 1"))).toBe(true);
    });
    expect(isShown(screen.getByText("⏳ 待處理 1"))).toBe(true);
    expect(isShown(screen.getByText("✗ 錯誤 1"))).toBe(true);
    expect(isShown(screen.getByText("Real-Debrid 速率限制，請稍後再試"))).toBe(true);

    await fireEvent.click(screen.getByRole("button", { name: "複製 2 條下載連結" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("copy_rd_links_bulk", {
        links: ["https://rd.example/a", "https://rd.example/b"],
      });
    });
  });

  it("validates, saves, and reverts settings in 下載偏好 via write_settings + update_sidecar_settings", async () => {
    let savedMinSize = 0;
    handlers.read_settings = () =>
      ({
        version: 1,
        ui: { theme: "light", scale: "auto" },
        rd: { api_token: "", file_pick: "smart", min_size_mb: savedMinSize, cache_wait_seconds: 5 },
        p115: { qr_app: "tv", wp_path_id: "" },
      }) satisfies Settings;
    handlers.write_settings = (args) => {
      savedMinSize = (args?.settings as Settings).rd.min_size_mb;
      return null;
    };
    handlers.update_sidecar_settings = () => null;

    await mountApp();
    await clickNav(SETTINGS_NAV);
    await clickSettingsSection("下載偏好");

    const minSizeInput = screen.getByLabelText(/最小檔案大小/) as HTMLInputElement;
    const saveBtn = screen.getByRole("button", { name: "儲存設定" }) as HTMLButtonElement;

    await fireEvent.input(minSizeInput, { target: { value: "-1" } });
    expect(isShown(screen.getByText("不能為負"))).toBe(true);
    expect(saveBtn.disabled).toBe(true);

    await fireEvent.input(minSizeInput, { target: { value: "250" } });
    expect(saveBtn.disabled).toBe(false);
    await fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("write_settings", {
        settings: expect.objectContaining({
          rd: expect.objectContaining({ min_size_mb: 250, api_token: "" }),
        }),
      });
      expect(tauriMocks.invoke).toHaveBeenCalledWith("update_sidecar_settings", expect.anything());
    });
    expect(isShown(screen.getByText("設定已儲存"))).toBe(true);

    await fireEvent.input(minSizeInput, { target: { value: "999" } });
    await fireEvent.click(screen.getByRole("button", { name: "還原" }));
    expect(minSizeInput.value).toBe("250");
  });
});

describe("115 Offline View, QuickPaste mixed routing, QR login, and manual cookies", () => {
  const SAMPLE_ED2K =
    "ed2k://|file|Sample.mp4|1048576|0123456789abcdef0123456789abcdef|/";
  const SAMPLE_MAGNET = "magnet:?xt=urn:btih:abc";

  it("auto-routes mixed JavDB URL + magnet + ed2k via + 快速貼上 and jumps via Toast", async () => {
    handlers.p115_register_ed2k = () => ({
      registered: [
        {
          handle_id: "e-1",
          name: "Sample.mp4",
          size_bytes: 1048576,
          ed2k_redacted: "ed2k://|file|Sample.mp4|1048576|01234567...|/",
          deduped: false,
        },
      ],
      invalid: [],
    });

    await mountApp();
    await quickPaste(`https://javdb.com/v/MIX01\n${SAMPLE_MAGNET}\n${SAMPLE_ED2K}`);

    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("register_magnets", {
        magnets: [SAMPLE_MAGNET],
      });
      expect(tauriMocks.invoke).toHaveBeenCalledWith("p115_register_ed2k", {
        links: [SAMPLE_ED2K],
      });
    });

    const toastJump = screen.getByRole("button", { name: "前往 115 離線" });
    await fireEvent.click(toastJump);
    expect(navBtn(P115_NAV).getAttribute("aria-current")).toBe("page");
    expect(showsCell("Sample.mp4")).toBe(true);
  });

  it("supports select-all, single-row remove, wp_path_id save/send/validation, and Chinese cloud statuses on 115 view", async () => {
    let savedWpPathId = "";
    handlers.read_settings = () =>
      ({
        version: 1,
        ui: { theme: "light", scale: "auto" },
        rd: { api_token: "", file_pick: "smart", min_size_mb: 0, cache_wait_seconds: 5 },
        p115: { qr_app: "tv", wp_path_id: savedWpPathId },
      }) satisfies Settings;
    handlers.p115_has_cookies = () => ({ present: true });
    handlers.p115_register_ed2k = () => ({
      registered: [
        {
          handle_id: "e-1",
          name: "One.mp4",
          size_bytes: 1048576,
          ed2k_redacted: "ed2k://|file|One.mp4|1048576|01234567...|/",
          deduped: false,
        },
        {
          handle_id: "e-2",
          name: "Two.mp4",
          size_bytes: 2097152,
          ed2k_redacted: "ed2k://|file|Two.mp4|2097152|fedcba98...|/",
          deduped: false,
        },
      ],
      invalid: [],
    });
    handlers.p115_forget_ed2k = () => 1;
    handlers.p115_add_offline = () => ({
      results: [{ handle_id: "e-1", status: "added", info_hash: "ih-1", errcode: 0, message: "" }],
      unknown_handles: [],
      circuit_break: null,
    });
    handlers.p115_task_list = () => ({
      page: 1,
      page_count: 1,
      count: 2,
      tasks: [
        { info_hash: "h1", name: "Done.mp4", size_bytes: 1000, status: "completed", raw_status: 2, percent_done: 100, file_id: "f1" },
        { info_hash: "h2", name: "Busy.mp4", size_bytes: 2000, status: "downloading", raw_status: 1, percent_done: 45, file_id: "" },
      ],
    });
    handlers.write_settings = (args) => {
      savedWpPathId = (args?.settings as Settings).p115.wp_path_id;
      return null;
    };
    handlers.update_sidecar_settings = () => null;

    await mountApp();
    await clickNav(P115_NAV);
    await quickPaste(`${SAMPLE_ED2K}\ned2k://|file|Two.mp4|2097152|fedcba9876543210fedcba9876543210|/`);
    await waitFor(() => expect(showsCell("Two.mp4")).toBe(true));

    // Single-row remove
    await fireEvent.click(screen.getByRole("button", { name: "移除 Two.mp4" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("p115_forget_ed2k", { handleIds: ["e-2"] });
    });
    expect(showsCell("Two.mp4")).toBe(false);

    // Select-all toggle
    const selectAll = screen.getByRole("checkbox", { name: "全選或取消全選 ed2k" }) as HTMLInputElement;
    expect(selectAll.checked).toBe(true);
    await fireEvent.click(selectAll);
    expect(selectAll.checked).toBe(false);
    await fireEvent.click(selectAll);
    expect(selectAll.checked).toBe(true);

    // Non-numeric wp_path_id blocked
    const wpInput = document.getElementById("p115-wp-path-id-input") as HTMLInputElement;
    await fireEvent.input(wpInput, { target: { value: "abc-123" } });
    await fireEvent.click(screen.getByRole("button", { name: /批次送至 115 離線/ }));
    expect(isShown(screen.getByText("目標資料夾 ID 格式錯誤：必須為空或純數字目錄 ID"))).toBe(true);
    expect(tauriMocks.invoke).not.toHaveBeenCalledWith("p115_add_offline", expect.anything());

    // Valid wp_path_id saved + sent
    await fireEvent.input(wpInput, { target: { value: "283940123456" } });
    await fireEvent.click(screen.getByRole("button", { name: "存為預設" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("write_settings", {
        settings: expect.objectContaining({ p115: expect.objectContaining({ wp_path_id: "283940123456" }) }),
      });
    });
    await fireEvent.click(screen.getByRole("button", { name: /批次送至 115 離線/ }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("p115_add_offline", {
        handleIds: ["e-1"],
        wpPathId: "283940123456",
      });
    });

    // Cloud sub-tab renders localized Chinese status labels
    await fireEvent.click(screen.getByRole("tab", { name: "雲端離線進度" }));
    await fireEvent.click(screen.getByRole("button", { name: "查詢 115 離線進度" }));
    await waitFor(() => {
      expect(isShown(screen.getByText("已完成"))).toBe(true);
      expect(isShown(screen.getByText("下載中"))).toBe(true);
    });
  });

  it("renders inline SVG QR login and completes on confirmed poll", async () => {
    handlers.p115_qr_start = () => ({
      uid: "qr-uid-1",
      time: 1700000000,
      sign: "qr-sign-1",
      qrcode: "https://115.com/scan/dg-test",
    });
    handlers.p115_qr_poll = () => ({ status: "confirmed", raw_status: 2 });
    handlers.p115_qr_complete = () => ({ logged_in: true, uid_masked: "123***78", app: "tv" });

    await mountApp();
    await clickNav(SETTINGS_NAV);
    await fireEvent.click(screen.getByRole("button", { name: "掃碼登入 115" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("p115_qr_complete", { uid: "qr-uid-1", app: "tv" });
    });
    expect(isShown(screen.getByText(/✓ 已登入（123\*\*\*78）/))).toBe(true);
  });

  it("cancels active 115 QR login automatically when leaving Settings", async () => {
    let resolvePoll: (v: unknown) => void = () => {};
    handlers.p115_qr_start = () => ({
      uid: "qr-uid-cancel",
      time: 1700000000,
      sign: "qr-sign-cancel",
      qrcode: "https://115.com/scan/dg-cancel",
    });
    handlers.p115_qr_poll = () => new Promise((res) => { resolvePoll = res; });

    await mountApp();
    await clickNav(SETTINGS_NAV);
    await fireEvent.click(screen.getByRole("button", { name: "掃碼登入 115" }));
    await waitFor(() => {
      expect(screen.getByRole("img", { name: "115 QR Code" })).not.toBeNull();
    });

    // Leaving Settings aborts QR polling and clears the QR box.
    await clickNav(WORKSPACE_NAV);
    resolvePoll({ status: "confirmed", raw_status: 2 });
    await act();
    expect(tauriMocks.invoke).not.toHaveBeenCalledWith("p115_qr_complete", expect.anything());
  });

  it("saves manually pasted 115 cookies, clears input, and refreshes session", async () => {
    handlers.p115_save_cookies = () => null;
    handlers.p115_check_session = () => ({ valid: true, uid_masked: "987***21", has_sign: true });

    await mountApp();
    await clickNav(SETTINGS_NAV);

    const cookieInput = document.getElementById("p115-cookie-input") as HTMLInputElement;
    expect(cookieInput.type).toBe("password");
    const sampleCookie = "UID=12345_A1_1; CID=abc; SEID=def; KID=ghi";
    await fireEvent.input(cookieInput, { target: { value: `  ${sampleCookie}  ` } });
    await fireEvent.click(screen.getByRole("button", { name: "儲存 Cookie" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("p115_save_cookies", { cookies: sampleCookie });
    });
    expect(cookieInput.value).toBe("");
    await waitFor(() => {
      expect(isShown(screen.getByText(/✓ 已登入（987\*\*\*21）/))).toBe(true);
    });
  });

  it("shows Traditional Chinese error when manual 115 cookie format is invalid", async () => {
    handlers.p115_save_cookies = () => {
      throw "p115_cookies_invalid";
    };

    await mountApp();
    await clickNav(SETTINGS_NAV);

    const cookieInput = document.getElementById("p115-cookie-input") as HTMLInputElement;
    await fireEvent.input(cookieInput, { target: { value: "UID=only_one" } });
    await fireEvent.click(screen.getByRole("button", { name: "儲存 Cookie" }));
    await waitFor(() => {
      expect(isShown(screen.getByText(/儲存失敗：115 Cookie 格式無效.*UID.*CID.*SEID.*KID/))).toBe(true);
    });
  });

  it("keeps QuickPaste modal open with error when all pasted items are rejected by backend validation (E4)", async () => {
    handlers.register_magnets = () => ({
      registered: [],
      invalid: [SAMPLE_MAGNET],
    });

    await mountApp();
    await quickPaste(SAMPLE_MAGNET);

    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("register_magnets", {
        magnets: [SAMPLE_MAGNET],
      });
    });

    const dialog = screen.getByRole("dialog");
    expect(dialog).not.toBeNull();
    expect(within(dialog).getByText(/無效/)).not.toBeNull();
    expect(screen.queryByText(/已匯入：/)).toBeNull();
  });

  it("forwards explicit empty string wpPathId when user clears input despite saved default (E5)", async () => {
    handlers.read_settings = () =>
      ({
        version: 1,
        ui: { theme: "light", scale: "auto" },
        rd: { api_token: "", file_pick: "smart", min_size_mb: 0, cache_wait_seconds: 5 },
        p115: { qr_app: "tv", wp_path_id: "987654" },
      }) satisfies Settings;
    handlers.p115_has_cookies = () => ({ present: true });
    handlers.p115_register_ed2k = () => ({
      registered: [
        {
          handle_id: "e-1",
          name: "Sample.mp4",
          size_bytes: 1048576,
          ed2k_redacted: "ed2k://|file|Sample.mp4|1048576|01234567...|/",
          deduped: false,
        },
      ],
      invalid: [],
    });
    handlers.p115_add_offline = () => ({
      results: [{ handle_id: "e-1", status: "added", info_hash: "ih-1", errcode: 0, message: "" }],
      unknown_handles: [],
      circuit_break: null,
    });

    await mountApp();
    await clickNav(P115_NAV);
    await quickPaste(SAMPLE_ED2K);
    await waitFor(() => expect(showsCell("Sample.mp4")).toBe(true));

    const wpInput = document.getElementById("p115-wp-path-id-input") as HTMLInputElement;
    expect(wpInput.value).toBe("987654");
    await fireEvent.input(wpInput, { target: { value: "" } });

    await fireEvent.click(screen.getByRole("button", { name: /批次送至 115 離線/ }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("p115_add_offline", {
        handleIds: ["e-1"],
        wpPathId: "",
      });
    });
  });

  it("disables cancel button and shows 取消中… immediately during slow p115_add_offline, and blocks 登出 115 (U1, U7)", async () => {
    let resolveAdd: (v: unknown) => void = () => {};
    handlers.p115_has_cookies = () => ({ present: true });
    handlers.p115_register_ed2k = () => ({
      registered: [
        {
          handle_id: "e-1",
          name: "Slow.mp4",
          size_bytes: 1048576,
          ed2k_redacted: "ed2k://|file|Slow.mp4|1048576|01234567...|/",
          deduped: false,
        },
      ],
      invalid: [],
    });
    handlers.p115_add_offline = () => new Promise((res) => { resolveAdd = res; });

    await mountApp();
    await clickNav(P115_NAV);
    await quickPaste(SAMPLE_ED2K);
    await waitFor(() => expect(showsCell("Slow.mp4")).toBe(true));

    await fireEvent.click(screen.getByRole("button", { name: /批次送至 115 離線/ }));

    const cancelBtn = screen.getByRole("button", { name: "取消送出" }) as HTMLButtonElement;
    expect(cancelBtn.disabled).toBe(false);

    // U7: 登出 115 disabled in Settings while sending
    await clickNav(SETTINGS_NAV);
    const logoutBtn = screen.getByRole("button", { name: "登出 115" }) as HTMLButtonElement;
    expect(logoutBtn.disabled).toBe(true);

    // U1: clicking 取消送出 immediately disables and shows 取消中…
    await clickNav(P115_NAV);
    await fireEvent.click(screen.getByRole("button", { name: "取消送出" }));
    const cancelingBtn = screen.getByRole("button", { name: "取消中…" }) as HTMLButtonElement;
    expect(cancelingBtn.disabled).toBe(true);

    resolveAdd({
      results: [{ handle_id: "e-1", status: "added", info_hash: "ih-1", errcode: 0, message: "" }],
      unknown_handles: [],
      circuit_break: null,
    });
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "取消中…" })).toBeNull();
    });
  });

  it("surfaces error and sets p115_auth_expired circuit break when saveP115Cookies or loadP115Tasks fails with p115_auth_expired (U2, U3)", async () => {
    handlers.p115_save_cookies = () => null;
    handlers.p115_check_session = () => {
      throw "p115_auth_expired";
    };

    await mountApp();
    await clickNav(SETTINGS_NAV);

    const cookieInput = document.getElementById("p115-cookie-input") as HTMLInputElement;
    await fireEvent.input(cookieInput, { target: { value: "UID=12345_A1_1; CID=abc; SEID=def; KID=ghi" } });
    await fireEvent.click(screen.getByRole("button", { name: "儲存 Cookie" }));

    await waitFor(() => {
      const msgEl = screen.getByText(/115 Cookie 已存進系統金鑰圈，但連線驗證失敗/);
      expect(isShown(msgEl)).toBe(true);
      expect(msgEl.getAttribute("data-kind")).toBe("error");
    });

    await clickNav(P115_NAV);
    expect(isShown(screen.getByRole("button", { name: "前往設定重新登入" }))).toBe(true);

    // U3: clearing on p115CheckSession success, then re-triggering via loadP115Tasks failure, then clearing on task_list success
    handlers.p115_check_session = () => ({ valid: true, uid_masked: "123***45", has_sign: true });
    await clickNav(SETTINGS_NAV);
    await fireEvent.click(screen.getByRole("button", { name: "測試 115 連線" }));
    await waitFor(() => {
      expect(isShown(screen.getByText(/連線正常：帳號/))).toBe(true);
    });
    await clickNav(P115_NAV);
    expect(screen.queryByRole("button", { name: "前往設定重新登入" })).toBeNull();

    handlers.p115_task_list = () => {
      throw "p115_auth_expired";
    };
    await fireEvent.click(screen.getByRole("tab", { name: "雲端離線進度" }));
    await fireEvent.click(screen.getByRole("button", { name: "查詢 115 離線進度" }));
    await waitFor(() => {
      expect(isShown(screen.getByRole("button", { name: "前往設定重新登入" }))).toBe(true);
    });

    handlers.p115_task_list = () => ({
      page: 1,
      page_count: 1,
      count: 2,
      tasks: [
        { info_hash: "", name: "EmptyHashA.mp4", size_bytes: 1000, status: "parsing", raw_status: 3, percent_done: 0, file_id: "" },
        { info_hash: "", name: "EmptyHashB.mp4", size_bytes: 2000, status: "queued", raw_status: 0, percent_done: 0, file_id: "" },
      ],
    });
    await fireEvent.click(screen.getByRole("button", { name: "查詢 115 離線進度" }));
    await waitFor(() => {
      expect(showsCell("EmptyHashA.mp4")).toBe(true);
      expect(showsCell("EmptyHashB.mp4")).toBe(true);
    });
    expect(screen.queryByRole("button", { name: "前往設定重新登入" })).toBeNull();
  });

  it("clears stale p115CircuitBreak when p115Logout succeeds", async () => {
    handlers.p115_has_cookies = () => ({ present: true });
    handlers.p115_task_list = () => {
      throw "p115_auth_expired";
    };
    handlers.p115_clear_cookies = () => null;

    await mountApp();
    await clickNav(P115_NAV);
    await fireEvent.click(screen.getByRole("tab", { name: "雲端離線進度" }));
    await fireEvent.click(screen.getByRole("button", { name: "查詢 115 離線進度" }));
    await waitFor(() => {
      expect(isShown(screen.getByRole("button", { name: "前往設定重新登入" }))).toBe(true);
    });

    await fireEvent.click(screen.getByRole("button", { name: "前往設定重新登入" }));
    await fireEvent.click(screen.getByRole("button", { name: "登出 115" }));
    await waitFor(() => {
      expect(isShown(screen.getByText(/已登出 115/))).toBe(true);
    });

    await clickNav(P115_NAV);
    expect(isShown(screen.getByRole("button", { name: "前往設定登入 115" }))).toBe(true);
    expect(screen.queryByRole("button", { name: "前往設定重新登入" })).toBeNull();
  });

  it("handles rapid same-millisecond magnet pastes without each_key_duplicate (U5)", async () => {
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(1700000000000);
    try {
      let call = 0;
      handlers.register_magnets = () => {
        call += 1;
        return {
          registered: [
            {
              handle_id: `h-fast-${call}`,
              magnet_redacted:
                call === 1
                  ? "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
                  : "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
              name: `FAST-00${call}`,
              deduped: false,
            },
          ],
          invalid: [],
        };
      };

      await mountApp();
      await quickPaste("magnet:?xt=urn:btih:aaa");
      await waitFor(() => expect(showsCell("FAST-001")).toBe(true));

      await quickPaste("magnet:?xt=urn:btih:bbb");
      await waitFor(() => expect(showsCell("FAST-002")).toBe(true));
    } finally {
      nowSpy.mockRestore();
    }
  });

  it("syncs p115HasCookies and p115UidMasked when p115_qr_complete finishes after leaving Settings (U6)", async () => {
    let resolveComplete: (v: unknown) => void = () => {};
    handlers.p115_qr_start = () => ({
      uid: "qr-uid-u6",
      time: 1700000000,
      sign: "qr-sign-u6",
      qrcode: "https://115.com/scan/dg-u6",
    });
    handlers.p115_qr_poll = () => ({ status: "confirmed", raw_status: 2 });
    handlers.p115_qr_complete = () => new Promise((res) => { resolveComplete = res; });

    await mountApp();
    await clickNav(SETTINGS_NAV);
    await fireEvent.click(screen.getByRole("button", { name: "掃碼登入 115" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("p115_qr_complete", { uid: "qr-uid-u6", app: "tv" });
    });

    // Leave Settings while p115_qr_complete is still in flight
    await clickNav(WORKSPACE_NAV);

    resolveComplete({ logged_in: true, uid_masked: "777***88", app: "tv" });
    await act();

    await clickNav(SETTINGS_NAV);
    await waitFor(() => {
      expect(isShown(screen.getByText(/✓ 已登入（777\*\*\*88）/))).toBe(true);
    });
  });

  it("renders app version, commit sha, and build time in StatusBar", async () => {
    await mountApp();
    const statusBar = screen.getByRole("contentinfo", { name: "系統狀態列" });
    const versionBadge = within(statusBar).getByText(
      /^v\d+\.\d+\.\d+ · (?:[0-9a-f]{4,}|dev) · \d{4}-\d{2}-\d{2} \d{2}:\d{2}$/,
    );
    expect(versionBadge).not.toBeNull();
    expect(versionBadge.getAttribute("title")).toMatch(
      /^版本 v\d+\.\d+\.\d+ · commit (?:[0-9a-f]{4,}|dev) · 編譯於 \d{4}-\d{2}-\d{2} \d{2}:\d{2}$/,
    );
  });
});

describe("Local Downloads View integration and Tauri event wiring", () => {
  const sampleDownload = (over: Partial<DownloadItem> = {}): DownloadItem => ({
    task_id: "dl_1",
    dedupe_key: "https://real-debrid.com/d/abc",
    torrent_id: "t-1",
    code: "SNOS-192",
    filename: "SNOS-192.mp4",
    resolved_filename: "SNOS-192.mp4",
    target_dir: String.raw`D:\Downloads`,
    total_bytes: 100 * 1024 * 1024,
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

  it("navigates to 本機下載 from sidebar and RdTasksView, renders download://state and download://progress, and updates badge", async () => {
    const initialItem = sampleDownload({ task_id: "dl_1", status: "ready" });
    handlers.download_list = () => [initialItem];

    await mountApp();
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("download_list");
    });

    expect(within(navBtn(DOWNLOADS_NAV)).getByText("1")).not.toBeNull();

    await clickNav(RD_NAV);
    await fireEvent.click(screen.getByRole("button", { name: "前往本機下載（1）" }));
    expect(navBtn(DOWNLOADS_NAV).getAttribute("aria-current")).toBe("page");
    expect(isShown(heading("本機下載佇列"))).toBe(true);
    expect(showsCell("SNOS-192")).toBe(true);

    await emitTauriEvent<DownloadStateEvent>("download://state", {
      items: [
        sampleDownload({ task_id: "dl_1", status: "downloading" }),
        sampleDownload({ task_id: "dl_2", code: "ABC-002", filename: "ABC-002.mp4", status: "paused" }),
      ],
      reason: "started",
    });

    expect(within(navBtn(DOWNLOADS_NAV)).getByText("1/2")).not.toBeNull();
    expect(showsCell("ABC-002")).toBe(true);

    await emitTauriEvent<DownloadProgressEvent>("download://progress", {
      items: [
        {
          task_id: "dl_1",
          downloaded_bytes: 50 * 1024 * 1024,
          total_bytes: 100 * 1024 * 1024,
          speed_bps: 10 * 1024 * 1024,
          eta_secs: 5,
        },
      ],
    });

    const row = screen.getByRole("cell", { name: "SNOS-192" }).closest("tr")!;
    expect(within(row).getByText(/10\.0 MB\/s/)).not.toBeNull();
    expect(within(row).getByText(/00:05/)).not.toBeNull();
  });

  it("triggers Toast when download://state emits disk_full_circuit_break", async () => {
    await mountApp();
    await emitTauriEvent<DownloadStateEvent>("download://state", {
      items: [
        sampleDownload({
          task_id: "dl_disk",
          status: "failed",
          error_code: "disk_full",
          error_message: "磁碟可用空間不足",
        }),
      ],
      reason: "disk_full_circuit_break",
    });

    expect(screen.getByText("磁碟空間不足，已自動暫停其餘排隊下載任務。")).not.toBeNull();
  });

  it("syncs download_pick_dir and download_set_concurrency into DownloadsView and settings", async () => {
    handlers.download_pick_dir = () => String.raw`D:\JavDownloads`;
    handlers.download_set_concurrency = (args) => Number(args?.maxConcurrency ?? 2);
    handlers.write_settings = () => null;
    handlers.update_sidecar_settings = () => null;

    await mountApp();
    await clickNav(DOWNLOADS_NAV);

    await fireEvent.click(screen.getByRole("button", { name: "選擇資料夾…" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("download_pick_dir");
    });
    expect(isShown(screen.getByText(String.raw`D:\JavDownloads`))).toBe(true);

    const select = screen.getByLabelText("最大並行數") as HTMLSelectElement;
    await fireEvent.change(select, { target: { value: "4" } });
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("download_set_concurrency", {
        maxConcurrency: 4,
      });
    });

    // Verify saving settings later does not clobber picked download_dir or max_concurrency
    await clickNav(SETTINGS_NAV);
    await clickSettingsSection("下載偏好");
    await fireEvent.click(screen.getByRole("button", { name: "儲存設定" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("write_settings", {
        settings: expect.objectContaining({
          download: { download_dir: String.raw`D:\JavDownloads`, max_concurrency: 4 },
        }),
      });
    });
  });

  it("registers download event listeners before invoking download_list on mount", async () => {
    const callOrder: string[] = [];
    const origListen = tauriMocks.listen.getMockImplementation()!;
    const origInvoke = tauriMocks.invoke.getMockImplementation()!;
    tauriMocks.listen.mockImplementation(async (eventName: string, cb: (event: { payload: unknown }) => void) => {
      callOrder.push(`listen:${eventName}`);
      return origListen(eventName, cb);
    });
    tauriMocks.invoke.mockImplementation((cmd: string, args?: Record<string, unknown>) => {
      if (cmd === "download_list") {
        callOrder.push("invoke:download_list");
      }
      return origInvoke(cmd, args);
    });

    try {
      await mountApp();
      await waitFor(() => {
        expect(callOrder).toContain("invoke:download_list");
      });

      const pIdx = callOrder.indexOf("listen:download://progress");
      const sIdx = callOrder.indexOf("listen:download://state");
      const lIdx = callOrder.indexOf("invoke:download_list");
      expect(pIdx).toBeGreaterThanOrEqual(0);
      expect(sIdx).toBeGreaterThanOrEqual(0);
      expect(pIdx).toBeLessThan(lIdx);
      expect(sIdx).toBeLessThan(lIdx);
    } finally {
      tauriMocks.listen.mockImplementation(origListen);
      tauriMocks.invoke.mockImplementation(origInvoke);
    }
  });
});

describe("Sehuatang URL routing and Settings cookies card", () => {
  it("QuickPaste routes sehuatang URL into urlBatch and triggers fetch_sehuatang", async () => {
    const shtUrl = "https://www.sehuatang.org/forum.php?mod=viewthread&tid=123";
    handlers.fetch_sehuatang = ({ url }: { url?: string } = {}) => ({
      engine: "curl_cffi",
      url: url ?? shtUrl,
      code: "FC2-PPV-1234567",
      title: "FC2-PPV-1234567 test",
      magnet_count: 1,
      magnets: [
        {
          handle_id: "h-sht-1",
          name: "FC2-PPV-1234567",
          size: "",
          tags: [],
          date: "2024-10-29",
          magnet_redacted: "magnet:?xt=urn:btih:0123456789abcdef",
        },
      ],
    });

    await mountApp();

    await fireEvent.click(screen.getByRole("button", { name: "+ 快速貼上" }));
    const modal = screen.getByRole("dialog");
    const textarea = modal.querySelector("textarea") as HTMLTextAreaElement;
    await fireEvent.input(textarea, { target: { value: shtUrl } });
    await fireEvent.click(within(modal).getByRole("button", { name: "加入並自動分流" }));

    await waitFor(() => {
      const urlInput = document.querySelector("textarea.url-input") as HTMLTextAreaElement;
      expect(urlInput.value).toContain(shtUrl);
    });

    await fireEvent.click(screen.getByRole("button", { name: "開始擷取" }));

    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("fetch_sehuatang", {
        url: shtUrl,
        batchId: expect.any(String),
      });
    });
  });

  it("SettingsView displays Sehuatang cookies card, saves without echoing raw cookies, and requires two-step clear", async () => {
    const sampleCookie = "_safe=abc123; cPNj_2132_saltkey=xyz";
    let storedPresent = false;
    handlers.get_sehuatang_cookies_status = () =>
      ({ present: storedPresent, storage: storedPresent ? "keyring" : "none" }) satisfies SehuatangCookiesStatus;
    handlers.save_sehuatang_cookies = () => {
      storedPresent = true;
      return { present: true, storage: "keyring" } satisfies SehuatangCookiesStatus;
    };
    handlers.clear_sehuatang_cookies = () => {
      storedPresent = false;
      return { present: false, storage: "none" } satisfies SehuatangCookiesStatus;
    };

    await mountApp();
    await clickNav(SETTINGS_NAV);

    const card = screen.getByRole("region", { name: "色花堂（sehuatang.org）Cookies" });
    expect(isShown(card)).toBe(true);
    expect(within(card).getByText("SEHUATANG_COOKIES.JavDBMagnet")).toBeTruthy();

    // Open paste form and save
    await fireEvent.click(within(card).getByRole("button", { name: "貼上新 cookies" }));
    const pasteBox = within(card).getByPlaceholderText(/_safe=\.\.\./) as HTMLTextAreaElement;
    await fireEvent.input(pasteBox, { target: { value: sampleCookie } });
    await fireEvent.click(within(card).getByRole("button", { name: "儲存到認證管理員" }));

    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("save_sehuatang_cookies", {
        cookies: sampleCookie,
      });
    });
    expect(card.textContent).not.toContain(sampleCookie);
    expect(within(card).getByText(/✓ 色花堂 cookies 已加密儲存/)).toBeTruthy();

    // Two-step clear: first click arms confirmation without calling clear_sehuatang_cookies
    await fireEvent.click(within(card).getByRole("button", { name: "清除 cookies" }));
    expect(
      tauriMocks.invoke.mock.calls.some((c) => c[0] === "clear_sehuatang_cookies"),
    ).toBe(false);
    expect(within(card).getByText(/確定要清除色花堂 cookies？/)).toBeTruthy();

    // Second click confirms and calls clear_sehuatang_cookies
    await fireEvent.click(within(card).getByRole("button", { name: "確定清除" }));
    await waitFor(() => {
      expect(tauriMocks.invoke).toHaveBeenCalledWith("clear_sehuatang_cookies");
    });
    expect(within(card).getByText(/尚未設定色花堂 cookies/)).toBeTruthy();
  });

  it("shows friendly Chinese messages for sehuatang cookie errors and stale sidecar", async () => {
    handlers.get_sehuatang_cookies_status = () =>
      ({ present: true, storage: "keyring" }) satisfies SehuatangCookiesStatus;

    await mountApp();
    await clickNav(SETTINGS_NAV);

    const card = screen.getByRole("region", { name: "色花堂（sehuatang.org）Cookies" });

    // 1. sehuatang_cookies_too_large
    handlers.save_sehuatang_cookies = () => {
      throw new Error("sehuatang_cookies_too_large");
    };
    await fireEvent.click(within(card).getByRole("button", { name: "貼上新 cookies" }));
    const pasteBox = within(card).getByPlaceholderText(/_safe=\.\.\./) as HTMLTextAreaElement;
    await fireEvent.input(pasteBox, { target: { value: "_safe=x" } });
    await fireEvent.click(within(card).getByRole("button", { name: "儲存到認證管理員" }));
    await waitFor(() => {
      expect(within(card).getByText(/cookies 字串超過 64 KiB 上限/)).toBeTruthy();
    });

    // 2. sehuatang_cookies_invalid
    handlers.save_sehuatang_cookies = () => {
      throw new Error("sehuatang_cookies_invalid");
    };
    await fireEvent.click(within(card).getByRole("button", { name: "儲存到認證管理員" }));
    await waitFor(() => {
      expect(within(card).getByText(/cookies 格式無效/)).toBeTruthy();
    });

    // 3. sehuatang_cookies_cleared_sidecar_stale
    handlers.clear_sehuatang_cookies = () => {
      throw new Error("sehuatang_cookies_cleared_sidecar_stale: timeout");
    };
    await fireEvent.click(within(card).getByRole("button", { name: "清除 cookies" }));
    await fireEvent.click(within(card).getByRole("button", { name: "確定清除" }));
    await waitFor(() => {
      expect(within(card).getByText(/但執行中的 sidecar 未能同步/)).toBeTruthy();
    });
  });
});
