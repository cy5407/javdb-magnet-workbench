/// <reference types="vitest" />
import { execSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import { svelte } from "@sveltejs/vite-plugin-svelte";
import { svelteTesting } from "@testing-library/svelte/vite";

function readAppVersion(): string {
  try {
    const pkgPath = fileURLToPath(new URL("./package.json", import.meta.url));
    const pkg = JSON.parse(readFileSync(pkgPath, "utf8")) as { version?: string };
    return typeof pkg.version === "string" && pkg.version.trim() ? pkg.version.trim() : "dev";
  } catch {
    return "dev";
  }
}

function readGitShortSha(): string {
  try {
    const sha = execSync("git rev-parse --short HEAD", {
      cwd: fileURLToPath(new URL(".", import.meta.url)),
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    }).trim();
    return sha || "dev";
  } catch {
    return "dev";
  }
}

function formatLocalBuildTime(d = new Date()): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

const host = process.env.TAURI_DEV_HOST;

export default defineConfig({
  // svelteTesting() is a no-op outside `vitest`. It stops @testing-library's
  // runtime from being externalized, which would otherwise make its
  // `import { mount } from "svelte"` resolve to Svelte's SERVER build, where
  // mount() throws. The plugin's autoCleanup setup file WOULD work here
  // (it only bails when `globals` is on, and this project keeps globals
  // off) — it is disabled because App.test.ts wires setup/cleanup in the
  // test file, where the ordering against the Tauri invoke mock is visible.
  plugins: [svelte(), svelteTesting({ autoCleanup: false })],
  define: {
    __APP_VERSION__: JSON.stringify(readAppVersion()),
    __APP_GIT_SHA__: JSON.stringify(readGitShortSha()),
    __APP_BUILD_TIME__: JSON.stringify(formatLocalBuildTime()),
  },
  clearScreen: false,
  server: {
    port: 1420,
    strictPort: true,
    host: host || false,
    hmr: host
      ? {
          protocol: "ws",
          host,
          port: 1421,
        }
      : undefined,
    watch: {
      ignored: ["**/src-tauri/**"],
    },
  },
  test: {
    // The glob spans both layers: the pure units under src/lib (parse /
    // filter / sort / group-pick / scraper / rdSender) and the App.svelte
    // component test that renders the four tabs into jsdom.
    environment: "jsdom",
    include: ["src/**/*.test.ts"],
    coverage: {
      reporter: ["text", "json", "html", "lcov"],
      include: ["src/main.ts", "src/lib/**/*.ts"],
      exclude: ["src/lib/**/*.test.ts"],
    },
  },
});
