import { describe, expect, it } from "vitest";
import { ApiFailure, toFailure } from "./graphql-client";
import { connectionState, describeFailure, toPanel } from "./panel-state";

const down = new ApiFailure("STORE_UNAVAILABLE", "The case store is not reachable.");

describe("toPanel", () => {
  it("is loading before the first answer, never zero or empty", () => {
    expect(toPanel({ data: undefined, error: null, isFetching: true })).toEqual({ kind: "loading" });
  });

  it("is an error when nothing has ever loaded", () => {
    expect(toPanel({ data: undefined, error: down, isFetching: false })).toEqual({ kind: "error", failure: down });
  });

  it("separates an empty answer from a failure", () => {
    expect(toPanel({ data: [] as string[], error: null, isFetching: false }, (d) => d.length === 0)).toEqual({ kind: "empty", stale: null });
  });

  it("keeps the last good data and marks it stale when a later poll fails", () => {
    expect(toPanel({ data: ["case"], error: down, isFetching: false }, (d) => d.length === 0)).toEqual({ kind: "ready", data: ["case"], stale: down });
  });

  it("does not call an old empty queue clear while the store is down", () => {
    expect(toPanel({ data: [] as string[], error: down, isFetching: false }, (d) => d.length === 0)).toEqual({ kind: "empty", stale: down });
  });
});

describe("connectionState", () => {
  it.each([
    [[{ data: undefined, error: null }], "connecting"],
    [[{ data: 1, error: null }, { data: undefined, error: null }], "connected"],
    [[{ data: 1, error: null }, { data: undefined, error: down }], "degraded"],
    [[{ data: undefined, error: new ApiFailure("API_UNREACHABLE", "x") }, { data: undefined, error: null }], "offline"],
  ] as const)("%j is %s", (queries, expected) => {
    expect(connectionState([...queries])).toBe(expected);
  });
});

describe("describeFailure", () => {
  it.each(["API_UNREACHABLE", "STORE_UNAVAILABLE", "UNAUTHENTICATED", "NOT_CONFIGURED", "NOT_FOUND", "TIMEOUT", "SOMETHING_NEW"])(
    "has a title and a next step for %s", (code) => {
      const copy = describeFailure(new ApiFailure(code, "raw"));
      expect(copy.title.length).toBeGreaterThan(5);
      expect(copy.next.length).toBeGreaterThan(10);
    });
});

describe("toFailure", () => {
  it("wraps unknown throwables", () => {
    expect(toFailure("boom").code).toBe("UNKNOWN");
    expect(toFailure(down)).toBe(down);
  });
});
