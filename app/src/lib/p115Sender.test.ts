import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  MAX_P115_BATCH_SIZE,
  P115_CHUNK_DELAY_MAX_MS,
  P115_CHUNK_DELAY_MIN_MS,
  isP115CircuitBreakCode,
  p115ErrorMessage,
  sendP115OfflineBatch,
  type P115BatchProgressEvent,
} from "./p115Sender";
import type { P115AddOfflineResult, P115CircuitBreakCode } from "./types";

const tauriMocks = vi.hoisted(() => ({ invoke: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: tauriMocks.invoke }));

beforeEach(() => {
  tauriMocks.invoke.mockReset();
});

const makeHandles = (n: number): string[] =>
  Array.from({ length: n }, (_, i) => `h-${i + 1}`);

const okChunk = (chunk: string[], circuit_break: P115CircuitBreakCode | null = null): P115AddOfflineResult => ({
  results: chunk.map((handle_id) => ({
    handle_id,
    status: "added",
    info_hash: `hash-${handle_id}`,
    errcode: 0,
    message: "",
  })),
  unknown_handles: [],
  circuit_break,
});

describe("sendP115OfflineBatch", () => {
  it("chunks 45 handles into 20 + 20 + 5 sequentially (concurrency=1) with 2000-3500ms delays", async () => {
    const handles = makeHandles(45);
    const chunkSizes: number[] = [];
    const delays: number[] = [];
    let activeCalls = 0;
    let maxConcurrency = 0;

    const fetcher = vi.fn(async (chunk: string[]) => {
      activeCalls += 1;
      maxConcurrency = Math.max(maxConcurrency, activeCalls);
      chunkSizes.push(chunk.length);
      // Yield a microtask to catch any accidental overlap
      await Promise.resolve();
      activeCalls -= 1;
      return okChunk(chunk);
    });

    const sleep = vi.fn(async (ms: number) => {
      delays.push(ms);
    });

    const events: P115BatchProgressEvent[] = [];
    const summary = await sendP115OfflineBatch(handles, (ev) => events.push(ev), {
      fetcher,
      sleep,
    });

    expect(MAX_P115_BATCH_SIZE).toBe(20);
    expect(chunkSizes).toEqual([20, 20, 5]);
    expect(maxConcurrency).toBe(1);
    expect(delays).toHaveLength(2);
    for (const ms of delays) {
      expect(ms).toBeGreaterThanOrEqual(P115_CHUNK_DELAY_MIN_MS);
      expect(ms).toBeLessThanOrEqual(P115_CHUNK_DELAY_MAX_MS);
    }
    expect(summary.results).toHaveLength(45);
    expect(summary.remainingHandles).toEqual([]);
    expect(summary.circuitBreak).toBeNull();
    expect(summary.aborted).toBe(false);
    expect(events).toHaveLength(3);
  });

  it.each<P115CircuitBreakCode>([
    "p115_captcha_required",
    "p115_auth_expired",
    "p115_rate_limited",
    "p115_quota_exceeded",
  ])("immediately circuit-breaks on thrown pure error code %s without sending chunk 2", async (code) => {
    const handles = makeHandles(25);
    const fetcher = vi.fn(async () => {
      throw code;
    });
    const sleep = vi.fn(async () => {});

    const summary = await sendP115OfflineBatch(handles, () => {}, { fetcher, sleep });

    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(sleep).not.toHaveBeenCalled();
    expect(summary.circuitBreak).toBe(code);
    expect(summary.results).toEqual([]);
    expect(summary.remainingHandles).toEqual(handles);
  });

  it("immediately circuit-breaks when chunk 1 returns batch.circuit_break != null while preserving chunk 1 results", async () => {
    const handles = makeHandles(25);
    const fetcher = vi.fn(async (chunk: string[]) => okChunk(chunk, "p115_captcha_required"));
    const sleep = vi.fn(async () => {});

    const summary = await sendP115OfflineBatch(handles, () => {}, { fetcher, sleep });

    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(sleep).not.toHaveBeenCalled();
    expect(summary.circuitBreak).toBe("p115_captcha_required");
    expect(summary.results).toHaveLength(20);
    expect(summary.results[0].handle_id).toBe("h-1");
    expect(summary.remainingHandles).toEqual(handles.slice(20));
  });

  it("stops immediately when AbortSignal is triggered between chunks", async () => {
    const handles = makeHandles(45);
    const ac = new AbortController();
    const fetcher = vi.fn(async (chunk: string[]) => okChunk(chunk));
    const sleep = vi.fn(async (_ms: number, signal?: AbortSignal) => {
      ac.abort();
      expect(signal?.aborted).toBe(true);
    });

    const summary = await sendP115OfflineBatch(handles, () => {}, {
      fetcher,
      sleep,
      signal: ac.signal,
    });

    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(summary.aborted).toBe(true);
    expect(summary.results).toHaveLength(20);
    expect(summary.remainingHandles).toEqual(handles.slice(20));
  });

  it("recognizes only exact circuit-break codes and maps error messages", () => {
    expect(isP115CircuitBreakCode("p115_auth_expired")).toBe(true);
    expect(isP115CircuitBreakCode("p115_captcha_required")).toBe(true);
    expect(isP115CircuitBreakCode("p115_rate_limited")).toBe(true);
    expect(isP115CircuitBreakCode("p115_quota_exceeded")).toBe(true);
    expect(isP115CircuitBreakCode("p115_network")).toBe(false);
    expect(isP115CircuitBreakCode("p115_auth_expired: extra")).toBe(false);

    expect(p115ErrorMessage("p115_auth_expired")).toContain("失效");
    expect(p115ErrorMessage("p115_captcha_required")).toContain("驗證");
    expect(p115ErrorMessage("unknown_xyz")).toContain("unknown_xyz");
  });

  it("defaultFetcher forwards empty string wpPathId explicitly and omits only when undefined", async () => {
    tauriMocks.invoke.mockResolvedValue(okChunk(["h-1"]));
    await sendP115OfflineBatch(["h-1"], () => {}, { wpPathId: "" });
    expect(tauriMocks.invoke).toHaveBeenCalledWith("p115_add_offline", {
      handleIds: ["h-1"],
      wpPathId: "",
    });

    tauriMocks.invoke.mockClear();
    await sendP115OfflineBatch(["h-1"], () => {}, {});
    expect(tauriMocks.invoke).toHaveBeenCalledWith("p115_add_offline", {
      handleIds: ["h-1"],
    });
  });
});
