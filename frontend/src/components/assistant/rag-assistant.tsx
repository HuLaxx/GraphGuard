"use client";

import { useState, type FormEvent } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { PanelEmpty, PanelLoading } from "@/components/ui/panel-status";
import { fetchRagIndexes, fetchRagStatus, ingestRepo, queryRag, type RagResponse } from "@/lib/rag-client";

interface Message {
    role: "user" | "assistant";
    content: string;
    sources?: RagResponse["sources"];
}

const EXAMPLES = ["How do transactions reach Neo4j?", "Which features does XGBoost use?", "Where is drift detection implemented?"];
const ALLOW_INGEST = process.env.NEXT_PUBLIC_RAG_ALLOW_INGEST === "true";

function sourceName(source: RagResponse["sources"][number]): string {
    return typeof source.metadata?.source === "string" ? source.metadata.source : source.id;
}

export function RagAssistant() {
    const [question, setQuestion] = useState("");
    const [messages, setMessages] = useState<Message[]>([]);
    const [chosenIndex, setChosenIndex] = useState<string>();

    const status = useQuery({ queryKey: ["rag", "status"], queryFn: fetchRagStatus, retry: false });
    const indexes = useQuery<{ indexes?: string[] }>({
        queryKey: ["rag", "indexes"], queryFn: fetchRagIndexes, retry: false, enabled: status.isSuccess,
    });
    const names = indexes.data?.indexes ?? [];
    const activeIndex = chosenIndex ?? names[0];

    const ask = useMutation({
        mutationFn: (text: string) => queryRag(text, activeIndex),
        onSuccess: ({ answer, sources }) => setMessages((all) => [...all, { role: "assistant", content: answer, sources }]),
    });
    const ingest = useMutation({ mutationFn: () => ingestRepo(activeIndex) });

    const send = (text: string) => {
        if (text.trim().length < 3 || ask.isPending) return;
        setMessages((all) => [...all, { role: "user", content: text.trim() }]);
        setQuestion("");
        ask.mutate(text.trim());
    };
    const submit = (event: FormEvent) => {
        event.preventDefault();
        send(question);
    };
    const lastQuestion = messages.findLast((message) => message.role === "user")?.content;

    return (
        <Card>
            <CardHeader className="pb-3">
                <div className="flex flex-wrap items-start justify-between gap-4">
                    <div>
                        <CardTitle>Investigator copilot</CardTitle>
                        <p className="mt-1 text-sm text-zinc-400">Answers questions about this codebase from its own documents.</p>
                    </div>
                    {status.isSuccess && (
                        <div className="flex items-center gap-2">
                            {ALLOW_INGEST && (
                                <Button variant="outline" size="sm" aria-disabled={ingest.isPending} onClick={() => !ingest.isPending && ingest.mutate()}>
                                    {ingest.isPending ? "Indexing" : "Index repository"}
                                </Button>
                            )}
                            <label className="flex items-center gap-2 text-xs text-zinc-300">
                                Index
                                <select
                                    className="rounded-lg border border-zinc-600 bg-zinc-900 px-2 py-1 text-xs text-zinc-100"
                                    value={activeIndex ?? ""}
                                    onChange={(event) => setChosenIndex(event.target.value)}
                                >
                                    {names.length === 0 && <option value="">default</option>}
                                    {names.map((name) => <option key={name} value={name}>{name}</option>)}
                                </select>
                            </label>
                        </div>
                    )}
                </div>
            </CardHeader>
            <CardContent className="space-y-4">
                {status.isPending && <PanelLoading label="Checking the copilot" rows={2} />}
                {status.isError && (
                    <PanelEmpty title="The copilot is not running">
                        It is an optional local service. The repository&apos;s docs/RAG.md explains how to start it.
                    </PanelEmpty>
                )}
                {status.isSuccess && (
                    <>
                        <div role="log" aria-label="Copilot conversation" tabIndex={0} className="max-h-80 min-h-40 space-y-4 overflow-y-auto rounded-xl border border-zinc-800 bg-zinc-950/60 p-4 text-sm">
                            {messages.length === 0 && (
                                <div className="space-y-3">
                                    <p className="text-zinc-300">Try one of these:</p>
                                    <div className="flex flex-wrap gap-2">
                                        {EXAMPLES.map((example) => (
                                            <Button key={example} variant="outline" size="sm" onClick={() => send(example)}>{example}</Button>
                                        ))}
                                    </div>
                                </div>
                            )}
                            {messages.map((message, index) => (
                                <div key={index} className={message.role === "user" ? "text-right" : "text-left"}>
                                    <span className="sr-only">{message.role === "user" ? "You asked:" : "Copilot answered:"}</span>
                                    <p className={`inline-block rounded-lg px-3 py-2 text-left text-zinc-100 ${message.role === "user" ? "bg-zinc-800" : "bg-zinc-900"}`}>
                                        {message.content}
                                    </p>
                                    {message.sources && message.sources.length > 0 && (
                                        <ul className="mt-2 space-y-1 text-xs text-zinc-400">
                                            {message.sources.slice(0, 4).map((source) => (
                                                <li key={source.id}>{sourceName(source)} (score {source.score.toFixed(2)})</li>
                                            ))}
                                        </ul>
                                    )}
                                </div>
                            ))}
                            {ask.isPending && <p className="text-zinc-300">Looking through the documents</p>}
                        </div>

                        {ask.isError && (
                            <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-red-500/50 bg-red-950/50 px-4 py-3 text-sm text-red-100">
                                No answer came back. {ask.error.message}
                                {lastQuestion && (
                                    <Button variant="outline" size="sm" onClick={() => ask.mutate(lastQuestion)}>Ask again</Button>
                                )}
                            </div>
                        )}
                        {(ingest.isSuccess || ingest.isError) && (
                            <p role="status" className={ingest.isError ? "text-sm text-red-300" : "text-sm text-emerald-300"}>
                                {ingest.isError
                                    ? `Indexing failed. ${ingest.error.message}`
                                    : `Indexed ${ingest.data.files_indexed} files (${ingest.data.indexed_chunks} chunks) into ${ingest.data.index}.`}
                            </p>
                        )}

                        <form onSubmit={submit} className="flex gap-2">
                            <label htmlFor="copilot-question" className="sr-only">Your question</label>
                            <input
                                id="copilot-question"
                                className="min-w-0 flex-1 rounded-lg border border-zinc-600 bg-zinc-900 px-3 py-2 text-sm text-zinc-100 placeholder:text-zinc-400"
                                placeholder="Ask about the system"
                                value={question}
                                onChange={(event) => setQuestion(event.target.value)}
                            />
                            <Button type="submit" aria-disabled={question.trim().length < 3 || ask.isPending}>Ask</Button>
                        </form>
                        <p className="text-xs text-zinc-400">
                            Store: {status.data.vector_store}. Embeddings: {status.data.embeddings_provider}. Model: {status.data.llm_provider} {status.data.llm_model}.
                        </p>
                    </>
                )}
            </CardContent>
        </Card>
    );
}
