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
