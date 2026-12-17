import { CircleSlash2, RotateCw, AlertTriangle } from "lucide-react";
import { describeFailure } from "@/lib/panel-state";
import type { ApiFailure } from "@/lib/graphql-client";
import { cn } from "@/lib/utils";

/**
 * Shared loading, empty, error and stale presentation for data panels.
 * Panels stay silent to assistive tech; the page's one ConnectionBanner announces
 * changes, so an outage is read out once instead of once per panel.
 */

export function Skeleton({ className }: { className?: string }) {
    return <span aria-hidden="true" className={cn("block rounded-md bg-zinc-800 motion-safe:animate-pulse", className)} />;
}

export function PanelLoading({ label, rows = 4 }: { label: string; rows?: number }) {
    return (
        <div aria-busy="true" data-panel="loading" className="space-y-3 py-2">
            <p className="text-sm text-zinc-400">{label}</p>
            {Array.from({ length: rows }, (_, row) => (
                <Skeleton key={row} className="h-8 w-full" />
            ))}
        </div>
    );
}

export function PanelEmpty({ title, children }: { title: string; children?: React.ReactNode }) {
    return (
        <div data-panel="empty" className="flex flex-col items-center gap-2 px-4 py-10 text-center">
            <CircleSlash2 aria-hidden="true" className="h-6 w-6 text-zinc-400" />
            <p className="font-medium text-zinc-100">{title}</p>
            {children && <div className="max-w-sm text-sm text-zinc-400">{children}</div>}
        </div>
    );
}

export function PanelError({ failure }: { failure: ApiFailure }) {
    const { title, next } = describeFailure(failure);
    return (
        <div data-panel="error" className="flex flex-col items-center gap-2 px-4 py-10 text-center">
            <AlertTriangle aria-hidden="true" className="h-6 w-6 text-amber-300" />
            <p className="font-medium text-zinc-100">{title}</p>
            <p className="max-w-sm text-sm text-zinc-400">{next}</p>
        </div>
    );
}

export function StaleNotice({ stale }: { stale: ApiFailure | null }) {
    if (!stale) return null;
    return (
        <p data-panel="stale" className="mb-3 flex items-center gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
            <RotateCw aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
            Last known data. {describeFailure(stale).title}.
        </p>
    );
}
