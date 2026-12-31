import { test, expect } from "@playwright/test";

test("operator can inspect a custom review without a refund amount", async ({
  page,
}) => {
  const expiry = new Date(Date.now() + 3600000).toISOString();
  await page.route("**/v1/console", (route) =>
    route.fulfill({
      json: {
        role: "operator",
        environment_id: "local",
        expires_at: expiry,
        policies: [],
        circuit: { state: "closed", failures: 0 },
        next_cursor: null,
        items: [
          {
            action_id: "test-action",
            agent_id: "client-00001",
            version: 1,
            created_at: new Date().toISOString(),
            status: "awaiting_approval",
            approval: { id: "review", expires_at: expiry },
            history: [],
            attempts: [],
            request: {
              method: "DELETE",
              target_url: "http://chaos-upstream:8000/api/refunds",
              body: {},
            },
          },
        ],
      },
    }),
  );
  await page.route("**/v1/actions/stream?mode=latest", (route) =>
    route.fulfill({ status: 204 }),
  );
  await page.goto("/");
  const row = page.locator(".reviews .row");
  await expect(row).toContainText("DELETE /api/refunds", { timeout: 3000 });
  await expect(page.getByRole("button", { name: "Run scenario" })).toHaveCount(
    0,
  );
  await row.click();
  await expect(page.getByRole("dialog")).toContainText("DELETE /api/refunds");
});

test("overview reads one page and older actions stay available on demand", async ({
  page,
}) => {
  const expiry = new Date(Date.now() + 3600000).toISOString();
  const item = (id: string) => ({
    action_id: id,
    agent_id: "client-00001",
    version: 3,
    created_at: new Date().toISOString(),
    status: "succeeded",
    history: [],
    attempts: [],
    request: {
      method: "POST",
      target_url: "https://example.test/" + id,
      body: {},
    },
  });
  const snapshot = {
    role: "operator",
    environment_id: "local",
    expires_at: expiry,
    policies: [],
    circuit: { state: "closed", failures: 0 },
  };
  let historyReads = 0;
  await page.route("**/v1/console", (route) =>
    route.fulfill({
      json: {
        ...snapshot,
        items: [item("newest")],
        next_cursor: "start",
        related: [
          {
            ...item("prior-review"),
            status: "awaiting_approval",
            approval: { id: "review", expires_at: expiry },
          },
        ],
      },
    }),
  );
  await page.route("**/v1/console?cursor=start", (route) => {
    historyReads++;
    return route.fulfill({
      json: { ...snapshot, items: [item("older")], next_cursor: null },
    });
  });
  const buckets = Array.from({ length: 60 }, () => [0, 0, 0, 0]);
  buckets[59] = [599, 0, 0, 1];
  await page.route("**/v1/console/traffic?minutes=1", (route) =>
    route.fulfill({
      json: {
        environment_id: "local",
        minutes: 1,
        at: new Date().toISOString(),
        buckets,
        pending: 1,
      },
    }),
  );
  await page.route("**/v1/actions/stream?mode=latest", (route) =>
    route.fulfill({ status: 204 }),
  );
  await page.goto("/");
  await expect(page.locator(".stats")).toContainText("600");
  await expect(page.locator(".reviews .row")).toContainText("prior-review");
  await page.getByRole("button", { name: "View all" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("newest");
  expect(historyReads).toBe(0);
  await dialog.getByRole("button", { name: "Older actions" }).click();
  await expect(dialog.locator(".tr .route")).toContainText("older");
  expect(historyReads).toBe(1);
  await dialog.getByRole("button", { name: "Latest actions" }).click();
  await expect(dialog).toContainText("newest");
});

test("find a receipt outside the first page, normalize Persian digits and keep the session scoped", async ({
  page,
}) => {
  const id = "64afe351-be87-4498-94d4-52327cbff000";
  const absent = "a4afe351-be87-4498-94d4-52327cbff000";
  const item = (action_id: string, amount: number) => ({
    action_id,
    agent_id: "client-00013",
    version: 3,
    created_at: new Date().toISOString(),
    status: "succeeded",
    history: [],
    attempts: [],
    request: {
      method: "POST",
      target_url: "http://chaos-upstream:8000/api/refunds",
      idempotency_key: "order-" + amount,
      body: { amount, currency: "USD" },
    },
  });
  const snapshot = {
    role: "operator",
    environment_id: "local",
    expires_at: new Date(Date.now() + 3600000).toISOString(),
    policies: [],
    circuit: { state: "closed", failures: 0 },
    items: [item("recent", 271)],
    next_cursor: "more",
  };
  await page.route("**/v1/console**", (route) => {
    const url = new URL(route.request().url());
    const focus = url.searchParams.get("focus");
    if (url.pathname.endsWith("traffic"))
      return route.fulfill({
        json: {
          minutes: 1,
          environment_id: "local",
          pending: 0,
          at: new Date().toISOString(),
          buckets: Array.from({ length: 60 }, () => [0, 0, 0, 0]),
        },
      });
    return route.fulfill({
      json: {
        ...snapshot,
        environment_id: focus === absent ? "foreign" : "local",
        related: focus ? [item(focus, 88)] : [],
      },
    });
  });
  await page.route("**/v1/actions/stream?mode=latest", (route) =>
    route.fulfill({ status: 204 }),
  );
  await page.goto("/");
  await expect(page.locator(".feed .refundLabel")).toContainText("271");
  await page.keyboard.press("/");
  const search = page.getByPlaceholder("Search actions or agents");
  await expect(search).toBeFocused();
  await search.fill("۲۷۱");
  const results = page.locator(".pane button.tr");
  await expect(results).toHaveCount(1);
  await search.fill(id);
  await expect(results).toContainText("88");
  await results.click();
  await expect(page.locator(".keyRow")).toContainText("order-88");
  await page.keyboard.press("Escape");
  await search.fill(absent);
  await expect(page.getByText("Lookup failed. Try again.")).toBeVisible();
  await expect(results).toHaveCount(0);
  await page.getByRole("button", { name: "Clear search" }).click();
  await expect(results).toContainText("271");
});
