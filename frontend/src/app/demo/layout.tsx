import type { Metadata } from "next";

export const metadata: Metadata = {
    title: "Fraud operations dashboard",
    description: "A GraphQL view over the Neo4j transaction graph: case queue, shared-device rings and analyst decisions.",
};

export default function Layout({ children }: { children: React.ReactNode }) {
    return children;
}
