/** Shapes returned by the queries in src/lib/queries.ts. Nullable means the server may not know. */

export type FraudStatus = "PENDING" | "IN_REVIEW" | "RESOLVED_FRAUD" | "RESOLVED_LEGITIMATE" | "ESCALATED";
export type Priority = "MEDIUM" | "HIGH" | "CRITICAL";
export type FraudLabel = "FRAUD" | "LEGITIMATE" | "NEEDS_MORE_INFO";

export interface FraudCase {
    id: string;
    userId: string | null;
    merchantName: string | null;
    amountVal: number | null;
    currencyCode: string | null;
    fraudScore: number;
    priority: Priority;
    status: FraudStatus;
    createdAt: string | null;
}

export interface FraudQueueData {
    items: FraudCase[];
    totalCount: number;
}

export interface DashboardMetrics {
    totalTransactions: number;
    fraudRate: number;
    autoApproved: number;
    autoDeclined: number;
    pendingReview: number;
    p99LatencyMs: number | null;
}

export interface GraphNode {
    id: string;
    type: "USER" | "MERCHANT" | "DEVICE";
    label: string;
    riskScore: number;
    isFlagged: boolean;
}

export interface GraphLink {
    source: string;
    target: string;
    type: string;
    amount: number | null;
}

export interface TransactionGraph {
    nodes: GraphNode[];
    edges: GraphLink[];
}

export interface RuleCheck {
    name: string;
    value: number;
    shapValue: number;
    impact: string;
    description: string;
}

export interface CaseExplanation {
    method: string;
    plainEnglish: string;
    features: RuleCheck[];
}
