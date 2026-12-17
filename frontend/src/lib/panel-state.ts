import type { ApiFailure } from "./graphql-client";

/**
 * What a data panel may show. "empty" is an answer from the server; "error" is the
 * absence of one. `stale` carries the failure that stopped newer data from loading.
 */
export type PanelState<T> =
    | { kind: "loading" }
    | { kind: "error"; failure: ApiFailure }
    | { kind: "empty"; stale: ApiFailure | null }
    | { kind: "ready"; data: T; stale: ApiFailure | null };

type QueryLike<T> = { data: T | undefined; error: ApiFailure | null };

export function toPanel<T>(
    { data, error }: QueryLike<T> & { isFetching?: boolean },
    isEmpty: (data: T) => boolean = () => false,
): PanelState<T> {
    if (data !== undefined) {
        return isEmpty(data) ? { kind: "empty", stale: error } : { kind: "ready", data, stale: error };
    }
    return error ? { kind: "error", failure: error } : { kind: "loading" };
}

export type Connection = "connecting" | "connected" | "degraded" | "offline";

export function connectionState(queries: ReadonlyArray<QueryLike<unknown>>): Connection {
    const failures = queries.flatMap((query) => (query.error ? [query.error.code] : []));
    if (failures.includes("API_UNREACHABLE")) return "offline";
    if (failures.length > 0) return "degraded";
    return queries.some((query) => query.data !== undefined) ? "connected" : "connecting";
}

const COPY: Record<string, { title: string; next: string }> = {
    API_UNREACHABLE: {
        title: "No API is answering",
        next: "Start the local API. This page reconnects by itself.",
    },
    STORE_UNAVAILABLE: {
        title: "The case database is down",
        next: "The API is up but cannot reach Neo4j. This page keeps retrying.",
    },
    TIMEOUT: {
        title: "The API is taking too long",
        next: "The request was stopped after 15 seconds. Try again in a moment.",
    },
    UNAUTHENTICATED: {
        title: "Not allowed to change cases",
        next: "Set the same API key for the API and the frontend, then restart both.",
    },
    NOT_CONFIGURED: {
        title: "Case actions are switched off",
        next: "The API was started without API_KEY, so it only allows reading.",
    },
    NOT_FOUND: {
        title: "That record no longer exists",
        next: "Refresh the queue and pick another case.",
    },
};

export function describeFailure(failure: ApiFailure): { title: string; next: string } {
    return COPY[failure.code] ?? {
        title: "The request failed",
        next: "Try again. If it keeps failing, check the API logs.",
    };
}
