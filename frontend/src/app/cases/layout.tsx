import type { Metadata } from "next";

export const metadata: Metadata = {
    title: "Case desk",
    description: "Review synthetic fraud cases with verified SHAP evidence and a signed audit trail. Runs locally.",
};

export default function Layout({ children }: { children: React.ReactNode }) {
    return children;
}
