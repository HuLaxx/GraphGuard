"use client";

import { useEffect } from "react";
import { Button } from "@/components/ui/button";

export default function RouteError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
    useEffect(() => console.error("Route failed to render", error), [error]);
    return (
        <main id="main" tabIndex={-1} className="mx-auto max-w-3xl px-6 pb-24 pt-40 outline-none">
            <div role="alert">
                <h1 className="text-3xl font-bold text-zinc-100">This page stopped working</h1>
                <p className="mt-4 text-zinc-300">
                    Something failed while drawing it. No case was changed.
                    {error.digest && <> Reference: <code className="font-mono">{error.digest}</code>.</>}
                </p>
            </div>
            <div className="mt-6 flex flex-wrap items-center gap-4">
                <Button onClick={reset}>Try again</Button>
                {/* A full load on purpose: client state may be what broke. */}
                {/* eslint-disable-next-line @next/next/no-html-link-for-pages */}
                <a href="/" className="text-zinc-100 underline underline-offset-4">Back to the start</a>
            </div>
        </main>
    );
}
