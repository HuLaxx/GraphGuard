import type { Metadata } from "next";
import Link from "next/link";
import { Footer } from "@/components/layout/footer";
import { Header } from "@/components/layout/header";

export const metadata: Metadata = { title: "Page not found" };

export default function NotFound() {
    return (
        <div className="min-h-screen bg-transparent">
            <Header />
            <main id="main" tabIndex={-1} className="mx-auto max-w-3xl px-6 pb-24 pt-40 outline-none">
                <h1 className="text-4xl font-bold text-zinc-100">This page does not exist</h1>
                <p className="mt-4 text-zinc-300">The address may be old or mistyped. These pages are a good place to start:</p>
                <ul className="mt-6 space-y-3 text-zinc-100">
                    <li><Link className="underline underline-offset-4" href="/">What GraphGuard does</Link></li>
                    <li><Link className="underline underline-offset-4" href="/cases">The case desk</Link></li>
                    <li><Link className="underline underline-offset-4" href="/demo">The operations dashboard</Link></li>
                </ul>
            </main>
            <Footer />
        </div>
    );
}
