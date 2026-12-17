import { readFileSync } from "node:fs";
import path from "node:path";
import { buildSchema, parse, validate } from "graphql";
import { describe, expect, it } from "vitest";
import * as queries from "./queries";

// backend/graphql/schema.graphql is generated from the resolvers and checked for freshness by pytest.
const schema = buildSchema(readFileSync(path.resolve(__dirname, "../../../backend/graphql/schema.graphql"), "utf8"));

describe("dashboard queries", () => {
  it.each(Object.entries(queries))("%s is valid against the server schema", (_name, document) => {
    expect(validate(schema, parse(document)).map((error) => error.message)).toEqual([]);
  });
});
