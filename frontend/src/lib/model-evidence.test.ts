import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { modelEvidence } from "./model-evidence";

const card = readFileSync(path.resolve(__dirname, "../../../docs/MODEL_CARD.md"), "utf8");

describe("model evidence shown on /analytics", () => {
  it.each(modelEvidence.metrics)("$label matches a row of docs/MODEL_CARD.md", ({ cardRow, logistic, xgboost }) => {
    const row = card.split("\n").find((line) => line.replaceAll("*", "").startsWith(`| ${cardRow} |`));
    expect(row, `no row "${cardRow}" in the model card`).toBeDefined();
    expect(row!.replaceAll("*", "").split("|").slice(2, 4).map((cell) => cell.trim())).toEqual([logistic, xgboost]);
  });

  it("links the CI run the card cites", () => {
    expect(card).toContain(modelEvidence.run);
  });
});
