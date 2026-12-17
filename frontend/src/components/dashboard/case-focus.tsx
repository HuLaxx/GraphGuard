"use client";

import { CheckCircle, XCircle } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { describeFailure } from "@/lib/panel-state";
import type { ApiFailure } from "@/lib/graphql-client";
import { formatCurrency, formatDate, formatPercent } from "@/lib/utils";
import type { FraudCase, FraudLabel } from "@/types";

interface CaseFocusProps {
    activeCase: FraudCase;
    saving: boolean;
    failure: ApiFailure | null;
    onLabel: (label: FraudLabel) => void;
}

export function CaseFocus({ activeCase, saving, failure, onLabel }: CaseFocusProps) {
    const facts = [
        ["Risk score", formatPercent(activeCase.fraudScore, 0)],
        ["Amount", formatCurrency(activeCase.amountVal, activeCase.currencyCode)],
        ["Merchant", activeCase.merchantName ?? "Unknown"],
        ["Detected", formatDate(activeCase.createdAt)],
    ];
    return (
        <Card>
            <CardHeader className="pb-3">
                <CardTitle>Selected case</CardTitle>
                <p className="font-mono text-sm text-zinc-300">{activeCase.id}</p>
            </CardHeader>
            <CardContent className="space-y-5">
                <dl className="grid grid-cols-2 gap-4 text-sm">
                    {facts.map(([term, value]) => (
                        <div key={term}>
                            <dt className="text-xs text-zinc-400">{term}</dt>
                            <dd className="break-words font-semibold text-zinc-100">{value}</dd>
                        </div>
                    ))}
                </dl>
                <div className="flex flex-wrap gap-2">
                    {/* aria-disabled keeps focus on the button while the decision is saved. */}
                    <Button
                        size="sm"
                        className="bg-none bg-emerald-700 text-white shadow-none hover:bg-emerald-600"
                        aria-disabled={saving}
                        onClick={() => !saving && onLabel("LEGITIMATE")}
                    >
                        <CheckCircle aria-hidden="true" className="mr-1.5 h-4 w-4" />
                        Mark legitimate
                    </Button>
                    <Button size="sm" variant="destructive" aria-disabled={saving} onClick={() => !saving && onLabel("FRAUD")}>
                        <XCircle aria-hidden="true" className="mr-1.5 h-4 w-4" />
                        Confirm fraud
                    </Button>
                </div>
                {saving && <p className="text-sm text-zinc-300">Saving the decision</p>}
                {failure && !saving && (
                    <div role="alert" className="rounded-lg border border-red-500/50 bg-red-950/50 px-4 py-3 text-sm text-red-100">
                        <p className="font-semibold">Decision not saved. {describeFailure(failure).title}.</p>
                        <p className="text-red-200">{describeFailure(failure).next}</p>
                    </div>
                )}
            </CardContent>
        </Card>
    );
}
