import { execSync } from "node:child_process";
import { appendFileSync, mkdirSync } from "node:fs";
import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, type Page } from "@playwright/test";

type StoreAction = "DOWN" | "UP" | "SEED" | "CLEAR";

/** Runs the command in E2E_STORE_<ACTION>. CI stops, starts and seeds a real Neo4j container. */
export function store(action: StoreAction) {
  const command = process.env[`E2E_STORE_${action}`];
  if (!command) throw new Error(`E2E_STORE_${action} is not set`);
  execSync(command, { cwd: path.resolve(__dirname, "../.."), stdio: "pipe", timeout: 120_000 });
}

const evidenceFile = path.resolve(__dirname, "../analyst-evidence/results.jsonl");
export function record(entry: Record<string, unknown>) {
  mkdirSync(path.dirname(evidenceFile), { recursive: true });
  appendFileSync(evidenceFile, `${JSON.stringify(entry)}\n`);
}

export async function open(page: Page, url: string) {
  await page.goto(url);
  await expect(page.locator(".gg-loader")).toHaveCount(0);
}

/**
 * Zero axe violations, WCAG 2.2 AA and best practice.
 * The fixed decorative layers make axe give up on contrast ("incomplete"), so they are
 * swapped for a flat zinc-900, lighter than the real page and so the harder case.
 */
export async function expectAccessible(page: Page, label: string) {
  const style = await page.addStyleTag({
    content: `body { background: #18181b !important; } body > [aria-hidden="true"], body > canvas, .noise { display: none !important; }
      *, *::before, *::after { animation: none !important; transition: none !important; }`,
  });
  const { violations, passes, incomplete } = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"])
    .analyze();
  await style.evaluate((node: Element) => node.remove());
  const contrastUnknown = incomplete.find((rule) => rule.id === "color-contrast")?.nodes.length ?? 0;
  record({ kind: "axe", label, violations: violations.length, rulesPassed: passes.length, contrastUnknown });
  expect(violations.map((rule) => `${rule.impact} ${rule.id}: ${rule.nodes.map((node) => `${node.target} ${node.any[0]?.message ?? ""}`).join(" | ")}`), label).toEqual([]);
}
