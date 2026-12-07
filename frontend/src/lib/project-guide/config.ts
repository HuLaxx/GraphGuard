/**
 * Per-project settings for the project assistant. Everything else under
 * src/lib/project-guide and src/components/project-guide is shared verbatim
 * across FleetFlow, GraphGuard and Sentinance.
 */
export const ASSISTANT_CONFIG = {
  homeProject: "graphguard",
  projectName: "GraphGuard",
  ownerName: "Rahul Khanke",
  contactLine: "email rahulkhanke786@gmail.com or message him at linkedin.com/in/rahulkhanke.",
  theme: "graphguard",
  launcherLabel: "Ask GraphGuard",
  eyebrow: "Project guide",
  title: "Ask about GraphGuard",
  subtitle: "Cited answers from the repo docs.",
  greeting:
    "Ask me how GraphGuard turns a payment into a reviewable fraud case, what the model scored on synthetic data, or about Rahul. I only answer from the project docs and his profile, and every answer links its sources.",
  placeholder: "Ask anything about GraphGuard…",
  suggestions: [
    "How does GraphGuard turn a transaction into a case?",
    "How does the XGBoost model perform, and on what data?",
    "How do Kafka, Avro and Neo4j fit together here?",
    "What skills and tools does Rahul work with?",
  ],
  /** Routes where the floating launcher would cover task UI. */
  hiddenPaths: [] as string[],
} as const;
