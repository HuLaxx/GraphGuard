import type { Metadata } from "next";

export const metadata: Metadata = {
    title: "Architecture",
    description: "How events, features, models and analyst review fit together in GraphGuard.",
};

export default function Layout({ children }: { children: React.ReactNode }) {
    return children;
}
