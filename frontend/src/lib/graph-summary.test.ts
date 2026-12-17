import { describe, expect, it } from "vitest";
import { connections, sharedDevices, summariseGraph } from "./graph-summary";

const node = (id: string, type: "USER" | "MERCHANT" | "DEVICE") => ({ id, type, label: id, riskScore: 0.9, isFlagged: true });
const edge = (source: string, target: string, type: string) => ({ source, target, type, amount: 10 });
const ring = {
  nodes: [node("u1", "USER"), node("u2", "USER"), node("d1", "DEVICE"), node("d2", "DEVICE"), node("m1", "MERCHANT")],
  edges: [edge("u1", "d1", "USED_DEVICE"), edge("u2", "d1", "USED_DEVICE"), edge("u2", "d2", "USED_DEVICE"), edge("u1", "m1", "PAID_TO"), edge("u2", "m1", "PAID_TO")],
};

describe("graph summary", () => {
  it("finds devices used by more than one user and ignores shared merchants", () => {
    expect(sharedDevices(ring)).toEqual([{ device: "d1", users: ["u1", "u2"] }]);
  });

  it("describes the graph in words", () => {
    expect(summariseGraph(ring)).toBe("2 users, 1 merchant and 2 devices. 2 users share device d1.");
    expect(summariseGraph({ nodes: [node("u1", "USER")], edges: [] })).toBe("1 user. No shared devices.");
  });

  it("lists every edge with readable labels for the table view", () => {
    expect(connections(ring)).toHaveLength(5);
    expect(connections(ring)[0]).toEqual({ from: "u1", relation: "used device", to: "d1", amount: 10 });
  });
});
