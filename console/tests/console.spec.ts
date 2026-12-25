import { test, expect, type Page } from "@playwright/test";
const click = (p: Page, name: string) =>
  p.getByRole("button", { name, exact: true }).click();
const close = (p: Page) => click(p, "Close");
const status = (p: Page) => p.getByRole("dialog").locator(".badge");
async function run(p: Page, title: string) {
  await p.locator(".scenarios button").filter({ hasText: title }).click();
  await click(p, "Run scenario");
  await expect(status(p)).toBeVisible();
}
test.beforeEach(async ({ page }) => {
  await page.goto("/");
  await expect(
    page.getByText("Private sandbox", { exact: false }),
  ).toBeVisible();
  await expect(page.locator("button.live")).toHaveText("Live");
});
test.afterEach(async ({ page }) => {
  await page.evaluate(() =>
    fetch("/v1/sandbox/session", { method: "DELETE" }).then((r) => r.status),
  );
});

test("SSE, pause, recovery, persisted approval, search and filters", async ({
  page,
}) => {
  await click(page, "Pause feed");
  const inject = () =>
    page.evaluate(async () => {
      const r = await fetch("/v1/chaos/run-scenario", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scenario: "high_refund" }),
      });
      return (await r.json()).action_ids[0];
    });
  const uid = await inject();
  await expect(page.locator(".reviews article")).toHaveCount(0);
  await click(page, "Resume feed");
  await expect(page.locator(".reviews article")).toHaveCount(1);
  await inject();
  await expect(page.locator(".reviews article")).toHaveCount(2);
  await page.reload();
  await page
    .locator(".reviews article")
    .last()
    .getByRole("button", { name: "Approve" })
    .click();
  await expect(page.locator(".reviews article")).toHaveCount(1);
  await click(page, "Reject");
  await expect(page.locator(".reviews article")).toHaveCount(0);
  await page.getByText("View all").click();
  await page.getByLabel("Status", { exact: true }).selectOption("succeeded");
  await page.getByPlaceholder("Search actions or agents").fill(uid);
  await page.locator(".pane button.tr").click();
  await expect(status(page)).toHaveText("Succeeded");
  await expect(page.getByText("Approved by reviewer")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByPlaceholder("Search actions or agents")).toHaveValue(
    uid,
  );
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("confirmed failure, edited replay, approval and original link", async ({
  page,
}) => {
  await click(page, "Run scenario");
  const amount = page.getByLabel("USD per action");
  await amount.fill("0");
  await expect(
    page.getByRole("button", { name: "Run scenario", exact: true }),
  ).toBeDisabled();
  await amount.fill("207");
  await click(page, "Run scenario");
  await expect(status(page)).toHaveText("Pending");
  await expect(page.getByRole("dialog")).toContainText("207");
  await click(page, "Reject");
  await close(page);
  await run(page, "Service unavailable");
  await expect(status(page)).toHaveText("Dead letter", { timeout: 12000 });
  await expect(
    page.locator(".step").filter({ hasText: "HTTP 503" }),
  ).toHaveCount(3);
  await close(page);
  await page.getByRole("button", { name: /Dead letters/ }).click();
  await page.locator(".item").click();
  await page.getByLabel("Replay payload").fill("bad");
  await click(page, "Replay with policy check");
  await expect(page.getByText("Enter a valid JSON object.")).toBeVisible();
  await page
    .getByLabel("Replay payload")
    .fill('{"amount":150,"currency":"USD"}');
  await click(page, "Replay with policy check");
  await expect(status(page)).toHaveText("Pending");
  await click(page, "Approve");
  await expect(status(page)).toHaveText("Succeeded");
  await page.getByText("Original action").click();
  await expect(status(page)).toHaveText("Dead letter");
  await expect(page.getByLabel("Replay payload")).toHaveCount(0);
  await close(page);
  await expect(page.getByText("No unresolved failures.")).toBeVisible();
});

test("policy dry run, recovery after response loss and circuit reset", async ({
  page,
}) => {
  await click(page, "Policies");
  await expect(page.locator("output")).toHaveText("REQUIRE_APPROVAL");
  await page.getByLabel("Limit in USD").fill("200");
  await click(page, "Save policy");
  await expect(page.locator("output")).toHaveText("ALLOW");
  await click(page, "Chaos Lab");
  await run(page, "Lost response");
  await expect(status(page)).toHaveText("Succeeded");
  await expect(
    page.locator(".step").filter({ hasText: "uncertain" }),
  ).toHaveCount(1);
  await close(page);
  await run(page, "Trip circuit breaker");
  await close(page);
  await click(page, "Circuits");
  await click(page, "Reset circuit");
  await expect(page.getByText("Closed · Ready for requests")).toBeVisible();
});

test("mobile navigation, review and session reset", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  const fits = async () =>
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(375);
  await fits();
  await click(page, "فارسی");
  await expect(page.locator("html")).toHaveAttribute("dir", "rtl");
  await page.reload();
  await expect(page.getByText("اولین سناریو را انتخاب کنید")).toBeVisible();
  await fits();
  await page.locator(".choices button").first().click();
  await expect(status(page)).toHaveText("منتظر تأیید");
  const box = await page.getByRole("dialog").boundingBox();
  expect(Math.abs(box!.x + box!.width / 2 - 187.5)).toBeLessThan(2);
  await click(page, "رد درخواست");
  await expect(status(page)).toHaveText("رد شده");
  await click(page, "بستن");
  await expect(page.getByText("ترافیک عملیات")).toBeVisible();
  await fits();
  await click(page, "English");
  await click(page, "Open navigation");
  await click(page, "Chaos Lab");
  await fits();
  await run(page, "High-value refund");
  await click(page, "Approve");
  await expect(status(page)).toHaveText("Succeeded");
  await close(page);
  await close(page);
  await click(page, "Open navigation");
  await click(page, "Reset demo");
  await click(page, "Reset now");
  await expect(page.getByRole("heading", { name: "Overview" })).toBeVisible();
  await expect(page.locator("button.tr")).toHaveCount(0);
});
