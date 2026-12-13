import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { defineConfig } from "@playwright/test";

function resolveChannel(): "msedge" | "chrome" | undefined {
  if (process.env.PW_CHANNEL) {
    return process.env.PW_CHANNEL as "msedge" | "chrome";
  }
  const edgePath = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
  if (fs.existsSync(edgePath)) {
    return "msedge";
  }
  const chromePath = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
  if (fs.existsSync(chromePath)) {
    return "chrome";
  }
  return "msedge";
}

export default defineConfig({
  testDir: "./e2e",
  outputDir: path.join(os.tmpdir(), "javdb-pw-results"),
  workers: 1,
  fullyParallel: false,
  retries: 0,
  timeout: 60_000,
  expect: {
    timeout: 10_000,
  },
  reporter: [["list"]],
  use: {
    channel: resolveChannel(),
    headless: process.env.PW_HEADLESS !== "0",
    viewport: { width: 1080, height: 760 },
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
});
