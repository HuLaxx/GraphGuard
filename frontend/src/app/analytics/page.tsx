import Link from "next/link";
import { Footer } from "@/components/layout/footer";
import { Header } from "@/components/layout/header";
import { modelEvidence } from "@/lib/model-evidence";

export default function AnalyticsPage() {
    return (
        <div className="min-h-screen bg-transparent">
            <Header />
            <main id="main" tabIndex={-1} className="mx-auto max-w-5xl space-y-8 px-4 pb-16 pt-28 outline-none sm:px-6">
                <div>
                    <h1 className="text-4xl font-bold text-zinc-100">How good is the model?</h1>
                    <p className="mt-3 max-w-2xl text-zinc-300">
                        Good enough to demonstrate the pipeline, not good enough to judge a payment. It was trained and tested
                        on generated data, and its false positive rate misses the target.
                    </p>
                </div>

                <section>
                    <h2 id="holdout" className="text-xl font-semibold text-zinc-100">Results on the held-out test set</h2>
                    <p className="mt-1 text-sm text-zinc-400">{modelEvidence.holdout}.</p>
                    <div tabIndex={0} role="region" aria-labelledby="holdout" className="mt-4 overflow-x-auto rounded-2xl border border-zinc-800 bg-zinc-900/60">
                        <table className="w-full text-left text-sm">
                            <thead className="border-b border-zinc-800 text-xs text-zinc-400">
                                <tr>
                                    <th scope="col" className="px-5 py-3 font-medium">Measure</th>
                                    <th scope="col" className="px-5 py-3 text-right font-medium">Logistic regression</th>
                                    <th scope="col" className="px-5 py-3 text-right font-medium">XGBoost (selected)</th>
                                </tr>
                            </thead>
                            <tbody className="divide-y divide-zinc-800">
                                {modelEvidence.metrics.map(({ label, logistic, xgboost, note }) => (
                                    <tr key={label}>
                                        <th scope="row" className="px-5 py-4 font-medium text-zinc-100">
                                            {label}
                                            <span className="mt-1 block text-xs font-normal text-zinc-400">{note}</span>
                                        </th>
                                        <td className="px-5 py-4 text-right tabular-nums text-zinc-300">{logistic}</td>
                                        <td className="px-5 py-4 text-right font-semibold tabular-nums text-zinc-100">{xgboost}</td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                </section>

                <p className="max-w-2xl text-sm text-zinc-300">
                    These numbers come from{" "}
                    <a href={modelEvidence.run} className="text-zinc-100 underline underline-offset-4">one CI run</a> and the{" "}
                    <a href="https://github.com/HuLaxx/GraphGuard/blob/main/docs/MODEL_CARD.md" className="text-zinc-100 underline underline-offset-4">model card</a>.
                    Nothing here is live: no production traffic exists to measure. To see why the model scored one
                    transaction, open the <Link href="/cases" className="text-zinc-100 underline underline-offset-4">case desk</Link>.
                </p>
            </main>
            <Footer />
        </div>
    );
}
