import { expect, test, type Page } from "@playwright/test";
import {
  ALLOWLISTED_MAGNET_1,
  ALLOWLISTED_MAGNET_2,
  ALLOWLISTED_MAGNET_3,
  ALLOWLISTED_MAGNET_4,
  E2EHarness,
  startViteServer,
  SYNTHETIC_RD_TOKEN,
  type ViteServer,
} from "./helpers/harness";

// Additional allowlisted synthetic fixtures from scripts/release-scan-allowlist.txt
// so the RD progress table overflows the 1080x760 viewport and genuinely scrolls.
const EXTRA_ALLOWLISTED_MAGNETS = [
  "magnet:?xt=urn:btih:0000000000000000000000000000000000000001",
  "magnet:?xt=urn:btih:0000000000000000000000000000000000000002",
  "magnet:?xt=urn:btih:0000000000000000000000000000000000000003",
  "magnet:?xt=urn:btih:0201592f00000000000000000000000000000001",
  "magnet:?xt=urn:btih:0201592f00000000000000000000000000000002",
  "magnet:?xt=urn:btih:0201592fdeadbeef0201592fdeadbeef02015920",
];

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

test("RD batch retry button stays sticky while scrolled and retries only failed rows", async ({
  page,
}) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);

    // 1. Configure RD Token via Settings UI
    await navTo(page, "settings");
    await page.locator("#rd-token-input").fill(SYNTHETIC_RD_TOKEN);
    const rdCard = page.locator("section.card", { hasText: "Real-Debrid Token" });
    await rdCard.getByRole("button", { name: "儲存" }).click();
    await expect(rdCard.getByText(/e2e_rd_user.*premium.*點數 1200/)).toBeVisible();

    // 2. Configure mock RD server: 2 specific magnets fail with HTTP 500 on first addMagnet, succeed on retry
    await harness.setScenario({
      rd: {
        mode: "instant_cache",
        torrent_modes: {
          aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa: "fail_once_500",
          bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb: "fail_once_500",
        },
      },
    });

    // 3. Import 10 magnets (2 will fail once + 8 succeed) via + 快速貼上
    const allMagnets = [
      ALLOWLISTED_MAGNET_1,
      ALLOWLISTED_MAGNET_2,
      ALLOWLISTED_MAGNET_3,
      ALLOWLISTED_MAGNET_4,
      ...EXTRA_ALLOWLISTED_MAGNETS,
    ];
    await navTo(page, "workspace");
    await page.getByRole("button", { name: "+ 快速貼上" }).click();
    await page.locator("#quick-paste-textarea").fill(allMagnets.join("\n"));
    await page.getByRole("button", { name: "加入並自動分流" }).click();

    const bulkBar = page.getByRole("region", { name: "批次送出操作列" });
    await expect(bulkBar.getByRole("button", { name: /送至 RD/ })).toBeVisible();
    await bulkBar.getByRole("button", { name: /送至 RD/ }).click();

    // 4. Switch to RD tasks view and wait for the batch to settle (8 completed, 2 failed)
    await navTo(page, "rd");
    const progressTable = page.locator(".rd-progress-table");
    await expect(progressTable.locator("tbody tr")).toHaveCount(allMagnets.length);
    await expect(progressTable.locator("tbody .badge", { hasText: "已完成" })).toHaveCount(8, {
      timeout: 20_000,
    });
    await expect(progressTable.locator("tbody .badge", { hasText: "失敗" })).toHaveCount(2, {
      timeout: 20_000,
    });

    const batchRetryBtn = page.getByRole("button", { name: "批次重試失敗項（2）" });
    await expect(batchRetryBtn).toBeVisible();
    await expect(batchRetryBtn).toBeEnabled();

    // 5. Scroll down to the bottom of the workspace scroll container and confirm sticky bar keeps button in viewport
    const scrollInfo = await page.locator("main.workspace-scroll").evaluate((el) => {
      el.scrollTop = el.scrollHeight;
      return {
        scrollHeight: el.scrollHeight,
        clientHeight: el.clientHeight,
        scrollTop: el.scrollTop,
      };
    });
    expect(scrollInfo.scrollHeight).toBeGreaterThan(scrollInfo.clientHeight);
    expect(scrollInfo.scrollTop).toBeGreaterThan(0);

    await expect(batchRetryBtn).toBeVisible();
    const btnBox = await batchRetryBtn.boundingBox();
    const viewport = page.viewportSize()!;
    expect(btnBox).not.toBeNull();
    expect(btnBox!.y).toBeGreaterThanOrEqual(0);
    expect(btnBox!.y + btnBox!.height).toBeLessThanOrEqual(viewport.height);
    // Sticky summary bar stays pinned near the top of the workspace scroll area
    expect(btnBox!.y).toBeLessThan(200);

    // 6. Click 批次重試失敗項（2） directly while scrolled -> both failed rows succeed and button disappears
    await batchRetryBtn.click();

    await expect(progressTable.locator("tbody .badge", { hasText: "已完成" })).toHaveCount(
      allMagnets.length,
      { timeout: 20_000 },
    );
    await expect(progressTable.locator("tbody .badge", { hasText: "失敗" })).toHaveCount(0);
    await expect(progressTable.locator(".link-row input")).toHaveCount(allMagnets.length);
    await expect(page.getByRole("button", { name: /批次重試失敗項/ })).toHaveCount(0);

    // 7. Confirm mock server saw exactly 12 addMagnet requests (10 initial + 2 retried)
    const addMagnetReqs = (await harness.getMockRequests()).filter(
      (r) => r.method === "POST" && r.path === "/rest/1.0/torrents/addMagnet",
    );
    expect(addMagnetReqs).toHaveLength(allMagnets.length + 2);
  } finally {
    await harness.teardown();
  }
});

test("RD reuses existing torrent when sending the same magnet a second time", async ({ page }) => {
  const harness = await E2EHarness.start({ viteUrl: vite.baseUrl });
  try {
    await harness.openApp(page);

    // 1. Configure RD Token via Settings UI
    await navTo(page, "settings");
    await page.locator("#rd-token-input").fill(SYNTHETIC_RD_TOKEN);
    const rdCard = page.locator("section.card", { hasText: "Real-Debrid Token" });
    await rdCard.getByRole("button", { name: "儲存" }).click();
    await expect(rdCard.getByText(/e2e_rd_user.*premium.*點數 1200/)).toBeVisible();

    // 2. Import 1 magnet via + 快速貼上 and send to RD
    await navTo(page, "workspace");
    await page.getByRole("button", { name: "+ 快速貼上" }).click();
    await page.locator("#quick-paste-textarea").fill(ALLOWLISTED_MAGNET_1);
    await page.getByRole("button", { name: "加入並自動分流" }).click();

    const bulkBar = page.getByRole("region", { name: "批次送出操作列" });
    await expect(bulkBar.getByRole("button", { name: /送至 RD/ })).toBeVisible();
    await bulkBar.getByRole("button", { name: /送至 RD/ }).click();

    // 3. Switch to RD view and confirm first send completes with download link
    await navTo(page, "rd");
    const progressTable = page.locator(".rd-progress-table");
    await expect(progressTable.locator("tbody .badge", { hasText: "已完成" })).toHaveCount(1, {
      timeout: 20_000,
    });
    await expect(progressTable.locator(".link-row input")).toHaveCount(1);
    const firstLink = await progressTable.locator(".link-row input").first().inputValue();
    expect(firstLink).toContain("https://download.real-debrid.com/");

    const firstRequests = await harness.getMockRequests();
    const addMagnetAfterFirst = firstRequests.filter(
      (r) => r.method === "POST" && r.path === "/rest/1.0/torrents/addMagnet",
    );
    const unrestrictAfterFirst = firstRequests.filter(
      (r) => r.method === "POST" && r.path === "/rest/1.0/unrestrict/link",
    );
    expect(addMagnetAfterFirst).toHaveLength(1);
    expect(unrestrictAfterFirst).toHaveLength(1);

    // 4. Return to workspace and send the SAME magnet again
    await navTo(page, "workspace");
    await expect(bulkBar.getByRole("button", { name: /送至 RD/ })).toBeVisible();
    await bulkBar.getByRole("button", { name: /送至 RD/ }).click();

    // 5. Wait for the second send to actually complete (unrestrict called a 2nd time via reuse),
    //    then verify UI shows completed + download link and addMagnet count is still 1.
    await expect
      .poll(
        async () =>
          (await harness.getMockRequests()).filter(
            (r) => r.method === "POST" && r.path === "/rest/1.0/unrestrict/link",
          ).length,
        { timeout: 20_000 },
      )
      .toBe(2);

    await navTo(page, "rd");
    await expect(progressTable.locator("tbody .badge", { hasText: "已完成" })).toHaveCount(1, {
      timeout: 20_000,
    });
    await expect(progressTable.locator(".link-row input")).toHaveCount(1);
    const secondLink = await progressTable.locator(".link-row input").first().inputValue();
    expect(secondLink).toBe(firstLink);

    const addMagnetAfterSecond = (await harness.getMockRequests()).filter(
      (r) => r.method === "POST" && r.path === "/rest/1.0/torrents/addMagnet",
    );
    expect(addMagnetAfterSecond).toHaveLength(1);
  } finally {
    await harness.teardown();
  }
});
