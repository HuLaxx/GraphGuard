import { describe, it, expect } from "vitest";
import { formatCurrency, formatDate, formatNumber, formatPercent, formatStatus } from "./utils";

describe("utils", () => {
  it("formats an amount in its own currency", () => {
    expect(formatCurrency(1840, "GBP")).toBe("£1,840.00");
    expect(formatCurrency(100, "USD")).toContain("$");
  });

  it("does not invent a currency or an amount", () => {
    expect(formatCurrency(12.5, null)).toBe("12.50 (currency unknown)");
    expect(formatCurrency(12.5, "nonsense")).toBe("12.50 (currency unknown)");
    expect(formatCurrency(null, "GBP")).toBe("Unknown");
  });

  it("formats numbers", () => {
    expect(formatNumber(999)).toBe("999");
    expect(formatNumber(1200)).toBe("1.2K");
    expect(formatNumber(2_000_000)).toBe("2.0M");
  });

  it("formats percent", () => {
    expect(formatPercent(0.1234, 1)).toBe("12.3%");
  });

  it("says when a date is missing or unreadable", () => {
    expect(formatDate(null)).toBe("Unknown");
    expect(formatDate("garbage")).toBe("Unknown");
    expect(formatDate("2026-09-21T13:13:20+00:00")).toMatch(/21 Sept?/);
  });

  it("writes every underscore in a status as a space", () => {
    expect(formatStatus("CLOSED_NO_ACTION")).toBe("Closed no action");
  });
});
