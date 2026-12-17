import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiFailure, graphqlRequest } from "./graphql-client";

const reply = (body: string, status = 200) => vi.stubGlobal("fetch", vi.fn(async () => new Response(body, { status })));
const codeOf = async (promise: Promise<unknown>) => {
  try { await promise; } catch (error) { return error instanceof ApiFailure ? error.code : `not an ApiFailure: ${error}`; }
  return "resolved";
};

afterEach(() => vi.unstubAllGlobals());

describe("graphqlRequest", () => {
  it("returns data", async () => {
    reply(JSON.stringify({ data: { ok: 1 } }));
    await expect(graphqlRequest<{ ok: number }>("{ ok }")).resolves.toEqual({ ok: 1 });
  });

  it("surfaces the server's error code even when data is present", async () => {
    reply(JSON.stringify({ data: { fraudQueue: null }, errors: [{ message: "x", extensions: { code: "STORE_UNAVAILABLE" } }] }));
    expect(await codeOf(graphqlRequest("{ x }"))).toBe("STORE_UNAVAILABLE");
  });

  it("treats a proxy error page as an unreachable API and does not leak its HTML", async () => {
    reply("<html>Internal Server Error</html>", 500);
    await expect(graphqlRequest("{ x }")).rejects.toMatchObject({ code: "API_UNREACHABLE", message: expect.not.stringContaining("<html>") });
  });

  it("treats a refused connection as an unreachable API", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("Failed to fetch"); }));
    expect(await codeOf(graphqlRequest("{ x }"))).toBe("API_UNREACHABLE");
  });

  it("gives up on a hanging API", async () => {
    vi.stubGlobal("fetch", vi.fn((_url: string, init: RequestInit) => new Promise((_resolve, reject) => {
      init.signal?.addEventListener("abort", () => reject(init.signal?.reason));
    })));
    expect(await codeOf(graphqlRequest("{ x }", {}, { timeoutMs: 20 }))).toBe("TIMEOUT");
  });
});
