import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import type { Page } from "@playwright/test";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

export const APP_DIR = path.resolve(__dirname, "..", "..");
export const REPO_ROOT = path.resolve(APP_DIR, "..");
export const PYTHON_EXE =
  process.platform === "win32"
    ? path.join(REPO_ROOT, ".venv", "Scripts", "python.exe")
    : path.join(REPO_ROOT, ".venv", "bin", "python");
export const MOCK_UPSTREAM_SCRIPT = path.join(REPO_ROOT, "tests", "e2e", "mock_upstream.py");
export const SIDECAR_SCRIPT = path.join(REPO_ROOT, "sidecar", "sidecar.py");
export const BRIDGE_EXE = path.join(
  APP_DIR,
  "src-tauri",
  "target",
  "debug",
  "examples",
  process.platform === "win32" ? "e2e_bridge.exe" : "e2e_bridge",
);
export const VITE_BIN = path.join(APP_DIR, "node_modules", "vite", "bin", "vite.js");

// Allowlisted synthetic fixtures from scripts/release-scan-allowlist.txt
export const ALLOWLISTED_MAGNET_1 =
  "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=SNOS-192";
export const ALLOWLISTED_MAGNET_2 =
  "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&dn=SNOS-192";
export const ALLOWLISTED_MAGNET_3 =
  "magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb&dn=SNOS-193";
export const ALLOWLISTED_MAGNET_4 =
  "magnet:?xt=urn:btih:cccccccccccccccccccccccccccccccccccccccc&dn=SNOS-194";
export const ALLOWLISTED_JDB_COOKIES =
  "_jdb_session=e2e_jdb_session; cf_clearance=e2e_cf_clearance";
// Pure ASCII alphanumeric synthetic token (passes secret_store::is_valid_rd_token, no "Bearer " prefix).
export const SYNTHETIC_RD_TOKEN = "e2eRdToken123456";
export const SYNTHETIC_P115_COOKIES =
  "UID=12345678_A1_1700000000; CID=e2e_cid_12345; SEID=e2e_seid_12345; KID=e2e_kid_12345";
export const SYNTHETIC_P115_COOKIES_WITH_PREFIX =
  "Cookie: UID=12345678_A1_1700000000; CID=e2e_cid_12345; SEID=e2e_seid_12345; KID=e2e_kid_12345; EXTRA=strip_me; FOO=bar";

export function makeEd2k(name: string, sizeBytes: number, seq: number): string {
  const md4 = seq.toString(16).padStart(32, "0");
  return `ed2k://|file|${name}|${sizeBytes}|${md4}|/`;
}

export async function findFreePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const addr = srv.address();
      if (!addr || typeof addr === "string") {
        srv.close(() => reject(new Error("failed to resolve ephemeral port")));
        return;
      }
      const { port } = addr;
      srv.close((err) => (err ? reject(err) : resolve(port)));
    });
  });
}

function killProcessTree(proc: ChildProcess | null | undefined): void {
  if (!proc || proc.pid === undefined || proc.exitCode !== null) return;
  try {
    if (process.platform === "win32") {
      execFileSync("taskkill", ["/T", "/F", "/PID", String(proc.pid)], {
        stdio: "ignore",
      });
    } else {
      proc.kill("SIGKILL");
    }
  } catch {
    // Process may have already exited.
  }
}

async function waitForProcessExit(proc: ChildProcess, timeoutMs: number): Promise<boolean> {
  if (proc.exitCode !== null) return true;
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      proc.off("exit", onExit);
      resolve(proc.exitCode !== null);
    }, timeoutMs);
    const onExit = () => {
      clearTimeout(timer);
      resolve(true);
    };
    proc.once("exit", onExit);
  });
}

async function waitForReadyMarker<T>(
  proc: ChildProcess,
  marker: string,
  label: string,
  timeoutMs = 15_000,
): Promise<T> {
  return new Promise((resolve, reject) => {
    let stdoutBuf = "";
    let stderrBuf = "";
    let settled = false;

    const cleanup = () => {
      clearTimeout(timer);
      proc.stdout?.off("data", onStdout);
      proc.stderr?.off("data", onStderr);
      proc.off("exit", onExit);
      proc.off("error", onError);
    };

    const fail = (err: Error) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(err);
    };

    const timer = setTimeout(() => {
      fail(
        new Error(
          `${label} timed out waiting for ${marker}. stdout=${stdoutBuf.trim()} stderr=${stderrBuf.trim()}`,
        ),
      );
    }, timeoutMs);

    const onStdout = (chunk: Buffer | string) => {
      stdoutBuf += chunk.toString();
      const lines = stdoutBuf.split(/\r?\n/);
      stdoutBuf = lines.pop() ?? "";
      for (const line of lines) {
        const trimmed = line.trim();
        if (trimmed.startsWith(marker)) {
          const jsonPart = trimmed.slice(marker.length).trim();
          try {
            const parsed = JSON.parse(jsonPart) as T;
            settled = true;
            cleanup();
            resolve(parsed);
            return;
          } catch (e) {
            fail(new Error(`${label} invalid ready JSON: ${trimmed} (${String(e)})`));
            return;
          }
        }
      }
    };

    const onStderr = (chunk: Buffer | string) => {
      stderrBuf += chunk.toString();
    };

    const onExit = (code: number | null, signal: NodeJS.Signals | null) => {
      fail(
        new Error(
          `${label} exited early (code=${code}, signal=${signal}). stderr=${stderrBuf.trim()}`,
        ),
      );
    };

    const onError = (err: Error) => {
      fail(new Error(`${label} spawn error: ${err.message}`));
    };

    proc.stdout?.on("data", onStdout);
    proc.stderr?.on("data", onStderr);
    proc.once("exit", onExit);
    proc.once("error", onError);
  });
}

export interface ViteServer {
  baseUrl: string;
  port: number;
  stop: () => Promise<void>;
}

export async function startViteServer(): Promise<ViteServer> {
  if (!fs.existsSync(VITE_BIN)) {
    throw new Error(`Vite CLI not found at ${VITE_BIN}. Run npm install in app/ first.`);
  }
  const port = await findFreePort();
  const baseUrl = `http://127.0.0.1:${port}`;
  const proc = spawn(
    process.execPath,
    [VITE_BIN, "--port", String(port), "--strictPort", "--host", "127.0.0.1"],
    {
      cwd: APP_DIR,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    },
  );

  let stderrBuf = "";
  proc.stderr?.on("data", (d) => {
    stderrBuf += d.toString();
  });

  const deadline = Date.now() + 20_000;
  let ready = false;
  while (Date.now() < deadline) {
    if (proc.exitCode !== null) {
      throw new Error(`Vite exited early with code ${proc.exitCode}: ${stderrBuf}`);
    }
    try {
      const resp = await fetch(baseUrl);
      if (resp.ok) {
        ready = true;
        break;
      }
    } catch {
      // Wait for Vite to start listening.
    }
    await new Promise((r) => setTimeout(r, 150));
  }
  if (!ready) {
    killProcessTree(proc);
    throw new Error(`Vite failed to respond on ${baseUrl}: ${stderrBuf}`);
  }

  return {
    baseUrl,
    port,
    stop: async () => {
      if (proc.exitCode === null) {
        proc.kill("SIGTERM");
        const exited = await waitForProcessExit(proc, 2_000);
        if (!exited) {
          killProcessTree(proc);
        }
      }
    },
  };
}

export interface MockRequestRecord {
  method: string;
  path: string;
  raw_path: string;
  query: Record<string, string[]>;
  headers: Record<string, string>;
  body_text: string;
  form: Record<string, string[]>;
  json: unknown;
}

export interface ClipboardSnapshot {
  text: string;
  history: string[];
}

export interface OpenedRecord {
  kind: string;
  target: string;
  with?: string;
}

export class E2EHarness {
  readonly viteUrl: string;
  readonly mockPort: number;
  readonly mockBaseUrl: string;
  readonly tempDir: string;
  readonly keyringService: string;

  bridgePort: number;
  bridgeBaseUrl: string;

  private mockProc: ChildProcess;
  private bridgeProc: ChildProcess;
  private ownedVite: ViteServer | null;
  private tornDown = false;

  private constructor(opts: {
    viteUrl: string;
    ownedVite: ViteServer | null;
    mockPort: number;
    mockProc: ChildProcess;
    bridgePort: number;
    bridgeProc: ChildProcess;
    tempDir: string;
    keyringService: string;
  }) {
    this.viteUrl = opts.viteUrl;
    this.ownedVite = opts.ownedVite;
    this.mockPort = opts.mockPort;
    this.mockBaseUrl = `http://127.0.0.1:${opts.mockPort}`;
    this.mockProc = opts.mockProc;
    this.bridgePort = opts.bridgePort;
    this.bridgeBaseUrl = `http://127.0.0.1:${opts.bridgePort}`;
    this.bridgeProc = opts.bridgeProc;
    this.tempDir = opts.tempDir;
    this.keyringService = opts.keyringService;
  }

  static async start(opts?: { viteUrl?: string }): Promise<E2EHarness> {
    if (!fs.existsSync(BRIDGE_EXE)) {
      throw new Error(
        `e2e_bridge binary missing at ${BRIDGE_EXE}. Build it with: cd app && npm run build && cd src-tauri && $env:TAURI_CONFIG='{"bundle":{"externalBin":[]}}' && cargo build --example e2e_bridge`,
      );
    }
    if (!fs.existsSync(PYTHON_EXE)) {
      throw new Error(`Python venv executable missing at ${PYTHON_EXE}`);
    }

    let ownedVite: ViteServer | null = null;
    const viteUrl = opts?.viteUrl ?? (ownedVite = await startViteServer()).baseUrl;

    let mockProc: ChildProcess | null = null;
    let bridgeProc: ChildProcess | null = null;
    const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "javdb-e2e-"));
    const keyringService = `JavDBMagnet-E2E-${process.pid}-${Date.now()}-${Math.random()
      .toString(36)
      .slice(2, 8)}`;

    try {
      mockProc = spawn(PYTHON_EXE, ["-u", MOCK_UPSTREAM_SCRIPT, "--host", "127.0.0.1", "--port", "0"], {
        cwd: REPO_ROOT,
        stdio: ["ignore", "pipe", "pipe"],
        windowsHide: true,
      });
      const mockReady = await waitForReadyMarker<{ port: number }>(
        mockProc,
        "MOCK_SERVER_READY",
        "mock_upstream",
      );
      const mockBaseUrl = `http://127.0.0.1:${mockReady.port}`;

      const spawned = await spawnBridgeProcess({
        tempDir,
        keyringService,
        mockBaseUrl,
      });
      bridgeProc = spawned.proc;

      return new E2EHarness({
        viteUrl,
        ownedVite,
        mockPort: mockReady.port,
        mockProc,
        bridgePort: spawned.port,
        bridgeProc,
        tempDir,
        keyringService,
      });
    } catch (err) {
      killProcessTree(bridgeProc);
      killProcessTree(mockProc);
      if (ownedVite) {
        await ownedVite.stop().catch(() => {});
      }
      try {
        fs.rmSync(tempDir, { recursive: true, force: true });
      } catch {
        // ignore cleanup error on failed start
      }
      throw err;
    }
  }

  async attachToPage(page: Page): Promise<void> {
    const bridgeBaseUrl = this.bridgeBaseUrl;
    await page.addInitScript(
      ({ bridgeUrl }) => {
        const callbacks = new Map<number, (payload: unknown) => void>();
        let nextCallbackId = 1;

        (window as unknown as { __TAURI_INTERNALS__: unknown }).__TAURI_INTERNALS__ = {
          metadata: {
            currentWindow: { label: "main" },
            currentWebview: { windowLabel: "main", label: "main" },
          },
          transformCallback(callback?: (payload: unknown) => void, once = false) {
            const id = nextCallbackId++;
            if (typeof callback === "function") {
              callbacks.set(id, (payload: unknown) => {
                if (once) callbacks.delete(id);
                callback(payload);
              });
            }
            return id;
          },
          unregisterCallback(id: number) {
            callbacks.delete(id);
          },
          convertFileSrc(filePath: string, protocol = "asset") {
            return `${protocol}://localhost/${encodeURIComponent(filePath)}`;
          },
          async invoke(cmd: string, args: Record<string, unknown> = {}) {
            const resp = await fetch(`${bridgeUrl}/invoke`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ cmd, args: args ?? {} }),
            });
            const data = (await resp.json()) as {
              ok: boolean;
              data?: unknown;
              error?: string;
            };
            if (!data.ok) {
              // Tauri runtime rejects with the raw Rust error string (NOT an Error object).
              return Promise.reject(data.error ?? "unknown_e2e_bridge_error");
            }
            return data.data;
          },
        };
      },
      { bridgeUrl: bridgeBaseUrl },
    );
  }

  async openApp(page: Page): Promise<void> {
    await this.attachToPage(page);
    await page.goto(this.viteUrl, { waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { level: 1, name: "擷取與挑選" }).waitFor({ state: "visible" });
    // Wait until onMount initial IPC hydration finishes (read_settings populates dataDir away from "（載入中）").
    await page.waitForFunction(
      () => {
        const shell = document.querySelector(".app-shell");
        return Boolean(shell) && !document.body.innerText.includes("設定載入中…");
      },
      undefined,
      { timeout: 10_000 },
    );
  }

  async resetMock(): Promise<void> {
    const resp = await fetch(`${this.mockBaseUrl}/__admin/reset`, { method: "POST" });
    if (!resp.ok) {
      throw new Error(`mock reset failed: ${resp.status}`);
    }
  }

  async setScenario(patch: Record<string, unknown>): Promise<void> {
    const resp = await fetch(`${this.mockBaseUrl}/__admin/scenario`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!resp.ok) {
      throw new Error(`mock setScenario failed: ${resp.status} ${await resp.text()}`);
    }
  }

  async getMockRequests(): Promise<MockRequestRecord[]> {
    const resp = await fetch(`${this.mockBaseUrl}/__admin/requests`);
    if (!resp.ok) {
      throw new Error(`mock getRequests failed: ${resp.status}`);
    }
    const payload = (await resp.json()) as { requests: MockRequestRecord[] };
    return payload.requests;
  }

  async invoke<T = unknown>(cmd: string, args: Record<string, unknown> = {}): Promise<T> {
    const resp = await fetch(`${this.bridgeBaseUrl}/invoke`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cmd, args }),
    });
    const payload = (await resp.json()) as { ok: boolean; data?: T; error?: string };
    if (!payload.ok) {
      throw new Error(payload.error ?? `invoke ${cmd} failed`);
    }
    return payload.data as T;
  }

  async getClipboard(): Promise<ClipboardSnapshot> {
    const resp = await fetch(`${this.bridgeBaseUrl}/__e2e/clipboard`);
    return (await resp.json()) as ClipboardSnapshot;
  }

  async clearClipboard(): Promise<void> {
    await fetch(`${this.bridgeBaseUrl}/__e2e/clipboard/clear`, { method: "POST" });
  }

  async getOpened(): Promise<OpenedRecord[]> {
    const resp = await fetch(`${this.bridgeBaseUrl}/__e2e/opened`);
    const data = (await resp.json()) as { opened: OpenedRecord[] };
    return data.opened;
  }

  async clearOpened(): Promise<void> {
    await fetch(`${this.bridgeBaseUrl}/__e2e/opened/clear`, { method: "POST" });
  }

  async restartBridge(): Promise<void> {
    await stopBridgeProcess(this.bridgeProc, this.bridgeBaseUrl);
    const spawned = await spawnBridgeProcess({
      tempDir: this.tempDir,
      keyringService: this.keyringService,
      mockBaseUrl: this.mockBaseUrl,
    });
    this.bridgeProc = spawned.proc;
    this.bridgePort = spawned.port;
    this.bridgeBaseUrl = `http://127.0.0.1:${spawned.port}`;
  }

  async teardown(): Promise<void> {
    if (this.tornDown) return;
    this.tornDown = true;

    try {
      let cleaned = false;
      try {
        const resp = await fetch(`${this.bridgeBaseUrl}/__e2e/cleanup_keyring`, {
          method: "POST",
          signal: AbortSignal.timeout(3_000),
        });
        cleaned = resp.ok;
      } catch {
        cleaned = false;
      }

      await stopBridgeProcess(this.bridgeProc, this.bridgeBaseUrl);

      if (!cleaned && fs.existsSync(BRIDGE_EXE)) {
        try {
          execFileSync(BRIDGE_EXE, ["--cleanup-keyring"], {
            env: {
              ...process.env,
              APPDATA: this.tempDir,
              LOCALAPPDATA: this.tempDir,
              JAVDB_E2E_KEYRING_SERVICE: this.keyringService,
            },
            stdio: "ignore",
            timeout: 5_000,
          });
        } catch {
          // Best-effort fallback cleanup.
        }
      }
    } finally {
      if (this.mockProc.exitCode === null) {
        this.mockProc.kill("SIGTERM");
        const exited = await waitForProcessExit(this.mockProc, 2_000);
        if (!exited) {
          killProcessTree(this.mockProc);
        }
      }

      if (this.ownedVite) {
        await this.ownedVite.stop().catch(() => {});
      }

      for (let attempt = 0; attempt < 4; attempt++) {
        try {
          fs.rmSync(this.tempDir, { recursive: true, force: true });
          break;
        } catch {
          await new Promise((r) => setTimeout(r, 150));
        }
      }
    }
  }
}

async function spawnBridgeProcess(opts: {
  tempDir: string;
  keyringService: string;
  mockBaseUrl: string;
}): Promise<{ proc: ChildProcess; port: number }> {
  const proc = spawn(BRIDGE_EXE, [], {
    cwd: APP_DIR,
    env: {
      ...process.env,
      APPDATA: opts.tempDir,
      LOCALAPPDATA: opts.tempDir,
      JAVDB_E2E_KEYRING_SERVICE: opts.keyringService,
      JAVDB_E2E_PYTHON: PYTHON_EXE,
      JAVDB_E2E_SIDECAR_SCRIPT: SIDECAR_SCRIPT,
      JAVDB_TEST_P115_QRCODE_BASE: opts.mockBaseUrl,
      JAVDB_TEST_P115_PASSPORT_BASE: opts.mockBaseUrl,
      JAVDB_TEST_P115_OFFLINE_BASE: opts.mockBaseUrl,
      JAVDB_TEST_RD_API_BASE: `${opts.mockBaseUrl}/rest/1.0`,
      JAVDB_TEST_JAVDB_BASE: opts.mockBaseUrl,
    },
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
  });

  try {
    const ready = await waitForReadyMarker<{ port: number }>(
      proc,
      "E2E_BRIDGE_READY",
      "e2e_bridge",
    );
    return { proc, port: ready.port };
  } catch (err) {
    killProcessTree(proc);
    throw err;
  }
}

async function stopBridgeProcess(proc: ChildProcess, bridgeBaseUrl: string): Promise<void> {
  if (proc.exitCode !== null) return;
  try {
    await fetch(`${bridgeBaseUrl}/__e2e/shutdown`, {
      method: "POST",
      signal: AbortSignal.timeout(2_500),
    });
  } catch {
    // Bridge may already be unresponsive or closed.
  }
  const exited = await waitForProcessExit(proc, 3_000);
  if (!exited) {
    killProcessTree(proc);
  }
}
