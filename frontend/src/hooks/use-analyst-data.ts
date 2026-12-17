"use client";

import { useMutation, useQuery, useQueryClient, type Query } from "@tanstack/react-query";
import { graphqlRequest, toFailure, type ApiFailure } from "@/lib/graphql-client";
import { CASE_EXPLANATION, DASHBOARD_METRICS, FRAUD_QUEUE, LABEL_CASE, SUSPICIOUS_SUBGRAPH } from "@/lib/queries";
import type {
    CaseExplanation, DashboardMetrics, FraudLabel, FraudQueueData, FraudStatus, TransactionGraph,
} from "@/types";

const POLL_MS = 5_000;
const POLL_AFTER_FAILURE_MS = 10_000;

/**
 * react-query keeps the last good `data` when a later poll fails, which is what lets the
 * panels say "stale" instead of going blank. Retries are off: the poll is the retry.
 */
function useGraphql<T>(key: readonly unknown[], query: string, field: string, options: {
    variables?: Record<string, unknown>;
    enabled?: boolean;
} = {}) {
    return useQuery<T, ApiFailure>({
        queryKey: ["analyst", ...key],
        queryFn: async ({ signal }) => {
            try {
                const data = await graphqlRequest<Record<string, T>>(query, options.variables, { signal });
                return data[field];
            } catch (error) {
                throw signal.aborted ? error : toFailure(error);
            }
        },
        enabled: options.enabled ?? true,
        retry: false,
        staleTime: 0,
        refetchOnReconnect: true,
        refetchInterval: (state: Query<T, ApiFailure>) =>
            state.state.status === "error" ? POLL_AFTER_FAILURE_MS : POLL_MS,
    });
}

export const useDashboardMetrics = () =>
    useGraphql<DashboardMetrics>(["metrics"], DASHBOARD_METRICS, "dashboardMetrics");

export const useFraudQueue = () => useGraphql<FraudQueueData>(["queue"], FRAUD_QUEUE, "fraudQueue");

export const useSubgraph = (userId: string | null | undefined) =>
    useGraphql<TransactionGraph>(["subgraph", userId], SUSPICIOUS_SUBGRAPH, "suspiciousSubgraph", {
        variables: { userId },
        enabled: Boolean(userId),
    });

export const useExplanation = (transactionId: string | undefined) =>
    useGraphql<CaseExplanation | null>(["explanation", transactionId], CASE_EXPLANATION, "shapExplanation", {
        variables: { transactionId },
        enabled: Boolean(transactionId),
    });

export function useLabelCase() {
    const client = useQueryClient();
    return useMutation<{ id: string; status: FraudStatus }, ApiFailure, { id: string; label: FraudLabel }>({
        mutationFn: async ({ id, label }) => {
            try {
                const data = await graphqlRequest<{ labelCase: { id: string; status: FraudStatus } }>(LABEL_CASE, {
                    id, label, notes: `Labelled ${label} in the analyst demo`,
                });
                return data.labelCase;
            } catch (error) {
                throw toFailure(error);
            }
        },
        // Only a confirmed write refreshes the queue; nothing is removed optimistically.
        onSuccess: () => client.invalidateQueries({ queryKey: ["analyst"] }),
    });
}

export function useRetryAnalystData() {
    const client = useQueryClient();
    return () => client.refetchQueries({ queryKey: ["analyst"], type: "active" });
}
