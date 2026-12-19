import Link from "next/link";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { PanelEmpty, PanelError, PanelLoading, StaleNotice } from "@/components/ui/panel-status";
import type { PanelState } from "@/lib/panel-state";
import type { CaseExplanation } from "@/types";

/** The GraphQL path explains a case with two fixed rules. Model attributions live on the signed case desk. */
export function RuleChecks({ state }: { state: PanelState<CaseExplanation | null> }) {
    return (
        <Card>
            <CardHeader className="pb-3">
                <CardTitle>Rule checks</CardTitle>
                <p className="text-sm text-zinc-400">
                    Two fixed rules, not SHAP. Verified model attributions are on the{" "}
                    <Link href="/cases" className="text-zinc-100 underline underline-offset-4">case desk</Link>.
                </p>
            </CardHeader>
            <CardContent>
                {state.kind === "loading" && <PanelLoading label="Running rule checks" rows={2} />}
                {state.kind === "error" && <PanelError failure={state.failure} />}
                {state.kind === "empty" && <PanelEmpty title="No checks for this case">It may have been removed.</PanelEmpty>}
                {state.kind === "ready" && state.data && (
                    <>
                        <StaleNotice stale={state.stale} />
                        <p className="mb-4 text-sm text-zinc-200">{state.data.plainEnglish}</p>
                        <ul className="divide-y divide-zinc-800">
                            {state.data.features.map((check) => (
                                <li key={check.name} className="flex items-start justify-between gap-4 py-3 text-sm">
                                    <span>
                                        <span className="block text-zinc-100">{check.name}: {check.value}</span>
                                        <span className="text-xs text-zinc-400">{check.description}</span>
                                    </span>
                                    <span className={check.shapValue > 0 ? "whitespace-nowrap font-medium text-red-300" : "whitespace-nowrap text-zinc-400"}>
                                        {check.shapValue > 0 ? "Raises risk" : "Did not fire"}
                                    </span>
                                </li>
                            ))}
                        </ul>
                    </>
                )}
            </CardContent>
        </Card>
    );
}
