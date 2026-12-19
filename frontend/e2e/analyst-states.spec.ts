import { expect, test, type Page } from "@playwright/test";
import { expectAccessible, open, record, store } from "./support";

const banner = (page: Page) => page.getByRole("region", { name: "Connection" });
const caseButton = (page: Page, id: string) => page.getByRole("button", { name: id, exact: true });

test.beforeEach(() => store("SEED"));

test("ready: ingested cases, their own currency, and the shared-device ring in words", async ({ page }) => {
  await open(page, "/demo");
  await expect(banner(page)).toHaveAttribute("data-connection", "connected");
  await expect(page.getByRole("button", { name: /^syn-txn-/ })).toHaveCount(4);
  await expect(page.getByRole("row", { name: /syn-txn-001/ })).toContainText("£1,840.00");
  await expect(page.getByRole("img", { name: /3 users share device syn-device-ring/ })).toBeVisible();
  await expect(page.getByText("Not measured")).toBeVisible();
  await expect(page.getByText("Two fixed rules, not SHAP.")).toBeVisible();
  await expectAccessible(page, "/demo ready");
  await page.screenshot({ path: "analyst-evidence/demo-ready.png", fullPage: true });
});

test("loading: skeletons, and no zero that could be read as a result", async ({ page }) => {
  let release = () => {};
  const held = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/graphql", async (route) => { await held; await route.continue(); });
  await open(page, "/demo");
  await expect(page.getByText("Loading cases")).toBeVisible();
  await expect(page.locator("main dl").first()).toHaveAttribute("aria-busy", "true");
  await expect(page.locator("main dl").first()).not.toContainText(/\b0(\.0)?%|\b0\b(?!%)/);
  await expect(page.getByText("Nothing to review")).toHaveCount(0);
  await expectAccessible(page, "/demo loading");
  release();
  await expect(caseButton(page, "syn-txn-001")).toBeVisible();
});

test("a decision made with the keyboard is saved, announced and still there after a reload", async ({ page }) => {
  await open(page, "/demo");
  const second = caseButton(page, "syn-txn-002");
  await second.focus();
  await page.keyboard.press("Enter");
  await expect(second).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "Mark legitimate" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.locator("[aria-live=polite]", { hasText: "syn-txn-002 saved as resolved legitimate." })).toBeVisible();
  await expect(second).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Mark legitimate" })).toBeFocused();
  await page.reload();
  await expect(page.getByRole("button", { name: /^syn-txn-/ })).toHaveCount(3);
});

test("outage: old cases stay marked stale, a failed decision is not shown as saved, and the page recovers", async ({ page }) => {
  await open(page, "/demo");
  await expect(caseButton(page, "syn-txn-001")).toBeVisible();
  try {
    const downAt = Date.now(); // Includes the container's own shutdown: the page may notice before it ends.
    store("DOWN");
    await expect(banner(page)).toHaveAttribute("data-connection", "degraded", { timeout: 45_000 });
    const detectedMs = Date.now() - downAt;
    await expect(banner(page).getByRole("status")).toContainText("The case database is down");
    await expect(page.getByText(/^Last known data\./).first()).toBeVisible();
    await expect(page.getByRole("button", { name: /^syn-txn-/ })).toHaveCount(4);

    await page.getByRole("button", { name: "Confirm fraud" }).click();
    await expect(page.locator("main").getByRole("alert")).toContainText("Decision not saved", { timeout: 30_000 });
    await expect(page.getByText("saved as")).toHaveCount(0);
    await expect(caseButton(page, "syn-txn-001")).toBeVisible();
    await expectAccessible(page, "/demo outage with stale data");
    await page.screenshot({ path: "analyst-evidence/demo-outage.png", fullPage: true });

    store("UP");
    const upAt = Date.now();
    await expect(banner(page)).toHaveAttribute("data-connection", "connected", { timeout: 60_000 });
    record({ kind: "outage", detectedMs, recoveredMs: Date.now() - upAt });
    await expect(page.getByText(/^Last known data\./)).toHaveCount(0);
    // The failed decision really was not written.
    await expect(caseButton(page, "syn-txn-001")).toBeVisible();
  } finally {
    store("UP");
  }
});

test("outage on first load: an error, never an empty queue", async ({ page }) => {
  try {
    store("DOWN");
    await open(page, "/demo");
    await expect(page.locator('[data-panel="error"]')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByText("Nothing to review")).toHaveCount(0);
    await expect(page.locator("main dl").first()).toContainText("Unavailable");
    await expectAccessible(page, "/demo outage on first load");
  } finally {
    store("UP");
  }
});

test("empty: says there is nothing to review and how to get a case", async ({ page }) => {
  store("CLEAR");
  await open(page, "/demo");
  await expect(page.getByText("Nothing to review")).toBeVisible();
  await expect(banner(page)).toHaveAttribute("data-connection", "connected");
  await expect(page.getByRole("button", { name: "Confirm fraud" })).toHaveCount(0);
  await expectAccessible(page, "/demo empty");
});

test("offline: no API means instructions, not invented cases", async ({ page }) => {
  await page.route("**/graphql", (route) => route.abort("connectionrefused"));
  await open(page, "/demo");
  await expect(page.getByRole("heading", { name: "Run this dashboard on your machine" })).toBeVisible();
  await expect(page.locator("main table")).toHaveCount(0);
  await expect(page.getByText("The copilot is not running")).toBeVisible();
  await expectAccessible(page, "/demo offline");
  await page.screenshot({ path: "analyst-evidence/demo-offline.png", fullPage: true });

  await page.unroute("**/graphql");
  await page.getByRole("button", { name: "Check now" }).click();
  await expect(caseButton(page, "syn-txn-001")).toBeVisible();
});
