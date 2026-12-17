import type { Metadata } from "next";

export const metadata: Metadata = {
    title: "Model results",
    description: "Held-out synthetic results for the GraphGuard fraud models, including the false positive rate that misses its target.",
};

export default function Layout({ children }: { children: React.ReactNode }) {
    return children;
}
