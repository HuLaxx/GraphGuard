import { expect, test } from "@playwright/test";
import { expectAccessible, open } from "./support";

const ROUTES = ["/", "/architecture", "/stack", "/cases", "/analytics", "/no-such-page"];
const SIZES = { desktop: { width: 1280, height: 900 }, mobile: { width: 390, height: 844 } };

for (const [size, viewport] of Object.entries(SIZES)) {
  test.describe(size, () => {
    test.use({ viewport });
    for (const route of ROUTES) {
      test(`${route} has no axe violations`, async ({ page }) => {
        await open(page, route);
        await expectAccessible(page, `${route} ${size}`);
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
        expect(overflow, "horizontal overflow in px").toBeLessThanOrEqual(0);
      });
    }
  });
}

test("every route has its own title and one h1", async ({ page }) => {
  const titles = new Set<string>();
  for (const route of [...ROUTES, "/demo"]) {
    await open(page, route);
    titles.add(await page.title());
    await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1);
  }
  expect(titles.size).toBe(ROUTES.length + 1);
});

test("the skip link is the first stop and lands on the content", async ({ page }) => {
  await open(page, "/stack");
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: "Skip to content" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#main")).toBeFocused();
});

test("the mobile menu is named, reports its state, and Escape returns focus", async ({ page }) => {
  await page.setViewportSize(SIZES.mobile);
  await open(page, "/cases");
  await page.getByRole("button", { name: "Open menu" }).click();
  const close = page.getByRole("button", { name: "Close menu" });
  await expect(close).toHaveAttribute("aria-expanded", "true");
  await expect(page.getByRole("link", { name: "Case Desk" })).toHaveAttribute("aria-current", "page");
  await expectAccessible(page, "mobile menu open");
  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "Open menu" })).toBeFocused();
});

test("reduced motion stops the ambient loops", async ({ browser }) => {
  const context = await browser.newContext({ reducedMotion: "reduce" });
  const page = await context.newPage();
  await open(page, "/demo");
  const running = await page.evaluate(() => document.getAnimations()
    .filter((animation) => animation.playState === "running" && animation.effect?.getComputedTiming().iterations === Infinity)
    .map((animation) => (animation as CSSAnimation).animationName));
  expect(running).toEqual([]);
  await context.close();
});

test("a rejected case-desk sign-in explains itself", async ({ page }) => {
  await open(page, "/cases");
  await page.getByLabel("Operator-issued reviewer token").fill("not-a-real-token");
  await page.getByRole("button", { name: "Verify signed session" }).click();
  // The signed bridge is development-only, so the production build refuses it.
  await expect(page.locator("main").getByRole("alert")).toContainText("only in local development mode");
  await expectAccessible(page, "/cases sign-in refused");
});

for (const route of ["/Dashboard", "/CaseDetail"]) {
  test(`${route}, the old page of invented cases, is gone`, async ({ request }) => {
    expect((await request.get(route)).status()).toBe(404);
  });
}
