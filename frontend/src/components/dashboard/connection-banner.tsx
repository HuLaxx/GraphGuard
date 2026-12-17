"use client";

import { RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { describeFailure, type Connection } from "@/lib/panel-state";
import type { ApiFailure } from "@/lib/graphql-client";
import { cn } from "@/lib/utils";

const TONE: Record<Connection, string> = {
    connecting: "border-zinc-700 bg-zinc-900/60",
    connected: "border-emerald-500/40 bg-emerald-950/40",
    degraded: "border-amber-500/50 bg-amber-950/40",
    offline: "border-amber-500/50 bg-amber-950/40",
};
const DOT: Record<Connection, string> = {
    connecting: "bg-zinc-400",
    connected: "bg-emerald-400",
    degraded: "bg-amber-400",
    offline: "bg-amber-400",
};

interface ConnectionBannerProps {
    connection: Connection;
    failure: ApiFailure | null;
    lastUpdated: number;
    checking: boolean;
    onRetry: () => void;
}

export function ConnectionBanner({ connection, failure, lastUpdated, checking, onRetry }: ConnectionBannerProps) {
    const copy = failure
        ? describeFailure(failure)
        : connection === "connected"
            ? { title: "Connected", next: "The API and its database are answering. Cases and scores are synthetic." }
            : { title: "Connecting", next: "Waiting for the first answer from the API." };
    const updated = lastUpdated > 0
        ? new Intl.DateTimeFormat("en-GB", { timeStyle: "medium" }).format(lastUpdated)
        : null;

    return (
        <section
            aria-label="Connection"
            data-connection={connection}
            className={cn("flex flex-col gap-4 rounded-2xl border p-5 sm:flex-row sm:items-center", TONE[connection])}
        >
            <span aria-hidden="true" className={cn("h-2.5 w-2.5 shrink-0 rounded-full", DOT[connection])} />
            {/* Only the sentence is live: the clock below would otherwise be read out on every poll. */}
            <div className="flex-1">
                <div role="status">
                    <p className="font-semibold text-zinc-100">{copy.title}</p>
                    <p className="text-sm text-zinc-300">{copy.next}</p>
                </div>
                {updated && (
                    <p className="mt-1 text-xs tabular-nums text-zinc-400">Last answer {updated}</p>
                )}
            </div>
            <Button variant="outline" size="sm" onClick={onRetry} aria-disabled={checking}>
                <RefreshCw aria-hidden="true" className={cn("mr-2 h-3.5 w-3.5", checking && "motion-safe:animate-spin")} />
                Check now
            </Button>
        </section>
    );
}
