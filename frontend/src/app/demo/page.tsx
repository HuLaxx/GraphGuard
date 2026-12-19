"use client";

import { useState } from "react";
import { RagAssistant } from "@/components/assistant/rag-assistant";
import { CaseFocus, ConnectionBanner, FraudQueue, MetricsGrid, NetworkGraph, RuleChecks } from "@/components/dashboard";
import { Footer } from "@/components/layout/footer";
import { Header } from "@/components/layout/header";
import {
    useDashboardMetrics, useExplanation, useFraudQueue, useLabelCase, useRetryAnalystData, useSubgraph,
} from "@/hooks/use-analyst-data";
import { connectionState, toPanel } from "@/lib/panel-state";
import { formatStatus } from "@/lib/utils";
import type { FraudLabel } from "@/types";

const RUN_LOCALLY = `docker compose -f docker-compose.ingestion.yml up -d --wait neo4j
export NEO4J_PASSWORD=graphguard-integration-only API_KEY=local-demo-key
python -m pip install -r requirements-graphql-ci.txt
python -m backend.graphql.seed_synthetic
python -m uvicorn backend.graphql.server:app --port 8000

# in a second terminal
NEXT_PUBLIC_API_KEY=local-demo-key npm --prefix frontend run dev`;

export default function DemoPage() {
    const [selectedId, setSelectedId] = useState<string | null>(null);
    const metrics = useDashboardMetrics();
    const queue = useFraudQueue();
    const label = useLabelCase();
    const retry = useRetryAnalystData();

    const cases = queue.data?.items ?? [];
    const activeCase = cases.find((item) => item.id === selectedId) ?? cases[0];
    const graph = useSubgraph(activeCase?.userId);
    const explanation = useExplanation(activeCase?.id);

    const connection = connectionState([metrics, queue]);
    const neverConnected = connection === "offline" && !queue.data && !metrics.data;

    const select = (id: string) => {
        setSelectedId(id);
        label.reset();
    };
    const decide = (decision: FraudLabel) => {
        const index = cases.findIndex((item) => item.id === activeCase.id);
        const next = cases[index + 1] ?? cases[index - 1];
        label.mutate({ id: activeCase.id, label: decision }, { onSuccess: () => setSelectedId(next?.id ?? null) });
    };

    return (
        <div className="min-h-screen bg-transparent">
            <Header />
            <main id="main" tabIndex={-1} className="mx-auto max-w-7xl space-y-8 px-4 pb-20 pt-28 outline-none sm:px-6">
                <div>
                    <h1 className="text-4xl font-bold text-zinc-100">Fraud operations dashboard</h1>
                    <p className="mt-3 max-w-2xl text-zinc-400">
                        A GraphQL view over the Neo4j graph that the Kafka pipeline writes. Every case here is synthetic.
                    </p>
                </div>

                <ConnectionBanner
                    connection={connection}
                    failure={queue.error ?? metrics.error}
                    lastUpdated={Math.max(queue.dataUpdatedAt, metrics.dataUpdatedAt)}
                    checking={queue.isFetching || metrics.isFetching}
                    onRetry={retry}
                />

                {neverConnected ? (
                    <section aria-labelledby="run-locally" className="rounded-2xl border border-zinc-800 bg-zinc-900/60 p-6">
                        <h2 id="run-locally" className="text-xl font-semibold text-zinc-100">Run this dashboard on your machine</h2>
                        <p className="mt-2 max-w-2xl text-sm text-zinc-400">
                            The hosted site has no database behind it, so it shows no cases rather than made-up ones.
                            With Docker, Python 3.11 and Node 22, these commands start the full view from the repository root:
                        </p>
                        <pre tabIndex={0} aria-label="Commands to run the dashboard locally" className="mt-4 overflow-x-auto rounded-xl border border-zinc-800 bg-zinc-950 p-4 font-mono text-sm leading-relaxed text-zinc-200">
                            {RUN_LOCALLY}
                        </pre>
                    </section>
                ) : (
                    <>
                        <MetricsGrid state={toPanel(metrics)} />

                        {/* Kept outside the case card: the card moves on to the next case after a decision. */}
                        <p aria-live="polite" className={label.isSuccess ? "rounded-lg border border-emerald-500/40 bg-emerald-950/40 px-4 py-3 text-sm text-emerald-100" : "sr-only"}>
                            {label.isSuccess ? `${label.data.id} saved as ${formatStatus(label.data.status).toLowerCase()}.` : ""}
                        </p>

                        <div className="grid items-start gap-6 lg:grid-cols-[1.25fr_0.75fr]">
                            <FraudQueue
                                state={toPanel(queue, (data) => data.items.length === 0)}
                                selectedId={activeCase?.id}
                                onSelect={(item) => select(item.id)}
                            />
                            {activeCase && (
                                <div className="space-y-6">
                                    <CaseFocus activeCase={activeCase} saving={label.isPending} failure={label.error} onLabel={decide} />
                                    <RuleChecks state={toPanel(explanation, (data) => data === null)} />
                                </div>
                            )}
                        </div>

                        {activeCase && (
                            <NetworkGraph
                                state={toPanel(graph, (data) => data.nodes.length === 0)}
                                userId={activeCase.userId}
                            />
                        )}
                    </>
                )}

                <RagAssistant />
            </main>
            <Footer />
        </div>
    );
}
