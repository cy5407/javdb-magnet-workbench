<script lang="ts">
  import type { CookiesStatus, Theme } from "../lib/types";

  interface Props {
    cookiesStatus: CookiesStatus | null;
    rdHasToken: boolean;
    p115HasCookies: boolean;
    sidecarLabel: string;
    theme: Theme;
    settingsWriteBusy: boolean;
    onJumpAccounts: () => void;
    onJumpMaintenance: () => void;
    onToggleTheme: () => void;
  }

  let {
    cookiesStatus,
    rdHasToken,
    p115HasCookies,
    sidecarLabel,
    theme,
    settingsWriteBusy,
    onJumpAccounts,
    onJumpMaintenance,
    onToggleTheme,
  }: Props = $props();

  let cookiesOk = $derived(Boolean(cookiesStatus?.present));
  const appVersion = typeof __APP_VERSION__ !== "undefined" ? __APP_VERSION__ : "dev";
  const appGitSha = typeof __APP_GIT_SHA__ !== "undefined" ? __APP_GIT_SHA__ : "dev";
  const appBuildTime = typeof __APP_BUILD_TIME__ !== "undefined" ? __APP_BUILD_TIME__ : "dev";
</script>

<footer class="statusbar" aria-label="系統狀態列">
  <div class="status-items">
    <button
      type="button"
      class="status-item"
      onclick={onJumpAccounts}
      title="前往帳號與憑證管理 JavDB Cookies"
    >
      <span class="dot" data-state={cookiesOk ? "ok" : "warn"}></span>
      JavDB Cookies
    </button>
    <button
      type="button"
      class="status-item"
      onclick={onJumpAccounts}
      title="前往帳號與憑證管理 RD Token"
    >
      <span class="dot" data-state={rdHasToken ? "ok" : "err"}></span>
      RD Token
    </button>
    <button
      type="button"
      class="status-item"
      onclick={onJumpAccounts}
      title="前往帳號與憑證管理 115 Cookie"
    >
      <span class="dot" data-state={p115HasCookies ? "ok" : "muted"}></span>
      115 Cookie
    </button>
    <button
      type="button"
      class="status-item"
      onclick={onJumpMaintenance}
      title="前往維護與匯入檢查 Sidecar"
    >
      <span class="dot" data-state="ok"></span>
      {sidecarLabel}
    </button>
  </div>

  <div class="status-right">
    <span
      class="status-version"
      title={`版本 v${appVersion} · commit ${appGitSha} · 編譯於 ${appBuildTime}`}
    >
      v{appVersion} · {appGitSha} · {appBuildTime}
    </span>
    <button
      type="button"
      class="status-item theme-toggle"
      onclick={onToggleTheme}
      disabled={settingsWriteBusy}
      title="切換淺色／深色主題"
    >
      主題：{theme}
    </button>
  </div>
</footer>

<style>
  .statusbar {
    min-height: 30px;
    height: auto;
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 0.35rem 0.5rem;
    padding: 0.2rem 0.75rem;
    background: var(--surface-1);
    border-top: 1px solid var(--color-border);
    font-size: 0.78rem;
    color: var(--color-muted);
    flex-shrink: 0;
  }

  .status-items {
    display: flex;
    align-items: center;
    gap: 0.25rem;
    overflow-x: auto;
    min-width: 0;
  }

  .status-right {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }

  .status-version {
    font-size: 0.74rem;
    color: var(--color-muted);
    font-variant-numeric: tabular-nums;
    opacity: 0.85;
    user-select: text;
  }

  .status-item {
    border: none;
    background: transparent;
    color: var(--color-muted);
    padding: 0.15rem 0.45rem;
    font-size: 0.78rem;
    border-radius: 4px;
    gap: 0.35rem;
  }

  .status-item:hover:not(:disabled) {
    background: var(--surface-2);
    color: var(--color-fg);
  }

  .dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    display: inline-block;
    background: var(--color-muted);
  }

  .dot[data-state="ok"] {
    background: var(--color-ok);
  }

  .dot[data-state="warn"] {
    background: var(--color-warn);
  }

  .dot[data-state="err"] {
    background: var(--color-danger);
  }
</style>
