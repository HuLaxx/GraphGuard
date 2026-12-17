"use client";

import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { PanelEmpty, PanelError, PanelLoading, StaleNotice } from "@/components/ui/panel-status";
import type { PanelState } from "@/lib/panel-state";
import { cn, formatCurrency, formatDate, formatPercent, formatStatus, getPriorityColor } from "@/lib/utils";
import type { FraudCase, FraudQueueData } from "@/types";

interface FraudQueueProps {
    state: PanelState<FraudQueueData>;
    selectedId?: string;
    onSelect: (fraudCase: FraudCase) => void;
}

export function FraudQueue({ state, selectedId, onSelect }: FraudQueueProps) {
    return (
        <Card>
            <CardHeader className="pb-3">
                <CardTitle className="flex items-center justify-between gap-3">
                    Cases to review
                    {state.kind === "ready" && (
                        <Badge variant="secondary">
                            {state.data.items.length} of {state.data.totalCount}
                        </Badge>
                    )}
                </CardTitle>
            </CardHeader>
            <CardContent>
                {state.kind === "loading" && <PanelLoading label="Loading cases" rows={5} />}
                {state.kind === "error" && <PanelError failure={state.failure} />}
                {state.kind === "empty" && (
                    <>
                        <StaleNotice stale={state.stale} />
                        <PanelEmpty title={state.stale ? "The queue was empty at the last answer" : "Nothing to review"}>
                            No pending transaction is scored 70% or higher. Seed the synthetic ring to see one:
                            <code className="mt-2 block rounded bg-zinc-950 px-2 py-1 font-mono text-xs text-zinc-300">
                                python -m backend.graphql.seed_synthetic
                            </code>
                        </PanelEmpty>
                    </>
                )}
                {state.kind === "ready" && (
                    <>
                        <StaleNotice stale={state.stale} />
                        <div className="overflow-x-auto">
                            <table className="w-full text-sm">
                                <caption className="sr-only">Pending cases, newest first. Choose one to inspect it.</caption>
                                <thead>
                                    <tr className="border-b border-zinc-800 text-left text-xs text-zinc-400">
                                        {["Case", "Priority", "Score", "Amount", "User", "Time"].map((heading) => (
                                            <th key={heading} scope="col" className="px-3 py-3 font-medium">{heading}</th>
                                        ))}
                                    </tr>
                                </thead>
                                <tbody>
                                    {state.data.items.map((item) => {
                                        const selected = selectedId === item.id;
                                        return (
                                            <tr
                                                key={item.id}
                                                onClick={() => onSelect(item)}
                                                className={cn(
                                                    "cursor-pointer border-b border-zinc-800/50 transition-colors hover:bg-zinc-800/50",
                                                    selected && "bg-zinc-800/80",
                                                )}
                                            >
                                                <th scope="row" className="px-3 py-2 text-left font-normal">
                                                    {/* The row click is a mouse shortcut; this button is the keyboard path. */}
                                                    <button
                                                        type="button"
                                                        aria-pressed={selected}
                                                        onClick={(event) => {
                                                            event.stopPropagation();
                                                            onSelect(item);
                                                        }}
                                                        className="whitespace-nowrap rounded py-1 text-left font-mono text-xs text-zinc-100 underline decoration-zinc-500 underline-offset-4 hover:decoration-zinc-100"
                                                    >
                                                        {item.id}
                                                    </button>
                                                </th>
                                                <td className="px-3 py-2">
                                                    <Badge className={getPriorityColor(item.priority)}>{formatStatus(item.priority)}</Badge>
                                                </td>
                                                <td className="px-3 py-2 tabular-nums text-zinc-100">{formatPercent(item.fraudScore, 0)}</td>
                                                <td className="whitespace-nowrap px-3 py-2 tabular-nums text-zinc-100">
                                                    {formatCurrency(item.amountVal, item.currencyCode)}
                                                </td>
                                                <td className="whitespace-nowrap px-3 py-2 text-zinc-300">{item.userId ?? "Unknown"}</td>
                                                <td className="whitespace-nowrap px-3 py-2 text-xs text-zinc-400">{formatDate(item.createdAt)}</td>
                                            </tr>
                                        );
                                    })}
                                </tbody>
                            </table>
                        </div>
                    </>
                )}
            </CardContent>
        </Card>
    );
}
