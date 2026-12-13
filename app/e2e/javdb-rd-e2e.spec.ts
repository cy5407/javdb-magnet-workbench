import { expect, test, type Page } from "@playwright/test";
import {
  ALLOWLISTED_JDB_COOKIES,
  ALLOWLISTED_MAGNET_1,
  ALLOWLISTED_MAGNET_2,
  E2EHarness,
  startViteServer,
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

test("JavDB mock scrape -> filter/sort -> copy magnet -> save RD token -> send magnet -> completed & pending/retry flow", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);

    // 1. Save JavDB cookies & RD token via Settings UI
    await navTo(page, "settings");
    await page.getByRole("button", { name: "貼上新 cookies" }).click();
    await page.locator('textarea[placeholder*="_jdb_session"]').fill(ALLOWLISTED_JDB_COOKIES);
    await page.getByRole("button", { name: "儲存到認證管理員" }).click();
    await expect(page.locator(".inline-msg", { hasText: "cookies 已加密儲存到憑證管理員" })).toBeVisible();

    await page.locator("#rd-token-input").fill(SYNTHETIC_RD_TOKEN);
    const rdCard = page.locator("section.card", { hasText: "Real-Debrid Token" });
    await rdCard.getByRole("button", { name: "儲存" }).click();
    await expect(rdCard.getByText(/e2e_rd_user.*premium.*點數 1200/)).toBeVisible();
    await expect(
      page.locator("footer.statusbar button", { hasText: "RD Token" }).locator(".dot"),
    ).toHaveAttribute("data-state", "ok");

    // Verify mock /rest/1.0/user saw Bearer token
    const userReqs = (await harness.getMockRequests()).filter((r) => r.path === "/rest/1.0/user");
    expect(userReqs.length).toBeGreaterThanOrEqual(1);
    expect(userReqs[0].headers.Authorization ?? userReqs[0].headers.authorization).toBe(
      `Bearer ${SYNTHETIC_RD_TOKEN}`,
    );

    // Set cache_wait_seconds to minimum (5s) so the pending branch settles quickly
    await page.locator(".settings-nav").getByRole("button", { name: "下載偏好" }).click();
    await page.locator("#set-cache-wait").fill("5");
    await page.getByRole("button", { name: /儲存設定/ }).click();
    await expect(page.locator(".inline-msg", { hasText: "設定已儲存" })).toBeVisible();

    // 2. JavDB scrape
    await navTo(page, "workspace");
    await page.locator("textarea.url-input").fill("https://javdb.com/v/SNOS-192");
    await page.getByRole("button", { name: "開始擷取" }).click();

    const javdbTable = page.locator(".javdb-table");
    await expect(javdbTable.locator("tbody tr")).toHaveCount(2);
    await expect(javdbTable).toContainText("SNOS-192-FHD.mp4");
    await expect(javdbTable).toContainText("SNOS-192-SD.mp4");

    // 3. Filter (HD only) & Sort (size asc/desc)
    await page.getByLabel("只顯示高清").check();
    await expect(javdbTable.locator("tbody tr")).toHaveCount(1);
    await expect(javdbTable).toContainText("SNOS-192-FHD.mp4");

    await page.getByRole("button", { name: "重置" }).click();
    await expect(javdbTable.locator("tbody tr")).toHaveCount(2);

    // Sort by size ascending: 1.20GB SD comes first, then click again for descending: 5.67GB FHD comes first
    await javdbTable.locator("th button", { hasText: "大小" }).click();
    await expect(javdbTable.locator("tbody tr").first()).toContainText("SNOS-192-SD.mp4");
    await javdbTable.locator("th button", { hasText: "大小" }).click();
    await expect(javdbTable.locator("tbody tr").first()).toContainText("SNOS-192-FHD.mp4");

    // 4. Copy single magnet + bulk copy verified against /__e2e/clipboard
    await harness.clearClipboard();
    await javdbTable.locator("tbody tr").first().getByRole("button", { name: "複製" }).click();
    await expect(page.locator(".toast-host .toast").last()).toContainText("已複製");
    const singleClip = await harness.getClipboard();
    expect(singleClip.text).toBe(ALLOWLISTED_MAGNET_1);

    await harness.clearClipboard();
    await page
      .getByRole("region", { name: "批次送出操作列" })
      .getByRole("button", { name: /複製已勾選（2）/ })
      .click();
    await expect(page.locator(".toast-host .toast").last()).toContainText("已複製 2 個磁力連結");
    const bulkClip = await harness.getClipboard();
    expect(bulkClip.text.split("\n")).toEqual([ALLOWLISTED_MAGNET_1, ALLOWLISTED_MAGNET_2]);

    // 5. Send both to RD: magnet 1 completes immediately, magnet 2 goes to pending
    await harness.setScenario({
      rd: {
        mode: "instant_cache",
        torrent_modes: {
          aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa: "always_pending",
        },
      },
    });
    await page
      .getByRole("region", { name: "批次送出操作列" })
      .getByRole("button", { name: /送至 RD/ })
      .click();
    await page.getByRole("button", { name: "全部送出（2）" }).click();

    await navTo(page, "rd");
    const progressTable = page.locator(".rd-progress-table");
    await expect(progressTable.locator("tbody tr")).toHaveCount(2);
    await expect(progressTable.getByText("已完成")).toBeVisible({ timeout: 15_000 });
    await expect(progressTable.getByText("RD 處理中")).toBeVisible({ timeout: 15_000 });
    await expect(progressTable.locator(".link-row input")).toHaveValue(
      /https:\/\/download\.real-debrid\.com\/e2e\/.+\/SNOS-192\.mp4/,
    );

    // 6. Pending tab -> update mock so torrent completes on retry -> retryAllPending resolves it
    await page.getByRole("tab", { name: /待處理佇列（1）/ }).click();
    await expect(page.locator(".rd-pending-table tbody tr")).toHaveCount(1);

    await harness.clearClipboard();
    await harness.setScenario({
      rd: {
        torrent_modes: {
          "*": "pending_then_completed",
        },
        pending_polls: 0,
      },
    });
    await page.getByRole("button", { name: "全部重試（查 RD）" }).click();
    await expect(page.locator(".inline-msg", { hasText: "重試完成：1 個完成" })).toBeVisible({
      timeout: 15_000,
    });
    await expect(page.getByRole("tab", { name: "待處理佇列（0）" })).toBeVisible();

    const retryClip = await harness.getClipboard();
    expect(retryClip.text).toMatch(/^https:\/\/download\.real-debrid\.com\/e2e\/.+\/SNOS-192\.mp4$/);

    // Progress tab now shows both rows completed & bulk copy copies 2 links
    await page.getByRole("tab", { name: /本次下載連結（2）/ }).click();
    await expect(progressTable.locator("tbody .badge", { hasText: "已完成" })).toHaveCount(2);

    await harness.clearClipboard();
    await page.getByRole("button", { name: "複製 2 條下載連結" }).click();
    await expect(page.locator(".toast-host .toast").last()).toContainText("已複製 2 條 RD 下載連結");
    const finalClip = await harness.getClipboard();
    expect(finalClip.text.split("\n").length).toBe(2);
  } finally {
    await harness.teardown();
  }
});
