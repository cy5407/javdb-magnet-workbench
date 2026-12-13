import { expect, test, type Page } from "@playwright/test";
import {
  ALLOWLISTED_JDB_COOKIES,
  E2EHarness,
  makeEd2k,
  startViteServer,
  SYNTHETIC_P115_COOKIES,
  SYNTHETIC_RD_TOKEN,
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

async function quickPaste(page: Page, text: string): Promise<void> {
  await page.locator(".workspace-header").getByRole("button", { name: "+ 快速貼上" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.waitFor({ state: "visible" });
  await page.locator("#quick-paste-textarea").fill(text);
  await dialog.getByRole("button", { name: /加入並自動分流/ }).click();
  await dialog.waitFor({ state: "hidden" });
}

async function assertViewportContainment(page: Page, label: string): Promise<void> {
  const report = await page.evaluate((ctxLabel) => {
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const docScrollW = document.documentElement.scrollWidth;
    const issues: string[] = [];

    if (docScrollW > vw) {
      issues.push(`${ctxLabel}: document scrollWidth=${docScrollW} > innerWidth=${vw}`);
    }

    const isActuallyVisible = (el: Element): boolean => {
      const style = window.getComputedStyle(el);
      if (style.display === "none" || style.visibility === "hidden") return false;
      if ((el as HTMLElement).closest("[hidden]")) return false;
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    };

    for (const card of document.querySelectorAll(".card")) {
      if (!isActuallyVisible(card)) continue;
      const r = card.getBoundingClientRect();
      if (r.left < -1 || r.right > vw + 1) {
        issues.push(`${ctxLabel}: .card overflows viewport (left=${r.left.toFixed(1)}, right=${r.right.toFixed(1)}, vw=${vw})`);
      }
    }

    for (const wrap of document.querySelectorAll(".table-wrap")) {
      if (!isActuallyVisible(wrap)) continue;
      const wrapRect = wrap.getBoundingClientRect();
      if (wrapRect.right > vw + 1) {
        issues.push(`${ctxLabel}: .table-wrap right=${wrapRect.right.toFixed(1)} > vw=${vw}`);
      }
      const table = wrap.querySelector("table.data-table");
      if (table && isActuallyVisible(table)) {
        if (table.scrollWidth > wrap.clientWidth + 1) {
          issues.push(
            `${ctxLabel}: table.scrollWidth=${table.scrollWidth} > tableWrap.clientWidth=${wrap.clientWidth}`,
          );
        }
        const tableRect = table.getBoundingClientRect();
        if (tableRect.right > vw + 1) {
          issues.push(`${ctxLabel}: table right=${tableRect.right.toFixed(1)} > vw=${vw}`);
        }
      }
    }

    for (const btn of document.querySelectorAll("main button, .bulk-bar button, .statusbar button")) {
      if (!isActuallyVisible(btn)) continue;
      const r = btn.getBoundingClientRect();
      if (r.right > vw + 1 || r.left < -1) {
        issues.push(
          `${ctxLabel}: button "${btn.textContent?.trim()}" clipped (left=${r.left.toFixed(1)}, right=${r.right.toFixed(1)}, vw=${vw})`,
        );
      }
      if (r.bottom > vh + 1 && !btn.closest(".workspace-scroll")) {
        issues.push(
          `${ctxLabel}: fixed/footer button "${btn.textContent?.trim()}" bottom=${r.bottom.toFixed(1)} > vh=${vh}`,
        );
      }
    }

    return issues;
  }, label);

  expect(report, `Containment issues for ${label}`).toEqual([]);
}

test("default 1080x760 has zero overflow or right-edge clipping across all views and sub-tabs", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);

    // Seed JavDB cookies, RD token, and 115 cookies so all views carry real populated tables.
    await harness.invoke("save_cookies", { cookies: ALLOWLISTED_JDB_COOKIES });
    await harness.invoke("rd_save_token", { token: SYNTHETIC_RD_TOKEN });
    await harness.invoke("p115_save_cookies", { cookies: SYNTHETIC_P115_COOKIES });
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { level: 1, name: "擷取與挑選" }).waitFor({ state: "visible" });

    // 1. Workspace with scraped JavDB table
    await page.locator("textarea.url-input").fill("https://javdb.com/v/SNOS-192");
    await page.getByRole("button", { name: "開始擷取" }).click();
    await expect(page.locator(".javdb-table")).toBeVisible();
    await assertViewportContainment(page, "workspace-populated");

    // 2. Send one magnet to RD (completed) and another as pending so both RD sub-tabs have rows
    await harness.setScenario({
      rd: {
        mode: "instant_cache",
        torrent_modes: {
          aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa: "always_pending",
        },
      },
    });
    // Set cache_wait_seconds to 5 for fast pending test
    await navTo(page, "settings");
    await page.locator(".settings-nav").getByRole("button", { name: "下載偏好" }).click();
    await page.locator("#set-cache-wait").fill("5");
    await page.getByRole("button", { name: /儲存設定/ }).click();
    await expect(page.locator(".inline-msg", { hasText: "設定已儲存" })).toBeVisible();

    await navTo(page, "workspace");
    // Uncheck low-likelihood prompt by selecting RD candidates or sending both and confirming
    await page.getByRole("region", { name: "批次送出操作列" }).getByRole("button", { name: /送至 RD/ }).click();
    const confirmAll = page.getByRole("button", { name: /全部送出/ });
    if (await confirmAll.isVisible()) {
      await confirmAll.click();
    }
    await navTo(page, "rd");
    await expect(page.locator(".rd-progress-table tbody tr")).toHaveCount(2, { timeout: 20_000 });
    await expect(page.locator(".rd-progress-table").getByText("已完成")).toBeVisible({
      timeout: 15_000,
    });
    await expect(page.locator(".rd-progress-table").getByText("RD 處理中")).toBeVisible({
      timeout: 15_000,
    });
    await assertViewportContainment(page, "rd-progress-tab");

    // Check .link-row input width stays inside card
    const linkInputOk = await page.evaluate(() => {
      const input = document.querySelector(".link-row input") as HTMLInputElement | null;
      const card = input?.closest(".card");
      if (!input || !card) return false;
      const ir = input.getBoundingClientRect();
      const cr = card.getBoundingClientRect();
      return ir.right <= cr.right + 1 && ir.width > 50;
    });
    expect(linkInputOk).toBe(true);

    // RD Pending sub-tab
    await page.getByRole("tab", { name: /待處理佇列/ }).click();
    await expect(page.locator(".rd-pending-table tbody tr")).toHaveCount(1);
    await assertViewportContainment(page, "rd-pending-tab");

    // 3. 115 Queue with long CJK + emoji filenames & ed2k_redacted
    const longCjkEd2k = makeEd2k(
      "白豚_👑_超長中文測試檔案名稱_第一卷_第二集_繁體中文測試_4K_HDR_1080P_完整版_無碼流出.mp4",
      5_368_709_120,
      1,
    );
    const secondEd2k = makeEd2k("SNOS-192_測試特典_🎬.mkv", 2_147_483_648, 2);
    await quickPaste(page, `${longCjkEd2k}\n${secondEd2k}`);

    await navTo(page, "p115");
    await expect(page.locator(".p115-queue-table tbody tr")).toHaveCount(2);
    await assertViewportContainment(page, "p115-queue-tab");

    // Explicitly verify "狀態" and "動作" headers and row buttons sit completely within viewport
    const p115Columns = await page.evaluate(() => {
      const vw = window.innerWidth;
      const table = document.querySelector(".p115-queue-table");
      if (!table) return null;
      const headers = Array.from(table.querySelectorAll("thead th")).map((th) => ({
        text: th.textContent?.trim() ?? "",
        right: th.getBoundingClientRect().right,
        left: th.getBoundingClientRect().left,
      }));
      const removeBtn = table.querySelector("tbody button");
      const removeRect = removeBtn?.getBoundingClientRect();
      return { vw, headers, removeRight: removeRect?.right ?? -1 };
    });
    expect(p115Columns).not.toBeNull();
    const statusHdr = p115Columns!.headers.find((h) => h.text === "狀態");
    const actionHdr = p115Columns!.headers.find((h) => h.text === "動作");
    expect(statusHdr).toBeDefined();
    expect(actionHdr).toBeDefined();
    expect(statusHdr!.right).toBeLessThanOrEqual(p115Columns!.vw);
    expect(actionHdr!.right).toBeLessThanOrEqual(p115Columns!.vw);
    expect(p115Columns!.removeRight).toBeLessThanOrEqual(p115Columns!.vw);

    // 4. 115 Cloud sub-tab
    await page.getByRole("tab", { name: "雲端離線進度" }).click();
    await page.getByRole("button", { name: /查詢 115 離線進度/ }).click();
    await expect(page.locator(".p115-cloud-table tbody tr")).toHaveCount(6);
    await assertViewportContainment(page, "p115-cloud-tab");

    // 5. Settings sections
    await navTo(page, "settings");
    for (const sec of ["帳號與憑證", "下載偏好", "外觀與目錄", "維護與匯入"] as const) {
      await page.locator(".settings-nav").getByRole("button", { name: sec }).click();
      await assertViewportContainment(page, `settings-${sec}`);
    }
  } finally {
    await harness.teardown();
  }
});

test("narrow viewports (< 860px: 800x700 and 720x560) collapse sidebar to 56px icon rail with zero horizontal overflow", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);

    const longEd2k = makeEd2k("窄視窗測試_白豚_👑_超長文件名測試.mp4", 1_073_741_824, 10);
    await quickPaste(page, longEd2k);

    for (const vp of [
      { width: 800, height: 700 },
      { width: 720, height: 560 },
    ]) {
      await page.setViewportSize(vp);
      await expect(page.locator("aside.sidebar")).toHaveCSS("width", "56px");

      const sidebarState = await page.evaluate(() => {
        const aside = document.querySelector("aside.sidebar");
        const brandName = document.querySelector(".brand-name");
        const navLabel = document.querySelector(".nav-label");
        return {
          width: aside ? Math.round(aside.getBoundingClientRect().width) : -1,
          brandVisible: brandName ? window.getComputedStyle(brandName).display !== "none" : true,
          labelVisible: navLabel ? window.getComputedStyle(navLabel).display !== "none" : true,
        };
      });
      expect(sidebarState.width).toBe(56);
      expect(sidebarState.brandVisible).toBe(false);
      expect(sidebarState.labelVisible).toBe(false);

      for (const nav of ["workspace", "p115", "rd", "settings"] as const) {
        await navTo(page, nav);
        const overflow = await page.evaluate(() => ({
          scrollW: document.documentElement.scrollWidth,
          innerW: window.innerWidth,
        }));
        expect(
          overflow.scrollW,
          `viewport ${vp.width}x${vp.height} nav=${nav} horizontal overflow`,
        ).toBeLessThanOrEqual(overflow.innerW);
      }
    }
  } finally {
    await harness.teardown();
  }
});

test("high scaling (deviceScaleFactor 1.5 + ui.scale 1.5 and 2.0) preserves StatusBar and Settings layout", async ({
  browser,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  const context = await browser.newContext({
    viewport: { width: 1080, height: 760 },
    deviceScaleFactor: 1.5,
  });
  const page = await context.newPage();

  try {
    await harness.openApp(page);
    await navTo(page, "settings");
    await page.locator(".settings-nav").getByRole("button", { name: "外觀與目錄" }).click();

    for (const scaleVal of ["1.5", "2.0"]) {
      const expectedPx = `${parseFloat(scaleVal) * 16}px`;
      await page.locator("#set-scale").selectOption(scaleVal);
      await page.getByRole("button", { name: "儲存外觀設定" }).click();
      await expect(page.locator("#set-scale")).toHaveValue(scaleVal);
      await expect(page.locator("html")).toHaveCSS("font-size", expectedPx);

      const metrics = await page.evaluate(() => {
        const rootFontSize = document.documentElement.style.fontSize;
        const bar = document.querySelector("footer.statusbar")!;
        const barRect = bar.getBoundingClientRect();
        const barButtons = Array.from(bar.querySelectorAll("button")).map((b) => {
          const r = b.getBoundingClientRect();
          return {
            text: b.textContent?.trim() ?? "",
            top: r.top,
            bottom: r.bottom,
            left: r.left,
            right: r.right,
          };
        });
        return {
          rootFontSize,
          docScrollW: document.documentElement.scrollWidth,
          innerW: window.innerWidth,
          innerH: window.innerHeight,
          barHeight: barRect.height,
          barTop: barRect.top,
          barBottom: barRect.bottom,
          barButtons,
        };
      });

      expect(metrics.rootFontSize).toBe(expectedPx);
      expect(metrics.barHeight).toBeGreaterThanOrEqual(30);
      expect(metrics.barBottom).toBeLessThanOrEqual(metrics.innerH + 1);
      expect(metrics.docScrollW).toBeLessThanOrEqual(metrics.innerW);
      for (const btn of metrics.barButtons) {
        expect(btn.top, `StatusBar button "${btn.text}" clipped at top`).toBeGreaterThanOrEqual(
          metrics.barTop - 1,
        );
        expect(btn.bottom, `StatusBar button "${btn.text}" clipped at bottom`).toBeLessThanOrEqual(
          metrics.barBottom + 1,
        );
      }

      await assertViewportContainment(page, `high-scale-${scaleVal}-appearance`);
      await page.locator(".settings-nav").getByRole("button", { name: "帳號與憑證" }).click();
      await assertViewportContainment(page, `high-scale-${scaleVal}-accounts`);
      await page.locator(".settings-nav").getByRole("button", { name: "外觀與目錄" }).click();
    }
  } finally {
    await context.close();
    await harness.teardown();
  }
});

test("UX responsiveness: slow 1500ms mock keeps tabs responsive, cancel flips immediately to 取消中…, and double-clicks do not fire duplicate RPCs", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);
    await harness.invoke("p115_save_cookies", { cookies: SYNTHETIC_P115_COOKIES });
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.getByRole("heading", { level: 1, name: "擷取與挑選" }).waitFor({ state: "visible" });

    // Test 1: Double-click protection on cloud task list with slow mock response
    await harness.setScenario({ p115: { delay_ms: 800 } });
    await navTo(page, "p115");
    await page.getByRole("tab", { name: "雲端離線進度" }).click();

    const loadTasksBtn = page.getByRole("button", { name: /查詢 115 離線進度/ });
    await loadTasksBtn.dblclick();
    await expect(page.locator(".p115-cloud-table tbody tr")).toHaveCount(6);

    const reqsAfterDbl = await harness.getMockRequests();
    const taskListCalls = reqsAfterDbl.filter(
      (r) => r.path === "/web/lixian/" && r.query.ac?.[0] === "task_lists",
    );
    expect(taskListCalls.length).toBe(1);

    // Test 2: Non-blocking tab switch + immediate "取消中…" during 1500ms add_task_urls
    await harness.resetMock();
    await harness.setScenario({ p115: { delay_ms: 1500 } });
    await page.getByRole("tab", { name: /待送清單/ }).click();

    const items = [
      makeEd2k("慢回應測試A.mp4", 1_000_000, 1),
      makeEd2k("慢回應測試B.mp4", 2_000_000, 2),
    ];
    await quickPaste(page, items.join("\n"));

    await page.getByRole("button", { name: /批次送至 115 離線/ }).click();

    // Send button immediately indicates sending state
    await expect(page.getByRole("button", { name: "送出中…" })).toBeVisible();
    await expect(page.getByRole("button", { name: "送出中…" })).toBeDisabled();

    // UI remains non-blocking: switching tabs works immediately while RPC is in-flight
    await navTo(page, "workspace");
    await expect(page.getByRole("heading", { level: 1, name: "擷取與挑選" })).toBeVisible();
    await navTo(page, "p115");
    await expect(page.getByRole("heading", { level: 1, name: "115 離線" })).toBeVisible();

    // Clicking "取消送出" immediately flips label to "取消中…" and disables button
    const cancelBtn = page.getByRole("button", { name: "取消送出" });
    await cancelBtn.click();
    const cancelingBtn = page.getByRole("button", { name: "取消中…" });
    await expect(cancelingBtn).toBeVisible();
    await expect(cancelingBtn).toBeDisabled();

    // Wait for in-flight RPC to settle
    await expect(page.locator(".inline-msg", { hasText: "批次送出完成" })).toBeVisible({
      timeout: 10_000,
    });
  } finally {
    await harness.teardown();
  }
});
