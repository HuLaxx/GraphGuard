/** Minimal GraphQL transport for the analyst demo: one request, one typed failure. */

export class ApiFailure extends Error {
    constructor(readonly code: string, message: string) {
        super(message);
        this.name = "ApiFailure";
    }
}

export function toFailure(error: unknown): ApiFailure {
    if (error instanceof ApiFailure) return error;
    return new ApiFailure("UNKNOWN", error instanceof Error ? error.message : "Unexpected error");
}

type GraphqlBody<T> = {
    data?: T | null;
    errors?: Array<{ message: string; extensions?: { code?: string } }>;
};

const ENDPOINT = process.env.NEXT_PUBLIC_GRAPHQL_URL || "/graphql";
// Local demo only: NEXT_PUBLIC_ values ship in the browser bundle, so never put a real key here.
const LOCAL_DEMO_KEY = process.env.NEXT_PUBLIC_API_KEY;

export async function graphqlRequest<T>(
    query: string,
    variables: Record<string, unknown> = {},
    { signal, timeoutMs = 15_000 }: { signal?: AbortSignal; timeoutMs?: number } = {},
): Promise<T> {
    const timeout = AbortSignal.timeout(timeoutMs);
    let body: GraphqlBody<T>;
    try {
        const response = await fetch(ENDPOINT, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                ...(LOCAL_DEMO_KEY ? { "X-API-Key": LOCAL_DEMO_KEY } : {}),
            },
            body: JSON.stringify({ query, variables }),
            cache: "no-store",
            signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
        });
        // A proxy error page is not JSON; it means no API answered, whatever its status.
        body = (await response.json()) as GraphqlBody<T>;
    } catch (error) {
        if (signal?.aborted) throw error;
        if (timeout.aborted) throw new ApiFailure("TIMEOUT", `No answer within ${timeoutMs / 1000} seconds.`);
        throw new ApiFailure("API_UNREACHABLE", "The GraphQL API did not answer.");
    }
    const [first] = body.errors ?? [];
    if (first) throw new ApiFailure(first.extensions?.code ?? "UNKNOWN", first.message);
    if (body.data == null) throw new ApiFailure("API_UNREACHABLE", "The response was not a GraphQL result.");
    return body.data;
}
