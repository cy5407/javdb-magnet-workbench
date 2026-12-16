<script lang="ts">
  import { open as openExternal } from "@tauri-apps/plugin-shell";
  import {
    FILE_PICK_VALUES,
    P115_QR_APP_VALUES,
    SCALE_PRESETS,
    THEME_VALUES,
  } from "../lib/settingsValidation";
  import type { QrSvgData } from "../lib/qrSvg";
  import type {
    CookiesStatus,
    LegacyImportPreview,
    LegacyImportReport,
    P115QrApp,
    RdUserInfo,
    SehuatangCookiesStatus,
    Settings,
    Theme,
  } from "../lib/types";

  export type SettingsSection = "accounts" | "preferences" | "appearance" | "maintenance";

  interface Props {
    activeSection: SettingsSection;
    theme: Theme;
    dataDir: string;
    logDir: string;
    pingMessage: string;
    settingsDraft: Settings | null;
    settingsErrors: Record<string, string>;
    settingsValid: boolean;
    settingsSaving: boolean;
    settingsWriteBusy: boolean;
    settingsMessage: string;
    settingsMessageKind: "ok" | "error" | "info";
    rdHasToken: boolean;
    rdUser: RdUserInfo | null;
    rdTokenInput: string;
    rdShowToken: boolean;
    rdMessage: string;
    cookiesStatus: CookiesStatus | null;
    cookiesError: string;
    cookiesMessage: { kind: "ok" | "info" | "error"; text: string } | null;
    cookiesPasteOpen: boolean;
    cookiesPasteInput: string;
    cookiesSaving: boolean;
    cookiesClearArmed: boolean;
    cookiesClearing: boolean;
    sehuatangCookiesStatus: SehuatangCookiesStatus | null;
    sehuatangCookiesError: string;
    sehuatangCookiesMessage: { kind: "ok" | "info" | "error"; text: string } | null;
    sehuatangCookiesPasteOpen: boolean;
    sehuatangCookiesPasteInput: string;
    sehuatangCookiesSaving: boolean;
    sehuatangCookiesClearArmed: boolean;
    sehuatangCookiesClearing: boolean;
    p115HasCookies: boolean;
    p115UidMasked: string;
    p115QrApp: P115QrApp;
    p115QrState: string;
    p115QrSvg: QrSvgData | null;
    p115QrMessage: string;
    isP115QrActive: boolean;
    p115BusyAuth: boolean;
    isP115Sending: boolean;
    p115CookieInput: string;
    p115SettingsMessage: { kind: "ok" | "info" | "error"; text: string } | null;
    legacyPath: string;
    legacyPreview: LegacyImportPreview | null;
    legacyReport: LegacyImportReport | null;
    legacyBusy: boolean;
    legacyError: string;
    flashKeys: Set<string>;
    formatBytes: (n: number) => string;
    onSelectSection: (s: SettingsSection) => void;
    onToggleTheme: () => void;
    onPingSidecar: () => void;
    onOpenDataDir: () => void;
    onOpenLogsDir: () => void;
    onRdTokenInputChange: (v: string) => void;
    onRdShowTokenChange: (v: boolean) => void;
    onRdTestToken: () => void;
    onRdSaveToken: () => void;
    onRdClearToken: () => void;
    onRdRefreshUser: () => void;
    onRefreshCookiesStatus: () => void;
    onToggleCookiesPaste: () => void;
    onCookiesPasteInputChange: (v: string) => void;
    onSaveCookies: () => void;
    onArmCookiesClear: () => void;
    onCancelCookiesClear: () => void;
    onClearCookies: () => void;
    onCreateCookiesTemplate: () => void;
    onRefreshSehuatangCookiesStatus: () => void;
    onToggleSehuatangCookiesPaste: () => void;
    onSehuatangCookiesPasteInputChange: (v: string) => void;
    onSaveSehuatangCookies: () => void;
    onArmSehuatangCookiesClear: () => void;
    onCancelSehuatangCookiesClear: () => void;
    onClearSehuatangCookies: () => void;
    onStartP115QrLogin: () => void;
    onCancelP115Qr: () => void;
    onP115CheckSession: () => void;
    onP115Logout: () => void;
    onP115CookieInputChange: (v: string) => void;
    onSaveP115Cookies: () => void;
    onSaveSettings: () => void;
    onRevertSettingsDraft: () => void;
    onLegacyPathChange: (v: string) => void;
    onPreviewLegacyImport: () => void;
    onApplyLegacyImportConfirmed: () => void;
  }

  let {
    activeSection,
    theme,
    dataDir,
    logDir,
    pingMessage,
    settingsDraft = $bindable(),
    settingsErrors,
    settingsValid,
    settingsSaving,
    settingsWriteBusy,
    settingsMessage,
    settingsMessageKind,
    rdHasToken,
    rdUser,
    rdTokenInput,
    rdShowToken,
    rdMessage,
    cookiesStatus,
    cookiesError,
    cookiesMessage,
    cookiesPasteOpen,
    cookiesPasteInput,
    cookiesSaving,
    cookiesClearArmed,
    cookiesClearing,
    sehuatangCookiesStatus,
    sehuatangCookiesError,
    sehuatangCookiesMessage,
    sehuatangCookiesPasteOpen,
    sehuatangCookiesPasteInput,
    sehuatangCookiesSaving,
    sehuatangCookiesClearArmed,
    sehuatangCookiesClearing,
    p115HasCookies,
    p115UidMasked,
    p115QrApp,
    p115QrState,
    p115QrSvg,
    p115QrMessage,
    isP115QrActive,
    p115BusyAuth,
    isP115Sending,
    p115CookieInput,
    p115SettingsMessage,
    legacyPath,
    legacyPreview,
    legacyReport,
    legacyBusy,
    legacyError,
    flashKeys,
    formatBytes,
    onSelectSection,
    onToggleTheme,
    onPingSidecar,
    onOpenDataDir,
    onOpenLogsDir,
    onRdTokenInputChange,
    onRdShowTokenChange,
    onRdTestToken,
    onRdSaveToken,
    onRdClearToken,
    onRdRefreshUser,
    onRefreshCookiesStatus,
    onToggleCookiesPaste,
    onCookiesPasteInputChange,
    onSaveCookies,
    onArmCookiesClear,
    onCancelCookiesClear,
    onClearCookies,
    onCreateCookiesTemplate,
    onRefreshSehuatangCookiesStatus,
    onToggleSehuatangCookiesPaste,
    onSehuatangCookiesPasteInputChange,
    onSaveSehuatangCookies,
    onArmSehuatangCookiesClear,
    onCancelSehuatangCookiesClear,
    onClearSehuatangCookies,
    onStartP115QrLogin,
    onCancelP115Qr,
    onP115CheckSession,
    onP115Logout,
    onP115CookieInputChange,
    onSaveP115Cookies,
    onSaveSettings,
    onRevertSettingsDraft,
    onLegacyPathChange,
    onPreviewLegacyImport,
    onApplyLegacyImportConfirmed,
  }: Props = $props();
</script>

<div class="settings-layout">
  <nav class="settings-nav" aria-label="設定分類">
    <button
      type="button"
      class:active={activeSection === "accounts"}
      onclick={() => onSelectSection("accounts")}
    >
      帳號與憑證
    </button>
    <button
      type="button"
      class:active={activeSection === "preferences"}
      onclick={() => onSelectSection("preferences")}
    >
      下載偏好
    </button>
    <button
      type="button"
      class:active={activeSection === "appearance"}
      onclick={() => onSelectSection("appearance")}
    >
      外觀與目錄
    </button>
    <button
      type="button"
      class:active={activeSection === "maintenance"}
      onclick={() => onSelectSection("maintenance")}
    >
      維護與匯入
    </button>
  </nav>

  <div class="settings-content">
    <div class="section-stack" hidden={activeSection !== "accounts"}>
      <section class="card">
        <h2>Real-Debrid Token</h2>
        <div class="row">
          <span class="muted">
            Token：{rdHasToken
              ? "✓ 已設定（下方欄位僅在更換時使用）"
              : "✗ 未設定"}
          </span>
          {#if rdHasToken}
            <button
              type="button"
              class="btn-secondary btn-sm"
              onclick={onRdRefreshUser}
              class:flash-ok={flashKeys.has("rd-refresh-user")}
            >
              {flashKeys.has("rd-refresh-user") ? "已更新 ✓" : "查詢帳號"}
            </button>
            <button
              type="button"
              class="btn-danger btn-sm"
              onclick={onRdClearToken}
              class:flash-ok={flashKeys.has("rd-clear-token")}
            >
              {flashKeys.has("rd-clear-token") ? "已清除 ✓" : "清除 Token"}
            </button>
          {/if}
        </div>
        {#if rdUser}
          <p class="muted small">
            {rdUser.username || "(無 username)"} ／ {rdUser.type} ／ 點數 {rdUser.points}
            {#if rdUser.expiration}
              ／ 到期 {rdUser.expiration}
            {/if}
          </p>
        {/if}

        <div class="stack form-block">
          <label class="small" for="rd-token-input">
            {rdHasToken ? "更換 Token" : "設定 Token"}（取得：
            <a
              href="https://real-debrid.com/apitoken"
              onclick={(e) => {
                e.preventDefault();
                openExternal("https://real-debrid.com/apitoken").catch((err) =>
                  console.warn("openExternal failed:", err),
                );
              }}
            >real-debrid.com/apitoken</a>）
          </label>
          <div class="row">
            <input
              id="rd-token-input"
              class="grow"
              type={rdShowToken ? "text" : "password"}
              value={rdTokenInput}
              oninput={(e) => onRdTokenInputChange((e.currentTarget as HTMLInputElement).value)}
              placeholder={rdHasToken ? "貼上新 Token 以更換" : "貼上 RD API Token"}
              spellcheck="false"
              autocomplete="off"
            />
            <label class="small check-inline">
              <input
                type="checkbox"
                checked={rdShowToken}
                onchange={(e) => onRdShowTokenChange((e.currentTarget as HTMLInputElement).checked)}
              />
              顯示
            </label>
            <button
              type="button"
              class="btn-secondary btn-sm"
              onclick={onRdTestToken}
              disabled={!rdTokenInput.trim()}
              class:flash-ok={flashKeys.has("rd-test-token")}
            >
              {flashKeys.has("rd-test-token") ? "已測試 ✓" : "測試連線"}
            </button>
            <button
              type="button"
              class="btn-primary btn-sm"
              onclick={onRdSaveToken}
              disabled={!rdTokenInput.trim()}
              class:flash-ok={flashKeys.has("rd-save-token")}
            >
              {flashKeys.has("rd-save-token") ? "已儲存 ✓" : "儲存"}
            </button>
          </div>
        </div>
        {#if rdMessage}
          <p class="inline-msg" data-kind="info">{rdMessage}</p>
        {/if}
      </section>

      <section class="card">
        <h2>115 雲端離線</h2>
        <div class="row">
          <span class="muted">
            登入狀態：{p115HasCookies
              ? `✓ 已登入${p115UidMasked ? `（${p115UidMasked}）` : ""}`
              : "✗ 未登入"}
          </span>
          <span class="badge">目前終端：{p115QrApp}</span>
          <button
            type="button"
            class="btn-primary btn-sm"
            onclick={onStartP115QrLogin}
            disabled={p115BusyAuth || p115QrState === "requesting_token" || p115QrState === "exchanging_cookie"}
            class:flash-ok={flashKeys.has("p115-login")}
          >
            {flashKeys.has("p115-login") ? "已登入 ✓" : "掃碼登入 115"}
          </button>
          {#if isP115QrActive || p115QrSvg !== null}
            <button type="button" class="btn-secondary btn-sm" onclick={onCancelP115Qr}>
              取消掃碼
            </button>
          {/if}
          {#if p115HasCookies}
            <button
              type="button"
              class="btn-secondary btn-sm"
              onclick={onP115CheckSession}
              disabled={p115BusyAuth}
              class:flash-ok={flashKeys.has("p115-check")}
            >
              {flashKeys.has("p115-check") ? "連線正常 ✓" : "測試 115 連線"}
            </button>
            <button
              type="button"
              class="btn-danger btn-sm"
              onclick={onP115Logout}
              disabled={p115BusyAuth || isP115Sending}
              title={isP115Sending ? "115 批次送出進行中，暫時無法登出" : ""}
              class:flash-ok={flashKeys.has("p115-logout")}
            >
              {flashKeys.has("p115-logout") ? "已登出 ✓" : "登出 115"}
            </button>
          {/if}
        </div>
        <p class="hint">
          115 Cookie 僅存於系統憑證管理員（<code>P115_COOKIES.JavDBMagnet</code>），終端槽位可在「下載偏好」調整。
        </p>

        {#if p115QrSvg}
          <div class="qr-box">
            <svg
              viewBox={p115QrSvg.viewBox}
              width="192"
              height="192"
              role="img"
              aria-label="115 QR Code"
              shape-rendering="crispEdges"
            >
              <rect width={p115QrSvg.viewBoxSize} height={p115QrSvg.viewBoxSize} fill="#ffffff" />
              <path d={p115QrSvg.pathD} fill="#000000" />
            </svg>
          </div>
        {/if}

        {#if p115QrMessage}
          <p
            class="inline-msg"
            data-kind={p115QrState === "error" || p115QrState === "expired"
              ? "error"
              : p115QrState === "logged_in"
                ? "ok"
                : "info"}
          >
            {p115QrMessage}
          </p>
        {/if}

        <div class="stack form-block">
          <label class="small" for="p115-cookie-input">
            手動貼上 Cookie（免裝 115 App）
          </label>
          <p class="hint">
            在瀏覽器登入 <code>115.com</code> → 按 <code>F12</code> → Network 任一請求的
            <code>Cookie</code> 欄位複製貼上，程式會自動只保留 <code>UID / CID / SEID / KID</code> 存進本機系統金鑰圈。
          </p>
          <div class="row">
            <input
              id="p115-cookie-input"
              type="password"
              class="grow"
              value={p115CookieInput}
              oninput={(e) => onP115CookieInputChange((e.currentTarget as HTMLInputElement).value)}
              placeholder="UID=...; CID=...; SEID=...; KID=..."
              spellcheck="false"
              autocomplete="off"
              disabled={p115BusyAuth}
            />
            <button
              type="button"
              class="btn-primary btn-sm"
              onclick={onSaveP115Cookies}
              disabled={p115BusyAuth || !p115CookieInput.trim()}
              class:flash-ok={flashKeys.has("p115-save-cookies")}
            >
              {flashKeys.has("p115-save-cookies") ? "已儲存 ✓" : "儲存 Cookie"}
            </button>
          </div>
        </div>

        {#if p115SettingsMessage}
          <p class="inline-msg" data-kind={p115SettingsMessage.kind}>{p115SettingsMessage.text}</p>
        {/if}
      </section>

      <section class="card">
        <h2>JavDB Cookies</h2>
        <p class="hint">
          JavDB 抓取需要登入後的 cookies。此區只顯示儲存狀態與大小，絕不讀取 cookies 內容；直接貼上即可免重啟即時生效。
        </p>
        {#if cookiesStatus}
          {#if cookiesStatus.storage === "keyring"}
            <div class="inline-msg" data-kind="ok">
              <strong>✓ cookies 已加密儲存</strong>（系統憑證管理員 <code>JAVDB_COOKIES.JavDBMagnet</code>）
            </div>
          {:else if cookiesStatus.storage === "file"}
            <div class="inline-msg" data-kind="info">
              <strong>○ cookies.txt 已建立</strong> ／ 大小 {formatBytes(cookiesStatus.size_bytes)}
              {#if cookiesStatus.modified_iso}
                ／ 修改時間 {cookiesStatus.modified_iso.replace("T", " ").slice(0, 19)}
              {/if}
              <div class="muted small">路徑：<code>{cookiesStatus.path}</code></div>
            </div>
          {:else}
            <div class="inline-msg" data-kind="error">
              <strong>✗ 尚未設定 cookies</strong>，JavDB 擷取會被 Cloudflare 擋下。
              <div class="muted small">預期路徑：<code>{cookiesStatus.path}</code></div>
            </div>
          {/if}
        {/if}

        {#if cookiesError}
          <p class="inline-msg" data-kind="error">{cookiesError}</p>
        {/if}
        {#if cookiesMessage}
          <p class="inline-msg" data-kind={cookiesMessage.kind}>{cookiesMessage.text}</p>
        {/if}
        {#if cookiesClearArmed}
          <div class="inline-msg" data-kind="error">
            <strong>確定要清除 cookies？</strong>
            會刪除系統憑證管理員的 <code>JAVDB_COOKIES.JavDBMagnet</code> 與資料目錄的 <code>cookies.txt</code>，並清空執行中 sidecar。
          </div>
        {/if}

        <div class="row form-block">
          <button
            type="button"
            class="btn-primary btn-sm"
            onclick={onToggleCookiesPaste}
            disabled={cookiesSaving}
          >
            {cookiesPasteOpen ? "取消輸入" : "貼上新 cookies"}
          </button>
          <button
            type="button"
            class="btn-secondary btn-sm"
            onclick={onRefreshCookiesStatus}
            class:flash-ok={flashKeys.has("cookies-refresh")}
          >
            {flashKeys.has("cookies-refresh") ? "已重整 ✓" : "重新整理 / 套用變更"}
          </button>
          {#if cookiesClearArmed}
            <button type="button" class="btn-danger btn-sm" onclick={onClearCookies} disabled={cookiesClearing}>
              {cookiesClearing ? "清除中…" : "確定清除"}
            </button>
            <button type="button" class="btn-secondary btn-sm" onclick={onCancelCookiesClear} disabled={cookiesClearing}>
              取消清除
            </button>
          {:else}
            <button
              type="button"
              class="btn-danger btn-sm"
              onclick={onArmCookiesClear}
              disabled={cookiesSaving || !cookiesStatus || cookiesStatus.storage === "none"}
              class:flash-ok={flashKeys.has("cookies-clear")}
            >
              {flashKeys.has("cookies-clear") ? "已清除 ✓" : "清除 cookies"}
            </button>
          {/if}
          {#if cookiesStatus && cookiesStatus.storage !== "file"}
            <button
              type="button"
              class="btn-ghost btn-sm"
              onclick={onCreateCookiesTemplate}
              class:flash-ok={flashKeys.has("cookies-template")}
            >
              {flashKeys.has("cookies-template") ? "已建立 ✓" : "建立 cookies.txt 範本"}
            </button>
          {/if}
        </div>

        {#if cookiesPasteOpen}
          <div class="stack form-block">
            <p class="hint">
              貼上瀏覽器 DevTools → Network → Request Headers → <code>Cookie:</code> 的值（不含 <code>Cookie: </code> 前綴），立即加密存入憑證管理員並推送給執行中 sidecar。
            </p>
            <textarea
              class="code-input"
              rows="3"
              value={cookiesPasteInput}
              oninput={(e) => onCookiesPasteInputChange((e.currentTarget as HTMLTextAreaElement).value)}
              spellcheck="false"
              placeholder="_jdb_session=...; cf_clearance=...; locale=zh"
              disabled={cookiesSaving}
            ></textarea>
            <div class="row">
              <button
                type="button"
                class="btn-primary btn-sm"
                onclick={onSaveCookies}
                disabled={cookiesSaving || !cookiesPasteInput.trim()}
                class:flash-ok={flashKeys.has("cookies-save")}
              >
                {cookiesSaving
                  ? "儲存中…"
                  : flashKeys.has("cookies-save")
                    ? "已儲存 ✓"
                    : "儲存到認證管理員"}
              </button>
              <button type="button" class="btn-secondary btn-sm" onclick={onToggleCookiesPaste} disabled={cookiesSaving}>
                取消
              </button>
            </div>
          </div>
        {/if}
      </section>

      <section class="card" aria-label="色花堂（sehuatang.org）Cookies">
        <h2>色花堂（sehuatang.org）Cookies</h2>
        <p class="hint">
          色花堂抓取若遇到年齡門檻或 Cloudflare 驗證，可貼上瀏覽器 cookies。此區只顯示儲存狀態，絕不讀取 cookies 內容；直接貼上即可免重啟即時生效。
        </p>
        {#if sehuatangCookiesStatus}
          {#if sehuatangCookiesStatus.storage === "keyring"}
            <div class="inline-msg" data-kind="ok">
              <strong>✓ 色花堂 cookies 已加密儲存</strong>（系統憑證管理員 <code>SEHUATANG_COOKIES.JavDBMagnet</code>）
            </div>
          {:else}
            <div class="inline-msg" data-kind="info">
              <strong>○ 尚未設定色花堂 cookies</strong>（系統憑證管理員 <code>SEHUATANG_COOKIES.JavDBMagnet</code>；若遇驗證頁或年齡門檻，請貼上 <code>sehuatang.org</code> cookies）
            </div>
          {/if}
        {/if}

        {#if sehuatangCookiesError}
          <p class="inline-msg" data-kind="error">{sehuatangCookiesError}</p>
        {/if}
        {#if sehuatangCookiesMessage}
          <p class="inline-msg" data-kind={sehuatangCookiesMessage.kind}>{sehuatangCookiesMessage.text}</p>
        {/if}
        {#if sehuatangCookiesClearArmed}
          <div class="inline-msg" data-kind="error">
            <strong>確定要清除色花堂 cookies？</strong>
            會刪除系統憑證管理員的 <code>SEHUATANG_COOKIES.JavDBMagnet</code>，並清空執行中 sidecar。
          </div>
        {/if}

        <div class="row form-block">
          <button
            type="button"
            class="btn-primary btn-sm"
            onclick={onToggleSehuatangCookiesPaste}
            disabled={sehuatangCookiesSaving}
          >
            {sehuatangCookiesPasteOpen ? "取消輸入" : "貼上新 cookies"}
          </button>
          <button
            type="button"
            class="btn-secondary btn-sm"
            onclick={onRefreshSehuatangCookiesStatus}
            class:flash-ok={flashKeys.has("sehuatang-cookies-refresh")}
          >
            {flashKeys.has("sehuatang-cookies-refresh") ? "已重整 ✓" : "重新整理狀態"}
          </button>
          {#if sehuatangCookiesClearArmed}
            <button
              type="button"
              class="btn-danger btn-sm"
              onclick={onClearSehuatangCookies}
              disabled={sehuatangCookiesClearing}
            >
              {sehuatangCookiesClearing ? "清除中…" : "確定清除"}
            </button>
            <button
              type="button"
              class="btn-secondary btn-sm"
              onclick={onCancelSehuatangCookiesClear}
              disabled={sehuatangCookiesClearing}
            >
              取消清除
            </button>
          {:else}
            <button
              type="button"
              class="btn-danger btn-sm"
              onclick={onArmSehuatangCookiesClear}
              disabled={sehuatangCookiesSaving || !sehuatangCookiesStatus || sehuatangCookiesStatus.storage === "none"}
              class:flash-ok={flashKeys.has("sehuatang-cookies-clear")}
            >
              {flashKeys.has("sehuatang-cookies-clear") ? "已清除 ✓" : "清除 cookies"}
            </button>
          {/if}
        </div>

        {#if sehuatangCookiesPasteOpen}
          <div class="stack form-block">
            <p class="hint">
              貼上瀏覽器 DevTools → Network → Request Headers → <code>Cookie:</code> 的值（不含 <code>Cookie: </code> 前綴），立即加密存入憑證管理員並推送給執行中 sidecar。
            </p>
            <textarea
              class="code-input"
              rows="3"
              value={sehuatangCookiesPasteInput}
              oninput={(e) => onSehuatangCookiesPasteInputChange((e.currentTarget as HTMLTextAreaElement).value)}
              spellcheck="false"
              placeholder="_safe=...; cPNj_2132_saltkey=...; cPNj_2132_auth=..."
              disabled={sehuatangCookiesSaving}
            ></textarea>
            <div class="row">
              <button
                type="button"
                class="btn-primary btn-sm"
                onclick={onSaveSehuatangCookies}
                disabled={sehuatangCookiesSaving || !sehuatangCookiesPasteInput.trim()}
                class:flash-ok={flashKeys.has("sehuatang-cookies-save")}
              >
                {sehuatangCookiesSaving
                  ? "儲存中…"
                  : flashKeys.has("sehuatang-cookies-save")
                    ? "已儲存 ✓"
                    : "儲存到認證管理員"}
              </button>
              <button
                type="button"
                class="btn-secondary btn-sm"
                onclick={onToggleSehuatangCookiesPaste}
                disabled={sehuatangCookiesSaving}
              >
                取消
              </button>
            </div>
          </div>
        {/if}
      </section>
    </div>

    <div class="section-stack" hidden={activeSection !== "preferences"}>
      <section class="card">
        <h2>下載偏好</h2>
        {#if settingsDraft}
          <fieldset class="pref-group">
            <legend>Real-Debrid 行為</legend>
            <div class="stack">
              <label class="field-label" for="set-file-pick">
                <span>檔案選擇策略（file_pick）</span>
                <select id="set-file-pick" bind:value={settingsDraft.rd.file_pick}>
                  {#each FILE_PICK_VALUES as v}
                    <option value={v}>{v}</option>
                  {/each}
                </select>
                {#if settingsErrors["rd.file_pick"]}
                  <span class="err-text">{settingsErrors["rd.file_pick"]}</span>
                {/if}
              </label>

              <label class="field-label" for="set-min-size">
                <span>最小檔案大小（MB；小於此值的影片視為廣告跳過）</span>
                <input
                  id="set-min-size"
                  type="number"
                  min="0"
                  max="1000000"
                  step="1"
                  bind:value={settingsDraft.rd.min_size_mb}
                />
                {#if settingsErrors["rd.min_size_mb"]}
                  <span class="err-text">{settingsErrors["rd.min_size_mb"]}</span>
                {/if}
              </label>

              <label class="field-label" for="set-cache-wait">
                <span>快取判定等待秒數（cache_wait_seconds；5–300）</span>
                <input
                  id="set-cache-wait"
                  type="number"
                  min="5"
                  max="300"
                  step="1"
                  bind:value={settingsDraft.rd.cache_wait_seconds}
                />
                {#if settingsErrors["rd.cache_wait_seconds"]}
                  <span class="err-text">{settingsErrors["rd.cache_wait_seconds"]}</span>
                {/if}
              </label>
            </div>
          </fieldset>

          <fieldset class="pref-group">
            <legend>115 離線設定</legend>
            <div class="stack">
              <label class="field-label" for="set-p115-qr-app">
                <span>QR 登入終端槽位（qr_app）</span>
                <select id="set-p115-qr-app" bind:value={settingsDraft.p115.qr_app}>
                  {#each P115_QR_APP_VALUES as v}
                    <option value={v}>{v}</option>
                  {/each}
                </select>
                {#if settingsErrors["p115.qr_app"]}
                  <span class="err-text">{settingsErrors["p115.qr_app"]}</span>
                {/if}
              </label>

              <label class="field-label" for="set-p115-wp-path-id">
                <span>預設目標資料夾 ID（wp_path_id；留空代表預設雲下載）</span>
                <input
                  id="set-p115-wp-path-id"
                  type="text"
                  bind:value={settingsDraft.p115.wp_path_id}
                  placeholder="留空或輸入純數字目錄 ID"
                  spellcheck="false"
                />
                {#if settingsErrors["p115.wp_path_id"]}
                  <span class="err-text">{settingsErrors["p115.wp_path_id"]}</span>
                {/if}
              </label>
            </div>
          </fieldset>

          <div class="row">
            <button
              type="button"
              class="btn-primary"
              onclick={onSaveSettings}
              disabled={!settingsValid || settingsWriteBusy}
              class:flash-ok={flashKeys.has("settings-save")}
            >
              {settingsSaving
                ? "儲存中…"
                : flashKeys.has("settings-save")
                  ? "已儲存 ✓"
                  : "儲存設定"}
            </button>
            <button type="button" class="btn-secondary" onclick={onRevertSettingsDraft} disabled={settingsWriteBusy}>
              還原
            </button>
          </div>
          {#if settingsMessage}
            <p class="inline-msg" data-kind={settingsMessageKind}>{settingsMessage}</p>
          {/if}
        {:else}
          <p class="muted">設定載入中…</p>
        {/if}
      </section>
    </div>

    <div class="section-stack" hidden={activeSection !== "appearance"}>
      <section class="card">
        <h2>外觀</h2>
        <div class="row">
          <button type="button" class="btn-secondary" onclick={onToggleTheme} disabled={settingsWriteBusy}>
            主題：{theme}（點擊切換）
          </button>
        </div>
        {#if settingsDraft}
          <div class="stack form-block">
            <label class="field-label" for="set-theme">
              <span>預設主題</span>
              <select id="set-theme" bind:value={settingsDraft.ui.theme}>
                {#each THEME_VALUES as v}
                  <option value={v}>{v}</option>
                {/each}
              </select>
            </label>
            <label class="field-label" for="set-scale">
              <span>介面縮放（scale；auto 或 0.5–3.0）</span>
              <select id="set-scale" bind:value={settingsDraft.ui.scale}>
                {#each SCALE_PRESETS as v}
                  <option value={v}>{v}</option>
                {/each}
              </select>
              {#if settingsErrors["ui.scale"]}
                <span class="err-text">{settingsErrors["ui.scale"]}</span>
              {/if}
            </label>
            <div class="row">
              <button
                type="button"
                class="btn-primary btn-sm"
                onclick={onSaveSettings}
                disabled={!settingsValid || settingsWriteBusy}
              >
                儲存外觀設定
              </button>
              <button type="button" class="btn-secondary btn-sm" onclick={onRevertSettingsDraft} disabled={settingsWriteBusy}>
                還原
              </button>
            </div>
          </div>
        {/if}
      </section>

      <section class="card">
        <h2>儲存位置</h2>
        <dl class="path-list">
          <dt>資料目錄</dt>
          <dd class="mono small">{dataDir}</dd>
          <dt>日誌目錄</dt>
          <dd class="mono small">{logDir}</dd>
        </dl>
        <div class="row form-block">
          <button type="button" class="btn-secondary btn-sm" onclick={onOpenDataDir}>打開資料目錄</button>
          <button type="button" class="btn-secondary btn-sm" onclick={onOpenLogsDir}>打開 logs 目錄</button>
        </div>
      </section>
    </div>

    <div class="section-stack" hidden={activeSection !== "maintenance"}>
      <section class="card">
        <h2>Sidecar 診斷</h2>
        <div class="row">
          <button
            type="button"
            class="btn-secondary"
            onclick={onPingSidecar}
            class:flash-ok={flashKeys.has("ping-sidecar")}
          >
            {flashKeys.has("ping-sidecar") ? "✓ Pong" : "Ping Sidecar"}
          </button>
          {#if pingMessage}
            <span class="muted small">{pingMessage}</span>
          {/if}
        </div>
      </section>

      <section class="card">
        <h2>匯入舊版資料</h2>
        <p class="hint">
          從舊版 Python GUI 目錄匯入 <code>.env</code> / <code>cookies.txt</code> / <code>pending_torrents.json</code>。舊檔不會被刪除。
        </p>
        <div class="row form-block">
          <input
            type="text"
            class="grow"
            value={legacyPath}
            oninput={(e) => onLegacyPathChange((e.currentTarget as HTMLInputElement).value)}
            placeholder="例如：C:\Users\you\Desktop\程式語言\爬蟲"
            spellcheck="false"
            disabled={settingsWriteBusy}
          />
          <button
            type="button"
            class="btn-secondary btn-sm"
            onclick={onPreviewLegacyImport}
            disabled={settingsWriteBusy || !legacyPath.trim()}
            class:flash-ok={flashKeys.has("legacy-preview")}
          >
            {legacyBusy ? "處理中…" : flashKeys.has("legacy-preview") ? "已預覽 ✓" : "預覽"}
          </button>
          <button
            type="button"
            class="btn-primary btn-sm"
            onclick={onApplyLegacyImportConfirmed}
            disabled={settingsWriteBusy || !legacyPreview || !legacyPreview.source_dir_valid}
            class:flash-ok={flashKeys.has("legacy-apply")}
          >
            {flashKeys.has("legacy-apply") ? "已匯入 ✓" : "匯入"}
          </button>
        </div>
        {#if legacyError}
          <p class="inline-msg" data-kind="error">{legacyError}</p>
        {/if}
        {#if legacyPreview}
          <div class="inline-msg" data-kind={legacyPreview.source_dir_valid ? "info" : "error"}>
            <strong>預覽：{legacyPreview.source_dir}</strong>
            {#if !legacyPreview.source_dir_valid}
              <p>路徑不存在或不是資料夾。</p>
            {:else}
              <ul>
                <li>
                  .env：{legacyPreview.env_present ? "存在" : "（無）"}
                  {#if legacyPreview.env_present}
                    ／RD_API_TOKEN：{legacyPreview.has_rd_token ? "✓" : "（無）"}
                  {/if}
                </li>
                <li>cookies.txt：{legacyPreview.cookies_present ? "存在" : "（無）"}</li>
                <li>
                  pending_torrents.json：{legacyPreview.pending_present ? `${legacyPreview.pending_count} 筆` : "（無）"}
                </li>
              </ul>
            {/if}
          </div>
        {/if}
        {#if legacyReport}
          <div class="inline-msg" data-kind="ok">
            <strong>匯入完成</strong>：pending 匯入 {legacyReport.pending_imported} 筆（略過 {legacyReport.pending_skipped} 筆）。
          </div>
        {/if}
      </section>
    </div>
  </div>
</div>

<style>
  .settings-layout {
    display: grid;
    grid-template-columns: 168px minmax(0, 1fr);
    gap: 1rem;
    align-items: start;
  }

  .settings-content {
    min-width: 0;
  }

  .settings-nav {
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
    position: sticky;
    top: 0;
  }

  .settings-nav button {
    justify-content: flex-start;
    border-color: transparent;
    background: transparent;
    color: var(--color-muted);
  }

  .settings-nav button:hover:not(:disabled) {
    background: var(--surface-2);
    color: var(--color-fg);
  }

  .settings-nav button.active {
    background: var(--color-accent-soft);
    border-color: var(--color-accent);
    color: var(--color-accent);
    font-weight: 600;
  }

  .section-stack {
    display: flex;
    flex-direction: column;
    gap: 0.85rem;
  }

  .form-block {
    margin-top: 0.65rem;
  }

  .check-inline {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
  }

  .pref-group {
    border: 1px solid var(--color-border);
    border-radius: 6px;
    padding: 0.75rem;
    margin: 0 0 0.75rem;
  }

  .pref-group legend {
    padding: 0 0.35rem;
    font-weight: 600;
    color: var(--color-muted);
  }

  .field-label {
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
    font-size: 0.86rem;
  }

  .path-list {
    display: grid;
    grid-template-columns: 5.5rem minmax(0, 1fr);
    gap: 0.45rem 0.75rem;
    margin: 0.35rem 0 0;
  }

  .path-list dt {
    color: var(--color-muted);
    font-weight: 600;
  }

  .path-list dd {
    margin: 0;
    word-break: break-all;
  }

  @media (max-width: 820px) {
    .settings-layout {
      grid-template-columns: minmax(0, 1fr);
    }
    .settings-nav {
      flex-direction: row;
      flex-wrap: wrap;
      position: static;
    }
  }
</style>
