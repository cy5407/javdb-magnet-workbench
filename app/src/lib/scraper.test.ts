import { describe, expect, it, vi } from "vitest";
import {
  applyScrapeProgressForRun,
  CLOUDFLARE_CIRCUIT_BREAKER_MESSAGE,
  DEFAULT_CF_BLOCK_TRIP_THRESHOLD,
  isAllowedJavdbUrl,
  isAllowedScrapeUrl,
  isAllowedSehuatangUrl,
  isCloudflareBlockError,
  isRateLimitError,
  MAX_RETRY_AFTER_MS,
  parseMagnetBatch,
  parseRetryAfterMs,
  parseUrlBatch,
  randomDelayMs,
  scrapeBatch,
  SEHUATANG_ALLOWED_HOST,
  selectFetchCommand,
} from "./scraper";
import type { FetchResult } from "./types";

const fakeResult = (url: string, n = 1): FetchResult => ({
  engine: "curl_cffi",
  url,
  code: "SNOS-192",
  title: "t",
  magnet_count: n,
  magnets: Array.from({ length: n }, (_, i) => ({
    handle_id: `h-${i}`,
    name: "n",
    size: "1GB, 1個文件",
    tags: [],
    date: "",
    magnet_redacted: "magnet:?xt=urn:btih:00000000...",
  })),
});

describe("parseUrlBatch", () => {
  it("trims, dedupes, drops blanks/comments/non-https", () => {
    const raw = [
      "https://javdb.com/v/A",
      "  https://javdb.com/v/B",
      "",
      "# this is a comment",
      "https://javdb.com/v/A", // dup
      "http://javdb.com/v/plaintext",
      "ftp://nope",
      "javascript:alert(1)",
      "https://javdb.com/v/C",
    ].join("\n");
    expect(parseUrlBatch(raw)).toEqual([
      "https://javdb.com/v/A",
      "https://javdb.com/v/B",
      "https://javdb.com/v/C",
    ]);
  });

  it("empty input → []", () => {
    expect(parseUrlBatch("")).toEqual([]);
    expect(parseUrlBatch("   \n  \n")).toEqual([]);
  });

  it("drops http URLs before they reach the HTTPS-only sidecar command", () => {
    expect(parseUrlBatch("http://javdb.com/v/A\nhttps://javdb.com/v/B")).toEqual([
      "https://javdb.com/v/B",
    ]);
  });

  it("keeps all javdb.com / *.javdb.com URLs and drops non-javdb or lookalike hosts", () => {
    const raw = [
      "https://javdb.com/v/A",
      "https://javdb.com/rankings/movies?p=daily&t=censored",
      "https://javdb.com/actors/9DNBV",
      "https://www.javdb.com/v/B",
      "https://JAVDB.COM/v/C",
      "https://ani.gamer.com.tw/",
      "https://www.google.com/search?q=test",
      "https://192.168.1.201/login",
      "https://evil-javdb.com/v/A",
      "https://javdb.com.evil.com/v/A",
      "https://javdb523.com/v/A",
      "https://",
      "chrome://newtab/",
    ].join("\n");
    expect(parseUrlBatch(raw)).toEqual([
      "https://javdb.com/v/A",
      "https://javdb.com/rankings/movies?p=daily&t=censored",
      "https://javdb.com/actors/9DNBV",
      "https://www.javdb.com/v/B",
      "https://JAVDB.COM/v/C",
    ]);
  });

  it("accepts sehuatang.org and *.sehuatang.org HTTPS URLs", () => {
    const raw = [
      "https://www.sehuatang.org/forum.php?mod=viewthread&tid=123",
      "https://sehuatang.org/thread-456-1-1.html",
      "https://sub.sehuatang.org/forum.php?mod=viewthread&tid=789",
    ].join("\n");
    expect(parseUrlBatch(raw)).toEqual([
      "https://www.sehuatang.org/forum.php?mod=viewthread&tid=123",
      "https://sehuatang.org/thread-456-1-1.html",
      "https://sub.sehuatang.org/forum.php?mod=viewthread&tid=789",
    ]);
  });

  it("mixes JavDB and Sehuatang URLs and dedupes", () => {
    const raw = [
      "https://javdb.com/v/A",
      "https://www.sehuatang.org/forum.php?mod=viewthread&tid=123",
      "https://javdb.com/v/A",
      "https://sehuatang.org/thread-456-1-1.html",
      "https://www.sehuatang.org/forum.php?mod=viewthread&tid=123",
    ].join("\n");
    expect(parseUrlBatch(raw)).toEqual([
      "https://javdb.com/v/A",
      "https://www.sehuatang.org/forum.php?mod=viewthread&tid=123",
      "https://sehuatang.org/thread-456-1-1.html",
    ]);
  });

  it("rejects http, lookalike hosts, credentials, backslashes, and control chars for sehuatang and javdb", () => {
    const raw = [
      "http://www.sehuatang.org/forum.php?mod=viewthread&tid=123",
      "https://evilsehuatang.org/thread-1-1-1.html",
      "https://sehuatang.org.evil.com/thread-1-1-1.html",
      "https://user:pass@www.sehuatang.org/thread-1-1-1.html",
      "https://user@javdb.com/v/A",
      String.raw`https://www.sehuatang.org\thread-1-1-1.html`,
      "https://www.sehuatang.org/thread-1-1-1.html\x00",
      "https://www.sehuatang.org/thread-999-1-1.html",
    ].join("\n");
    expect(parseUrlBatch(raw)).toEqual([
      "https://www.sehuatang.org/thread-999-1-1.html",
    ]);
    expect(isAllowedJavdbUrl("https://user:pass@javdb.com/v/A")).toBe(false);
    expect(isAllowedSehuatangUrl("https://www.sehuatang.org/thread-1-1-1.html\x7f")).toBe(false);
    expect(isAllowedScrapeUrl("https://www.sehuatang.org/thread-1-1-1.html")).toBe(true);
    expect(SEHUATANG_ALLOWED_HOST).toBe("sehuatang.org");
  });
});

describe("selectFetchCommand", () => {
  it("routes sehuatang.org / *.sehuatang.org to fetch_sehuatang and javdb.com to fetch_javdb", () => {
    expect(selectFetchCommand("https://sehuatang.org/thread-456-1-1.html")).toBe("fetch_sehuatang");
    expect(selectFetchCommand("https://www.sehuatang.org/forum.php?mod=viewthread&tid=123")).toBe(
      "fetch_sehuatang",
    );
    expect(selectFetchCommand("https://javdb.com/v/A")).toBe("fetch_javdb");
    expect(selectFetchCommand("https://www.javdb.com/v/B")).toBe("fetch_javdb");
  });
});

describe("parseMagnetBatch", () => {
  it("trims, dedupes, drops blanks/comments/non-magnets", () => {
    const raw = [
      "magnet:?xt=urn:btih:abc&dn=A",
      "  magnet:?xt=urn:btih:def&dn=B",
      "",
      "# comment",
      "magnet:?xt=urn:btih:abc&dn=A", // dup
      "https://javdb.com/v/x",         // wrong scheme
      "not a magnet",
    ].join("\n");
    expect(parseMagnetBatch(raw)).toEqual([
      "magnet:?xt=urn:btih:abc&dn=A",
      "magnet:?xt=urn:btih:def&dn=B",
    ]);
  });

  it("MAGNET: prefix is case-insensitive for parsing", () => {
    expect(parseMagnetBatch("MAGNET:?xt=urn:btih:abc")).toEqual([
      "MAGNET:?xt=urn:btih:abc",
    ]);
  });

  it("empty input → []", () => {
    expect(parseMagnetBatch("")).toEqual([]);
    expect(parseMagnetBatch("   \n  \n")).toEqual([]);
  });
});

describe("isRateLimitError", () => {
  it("matches known rate-limit phrases", () => {
    expect(isRateLimitError("HTTP 429: Too Many Requests")).toBe(true);
    expect(isRateLimitError("cloudflare challenge")).toBe(true);
    expect(isRateLimitError("rate-limit hit")).toBe(true);
    expect(isRateLimitError("Rate Limited")).toBe(true);
  });
  it("does not match generic errors", () => {
    expect(isRateLimitError("404 Not Found")).toBe(false);
    expect(isRateLimitError("connection reset")).toBe(false);
    expect(isRateLimitError("")).toBe(false);
  });
});

describe("randomDelayMs", () => {
  it("min===max returns min", () => {
    expect(randomDelayMs(500, 500)).toBe(500);
  });
  it("stays within bounds", () => {
    for (let i = 0; i < 50; i++) {
      const v = randomDelayMs(100, 200);
      expect(v).toBeGreaterThanOrEqual(100);
      expect(v).toBeLessThanOrEqual(200);
    }
  });
});

describe("applyScrapeProgressForRun", () => {
  it("applies progress only for the active run", () => {
    const original = {
      groups: [],
      scrapeProgress: { done: 0, total: 0 },
    };
    const group = {
      url: "https://javdb.com/v/A",
      status: "ok" as const,
      result: fakeResult("https://javdb.com/v/A"),
      error: null,
      finished_at: "2026-06-01T00:00:00.000Z",
    };

    const applied = applyScrapeProgressForRun(
      original,
      { index: 1, total: 1, group },
      7,
      7,
    );
    expect(applied.groups).toEqual([group]);
    expect(applied.scrapeProgress).toEqual({ done: 1, total: 1 });

    const stale = applyScrapeProgressForRun(
      { groups: [], scrapeProgress: { done: 0, total: 0 } },
      { index: 1, total: 1, group },
      8,
      7,
    );
    expect(stale.groups).toEqual([]);
    expect(stale.scrapeProgress).toEqual({ done: 0, total: 0 });
  });
});

describe("scrapeBatch", () => {
  const noSleep = vi.fn().mockResolvedValue(undefined);

  it("calls fetcher once per url, in order", async () => {
    const fetcher = vi.fn(async (url: string, _batchId: string) => fakeResult(url));
    const progress = vi.fn();
    const out = await scrapeBatch(
      ["https://javdb.com/v/A", "https://javdb.com/v/B"],
      progress,
      { sleep: noSleep, fetcher, delayRange: [0, 0], retryWaitRange: [0, 0] },
    );
    expect(fetcher.mock.calls.map((c) => c[0])).toEqual([
      "https://javdb.com/v/A",
      "https://javdb.com/v/B",
    ]);
    const batchIds = fetcher.mock.calls.map((c) => c[1]);
    expect(batchIds[0]).toEqual(expect.any(String));
    expect(batchIds[1]).toBe(batchIds[0]);
    expect(out).toHaveLength(2);
    expect(out[0].status).toBe("ok");
    expect(out[1].status).toBe("ok");
    expect(progress).toHaveBeenCalledTimes(2);
  });

  it("retries exactly once on rate-limit error", async () => {
    let attempts = 0;
    const fetcher = vi.fn(async (url: string) => {
      attempts++;
      if (attempts === 1) throw new Error("HTTP 429");
      return fakeResult(url);
    });
    const out = await scrapeBatch(
      ["https://javdb.com/v/A"],
      () => {},
      { sleep: noSleep, fetcher, delayRange: [0, 0], retryWaitRange: [0, 0] },
    );
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(out[0].status).toBe("ok");
  });

  it("does not retry on non-rate-limit errors", async () => {
    const fetcher = vi.fn(async () => {
      throw new Error("404 Not Found");
    });
    const out = await scrapeBatch(
      ["https://javdb.com/v/A"],
      () => {},
      { sleep: noSleep, fetcher, delayRange: [0, 0], retryWaitRange: [0, 0] },
    );
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(out[0].status).toBe("error");
    expect(out[0].error).toContain("404");
  });

  it("gives up after one retry on persistent rate-limit", async () => {
    const fetcher = vi.fn(async () => {
      throw new Error("HTTP 429");
    });
    const out = await scrapeBatch(
      ["https://javdb.com/v/A"],
      () => {},
      { sleep: noSleep, fetcher, delayRange: [0, 0], retryWaitRange: [0, 0] },
    );
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(out[0].status).toBe("error");
    expect(out[0].error).toContain("429");
  });

  it("aborting during retry backoff prevents the retry request", async () => {
    const ctrl = new AbortController();
    const sleep = vi.fn(async () => {
      ctrl.abort();
    });
    const progress = vi.fn();
    const fetcher = vi.fn(async () => {
      throw new Error("HTTP 429");
    });

    const out = await scrapeBatch(
      ["https://javdb.com/v/A"],
      progress,
      {
        sleep,
        fetcher,
        delayRange: [0, 0],
        retryWaitRange: [10, 10],
        signal: ctrl.signal,
      },
    );

    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(sleep).toHaveBeenCalledTimes(1);
    expect(out[0].status).toBe("pending");
    expect(out[0].finished_at).toBeNull();
    expect(progress).not.toHaveBeenCalled();
  });

  it("AbortSignal stops further URLs and leaves aborted fetch as pending", async () => {
    const ctrl = new AbortController();
    const urls = ["https://a", "https://b", "https://c"];
    const fetcher = vi.fn(async (u: string) => {
      if (u === "https://a") ctrl.abort();
      return fakeResult(u);
    });
    const out = await scrapeBatch(urls, () => {}, {
      sleep: noSleep,
      fetcher,
      delayRange: [0, 0],
      retryWaitRange: [0, 0],
      signal: ctrl.signal,
    });
    // Aborted fetch is marked pending (not ok/error)
    expect(out[0].status).toBe("pending");
    expect(out[1].status).toBe("pending");
    expect(out[2].status).toBe("pending");
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("rejects result when signal is aborted after fetcher resolves without setting ok/error status", async () => {
    const ctrl = new AbortController();
    const urls = ["https://a"];
    const fetcher = vi.fn(async (u: string) => {
      const res = fakeResult(u);
      ctrl.abort();
      return res;
    });

    const progress = vi.fn();
    const out = await scrapeBatch(urls, progress, {
      sleep: noSleep,
      fetcher,
      delayRange: [0, 0],
      retryWaitRange: [0, 0],
      signal: ctrl.signal,
    });

    expect(out[0].status).toBe("pending");
    expect(out[0].finished_at).toBeNull();
    expect(out[0].result).toBeNull();
    expect(progress).not.toHaveBeenCalled();
  });

  it("does not sleep before the first url, sleeps once between two urls", async () => {
    const sleep = vi.fn().mockResolvedValue(undefined);
    const fetcher = vi.fn(async (url: string) => fakeResult(url));
    await scrapeBatch(
      ["https://javdb.com/v/A", "https://javdb.com/v/B"],
      () => {},
      { sleep, fetcher, delayRange: [10, 10], retryWaitRange: [0, 0] },
    );
    expect(sleep).toHaveBeenCalledTimes(1);
    expect(sleep).toHaveBeenCalledWith(10);
    expect(fetcher).toHaveBeenCalledTimes(2);
    const [firstFetch, secondFetch] = fetcher.mock.invocationCallOrder;
    const [sleepCall] = sleep.mock.invocationCallOrder;
    expect(firstFetch).toBeLessThan(sleepCall);
    expect(sleepCall).toBeLessThan(secondFetch);
  });

  it("aborting during between-url sleep leaves the second url pending", async () => {
    const ctrl = new AbortController();
    const sleep = vi.fn(async () => {
      ctrl.abort();
    });
    const fetcher = vi.fn(async (u: string) => fakeResult(u));
    const out = await scrapeBatch(
      ["https://javdb.com/v/A", "https://javdb.com/v/B"],
      () => {},
      {
        sleep,
        fetcher,
        delayRange: [10, 10],
        retryWaitRange: [0, 0],
        signal: ctrl.signal,
      },
    );
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher).toHaveBeenCalledWith(
      "https://javdb.com/v/A",
      expect.any(String),
    );
    expect(sleep).toHaveBeenCalledTimes(1);
    expect(out[0].status).toBe("ok");
    expect(out[1].status).toBe("pending");
  });

  it("emits progress with index/total", async () => {
    const events: { index: number; total: number; status: string }[] = [];
    const fetcher = vi.fn(async (u: string) => fakeResult(u));
    await scrapeBatch(["https://x", "https://y"], (ev) => {
      events.push({ index: ev.index, total: ev.total, status: ev.group.status });
    }, { sleep: noSleep, fetcher, delayRange: [0, 0], retryWaitRange: [0, 0] });
    expect(events).toEqual([
      { index: 1, total: 2, status: "ok" },
      { index: 2, total: 2, status: "ok" },
    ]);
  });

  it("falls back to real setTimeout-based sleep when no sleep override is given", async () => {
    // Cover the default realSleep path. delayRange [0,0] keeps the
    // setTimeout interval at 0ms so the test completes immediately
    // (the wall-clock cost is one event-loop turn, not a real delay).
    const fetcher = vi.fn(async (u: string) => fakeResult(u));
    const out = await scrapeBatch(
      ["https://javdb.com/v/A", "https://javdb.com/v/B"],
      () => {},
      { fetcher, delayRange: [0, 0], retryWaitRange: [0, 0] },
    );
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(out[0].status).toBe("ok");
    expect(out[1].status).toBe("ok");
  });

  // Cover the `?? defaultFetcher` / `?? [DELAY...]` / `?? [RETRY...]` right-hand
  // sides in resolveScrapeOptions. With urls=[] the default fetcher is never
  // actually invoked (no Tauri runtime needed in vitest), but the option
  // resolution branch is exercised.
  it("uses default fetcher/delays/retry when options are omitted", async () => {
    const out = await scrapeBatch([], () => {});
    expect(out).toEqual([]);
  });

  it("uses a fresh metadata batch id for each scrapeBatch call", async () => {
    const fetcher = vi.fn(async (url: string, _batchId: string) => fakeResult(url));
    await scrapeBatch(["https://javdb.com/v/A"], () => {}, {
      fetcher, delayRange: [0, 0], retryWaitRange: [0, 0],
    });
    await scrapeBatch(["https://javdb.com/v/B"], () => {}, {
      fetcher, delayRange: [0, 0], retryWaitRange: [0, 0],
    });
    expect(fetcher.mock.calls[0][1]).not.toBe(fetcher.mock.calls[1][1]);
  });

  // Cover the catch branch `e instanceof Error ? e.message : String(e)` — the
  // String(e) side fires only when something non-Error is thrown.
  it("stringifies non-Error throws in fetcher", async () => {
    const fetcher = vi.fn(async () => {
      // Throwing a plain string is legal but bypasses the Error path.
      throw "raw-string-failure";
    });
    const out = await scrapeBatch(
      ["https://javdb.com/v/A"],
      () => {},
      { sleep: noSleep, fetcher, delayRange: [0, 0], retryWaitRange: [0, 0] },
    );
    expect(out[0].status).toBe("error");
    expect(out[0].error).toBe("raw-string-failure");
  });

  it("applyScrapeProgressForRun uses explicit monotonic done when provided", () => {
    const g = {
      url: "https://javdb.com/v/C",
      status: "ok" as const,
      result: fakeResult("https://javdb.com/v/C"),
      error: null,
      finished_at: "2026-06-01T00:00:00.000Z",
    };
    const next = applyScrapeProgressForRun(
      { groups: [], scrapeProgress: { done: 0, total: 3 } },
      { index: 3, done: 1, total: 3, group: g },
      1,
      1,
    );
    expect(next.groups[2]).toEqual(g);
    expect(next.scrapeProgress).toEqual({ done: 1, total: 3 });
  });

  it("runs concurrently when concurrency > 1, preserves slot order, and emits monotonic done", async () => {
    const urls = [
      "https://javdb.com/v/1",
      "https://javdb.com/v/2",
      "https://javdb.com/v/3",
      "https://javdb.com/v/4",
      "https://javdb.com/v/5",
      "https://javdb.com/v/6",
    ];
    let inFlight = 0;
    let peakInFlight = 0;
    const resolvers = new Map<string, () => void>();
    const fetcher = vi.fn(
      (url: string) =>
        new Promise<FetchResult>((resolve) => {
          inFlight += 1;
          peakInFlight = Math.max(peakInFlight, inFlight);
          resolvers.set(url, () => {
            inFlight -= 1;
            resolve(fakeResult(url));
          });
        }),
    );
    const events: { index: number; done?: number; url: string }[] = [];
    const batchPromise = scrapeBatch(
      urls,
      (ev) => events.push({ index: ev.index, done: ev.done, url: ev.group.url }),
      { sleep: noSleep, fetcher, delayRange: [0, 0], retryWaitRange: [0, 0], concurrency: 4 },
    );

    const waitForUrl = async (url: string) => {
      for (let t = 0; t < 20 && !resolvers.has(url); t++) {
        await Promise.resolve();
      }
      expect(resolvers.has(url)).toBe(true);
    };

    // Wait until all 4 initial workers have launched in parallel
    await waitForUrl("https://javdb.com/v/4");
    expect(peakInFlight).toBe(4);

    // Resolve in reverse order to verify out-of-order completion preserves slot order & monotonic done
    resolvers.get("https://javdb.com/v/4")!();
    resolvers.get("https://javdb.com/v/3")!();
    resolvers.get("https://javdb.com/v/2")!();
    resolvers.get("https://javdb.com/v/1")!();
    await waitForUrl("https://javdb.com/v/6");
    resolvers.get("https://javdb.com/v/6")!();
    resolvers.get("https://javdb.com/v/5")!();

    const out = await batchPromise;
    expect(out.map((g) => g.url)).toEqual(urls);
    expect(out.every((g) => g.status === "ok")).toBe(true);
    expect(events.map((e) => e.done)).toEqual([1, 2, 3, 4, 5, 6]);
    expect(events[0].index).toBe(4);
  });

  it("halves concurrency and applies shared cooldown on 429 in concurrent mode, then retries cleanly", async () => {
    let clockMs = 1000;
    const sleepCalls: number[] = [];
    const fakeSleep = vi.fn(async (ms: number) => {
      sleepCalls.push(ms);
      clockMs += ms;
    });
    const attempts = new Map<string, number>();
    const fetcher = vi.fn(async (url: string) => {
      const n = (attempts.get(url) ?? 0) + 1;
      attempts.set(url, n);
      if (url.endsWith("/1") && n === 1) {
        throw new Error("HTTP 429 Too Many Requests");
      }
      return fakeResult(url);
    });

    const out = await scrapeBatch(
      [
        "https://javdb.com/v/1",
        "https://javdb.com/v/2",
        "https://javdb.com/v/3",
        "https://javdb.com/v/4",
      ],
      () => {},
      {
        sleep: fakeSleep,
        fetcher,
        concurrency: 4,
        maxRetries: 2,
        delayRange: [0, 0],
        retryWaitRange: [100, 100],
        now: () => clockMs,
      },
    );

    expect(out.every((g) => g.status === "ok")).toBe(true);
    expect(attempts.get("https://javdb.com/v/1")).toBe(2);
    expect(sleepCalls.some((ms) => ms >= 100)).toBe(true);
  });

  it("aborting during concurrent batch stops remaining work cleanly without hanging", async () => {
    const ctrl = new AbortController();
    const urls = [
      "https://javdb.com/v/1",
      "https://javdb.com/v/2",
      "https://javdb.com/v/3",
      "https://javdb.com/v/4",
    ];
    const fetcher = vi.fn(async (u: string) => {
      if (u.endsWith("/1")) ctrl.abort();
      return fakeResult(u);
    });
    const out = await scrapeBatch(urls, () => {}, {
      sleep: noSleep,
      fetcher,
      concurrency: 2,
      delayRange: [0, 0],
      retryWaitRange: [0, 0],
      signal: ctrl.signal,
    });
    expect(out[0].status).toBe("pending");
    expect(out[2].status).toBe("pending");
    expect(out[3].status).toBe("pending");
    expect(fetcher.mock.calls.length).toBeLessThan(urls.length);
  });

  it("403 / challenge halves concurrency and triggers sibling cooldown without retrying the 403 URL", async () => {
    expect(isCloudflareBlockError("JavDB returned 403 / challenge")).toBe(true);
    expect(isRateLimitError("JavDB returned 403 / challenge")).toBe(false);
    expect(isRateLimitError("HTTP 503")).toBe(true);

    let clockMs = 1000;
    const sleepCalls: number[] = [];
    const fakeSleep = vi.fn(async (ms: number) => {
      sleepCalls.push(ms);
      clockMs += ms;
    });
    let inFlight = 0;
    let peakAfter403 = 0;
    let saw403 = false;
    const attempts = new Map<string, number>();

    const fetcher = vi.fn(async (url: string) => {
      const n = (attempts.get(url) ?? 0) + 1;
      attempts.set(url, n);
      inFlight += 1;
      if (saw403) peakAfter403 = Math.max(peakAfter403, inFlight);
      try {
        // Yield a microtask so concurrent workers overlap cleanly
        await Promise.resolve();
        if (url.endsWith("/1")) {
          saw403 = true;
          throw new Error("JavDB returned 403 / challenge");
        }
        return fakeResult(url);
      } finally {
        inFlight -= 1;
      }
    });

    const urls = Array.from({ length: 8 }, (_, i) => `https://javdb.com/v/${i + 1}`);
    const out = await scrapeBatch(urls, () => {}, {
      sleep: fakeSleep,
      fetcher,
      concurrency: 4,
      maxRetries: 2,
      delayRange: [0, 0],
      retryWaitRange: [200, 200],
      now: () => clockMs,
    });

    // URL 1 failed with 403 and was NOT retried
    expect(out[0].status).toBe("error");
    expect(out[0].error).toContain("403");
    expect(attempts.get("https://javdb.com/v/1")).toBe(1);
    // Sibling workers observed the shared cooldown triggered by 403
    expect(sleepCalls.some((ms) => ms >= 200)).toBe(true);
    // Remaining URLs succeeded
    expect(out.slice(1).every((g) => g.status === "ok")).toBe(true);
    expect(peakAfter403).toBeLessThanOrEqual(4);
  });

  it("retries HTTP 503 after backoff", async () => {
    let tries = 0;
    const fetcher = vi.fn(async (url: string) => {
      tries += 1;
      if (tries === 1) throw new Error("HTTP 503");
      return fakeResult(url);
    });
    const out = await scrapeBatch(["https://javdb.com/v/503"], () => {}, {
      sleep: noSleep,
      fetcher,
      delayRange: [0, 0],
      retryWaitRange: [10, 10],
    });
    expect(tries).toBe(2);
    expect(out[0].status).toBe("ok");
  });

  it("coalesces same-wave 429 burst so concurrency halves once instead of collapsing to 1", async () => {
    let clockMs = 1000;
    const sleepCalls: number[] = [];
    const fakeSleep = vi.fn(async (ms: number) => {
      sleepCalls.push(ms);
      clockMs += ms;
    });
    const wave1Resolvers: Array<() => void> = [];
    const wave2Resolvers: Array<() => void> = [];
    let wave1Count = 0;
    let inFlight = 0;
    let peakWave2 = 0;
    const attempts = new Map<string, number>();

    const fetcher = vi.fn(async (url: string) => {
      const n = (attempts.get(url) ?? 0) + 1;
      attempts.set(url, n);
      inFlight += 1;
      try {
        if (n === 1 && wave1Count < 4) {
          wave1Count += 1;
          await new Promise<void>((r) => wave1Resolvers.push(r));
          throw new Error("HTTP 429");
        }
        peakWave2 = Math.max(peakWave2, inFlight);
        await new Promise<void>((r) => wave2Resolvers.push(r));
        return fakeResult(url);
      } finally {
        inFlight -= 1;
      }
    });

    const urls = [
      "https://javdb.com/v/1",
      "https://javdb.com/v/2",
      "https://javdb.com/v/3",
      "https://javdb.com/v/4",
    ];
    const batchPromise = scrapeBatch(urls, () => {}, {
      sleep: fakeSleep,
      fetcher,
      concurrency: 4,
      maxRetries: 1,
      delayRange: [0, 0],
      retryWaitRange: [100, 100],
      now: () => clockMs,
    });

    // Wait for all 4 workers of wave 1 to be in flight simultaneously
    for (let t = 0; t < 20 && wave1Resolvers.length < 4; t++) {
      await Promise.resolve();
    }
    expect(wave1Resolvers).toHaveLength(4);

    // Reject all 4 simultaneously (same throttle epoch)
    for (const r of wave1Resolvers) r();

    // Wait for retries to start in wave 2 (activeLimit should be 2, not 1!)
    for (let t = 0; t < 50 && wave2Resolvers.length < 2; t++) {
      await Promise.resolve();
    }
    expect(peakWave2).toBe(2);

    // Backoff must NOT have compounded to 200ms/400ms from same-wave 429s
    expect(Math.max(...sleepCalls)).toBe(100);

    // Drain remaining wave 2 resolvers (4 total retries, 2 at a time)
    let resolvedWave2 = 0;
    while (resolvedWave2 < 4) {
      while (wave2Resolvers.length > 0) {
        wave2Resolvers.shift()!();
        resolvedWave2 += 1;
      }
      await Promise.resolve();
    }
    const out = await batchPromise;
    expect(out.every((g) => g.status === "ok")).toBe(true);
  });

  it("staggers request #2 after request #1 in concurrent mode (no 0ms simultaneous burst)", async () => {
    let clockMs = 1000;
    const launchTimes: number[] = [];
    const fakeSleep = vi.fn(async (ms: number) => {
      // Yield once before advancing clock so already-acquired sibling microtasks observe t=1000
      await Promise.resolve();
      clockMs += ms;
    });
    const fetcher = vi.fn(async (url: string) => {
      launchTimes.push(clockMs);
      return fakeResult(url);
    });

    await scrapeBatch(
      ["https://javdb.com/v/1", "https://javdb.com/v/2", "https://javdb.com/v/3"],
      () => {},
      {
        sleep: fakeSleep,
        fetcher,
        concurrency: 3,
        delayRange: [50, 50],
        retryWaitRange: [0, 0],
        now: () => clockMs,
      },
    );

    expect(launchTimes).toHaveLength(3);
    expect(launchTimes[0]).toBe(1000);
    expect(launchTimes[1]).toBeGreaterThanOrEqual(1050);
    expect(launchTimes[2]).toBeGreaterThanOrEqual(launchTimes[1] + 50);
  });

  it("aborting during real setTimeout cooldown resolves immediately without hanging", async () => {
    const ctrl = new AbortController();
    const fetcher = vi.fn(async () => {
      throw new Error("HTTP 429");
    });

    const started = Date.now();
    const batchPromise = scrapeBatch(
      ["https://javdb.com/v/1", "https://javdb.com/v/2"],
      () => {},
      {
        fetcher,
        concurrency: 2,
        maxRetries: 1,
        delayRange: [0, 0],
        // 10-second real cooldown that would hang if sleep ignored AbortSignal
        retryWaitRange: [10_000, 10_000],
        signal: ctrl.signal,
      },
    );

    // Abort shortly after workers enter the 10s real cooldown sleep
    setTimeout(() => ctrl.abort(), 30);
    const out = await batchPromise;
    const elapsedMs = Date.now() - started;

    expect(elapsedMs).toBeLessThan(1000);
    expect(out.every((g) => g.status === "pending")).toBe(true);
  });

  it("parseRetryAfterMs extracts seconds, caps at MAX_RETRY_AFTER_MS, and ignores invalid values", () => {
    expect(parseRetryAfterMs("HTTP 429 (Retry-After: 5s)")).toBe(5000);
    expect(parseRetryAfterMs("HTTP 503 (Retry-After: 2.5s)")).toBe(2500);
    expect(parseRetryAfterMs("HTTP 429 (Retry-After: 0s)")).toBe(0);
    expect(parseRetryAfterMs("HTTP 429 (Retry-After: 9999s)")).toBe(MAX_RETRY_AFTER_MS);
    expect(parseRetryAfterMs("HTTP 429")).toBeNull();
    expect(parseRetryAfterMs("")).toBeNull();
  });

  it("honors Retry-After header duration in sequential mode", async () => {
    const sleepCalls: number[] = [];
    const fakeSleep = vi.fn(async (ms: number) => {
      sleepCalls.push(ms);
    });
    let tries = 0;
    const fetcher = vi.fn(async (url: string) => {
      tries += 1;
      if (tries === 1) throw new Error("HTTP 429 (Retry-After: 4s)");
      return fakeResult(url);
    });

    const out = await scrapeBatch(["https://javdb.com/v/ra"], () => {}, {
      sleep: fakeSleep,
      fetcher,
      delayRange: [0, 0],
      retryWaitRange: [100, 100],
    });
    expect(out[0].status).toBe("ok");
    expect(sleepCalls).toEqual([4000]);
  });

  it("honors Retry-After duration in concurrent mode and extends same-wave sibling cooldown", async () => {
    let clockMs = 1000;
    const sleepCalls: number[] = [];
    const fakeSleep = vi.fn(async (ms: number) => {
      sleepCalls.push(ms);
      clockMs += ms;
    });
    const wave1Resolvers: Array<() => void> = [];
    const attempts = new Map<string, number>();

    const fetcher = vi.fn(async (url: string) => {
      const n = (attempts.get(url) ?? 0) + 1;
      attempts.set(url, n);
      if (n === 1 && !url.endsWith("/3")) {
        await new Promise<void>((r) => wave1Resolvers.push(r));
        if (url.endsWith("/1")) throw new Error("HTTP 429 (Retry-After: 2s)");
        if (url.endsWith("/2")) throw new Error("HTTP 503 (Retry-After: 5s)");
      }
      return fakeResult(url);
    });

    const batchPromise = scrapeBatch(
      ["https://javdb.com/v/1", "https://javdb.com/v/2", "https://javdb.com/v/3"],
      () => {},
      {
        sleep: fakeSleep,
        fetcher,
        concurrency: 2,
        maxRetries: 1,
        delayRange: [0, 0],
        retryWaitRange: [100, 100],
        now: () => clockMs,
      },
    );

    for (let t = 0; t < 20 && wave1Resolvers.length < 2; t++) {
      await Promise.resolve();
    }
    expect(wave1Resolvers).toHaveLength(2);
    // Reject url/1 (2s) then url/2 (5s) in the same flight epoch
    wave1Resolvers[0]();
    wave1Resolvers[1]();

    const out = await batchPromise;
    expect(out.every((g) => g.status === "ok")).toBe(true);
    // Must honor both 2000ms and the extended 5000ms Retry-After from the sibling
    expect(sleepCalls).toContain(2000);
    expect(sleepCalls).toContain(5000);
  });

  it("trips circuit breaker on sustained consecutive 403 blocks in concurrent mode and stops remaining URLs", async () => {
    expect(DEFAULT_CF_BLOCK_TRIP_THRESHOLD).toBe(3);
    let clockMs = 1000;
    const fakeSleep = vi.fn(async (ms: number) => {
      clockMs += ms;
    });
    const urls = Array.from({ length: 12 }, (_, i) => `https://javdb.com/v/${i + 1}`);
    const fetcher = vi.fn(async () => {
      throw new Error("JavDB returned 403 / challenge");
    });

    const events: { index: number; done?: number; error: string | null }[] = [];
    const out = await scrapeBatch(
      urls,
      (ev) => events.push({ index: ev.index, done: ev.done, error: ev.group.error }),
      {
        sleep: fakeSleep,
        fetcher,
        concurrency: 2,
        maxRetries: 2,
        delayRange: [0, 0],
        retryWaitRange: [100, 100],
        now: () => clockMs,
      },
    );

    // At most threshold + (concurrency - 1) requests can have been launched before tripping
    expect(fetcher.mock.calls.length).toBeLessThanOrEqual(4);
    expect(fetcher.mock.calls.length).toBeGreaterThanOrEqual(3);
    // Every group settled as error with monotonic done 1..12
    expect(out.every((g) => g.status === "error" && g.finished_at !== null)).toBe(true);
    expect(events.map((e) => e.done)).toEqual(
      Array.from({ length: urls.length }, (_, i) => i + 1),
    );
    // Unlaunched trailing URLs carry the circuit-breaker message
    expect(out[urls.length - 1].error).toBe(CLOUDFLARE_CIRCUIT_BREAKER_MESSAGE);
  });

  it("trips circuit breaker on sustained consecutive 403 blocks in sequential mode and resets counter on 200", async () => {
    // 2 x 403 -> 1 x 200 (resets streak) -> 2 x 403 -> 1 x 200: must NOT trip!
    const urlsReset = Array.from({ length: 6 }, (_, i) => `https://javdb.com/v/r${i + 1}`);
    const resetFetcher = vi.fn(async (url: string) => {
      if (url.endsWith("/r3") || url.endsWith("/r6")) return fakeResult(url);
      throw new Error("JavDB returned 403 / challenge");
    });
    const resetOut = await scrapeBatch(urlsReset, () => {}, {
      sleep: noSleep,
      fetcher: resetFetcher,
      delayRange: [0, 0],
      retryWaitRange: [0, 0],
    });
    expect(resetFetcher).toHaveBeenCalledTimes(6);
    expect(resetOut[2].status).toBe("ok");
    expect(resetOut[5].status).toBe("ok");

    // 3 consecutive 403s in sequential mode -> trips and skips remaining 5 URLs
    const urlsTrip = Array.from({ length: 8 }, (_, i) => `https://javdb.com/v/t${i + 1}`);
    const tripFetcher = vi.fn(async () => {
      throw new Error("JavDB returned 403 / challenge");
    });
    const events: number[] = [];
    const tripOut = await scrapeBatch(
      urlsTrip,
      (ev) => events.push(ev.done ?? ev.index),
      {
        sleep: noSleep,
        fetcher: tripFetcher,
        delayRange: [0, 0],
        retryWaitRange: [0, 0],
      },
    );
    expect(tripFetcher).toHaveBeenCalledTimes(3);
    expect(events).toEqual([1, 2, 3, 4, 5, 6, 7, 8]);
    expect(tripOut[0].error).toContain("403");
    expect(tripOut[2].error).toContain("403");
    expect(tripOut[3].error).toBe(CLOUDFLARE_CIRCUIT_BREAKER_MESSAGE);
    expect(tripOut[7].error).toBe(CLOUDFLARE_CIRCUIT_BREAKER_MESSAGE);
  });

  it("circuit breaker wakes real setTimeout cooldown immediately without hanging", async () => {
    const urls = Array.from({ length: 10 }, (_, i) => `https://javdb.com/v/${i + 1}`);
    const fetcher = vi.fn(async () => {
      throw new Error("JavDB returned 403 / challenge");
    });
    const started = Date.now();
    const out = await scrapeBatch(urls, () => {}, {
      fetcher,
      concurrency: 3,
      delayRange: [0, 0],
      retryWaitRange: [10_000, 10_000],
      cfBlockTripThreshold: 3,
    });
    const elapsedMs = Date.now() - started;
    expect(elapsedMs).toBeLessThan(1000);
    expect(fetcher.mock.calls.length).toBeLessThanOrEqual(3);
    expect(out[9].error).toBe(CLOUDFLARE_CIRCUIT_BREAKER_MESSAGE);
  });

  it("does not sleep 0ms on a late same-epoch 429 after the previous cooldown expired", async () => {
    let clockMs = 1000;
    const sleepCalls: number[] = [];
    const fakeSleep = vi.fn(async (ms: number) => {
      sleepCalls.push(ms);
      clockMs += ms;
    });
    const resolvers = new Map<string, () => void>();
    const attempts = new Map<string, number>();

    const fetcher = vi.fn(async (url: string) => {
      const n = (attempts.get(url) ?? 0) + 1;
      attempts.set(url, n);
      if (n === 1) {
        await new Promise<void>((r) => resolvers.set(url, r));
        throw new Error("HTTP 429");
      }
      return fakeResult(url);
    });

    const batchPromise = scrapeBatch(
      ["https://javdb.com/v/fast", "https://javdb.com/v/slow"],
      () => {},
      {
        sleep: fakeSleep,
        fetcher,
        concurrency: 2,
        maxRetries: 1,
        delayRange: [0, 0],
        retryWaitRange: [250, 250],
        now: () => clockMs,
      },
    );

    for (let t = 0; t < 20 && resolvers.size < 2; t++) {
      await Promise.resolve();
    }
    expect(resolvers.size).toBe(2);

    // Worker 1 fails at t=1000 (cooldownUntil = 1250), sleeps 250ms -> clockMs = 1250
    resolvers.get("https://javdb.com/v/fast")!();
    for (let t = 0; t < 30 && sleepCalls.length < 1; t++) {
      await Promise.resolve();
    }
    expect(sleepCalls).toEqual([250]);

    // Advance clock past cooldownUntil (1250 -> 2000), then slow same-epoch worker 2 returns 429
    clockMs = 2000;
    resolvers.get("https://javdb.com/v/slow")!();

    const out = await batchPromise;
    expect(out.every((g) => g.status === "ok")).toBe(true);
    // Both retries must wait at least retryWaitRange (never 0ms!)
    expect(sleepCalls).toEqual([250, 250]);
  });

  it("does not allow tiny sub-second Retry-After to undercut retryWaitRange floor", async () => {
    // Sequential mode
    const seqSleeps: number[] = [];
    let seqTries = 0;
    const seqOut = await scrapeBatch(["https://javdb.com/v/seq"], () => {}, {
      sleep: vi.fn(async (ms: number) => {
        seqSleeps.push(ms);
      }),
      fetcher: vi.fn(async (url: string) => {
        seqTries += 1;
        if (seqTries === 1) throw new Error("HTTP 429 (Retry-After: 0.05s)");
        return fakeResult(url);
      }),
      delayRange: [0, 0],
      retryWaitRange: [500, 500],
    });
    expect(seqOut[0].status).toBe("ok");
    expect(seqSleeps).toEqual([500]);

    // Concurrent mode
    let clockMs = 1000;
    const concSleeps: number[] = [];
    const attempts = new Map<string, number>();
    const concOut = await scrapeBatch(
      ["https://javdb.com/v/c1", "https://javdb.com/v/c2"],
      () => {},
      {
        sleep: vi.fn(async (ms: number) => {
          concSleeps.push(ms);
          clockMs += ms;
        }),
        fetcher: vi.fn(async (url: string) => {
          const n = (attempts.get(url) ?? 0) + 1;
          attempts.set(url, n);
          if (url.endsWith("/c1") && n === 1) {
            throw new Error("HTTP 429 (Retry-After: 0.05s)");
          }
          return fakeResult(url);
        }),
        concurrency: 2,
        maxRetries: 1,
        delayRange: [0, 0],
        retryWaitRange: [500, 500],
        now: () => clockMs,
      },
    );
    expect(concOut.every((g) => g.status === "ok")).toBe(true);
    expect(Math.min(...concSleeps)).toBeGreaterThanOrEqual(500);
  });

  it("user AbortSignal takes precedence over circuit breaker on trailing pending groups", async () => {
    const ctrl = new AbortController();
    const urls = Array.from({ length: 6 }, (_, i) => `https://javdb.com/v/${i + 1}`);
    let errEvents = 0;
    const fetcher = vi.fn(async () => {
      throw new Error("JavDB returned 403 / challenge");
    });

    const out = await scrapeBatch(
      urls,
      () => {
        errEvents += 1;
        // User cancels right as the 3rd 403 trips the breaker
        if (errEvents === 3) ctrl.abort();
      },
      {
        sleep: noSleep,
        fetcher,
        concurrency: 2,
        delayRange: [0, 0],
        retryWaitRange: [0, 0],
        signal: ctrl.signal,
        cfBlockTripThreshold: 3,
      },
    );

    // Trailing unstarted URLs must remain pending (user cancel wins over breaker message)
    expect(out[urls.length - 1].status).toBe("pending");
    expect(out[urls.length - 1].error).toBeNull();
  });

  it("isCloudflareBlockError returns false on empty input and parseRetryAfterMs rejects overflow", () => {
    expect(isCloudflareBlockError("")).toBe(false);
    expect(parseRetryAfterMs(`HTTP 429 (Retry-After: ${"9".repeat(400)}s)`)).toBeNull();
  });

  it("scrapeBatch with pre-aborted signal and real sleep exits immediately without fetching", async () => {
    const ctrl = new AbortController();
    ctrl.abort();
    const fetcher = vi.fn(async (url: string) => fakeResult(url));
    const out = await scrapeBatch(
      ["https://javdb.com/v/1", "https://javdb.com/v/2"],
      () => {},
      {
        signal: ctrl.signal,
        fetcher,
        concurrency: 2,
        delayRange: [5000, 5000],
      },
    );
    expect(fetcher).not.toHaveBeenCalled();
    expect(out.every((g) => g.status === "pending")).toBe(true);
  });

  it("cfBlockTripThreshold = 0 disables circuit breaker across sustained 403 responses", async () => {
    const fetcher = vi.fn(async () => {
      throw new Error("JavDB returned 403 / challenge");
    });
    const urls = Array.from({ length: 4 }, (_, i) => `https://javdb.com/v/cf0-${i + 1}`);
    const out = await scrapeBatch(urls, () => {}, {
      sleep: noSleep,
      fetcher,
      delayRange: [0, 0],
      retryWaitRange: [0, 0],
      cfBlockTripThreshold: 0,
    });
    expect(fetcher).toHaveBeenCalledTimes(4);
    expect(out.every((g) => g.status === "error" && g.error === "JavDB returned 403 / challenge")).toBe(true);
  });

  it("aborting while fetcher is rejecting in sequential mode keeps group pending", async () => {
    const ctrl = new AbortController();
    const fetcher = vi.fn(async () => {
      ctrl.abort();
      throw new Error("HTTP 500");
    });
    const out = await scrapeBatch(
      ["https://javdb.com/v/1", "https://javdb.com/v/2"],
      () => {},
      {
        sleep: noSleep,
        fetcher,
        signal: ctrl.signal,
        delayRange: [0, 0],
        retryWaitRange: [0, 0],
      },
    );
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(out.every((g) => g.status === "pending" && g.error === null)).toBe(true);
  });

  it("concurrent worker waking from 429 retry sleep stops with breaker message when siblings trip 403 breaker", async () => {
    let clockMs = 1000;
    let sleepCount = 0;
    let retrySleepResolve: (() => void) | null = null;
    const fakeSleep = vi.fn((ms: number) => {
      sleepCount += 1;
      if (sleepCount === 1) {
        return new Promise<void>((resolve) => {
          retrySleepResolve = () => {
            clockMs += ms;
            resolve();
          };
        });
      }
      clockMs += ms;
      return Promise.resolve();
    });
    const fetcher = vi.fn(async (url: string) => {
      if (url.endsWith("/rate")) {
        throw new Error("HTTP 429");
      }
      throw new Error("JavDB returned 403 / challenge");
    });

    const batchPromise = scrapeBatch(
      [
        "https://javdb.com/v/rate",
        "https://javdb.com/v/cf1",
        "https://javdb.com/v/cf2",
        "https://javdb.com/v/cf3",
      ],
      () => {},
      {
        sleep: fakeSleep,
        fetcher,
        concurrency: 2,
        maxRetries: 1,
        delayRange: [0, 0],
        retryWaitRange: [100, 100],
        cfBlockTripThreshold: 3,
        now: () => clockMs,
      },
    );

    for (let t = 0; t < 40 && !retrySleepResolve; t++) {
      await Promise.resolve();
    }
    expect(retrySleepResolve).not.toBeNull();
    // Let sibling worker run /cf1, /cf2, /cf3 and trip the breaker while /rate is still sleeping.
    for (let t = 0; t < 40; t++) {
      await Promise.resolve();
    }
    retrySleepResolve!();

    const out = await batchPromise;
    expect(out[0].status).toBe("error");
    expect(out[0].error).toBe(CLOUDFLARE_CIRCUIT_BREAKER_MESSAGE);
    // /rate must NOT have been retried after breaker tripped during sleep
    expect(fetcher.mock.calls.filter(([u]) => u.endsWith("/rate"))).toHaveLength(1);
  });

  it("aborting while a concurrent worker waits for a slot exits cleanly with pending status", async () => {
    const ctrl = new AbortController();
    let releaseFirst!: () => void;
    const fetcher = vi.fn(async (url: string) => {
      if (url.endsWith("/1")) {
        await new Promise<void>((r) => {
          releaseFirst = r;
        });
      }
      return fakeResult(url);
    });

    const batchPromise = scrapeBatch(
      ["https://javdb.com/v/1", "https://javdb.com/v/2", "https://javdb.com/v/3"],
      () => {},
      {
        sleep: noSleep,
        fetcher,
        concurrency: 2,
        delayRange: [0, 0],
        retryWaitRange: [0, 0],
        signal: ctrl.signal,
      },
    );

    // Wait for /1 and /2 to enter fetcher; then /2 finishes and /3 enters acquire/wait
    for (let t = 0; t < 30 && !releaseFirst; t++) {
      await Promise.resolve();
    }
    ctrl.abort();
    releaseFirst();
    const out = await batchPromise;
    expect(out[0].status).toBe("pending");
    expect(out[2].status).toBe("pending");
  });

  it("shrinks launch stagger on consecutive successes and doubles it back on 429 throttle", async () => {
    let clockMs = 1000;
    const preThrottleSleeps: number[] = [];
    const postThrottleSleeps: number[] = [];
    let throttled = false;

    const sleep = async (ms: number) => {
      if (throttled) {
        postThrottleSleeps.push(ms);
      } else {
        preThrottleSleeps.push(ms);
      }
      clockMs += ms;
    };

    let rateLimitedOnce = false;
    const fetcher = vi.fn(async (url: string) => {
      if (url.endsWith("/13") && !rateLimitedOnce) {
        rateLimitedOnce = true;
        throttled = true;
        throw new Error("HTTP 429 rate limit");
      }
      return fakeResult(url);
    });

    // 固定 jitter 抽到區間下限：stagger 抽樣會透過 now() 影響 /13 之前累積幾次
    // 成功，隨機抽樣下約 1/5 機率還沒縮到 <= 30 就撞 429（間歇失敗）。
    // 抽下限時：初始 60 → 縮一半 30 才會 <= 30；429 後加倍下限 >= 120，
    // 兩個 assertion 仍能分辨「有沒有縮小／加倍」。
    const rngSpy = vi
      .spyOn(globalThis.crypto, "getRandomValues")
      .mockImplementation(<T extends ArrayBufferView | null>(arr: T): T => {
        if (arr) new Uint8Array(arr.buffer, arr.byteOffset, arr.byteLength).fill(0);
        return arr;
      });

    const urls = Array.from({ length: 18 }, (_, i) => `https://javdb.com/v/${i + 1}`);
    let out;
    try {
      out = await scrapeBatch(urls, () => {}, {
        sleep,
        fetcher,
        concurrency: 4,
        delayRange: [60, 180],
        retryWaitRange: [0, 0],
        maxRetries: 1,
        now: () => clockMs,
      });
    } finally {
      rngSpy.mockRestore();
    }

    expect(out.every((g) => g.status === "ok")).toBe(true);

    // Before /13 hits 429, consecutive successes shrink stagger below initial 60ms floor down to <= 30ms
    expect(Math.min(...preThrottleSleeps)).toBeLessThanOrEqual(30);

    // After /13 hits 429, stagger resets and doubles to [120, 360]
    expect(Math.max(...postThrottleSleeps)).toBeGreaterThanOrEqual(120);
  });
});
