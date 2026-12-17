import { Card } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/panel-status";
import type { PanelState } from "@/lib/panel-state";
import { formatNumber, formatPercent } from "@/lib/utils";
import type { DashboardMetrics } from "@/types";

/** `null` is a number nobody measured. It is said in words, never shown as 0. */
const CARDS: Array<{ title: string; hint: string; value: (metrics: DashboardMetrics) => string | null }> = [
    { title: "Transactions", hint: "in the graph", value: (m) => formatNumber(m.totalTransactions) },
    { title: "Flagged", hint: "scored 70% or higher", value: (m) => formatPercent(m.fraudRate) },
    { title: "Pending review", hint: "flagged, no decision yet", value: (m) => formatNumber(m.pendingReview) },
    { title: "Auto approved", hint: "scored under 30%", value: (m) => formatNumber(m.autoApproved) },
    { title: "Latency p99", hint: "scoring API", value: (m) => (m.p99LatencyMs === null ? null : `${m.p99LatencyMs} ms`) },
];

export function MetricsGrid({ state }: { state: PanelState<DashboardMetrics> }) {
    return (
        <dl aria-busy={state.kind === "loading"} className="grid grid-cols-2 gap-4 md:grid-cols-3 xl:grid-cols-5">
            {CARDS.map(({ title, hint, value }) => {
                const text = state.kind === "ready" ? value(state.data) : null;
                return (
                    // A <dl> allows one wrapping <div> per group, so the card itself is that div.
                    <Card key={title} className="flex flex-col gap-1 p-5">
                        <dt className="text-sm text-zinc-400">{title}</dt>
                        <dd className="text-2xl font-bold tabular-nums text-zinc-100">
                            {state.kind === "loading" ? (
                                <>
                                    <Skeleton className="my-1 h-6 w-20" />
                                    <span className="sr-only">Loading</span>
                                </>
                            ) : text ?? (
                                <span className="text-base font-medium text-zinc-400">
                                    {state.kind === "ready" ? "Not measured" : "Unavailable"}
                                </span>
                            )}
                        </dd>
                        <dd className="text-xs text-zinc-400">{hint}</dd>
                    </Card>
                );
            })}
        </dl>
    );
}
