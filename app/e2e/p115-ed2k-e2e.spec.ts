import { expect, test, type Page } from "@playwright/test";
import {
  ALLOWLISTED_MAGNET_1,
  ALLOWLISTED_MAGNET_2,
  ALLOWLISTED_MAGNET_3,
  E2EHarness,
  makeEd2k,
  startViteServer,
  SYNTHETIC_P115_COOKIES,
  SYNTHETIC_P115_COOKIES_WITH_PREFIX,
  type ViteServer,
} from "./helpers/harness";

let vite: ViteServer;

test.beforeAll(async () => {
  vite = await startViteServer();
});

test.afterAll(async () => {
  await vite.stop();
});

async function navTo(page: Page, nav: "workspace" | "p115" | "rd" | "settings"): Promise<void> {
  await page.locator(`button[data-nav-item="${nav}"]`).click();
}

async function openQuickPaste(page: Page, text: string): Promise<ReturnType<Page["getByRole"]>> {
  await page.locator(".workspace-header").getByRole("button", { name: "+ 快速貼上" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.waitFor({ state: "visible" });
  await page.locator("#quick-paste-textarea").fill(text);
  await dialog.getByRole("button", { name: /加入並自動分流/ }).click();
  return dialog;
}

async function quickPasteExpectOk(page: Page, text: string): Promise<void> {
  const dialog = await openQuickPaste(page, text);
  await dialog.waitFor({ state: "hidden" });
}

test("QR login happy path renders CSP-safe inline SVG and persists OS Keyring credentials across e2e_bridge restart", async ({
  context,
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  const pageErrors: string[] = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));

  try {
    await harness.setScenario({
      p115: {
        qr_poll_steps: [{ status: 0 }, { status: 1 }, { status: 2 }],
      },
    });
    await harness.openApp(page);

    await navTo(page, "settings");
    await page.getByRole("button", { name: "掃碼登入 115" }).click();

    // Verify inline SVG QR code rendered with zero <img> or data: URI
    const qrBox = page.locator(".qr-box");
    await expect(qrBox.locator("svg")).toBeVisible();
    await expect(qrBox.locator("svg path")).toHaveCount(1);
    await expect(qrBox.locator("img")).toHaveCount(0);
    const hasDataUri = await qrBox.evaluate((el) => el.innerHTML.includes("data:"));
    expect(hasDataUri).toBe(false);

    // Wait for waiting -> scanned -> confirmed -> logged_in
    await expect(page.locator(".inline-msg", { hasText: "115 登入成功（帳號 123***78，終端 tv）" })).toBeVisible({
      timeout: 15_000,
    });
    await expect(page.locator("footer.statusbar button", { hasText: "115 Cookie" }).locator(".dot")).toHaveAttribute(
      "data-state",
      "ok",
    );

    // Restart e2e_bridge WITHOUT cleaning up keyring: verifies real OS Keyring persistence
    await harness.restartBridge();
    const page2 = await context.newPage();
    await harness.openApp(page2);

    await expect(page2.locator("footer.statusbar button", { hasText: "115 Cookie" }).locator(".dot")).toHaveAttribute(
      "data-state",
      "ok",
    );
    await navTo(page2, "settings");
    await expect(page2.getByText("✓ 已登入")).toBeVisible();
    await page2.getByRole("button", { name: "測試 115 連線" }).click();
    await expect(page2.locator(".inline-msg", { hasText: "連線正常：帳號 123***78" })).toBeVisible();

    // Logout removes keyring entry
    await page2.getByRole("button", { name: /登出 115/ }).click();
    await expect(page2.locator(".inline-msg", { hasText: "已登出 115" })).toBeVisible();
    const hasCookies = await harness.invoke<{ present: boolean }>("p115_has_cookies");
    expect(hasCookies.present).toBe(false);
    await page2.close();

    expect(pageErrors).toEqual([]);
  } finally {
    await harness.teardown();
  }
});

test("manual Cookie paste strips Cookie: prefix & extra keys, surfaces expired-cookie errors (U2), and checks format", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);
    await navTo(page, "settings");

    // 1. Invalid cookie format rejected cleanly
    await page.locator("#p115-cookie-input").fill("UID=abc_not_digits; CID=c1; SEID=s1; KID=k1");
    await page.getByRole("button", { name: "儲存 Cookie" }).click();
    await expect(page.locator(".inline-msg", { hasText: "115 Cookie 格式無效" })).toBeVisible();

    // 2. Valid format with Cookie: prefix + extra keys, but upstream returns 302 expired -> U2 surfaces error
    await harness.setScenario({ p115: { space_mode: "http_302" } });
    await page.locator("#p115-cookie-input").fill(SYNTHETIC_P115_COOKIES_WITH_PREFIX);
    await page.getByRole("button", { name: "儲存 Cookie" }).click();

    const errBanner = page.locator(".inline-msg[data-kind='error']", {
      hasText: "115 Cookie 已存進系統金鑰圈，但連線驗證失敗",
    });
    await expect(errBanner).toBeVisible();

    // Verify mock server received stripped canonical 4-key Cookie header (no "Cookie:" or "EXTRA")
    const reqs = await harness.getMockRequests();
    const spaceReq = reqs.find((r) => r.query.ac?.[0] === "space");
    expect(spaceReq).toBeDefined();
    expect(spaceReq!.headers.Cookie ?? spaceReq!.headers.cookie).toBe(SYNTHETIC_P115_COOKIES);

    // P115View shows auth_expired circuit break banner + re-login button
    await navTo(page, "p115");
    await expect(page.locator(".inline-msg", { hasText: "熔斷中止（p115_auth_expired）" })).toBeVisible();
    await page.getByRole("button", { name: "前往設定重新登入" }).click();
    await expect(page.getByRole("heading", { level: 1, name: "設定" })).toBeVisible();

    // 3. Switch mock back to normal -> session check passes and clears circuit break
    await harness.setScenario({ p115: { space_mode: "normal" } });
    await page.getByRole("button", { name: "測試 115 連線" }).click();
    await expect(page.locator(".inline-msg[data-kind='ok']", { hasText: "連線正常：帳號 123***78" })).toBeVisible();
  } finally {
    await harness.teardown();
  }
});

test("CJK & emoji ed2k:// (raw UTF-8 + percent-encoded) + UTF-8 byte cap parity (E3) + cloud task rendering", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);
    await harness.invoke("p115_save_cookies", { cookies: SYNTHETIC_P115_COOKIES });
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { level: 1, name: "擷取與挑選" }).waitFor({ state: "visible" });

    // Oversized UTF-8 CJK ed2k (< 4096 UTF-16 chars, > 4096 UTF-8 bytes) rejected by JS parity check (E3)
    const overUtf8Name = "豚".repeat(1400) + ".mp4"; // 1400 * 3 = 4200 UTF-8 bytes
    expect(overUtf8Name.length).toBeLessThan(4096);
    const overEd2k = makeEd2k(overUtf8Name, 123456, 99);
    const badDialog = await openQuickPaste(page, overEd2k);
    await expect(badDialog.locator(".err-text")).toContainText("無效的 ed2k:// 連結");
    await badDialog.getByRole("button", { name: "關閉" }).click();
    await badDialog.waitFor({ state: "hidden" });

    // Valid raw UTF-8 and %XX percent-encoded CJK + emoji ed2k links
    const rawUtf8Ed2k = makeEd2k("白豚_👑.mp4", 5_368_709_120, 1);
    const encodedName = encodeURIComponent("白豚_👑_編碼.mp4");
    const pctEd2k = makeEd2k(encodedName, 4_294_967_296, 2);

    await quickPasteExpectOk(page, `${rawUtf8Ed2k}\n${pctEd2k}`);
    await navTo(page, "p115");

    const rows = page.locator(".p115-queue-table tbody tr");
    await expect(rows).toHaveCount(2);
    await expect(rows.nth(0)).toContainText("白豚_👑.mp4");
    await expect(rows.nth(1)).toContainText("白豚_👑_編碼.mp4");

    await page.getByRole("button", { name: /批次送至 115 離線（2）/ }).click();
    await expect(page.locator(".inline-msg", { hasText: "批次送出完成：新增 2、已存在 0、失敗 0" })).toBeVisible();

    // Verify mock server received UTF-8 url[0] and url[1] verbatim
    const reqs = await harness.getMockRequests();
    const addReq = reqs.find((r) => r.query.ac?.[0] === "add_task_urls");
    expect(addReq).toBeDefined();
    expect(addReq!.form["url[0]"][0]).toBe(rawUtf8Ed2k);
    expect(addReq!.form["url[1]"][0]).toBe(pctEd2k);

    // Cloud tasks tab renders CJK & emoji names cleanly
    await page.getByRole("tab", { name: "雲端離線進度" }).click();
    await page.getByRole("button", { name: /查詢 115 離線進度/ }).click();
    await expect(page.locator(".p115-cloud-table")).toContainText("白豚_👑_已完成.mp4");
  } finally {
    await harness.teardown();
  }
});

test("mixed paste auto-routing, error isolation, all-invalid rejection (E4), and same-ms double quick-paste (U5)", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  const pageErrors: string[] = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));

  try {
    await harness.openApp(page);

    // 1. All-invalid paste keeps modal open with error text (E4)
    const oversizedAllowlistedMagnet = `${ALLOWLISTED_MAGNET_1}&dn=${"x".repeat(4100)}`;
    const invalidEd2k = "ed2k://|file|broken.mp4|0|00000000000000000000000000000001|/";
    const modal = await openQuickPaste(page, `${oversizedAllowlistedMagnet}\n${invalidEd2k}`);
    await expect(modal.locator(".err-text")).toContainText("格式無效或超過上限");
    await expect(modal).toBeVisible();
    await modal.getByRole("button", { name: "關閉" }).click();
    await modal.waitFor({ state: "hidden" });

    // 2. Mixed paste: JavDB URL + magnet + valid ed2k + malformed ed2k
    const validEd2k = makeEd2k("混貼測試_有效.mp4", 987654321, 5);
    const mixedText = [
      "# comment ignored",
      "https://javdb.com/v/SNOS-192",
      ALLOWLISTED_MAGNET_1,
      validEd2k,
      invalidEd2k,
    ].join("\n");
    await quickPasteExpectOk(page, mixedText);

    const toast = page.locator(".toast-host .toast").last();
    await expect(toast).toContainText("1 筆 JavDB 網址");
    await expect(toast).toContainText("1 筆 Magnet（RD）");
    await expect(toast).toContainText("1 筆 ed2k（115）");
    await expect(toast).toContainText("忽略 1 筆無效");

    // Verify urlBatch & manual magnet group on workspace
    await expect(page.locator("textarea.url-input")).toHaveValue(/https:\/\/javdb\.com\/v\/SNOS-192/);
    await expect(page.locator(".groups-list .group-card")).toHaveCount(1);

    // Click toast action to jump to 115 view
    await toast.getByRole("button", { name: "前往 115 離線" }).click();
    await expect(page.getByRole("heading", { level: 1, name: "115 離線" })).toBeVisible();
    await expect(page.locator(".p115-queue-table tbody tr")).toHaveCount(1);

    // 3. Rapid consecutive quick-pastes (U5 manualGroupSeq collision guard)
    await navTo(page, "workspace");
    await quickPasteExpectOk(page, ALLOWLISTED_MAGNET_2);
    await quickPasteExpectOk(page, ALLOWLISTED_MAGNET_3);
    await expect(page.locator(".groups-list .group-card")).toHaveCount(3);
    expect(pageErrors).toEqual([]);
  } finally {
    await harness.teardown();
  }
});

test("HTTP 302 cookie expiry triggers p115_auth_expired circuit break on add_offline (E1) and task_list (U3)", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);
    await harness.invoke("p115_save_cookies", { cookies: SYNTHETIC_P115_COOKIES });
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { level: 1, name: "擷取與挑選" }).waitFor({ state: "visible" });

    // 1. HTTP 302 on p115_add_offline -> circuit break with 0 retries, items preserved
    const links = [
      makeEd2k("302測試A.mp4", 1_000_000, 11),
      makeEd2k("302測試B.mp4", 2_000_000, 12),
    ];
    await quickPasteExpectOk(page, links.join("\n"));
    await navTo(page, "p115");

    await harness.setScenario({ p115: { add_task_mode: "http_302" } });
    await page.getByRole("button", { name: /批次送至 115 離線（2）/ }).click();

    await expect(page.locator(".inline-msg", { hasText: "熔斷中止（p115_auth_expired）" })).toBeVisible();
    await expect(page.getByRole("button", { name: "前往設定重新登入" })).toBeVisible();
    await expect(page.locator(".inline-msg", { hasText: "剩餘 2 筆保留未送" })).toBeVisible();

    const addReqs = (await harness.getMockRequests()).filter(
      (r) => r.query.ac?.[0] === "add_task_urls",
    );
    expect(addReqs.length).toBe(1);

    // 2. HTTP 302 on p115_task_list also surfaces circuit break banner + re-login button (U3)
    await harness.setScenario({ p115: { task_list_mode: "http_302" } });
    await page.getByRole("tab", { name: "雲端離線進度" }).click();
    await page.getByRole("button", { name: /查詢 115 離線進度/ }).click();

    await expect(page.locator(".inline-msg", { hasText: "熔斷中止（p115_auth_expired）" })).toBeVisible();
    await expect(page.getByRole("button", { name: "前往設定重新登入" })).toBeVisible();
  } finally {
    await harness.teardown();
  }
});

test("top-level 10008 marks all items already_exists (E2), and 911/429 trigger 0-retry circuit breaks", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);
    await harness.invoke("p115_save_cookies", { cookies: SYNTHETIC_P115_COOKIES });
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { level: 1, name: "擷取與挑選" }).waitFor({ state: "visible" });

    const links = [
      makeEd2k("重複測試1.mp4", 1_000_000, 21),
      makeEd2k("重複測試2.mp4", 2_000_000, 22),
      makeEd2k("風控測試3.mp4", 3_000_000, 23),
    ];
    await quickPasteExpectOk(page, links.join("\n"));
    await navTo(page, "p115");

    // 1. Top-level 10008 -> all marked "已存在", unchecked, not failed
    await harness.setScenario({ p115: { add_task_mode: "top_level_10008" } });
    await page.getByRole("button", { name: /批次送至 115 離線（3）/ }).click();
    await expect(page.locator(".inline-msg", { hasText: "新增 0、已存在 3、失敗 0" })).toBeVisible();
    await expect(page.locator(".p115-queue-table tbody .badge", { hasText: "已存在" })).toHaveCount(3);
    await expect(page.locator(".p115-queue-table tbody input[type='checkbox']:checked")).toHaveCount(0);

    // 2. Mixed item results with 911 captcha -> item 0 added, item 1 already_exists, item 2 triggers captcha circuit break
    await page.locator(".p115-queue-table thead input[type='checkbox']").check();
    await harness.setScenario({ p115: { add_task_mode: "mixed_item_results" } });
    await page.getByRole("button", { name: /批次送至 115 離線（3）/ }).click();
    await expect(page.locator(".inline-msg", { hasText: "熔斷中止（p115_captcha_required）" })).toBeVisible();
    await expect(page.locator(".p115-queue-table tbody .badge", { hasText: "已加入" })).toHaveCount(1);
    await expect(page.locator(".p115-queue-table tbody .badge", { hasText: "已存在" })).toHaveCount(1);

    // 3. HTTP 429 -> p115_rate_limited with 0 retries
    await harness.resetMock();
    await page.locator(".p115-queue-table thead input[type='checkbox']").check();
    await harness.setScenario({ p115: { add_task_mode: "http_429" } });
    await page.getByRole("button", { name: /批次送至 115 離線/ }).click();
    await expect(page.locator(".inline-msg", { hasText: "熔斷中止（p115_rate_limited）" })).toBeVisible();

    const reqs429 = (await harness.getMockRequests()).filter(
      (r) => r.query.ac?.[0] === "add_task_urls",
    );
    expect(reqs429.length).toBe(1);
  } finally {
    await harness.teardown();
  }
});

test("wp_path_id saved default vs temporary empty override sends exact form value (E5)", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);
    await harness.invoke("p115_save_cookies", { cookies: SYNTHETIC_P115_COOKIES });
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { level: 1, name: "擷取與挑選" }).waitFor({ state: "visible" });

    await navTo(page, "p115");
    await page.locator("#p115-wp-path-id-input").fill("987654");
    await page.getByRole("button", { name: "存為預設" }).click();
    await expect(page.locator(".inline-msg", { hasText: "已將目標資料夾 ID「987654」存為預設" })).toBeVisible();

    // Send item 1 with saved default 987654
    await quickPasteExpectOk(page, makeEd2k("目錄測試1.mp4", 1_000_000, 41));
    await page.getByRole("button", { name: /批次送至 115 離線（1）/ }).click();
    await expect(page.locator(".inline-msg", { hasText: "新增 1、已存在 0、失敗 0" })).toBeVisible();

    // Clear input to "" WITHOUT clicking "存為預設" -> must send wp_path_id="" (not fallback 987654)
    await page.locator("#p115-wp-path-id-input").fill("");
    await quickPasteExpectOk(page, makeEd2k("目錄測試2.mp4", 2_000_000, 42));
    await page.getByRole("button", { name: /批次送至 115 離線（1）/ }).click();
    await expect(page.locator(".inline-msg", { hasText: "新增 1、已存在 0、失敗 0" })).toBeVisible();

    const addReqs = (await harness.getMockRequests()).filter(
      (r) => r.query.ac?.[0] === "add_task_urls",
    );
    expect(addReqs.length).toBe(2);
    expect(addReqs[0].form.wp_path_id).toEqual(["987654"]);
    // p115.py omits wp_path_id from the upstream form when explicit "" overrides saved default.
    expect(addReqs[1].form.wp_path_id).toBeUndefined();
  } finally {
    await harness.teardown();
  }
});

test("p115_task_list pagination, status mapping, and multiple empty info_hash rows render without Svelte crash (U4)", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  const pageErrors: string[] = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));

  try {
    await harness.openApp(page);
    await harness.invoke("p115_save_cookies", { cookies: SYNTHETIC_P115_COOKIES });
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { level: 1, name: "擷取與挑選" }).waitFor({ state: "visible" });

    await navTo(page, "p115");
    await page.getByRole("tab", { name: "雲端離線進度" }).click();
    await page.getByRole("button", { name: /查詢 115 離線進度/ }).click();

    const table = page.locator(".p115-cloud-table");
    await expect(table.locator("tbody tr")).toHaveCount(6);
    await expect(table).toContainText("無Hash任務A_排隊中.mp4");
    await expect(table).toContainText("無Hash任務B_解析中_🎬.mp4");
    await expect(table.locator("tbody .badge", { hasText: "已完成" })).toHaveCount(1);
    await expect(table.locator("tbody .badge", { hasText: "下載中" })).toHaveCount(1);
    await expect(table.locator("tbody .badge", { hasText: "排隊中" })).toHaveCount(1);
    await expect(table.locator("tbody .badge", { hasText: "解析中" })).toHaveCount(2);
    await expect(table.locator("tbody .badge", { hasText: "失敗" })).toHaveCount(1);
    await expect(page.getByText("第 1 / 2 頁")).toBeVisible();

    await page.getByRole("button", { name: "下一頁" }).click();
    await expect(page.getByText("第 2 / 2 頁")).toBeVisible();
    await expect(table.locator("tbody tr")).toHaveCount(1);
    await expect(table).toContainText("第二頁任務_完結.mp4");

    await page.getByRole("button", { name: "上一頁" }).click();
    await expect(page.getByText("第 1 / 2 頁")).toBeVisible();
    await expect(table.locator("tbody tr")).toHaveCount(6);

    expect(pageErrors).toEqual([]);
  } finally {
    await harness.teardown();
  }
});

test("multi-chunk batch (25 items -> 20+5), isP115Sending logout guard (U7), mid-batch cancel, and p115_qr_complete abort state sync (U6)", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);
    await harness.invoke("p115_save_cookies", { cookies: SYNTHETIC_P115_COOKIES });
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { level: 1, name: "擷取與挑選" }).waitFor({ state: "visible" });

    // 1. Multi-chunk 25 items + logout guard + mid-batch cancel
    const batch25 = Array.from({ length: 25 }, (_, i) =>
      makeEd2k(`分批測試_${String(i + 1).padStart(2, "0")}.mp4`, 1_000_000 + i, 100 + i),
    ).join("\n");
    await quickPasteExpectOk(page, batch25);

    await harness.setScenario({ p115: { delay_ms: 500 } });
    await navTo(page, "p115");
    await page.getByRole("button", { name: /批次送至 115 離線（25）/ }).click();

    // While batch is active (chunk 1 + 2-3.5s inter-chunk sleep), switch to Settings and assert logout is disabled (U7)
    await navTo(page, "settings");
    const logoutBtn = page.getByRole("button", { name: /登出 115/ });
    await expect(logoutBtn).toBeDisabled();

    // Switch back to P115 and cancel before chunk 2 fires
    await navTo(page, "p115");
    await page.getByRole("button", { name: /取消送出/ }).click();
    await expect(page.locator(".inline-msg", { hasText: "已取消送出：新增 20、已存在 0、失敗 0，剩餘 5 筆未送" })).toBeVisible({
      timeout: 10_000,
    });

    const addReqs = (await harness.getMockRequests()).filter(
      (r) => r.query.ac?.[0] === "add_task_urls",
    );
    expect(addReqs.length).toBe(1);
    expect(Object.keys(addReqs[0].form).filter((k) => k.startsWith("url[")).length).toBe(20);

    // 2. U6: Leaving Settings while p115_qr_complete is in-flight still syncs logged-in state
    await harness.resetMock();
    await navTo(page, "settings");
    await page.getByRole("button", { name: /登出 115/ }).click();
    await expect(page.locator(".inline-msg", { hasText: "已登出 115" })).toBeVisible();

    await harness.setScenario({
      p115: {
        qr_poll_steps: [{ status: 2 }],
        qr_exchange: { delay_ms: 800 },
      },
    });
    await page.getByRole("button", { name: "掃碼登入 115" }).click();
    await expect(page.locator(".inline-msg", { hasText: "正在換取登入憑證" })).toBeVisible();

    // Navigate away immediately while p115_qr_complete is in-flight (aborts p115QrAbort)
    await navTo(page, "workspace");

    // Wait for in-flight p115_qr_complete to resolve -> StatusBar & Settings state must sync
    await expect(
      page.locator("footer.statusbar button", { hasText: "115 Cookie" }).locator(".dot"),
    ).toHaveAttribute("data-state", "ok", { timeout: 10_000 });

    await navTo(page, "settings");
    await expect(page.getByText("✓ 已登入（123***78）")).toBeVisible();
  } finally {
    await harness.teardown();
  }
});
