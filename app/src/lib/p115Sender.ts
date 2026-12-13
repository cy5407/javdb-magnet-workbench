// Batch driver for 115 Cloud Offline (ed2k://) submission.
//
// Strictly sequential (concurrency = 1), chunked to <= 20 handles per RPC
// (`MAX_P115_BATCH_SIZE`), with 2000–3500 ms random jitter between adjacent
// chunks, AbortSignal cancellation, and immediate 0-retry circuit-breaking on
// pure error codes or `batch.circuit_break != null`.

import { invoke } from "@tauri-apps/api/core";
import { errText } from "./errText";
import type {
  P115AddOfflineResult,
  P115CircuitBreakCode,
  P115OfflineItemResult,
} from "./types";

export const MAX_P115_BATCH_SIZE = 20;
export const MAX_P115_FRONTEND_BATCH = 200;
export const P115_CHUNK_DELAY_MIN_MS = 2000;
export const P115_CHUNK_DELAY_MAX_MS = 3500;

export const P115_CIRCUIT_BREAK_CODES: readonly P115CircuitBreakCode[] = [
  "p115_auth_expired",
  "p115_captcha_required",
  "p115_rate_limited",
  "p115_quota_exceeded",
] as const;

export function isP115CircuitBreakCode(code: string): code is P115CircuitBreakCode {
  return (
    code === "p115_auth_expired" ||
    code === "p115_captcha_required" ||
    code === "p115_rate_limited" ||
    code === "p115_quota_exceeded"
  );
}

export interface P115BatchProgressEvent {
  chunkIndex: number;
  chunkTotal: number;
  processedCount: number;
  totalCount: number;
  chunkResults: P115OfflineItemResult[];
  unknownHandles: string[];
  circuitBreak: P115CircuitBreakCode | null;
  errorCode: string | null;
}

export interface P115BatchSummary {
  results: P115OfflineItemResult[];
  unknownHandles: string[];
  remainingHandles: string[];
  circuitBreak: P115CircuitBreakCode | null;
  errorCode: string | null;
  aborted: boolean;
}

export interface P115SendBatchOptions {
  wpPathId?: string;
  signal?: AbortSignal;
  fetcher?: (handleIds: string[], wpPathId?: string) => Promise<P115AddOfflineResult>;
  sleep?: (ms: number, signal?: AbortSignal) => Promise<void>;
  random?: () => number;
}

const defaultFetcher = (
  handleIds: string[],
  wpPathId?: string,
): Promise<P115AddOfflineResult> =>
  invoke<P115AddOfflineResult>(
    "p115_add_offline",
    wpPathId !== undefined ? { handleIds, wpPathId } : { handleIds },
  );

function defaultSleep(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) return Promise.resolve();
  return new Promise((resolve) => {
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

function nextJitterMs(random: () => number): number {
  const r = Math.min(1, Math.max(0, random()));
  const span = P115_CHUNK_DELAY_MAX_MS - P115_CHUNK_DELAY_MIN_MS;
  return P115_CHUNK_DELAY_MIN_MS + Math.floor(r * (span + 1));
}

export async function sendP115OfflineBatch(
  handleIds: string[],
  onProgress: (ev: P115BatchProgressEvent) => void,
  opts: P115SendBatchOptions = {},
): Promise<P115BatchSummary> {
  const fetcher = opts.fetcher ?? defaultFetcher;
  const sleep = opts.sleep ?? defaultSleep;
  const random = opts.random ?? Math.random;
  const signal = opts.signal;

  const chunks: string[][] = [];
  for (let i = 0; i < handleIds.length; i += MAX_P115_BATCH_SIZE) {
    chunks.push(handleIds.slice(i, i + MAX_P115_BATCH_SIZE));
  }

  const results: P115OfflineItemResult[] = [];
  const unknownHandles: string[] = [];
  let remainingHandles: string[] = [];
  let circuitBreak: P115CircuitBreakCode | null = null;
  let errorCode: string | null = null;
  let aborted = false;
  let processedCount = 0;

  for (let idx = 0; idx < chunks.length; idx++) {
    if (signal?.aborted) {
      aborted = true;
      remainingHandles = chunks.slice(idx).flat();
      break;
    }

    const chunk = chunks[idx];
    try {
      const resp = await fetcher(chunk, opts.wpPathId);
      results.push(...resp.results);
      unknownHandles.push(...resp.unknown_handles);
      processedCount += chunk.length;

      const cb =
        resp.circuit_break !== null && isP115CircuitBreakCode(resp.circuit_break)
          ? resp.circuit_break
          : null;

      onProgress({
        chunkIndex: idx + 1,
        chunkTotal: chunks.length,
        processedCount,
        totalCount: handleIds.length,
        chunkResults: resp.results,
        unknownHandles: resp.unknown_handles,
        circuitBreak: cb,
        errorCode: null,
      });

      if (cb !== null) {
        circuitBreak = cb;
        remainingHandles = chunks.slice(idx + 1).flat();
        break;
      }
    } catch (e) {
      const code = errText(e);
      if (isP115CircuitBreakCode(code)) {
        circuitBreak = code;
        remainingHandles = chunks.slice(idx).flat();
        onProgress({
          chunkIndex: idx + 1,
          chunkTotal: chunks.length,
          processedCount,
          totalCount: handleIds.length,
          chunkResults: [],
          unknownHandles: [],
          circuitBreak: code,
          errorCode: code,
        });
        break;
      }

      errorCode = code;
      if (code === "p115_not_logged_in") {
        remainingHandles = chunks.slice(idx).flat();
        onProgress({
          chunkIndex: idx + 1,
          chunkTotal: chunks.length,
          processedCount,
          totalCount: handleIds.length,
          chunkResults: [],
          unknownHandles: [],
          circuitBreak: null,
          errorCode: code,
        });
        break;
      }

      const failedItems: P115OfflineItemResult[] = chunk.map((handle_id) => ({
        handle_id,
        status: "failed",
        info_hash: "",
        errcode: -1,
        message: code,
      }));
      results.push(...failedItems);
      processedCount += chunk.length;
      onProgress({
        chunkIndex: idx + 1,
        chunkTotal: chunks.length,
        processedCount,
        totalCount: handleIds.length,
        chunkResults: failedItems,
        unknownHandles: [],
        circuitBreak: null,
        errorCode: code,
      });
    }

    if (idx < chunks.length - 1) {
      if (signal?.aborted) {
        aborted = true;
        remainingHandles = chunks.slice(idx + 1).flat();
        break;
      }
      await sleep(nextJitterMs(random), signal);
      if (signal?.aborted) {
        aborted = true;
        remainingHandles = chunks.slice(idx + 1).flat();
        break;
      }
    }
  }

  return {
    results,
    unknownHandles,
    remainingHandles,
    circuitBreak,
    errorCode,
    aborted,
  };
}

export function p115ErrorMessage(code: string): string {
  switch (code) {
    case "p115_not_logged_in":
      return "尚未登入 115 帳號，請先至設定頁掃描 QR Code 登入";
    case "p115_cookies_invalid":
      return "115 登入憑證格式無效，請重新掃描 QR Code";
    case "p115_qr_expired":
      return "QR Code 已過期，請重新產生";
    case "p115_auth_expired":
      return "115 登入已失效（可能遭同端互踢或過期），請重新掃描 QR Code；若與其他工具衝突請更換終端槽位";
    case "p115_captcha_required":
      return "115 觸發安全驗證（911），已中止批次；請先至 115 官網或 App 完成驗證後再續送";
    case "p115_rate_limited":
      return "115 速率限制，已中止批次，建議冷卻後再手動續送";
    case "p115_quota_exceeded":
      return "115 離線配額或網盤空間不足，已中止批次";
    case "p115_invalid_request":
      return "115 拒絕此請求（簽名失效或連結無效）";
    case "p115_network":
      return "115 網路連線失敗或逾時，請稍後重試";
    case "p115_upstream_error":
      return "115 上游服務回傳非預期錯誤";
    case "bad_request":
      return "請求參數無效";
    case "internal":
      return "sidecar 內部錯誤";
    default:
      return `（其他錯誤：${code}）`;
  }
}
