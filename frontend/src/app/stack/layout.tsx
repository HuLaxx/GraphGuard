import type { Metadata } from "next";

export const metadata: Metadata = {
    title: "Tech stack",
    description: "The tools behind GraphGuard and where each one is used.",
};

export default function Layout({ children }: { children: React.ReactNode }) {
    return children;
}
