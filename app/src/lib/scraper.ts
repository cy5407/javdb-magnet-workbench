// Batch scrape worker: per-URL fetch_javdb invoke with adaptive high-concurrency
// anti-rate-limit pacing.
//
// Behavior contract:
//   - `concurrency === 1` (default when omitted): sequential execution with
//     `delayRange` between URLs (not before the first) and single retry on
//     rate-limit errors.
//   - `concurrency > 1` (production App default = 8): AIMD adaptive worker pool
//     with micro-jittered launch pacing, shared global cooldown on 429/Cloudflare,
//     multiplicative concurrency halving on throttle, and additive recovery on
//     sustained clean responses.
//   - Reports progress per settled URL via `onProgress` with monotonic `done`.

import { invoke } from "@tauri-apps/api/core";
import { errText } from "./errText";
import type { FetchResult, ScrapedGroup } from "./types";

const DELAY_MIN_MS = 3000;
const DELAY_MAX_MS = 6000;
const RETRY_WAIT_MIN_MS = 10000;
const RETRY_WAIT_MAX_MS = 15000;

/** Production high-concurrency anti-blocking profile for App.svelte. */
export const DEFAULT_CONCURRENT_SCRAPE_WORKERS = 16;
export const CONCURRENT_DELAY_RANGE_MS: [number, number] = [60, 180];
export const CONCURRENT_RETRY_WAIT_RANGE_MS: [number, number] = [2500, 5000];
/** Upper bound for server-supplied Retry-After wait durations (60s). */
export const MAX_RETRY_AFTER_MS = 60_000;
/** Consecutive HTTP 403 Cloudflare blocks before tripping the circuit breaker. */
export const DEFAULT_CF_BLOCK_TRIP_THRESHOLD = 3;
export const CLOUDFLARE_CIRCUIT_BREAKER_MESSAGE =
  "已中止剩餘請求：連續 403 Cloudflare 阻擋，請至設定更新網站 Cookies";

const RATE_LIMIT_PATTERNS = [
  /\b429\b/i,
  /\b503\b/i,
  /rate[\s-]?limit/i,
  /cloudflare/i,
  /too many requests/i,
  /service unavailable/i,
];

const CLOUDFLARE_BLOCK_PATTERN = /\b403\b/i;
const RETRY_AFTER_PATTERN = /retry-after:\s*(\d+(?:\.\d+)?)\s*s?\b/i;

export function isRateLimitError(message: string): boolean {
  if (!message) return false;
  return RATE_LIMIT_PATTERNS.some((re) => re.test(message));
}

/**
 * Matches non-retryable WAF / 403 block messages (e.g. sidecar's
 * `"JavDB returned 403 / challenge"` forwarded by Rust `commands::fetch_javdb`).
 * Triggers AIMD concurrency halving + sibling cooldown without blindly retrying
 * the blocked URL.
 */
export function isCloudflareBlockError(message: string): boolean {
  if (!message) return false;
  return CLOUDFLARE_BLOCK_PATTERN.test(message);
}

/**
 * Extract a server-supplied Retry-After delay (in ms) from a sidecar network
 * error message such as `"HTTP 429 (Retry-After: 5s)"`. Clamped to
 * `MAX_RETRY_AFTER_MS`; returns `null` when absent or unparseable.
 */
export function parseRetryAfterMs(message: string): number | null {
  if (!message) return null;
  const match = RETRY_AFTER_PATTERN.exec(message);
  if (!match) return null;
  const secs = Number(match[1]);
  if (!Number.isFinite(secs) || secs < 0) return null;
  return Math.min(Math.round(secs * 1000), MAX_RETRY_AFTER_MS);
}

export type JitterFn = () => number;

/**
 * Non-cryptographic fractional value in [0, 1) sourced from Web Crypto.
 *
 * Sonar's S2245 ("weak cryptography") fires on every `Math.random()`
 * regardless of intent, so even though our use here is purely jitter
 * (anti-rate-limit pacing, not a security primitive) we go through
 * `crypto.getRandomValues`. All our deploy targets expose it:
 * Tauri WebView2, vitest's jsdom 22+, and Node 19+. Tests that need
 * deterministic values can inject `rng` into `randomDelayMs` instead
 * of mocking the global.
 */
function jitterFraction(): number {
  const buf = new Uint32Array(1);
  // globalThis.crypto is the W3C Web Crypto entrypoint; present in
  // browsers, WebView2, jsdom, and Node 19+.
  globalThis.crypto.getRandomValues(buf);
  // 2 ** 32 = upper bound of Uint32 range; divisor maps to [0, 1).
  return buf[0] / 2 ** 32;
}

/**
 * Random integer in [min, max] inclusive. Used for between-URL pacing
 * jitter — not crypto-sensitive, but bits come from Web Crypto so
 * Sonar's weak-crypto rule doesn't flag this path. Tests can pass a
 * deterministic `rng` (e.g. `() => 0`) without touching the global.
 */
export function randomDelayMs(
  min: number,
  max: number,
  rng: JitterFn = jitterFraction,
): number {
  if (max <= min) return min;
  return Math.floor(min + rng() * (max - min + 1));
}

export type SleepFn = (ms: number) => Promise<void>;

function createRealSleep(signal?: AbortSignal): SleepFn {
  return (ms: number) => {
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
  };
}

export interface ScrapeProgressEvent {
  /** 1-based position in the batch */
  index: number;
  /** Monotonic count of settled groups (1..total); defaults to `index` */
  done?: number;
  total: number;
  group: ScrapedGroup;
}

export interface ScrapeUiSnapshot {
  groups: ScrapedGroup[];
  scrapeProgress: { done: number; total: number };
}

export function applyScrapeProgressForRun(
  state: ScrapeUiSnapshot,
  ev: ScrapeProgressEvent,
  activeRunId: number,
  eventRunId: number,
): ScrapeUiSnapshot {
  if (activeRunId !== eventRunId) return state;
  const groups = state.groups.slice();
  groups[ev.index - 1] = ev.group;
  return {
    groups,
    scrapeProgress: { done: ev.done ?? ev.index, total: ev.total },
  };
}

export interface ScrapeOptions {
  /** Abort flag the caller can flip to stop after the in-flight request */
  signal?: AbortSignal;
  /** Sleep impl (overridable for tests) */
  sleep?: SleepFn;
  /** Pacing overrides (tests use 0/0) */
  delayRange?: [number, number];
  retryWaitRange?: [number, number];
  /** Invoke override (tests inject a fake) */
  fetcher?: (url: string, batchId: string) => Promise<FetchResult>;
  /** Max concurrent workers (defaults to 1 for sequential; set >= 2 for adaptive pool) */
  concurrency?: number;
  /** Max retries on rate-limit errors (defaults to 1) */
  maxRetries?: number;
  /** Consecutive 403 Cloudflare blocks before aborting remaining URLs (defaults to 3; 0 disables) */
  cfBlockTripThreshold?: number;
  /** Monotonic clock in ms (overridable for deterministic tests) */
  now?: () => number;
}

function clampRetryAfterMs(retryAfterMs: number | null): number | null {
  return retryAfterMs !== null && retryAfterMs > 0
    ? Math.min(retryAfterMs, MAX_RETRY_AFTER_MS)
    : null;
}

function applyRetryAfterFloor(
  baseWaitMs: number,
  explicitMs: number | null,
): number {
  return explicitMs !== null ? Math.max(baseWaitMs, explicitMs) : baseWaitMs;
}

// Production wrapper around Tauri invoke; unit tests always inject a fake fetcher.
/* c8 ignore next 2 */
const defaultFetcher = (url: string, batchId: string): Promise<FetchResult> =>
  invoke<FetchResult>(selectFetchCommand(url), { url, batchId });

// A sidecar lives exactly as long as this frontend session, so a monotonic
// process-local id is sufficient. All URLs and retries in one scrapeBatch call
// share the id; a later call gets a new one. The sidecar uses this to keep
// first-occurrence metadata within a visible batch without pinning metadata
// from a web group that startScrape has already replaced.
let nextScrapeBatchId = 0;

const JAVDB_ALLOWED_HOST = "javdb.com";
export const SEHUATANG_ALLOWED_HOST = "sehuatang.org";

function hasControlCharsOrBackslash(s: string): boolean {
  for (let i = 0; i < s.length; i++) {
    const code = s.charCodeAt(i);
    if (code < 0x20 || code === 0x7f || code === 0x5c) {
      return true;
    }
  }
  return false;
}

function isAllowedHttpsHostUrl(candidate: string, allowedHost: string): boolean {
  if (typeof candidate !== "string" || candidate.length === 0) return false;
  if (hasControlCharsOrBackslash(candidate)) return false;
  if (!/^https:\/\//i.test(candidate)) return false;
  try {
    const parsed = new URL(candidate);
    if (parsed.protocol !== "https:") return false;
    if (parsed.username !== "" || parsed.password !== "") return false;
    const host = parsed.hostname.toLowerCase();
    return host === allowedHost || host.endsWith("." + allowedHost);
  } catch {
    return false;
  }
}

export function isAllowedJavdbUrl(candidate: string): boolean {
  return isAllowedHttpsHostUrl(candidate, JAVDB_ALLOWED_HOST);
}

export function isAllowedSehuatangUrl(candidate: string): boolean {
  return isAllowedHttpsHostUrl(candidate, SEHUATANG_ALLOWED_HOST);
}

export function isAllowedScrapeUrl(candidate: string): boolean {
  return isAllowedJavdbUrl(candidate) || isAllowedSehuatangUrl(candidate);
}

export function selectFetchCommand(url: string): "fetch_javdb" | "fetch_sehuatang" {
  return isAllowedSehuatangUrl(url) ? "fetch_sehuatang" : "fetch_javdb";
}

function parseBatchWithFilter(
  raw: string,
  predicate: (line: string) => boolean,
): string[] {
  if (!raw) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    if (!predicate(trimmed)) continue;
    if (seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
  }
  return out;
}

/**
 * Normalize whatever the user pasted into the textarea into a deduped,
 * trimmed list of HTTPS `javdb.com` (`*.javdb.com`) or `sehuatang.org`
 * (`*.sehuatang.org`) URL strings.
 * Empty lines, comment lines (`#`), non-HTTPS lines, and non-allowlisted
 * domains are dropped before reaching the concurrency queue or sidecar.
 */
export function parseUrlBatch(raw: string): string[] {
  return parseBatchWithFilter(raw, isAllowedScrapeUrl);
}

/**
 * Parse a "paste magnets directly" textarea into a deduped list of magnet
 * URIs. Strips inline whitespace, drops blank/comment lines, rejects
 * anything that doesn't start with `magnet:`. Sidecar dedupes again on
 * its side; this dedupe is mainly UX (the user sees fewer rows).
 */
export function parseMagnetBatch(raw: string): string[] {
  return parseBatchWithFilter(raw, (line) => /^magnet:/i.test(line));
}

interface ResolvedScrapeOptions {
  sleep: SleepFn;
  fetcher: (url: string, batchId: string) => Promise<FetchResult>;
  batchId: string;
  delayRange: [number, number];
  retryWaitRange: [number, number];
  concurrency: number;
  maxRetries: number;
  cfBlockTripThreshold: number;
  now: () => number;
  signal?: AbortSignal;
}

const defaultNow = (): number =>
  typeof globalThis.performance?.now === "function"
    ? globalThis.performance.now()
    : Date.now();

function resolveScrapeOptions(
  opts: ScrapeOptions,
  sleepSignal?: AbortSignal,
): ResolvedScrapeOptions {
  return {
    sleep: opts.sleep ?? createRealSleep(sleepSignal ?? opts.signal),
    fetcher: opts.fetcher ?? defaultFetcher,
    batchId: `scrape-${++nextScrapeBatchId}`,
    delayRange: opts.delayRange ?? [DELAY_MIN_MS, DELAY_MAX_MS],
    retryWaitRange: opts.retryWaitRange ?? [RETRY_WAIT_MIN_MS, RETRY_WAIT_MAX_MS],
    concurrency: Math.max(1, Math.floor(opts.concurrency ?? 1)),
    maxRetries: Math.max(0, Math.floor(opts.maxRetries ?? 1)),
    cfBlockTripThreshold: Math.max(
      0,
      Math.floor(opts.cfBlockTripThreshold ?? DEFAULT_CF_BLOCK_TRIP_THRESHOLD),
    ),
    now: opts.now ?? defaultNow,
    signal: opts.signal,
  };
}

/**
 * Tracks consecutive HTTP 403 Cloudflare blocks across a batch and trips a
 * circuit breaker once the threshold is reached (e.g. expired cf_clearance),
 * preventing workers from hammering Cloudflare with the remaining URLs.
 * Any successful 200 response resets the streak to 0.
 */
class CloudflareCircuitBreaker {
  private consecutiveBlocks = 0;
  private tripped = false;

  constructor(
    private readonly threshold: number,
    private readonly onTrip?: () => void,
  ) {}

  get isTripped(): boolean {
    return this.tripped;
  }

  recordSuccess(): void {
    this.consecutiveBlocks = 0;
  }

  recordCloudflareBlock(): boolean {
    if (this.threshold <= 0) return false;
    this.consecutiveBlocks += 1;
    if (!this.tripped && this.consecutiveBlocks >= this.threshold) {
      this.tripped = true;
      this.onTrip?.();
    }
    return this.tripped;
  }
}

/**
 * AIMD adaptive concurrency + global cooldown controller for high-concurrency
 * scraping. Halves concurrency once per flight epoch and pauses all sibling
 * workers when any worker hits 403/429/503/Cloudflare; honors server
 * Retry-After headers; additively recovers concurrency after sustained clean
 * 200 responses.
 */
class AdaptiveConcurrencyGate {
  private readonly maxLimit: number;
  private activeLimit: number;
  private inFlight = 0;
  private pendingWakeups = 0;
  private cleanStreak = 0;
  private throttleStreak = 0;
  private throttleEpoch = 0;
  private staggerScale = 1;
  private cooldownUntil = 0;
  private nextLaunchAt = 0;
  private readonly waiters: Array<() => void> = [];

  constructor(
    maxLimit: number,
    private readonly resolved: ResolvedScrapeOptions,
    private readonly breaker: CloudflareCircuitBreaker,
  ) {
    this.maxLimit = Math.max(1, maxLimit);
    this.activeLimit = this.maxLimit;
  }

  private effectiveDelayRange(): [number, number] {
    const [baseMin, baseMax] = this.resolved.delayRange;
    if (baseMax <= 0) return [0, 0];
    if (this.staggerScale < 1) {
      const floorMin = Math.min(baseMin, 10);
      const floorMax = Math.min(baseMax, 30);
      return [
        Math.max(floorMin, Math.round(baseMin * this.staggerScale)),
        Math.max(floorMax, Math.round(baseMax * this.staggerScale)),
      ];
    }
    return [
      Math.round(baseMin * this.staggerScale),
      Math.min(baseMax * 4, Math.round(baseMax * this.staggerScale)),
    ];
  }

  private wakeWaiters(): void {
    let available = this.activeLimit - this.inFlight - this.pendingWakeups;
    while (available > 0 && this.waiters.length > 0) {
      const next = this.waiters.shift();
      if (!next) break;
      this.pendingWakeups += 1;
      available -= 1;
      next();
    }
  }

  async acquire(): Promise<{ acquired: boolean; tripped: boolean; epoch: number }> {
    while (true) {
      if (this.resolved.signal?.aborted) {
        return { acquired: false, tripped: false, epoch: this.throttleEpoch };
      }
      if (this.breaker.isTripped) {
        return { acquired: false, tripped: true, epoch: this.throttleEpoch };
      }

      if (this.inFlight >= this.activeLimit) {
        await new Promise<void>((resolve) => {
          this.waiters.push(resolve);
        });
        if (this.pendingWakeups > 0) {
          this.pendingWakeups -= 1;
        }
        continue;
      }

      const now = this.resolved.now();
      const waitUntil = Math.max(this.cooldownUntil, this.nextLaunchAt);
      if (waitUntil > now) {
        await this.resolved.sleep(waitUntil - now);
        continue;
      }

      this.inFlight += 1;
      const stagger = randomDelayMs(...this.effectiveDelayRange());
      if (stagger > 0) {
        this.nextLaunchAt = this.resolved.now() + stagger;
      }
      return { acquired: true, tripped: false, epoch: this.throttleEpoch };
    }
  }

  release(): void {
    if (this.inFlight > 0) {
      this.inFlight -= 1;
    }
    this.wakeWaiters();
  }

  recordSuccess(): void {
    this.throttleStreak = 0;
    this.cleanStreak += 1;
    if (this.cleanStreak >= this.activeLimit) {
      this.cleanStreak = 0;
      this.staggerScale = Math.max(0.125, this.staggerScale * 0.5);
      if (this.activeLimit < this.maxLimit) {
        this.activeLimit += 1;
        this.wakeWaiters();
      }
    }
  }

  recordThrottle(epoch: number, retryAfterMs: number | null = null): number {
    const now = this.resolved.now();
    const explicitMs = clampRetryAfterMs(retryAfterMs);
    // Coalesce simultaneous failures from the same flight epoch so a single
    // burst of 429/403 responses halves concurrency and bumps streak once,
    // while still allowing a sibling's larger Retry-After to extend cooldown.
    if (epoch < this.throttleEpoch) {
      const priorRemaining = this.cooldownUntil - now;
      if (priorRemaining > 0) {
        if (explicitMs !== null) {
          this.cooldownUntil = Math.max(this.cooldownUntil, now + explicitMs);
        }
        return this.cooldownUntil - now;
      }
      // Previous cooldown already expired while this same-epoch request was
      // still in flight; enforce at least retryWaitRange (or larger Retry-After)
      // rather than returning 0ms or a sub-floor Retry-After.
      const fallback = randomDelayMs(...this.resolved.retryWaitRange);
      const lateWaitMs = applyRetryAfterFloor(fallback, explicitMs);
      if (lateWaitMs > 0) {
        this.cooldownUntil = Math.max(this.cooldownUntil, now + lateWaitMs);
      }
      return lateWaitMs;
    }
    this.throttleEpoch += 1;
    this.cleanStreak = 0;
    this.throttleStreak += 1;
    this.staggerScale = Math.min(4, Math.max(2, this.staggerScale * 2));
    this.activeLimit = Math.max(1, Math.floor(this.activeLimit / 2));
    const base = randomDelayMs(...this.resolved.retryWaitRange);
    const mult = Math.min(4, 2 ** (this.throttleStreak - 1));
    const cap = this.resolved.retryWaitRange[1] * 4;
    const backoffMs = Math.min(base * mult, cap);
    // Honor server Retry-After when longer than our backoff, without letting a
    // tiny/clock-skewed Retry-After undercut the anti-blocking floor.
    const waitMs = applyRetryAfterFloor(backoffMs, explicitMs);
    if (waitMs > 0) {
      this.cooldownUntil = Math.max(this.cooldownUntil, now + waitMs);
    }
    return waitMs;
  }

  abortAllWaiters(): void {
    while (this.waiters.length > 0) {
      const next = this.waiters.shift();
      if (!next) break;
      this.pendingWakeups += 1;
      next();
    }
  }
}

/**
 * Try a single URL with retries after rate-limit errors.
 * Mutates `group` in place to record the outcome (status/result/error).
 */
async function fetchGroupWithRetry(
  group: ScrapedGroup,
  resolved: ResolvedScrapeOptions,
  breaker: CloudflareCircuitBreaker,
  gate?: AdaptiveConcurrencyGate,
): Promise<boolean> {
  for (let attempt = 0; attempt <= resolved.maxRetries; attempt++) {
    let holdingSlot = false;
    let launchEpoch = 0;
    if (gate) {
      const slot = await gate.acquire();
      if (!slot.acquired) {
        if (slot.tripped && !resolved.signal?.aborted) {
          group.result = null;
          group.status = "error";
          group.error = CLOUDFLARE_CIRCUIT_BREAKER_MESSAGE;
          return true;
        }
        group.result = null;
        group.status = "pending";
        group.error = null;
        return false;
      }
      holdingSlot = true;
      launchEpoch = slot.epoch;
    }
    try {
      group.result = await resolved.fetcher(group.url, resolved.batchId);
      if (resolved.signal?.aborted) {
        group.result = null;
        group.status = "pending";
        group.error = null;
        return false;
      }
      breaker.recordSuccess();
      gate?.recordSuccess();
      group.status = "ok";
      group.error = null;
      return true;
    } catch (e) {
      if (resolved.signal?.aborted) {
        group.status = "pending";
        group.error = null;
        return false;
      }
      const message = errText(e);
      const rateLimited = isRateLimitError(message);
      const cfBlocked = isCloudflareBlockError(message);
      const retryAfterMs = parseRetryAfterMs(message);
      if (cfBlocked) {
        breaker.recordCloudflareBlock();
      }
      const throttled = rateLimited || cfBlocked;
      const waitMs = throttled && gate ? gate.recordThrottle(launchEpoch, retryAfterMs) : null;
      const canRetry =
        attempt < resolved.maxRetries &&
        rateLimited &&
        !cfBlocked &&
        !breaker.isTripped &&
        !resolved.signal?.aborted;
      if (!canRetry) {
        group.error = message;
        group.status = "error";
        return true;
      }
      // Release slot BEFORE sleeping so adaptive concurrency doesn't deadlock
      // while cooling down.
      if (holdingSlot && gate) {
        holdingSlot = false;
        gate.release();
      }
      const backoff =
        waitMs ??
        applyRetryAfterFloor(
          randomDelayMs(...resolved.retryWaitRange),
          clampRetryAfterMs(retryAfterMs),
        );
      await resolved.sleep(backoff);
      if (resolved.signal?.aborted) {
        group.status = "pending";
        group.error = null;
        return false;
      }
      if (breaker.isTripped) {
        group.error = CLOUDFLARE_CIRCUIT_BREAKER_MESSAGE;
        group.status = "error";
        return true;
      }
    } finally {
      if (holdingSlot && gate) {
        holdingSlot = false;
        gate.release();
      }
    }
  }
  return true;
}

/**
 * Run the batch. `onProgress` fires after every group settles (ok or error).
 * Returns the final array of groups in the order URLs were submitted.
 */
export async function scrapeBatch(
  urls: string[],
  onProgress: (ev: ScrapeProgressEvent) => void,
  opts: ScrapeOptions = {},
): Promise<ScrapedGroup[]> {
  // Linked sleep abort controller lets real setTimeout sleeps wake immediately
  // on EITHER user cancellation OR Cloudflare circuit-breaker tripping, while
  // keeping user abort semantics (`opts.signal?.aborted`) distinct.
  const sleepAbort = opts.sleep ? undefined : new AbortController();
  const onUserAbortForSleep = () => sleepAbort?.abort();
  if (sleepAbort && opts.signal) {
    if (opts.signal.aborted) {
      sleepAbort.abort();
    } else {
      opts.signal.addEventListener("abort", onUserAbortForSleep, { once: true });
    }
  }

  const resolved = resolveScrapeOptions(opts, sleepAbort?.signal);
  let gate: AdaptiveConcurrencyGate | undefined;
  const breaker = new CloudflareCircuitBreaker(resolved.cfBlockTripThreshold, () => {
    sleepAbort?.abort();
    gate?.abortAllWaiters();
  });

  const groups: ScrapedGroup[] = urls.map((url) => ({
    url,
    status: "pending",
    result: null,
    error: null,
    finished_at: null,
  }));

  try {
    if (resolved.concurrency <= 1 || groups.length <= 1) {
      for (let i = 0; i < groups.length; i++) {
        if (resolved.signal?.aborted) break;

        const group = groups[i];
        if (breaker.isTripped) {
          group.status = "error";
          group.error = CLOUDFLARE_CIRCUIT_BREAKER_MESSAGE;
          group.finished_at = new Date().toISOString();
          onProgress({ index: i + 1, done: i + 1, total: groups.length, group });
          continue;
        }

        if (i > 0) {
          await resolved.sleep(randomDelayMs(...resolved.delayRange));
          if (resolved.signal?.aborted) break;
        }

        const settled = await fetchGroupWithRetry(group, resolved, breaker);
        if (!settled) break;
        group.finished_at = new Date().toISOString();
        onProgress({ index: i + 1, done: i + 1, total: groups.length, group });
      }
      return groups;
    }

    const workerCount = Math.min(resolved.concurrency, groups.length);
    gate = new AdaptiveConcurrencyGate(workerCount, resolved, breaker);
    const onAbort = () => gate?.abortAllWaiters();
    resolved.signal?.addEventListener("abort", onAbort, { once: true });

    let nextIndex = 0;
    let completedCount = 0;

    try {
      const workers = Array.from({ length: workerCount }, async () => {
        while (nextIndex < groups.length) {
          if (resolved.signal?.aborted || breaker.isTripped) break;
          const i = nextIndex++;
          const group = groups[i];
          const settled = await fetchGroupWithRetry(group, resolved, breaker, gate);
          if (!settled) break;
          group.finished_at = new Date().toISOString();
          completedCount += 1;
          onProgress({
            index: i + 1,
            done: completedCount,
            total: groups.length,
            group,
          });
        }
      });
      await Promise.all(workers);

      if (breaker.isTripped && !resolved.signal?.aborted) {
        for (let i = 0; i < groups.length; i++) {
          const group = groups[i];
          if (group.status !== "pending") continue;
          group.status = "error";
          group.error = CLOUDFLARE_CIRCUIT_BREAKER_MESSAGE;
          group.finished_at = new Date().toISOString();
          completedCount += 1;
          onProgress({
            index: i + 1,
            done: completedCount,
            total: groups.length,
            group,
          });
        }
      }
    } finally {
      resolved.signal?.removeEventListener("abort", onAbort);
    }

    return groups;
  } finally {
    if (sleepAbort && opts.signal) {
      opts.signal.removeEventListener("abort", onUserAbortForSleep);
    }
  }
}
