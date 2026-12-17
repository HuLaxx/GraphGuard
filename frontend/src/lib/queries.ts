/** Checked against backend/graphql/schema.graphql by queries.test.ts. */

export const DASHBOARD_METRICS = /* GraphQL */ `
  query DashboardMetrics {
    dashboardMetrics {
      totalTransactions
      fraudRate
      autoApproved
      autoDeclined
      pendingReview
      p99LatencyMs
    }
  }
`;

export const FRAUD_QUEUE = /* GraphQL */ `
  query FraudQueue {
    fraudQueue(limit: 20, status: PENDING) {
      items {
        id
        userId
        merchantName
        amountVal
        currencyCode
        fraudScore
        priority
        status
        createdAt
      }
      totalCount
    }
  }
`;

export const SUSPICIOUS_SUBGRAPH = /* GraphQL */ `
  query SuspiciousSubgraph($userId: ID!) {
    suspiciousSubgraph(userId: $userId, hops: 2) {
      nodes {
        id
        type
        label
        riskScore
        isFlagged
      }
      edges {
        source
        target
        type
        amount
      }
    }
  }
`;

export const CASE_EXPLANATION = /* GraphQL */ `
  query CaseExplanation($transactionId: ID!) {
    shapExplanation(transactionId: $transactionId) {
      method
      plainEnglish
      features {
        name
        value
        shapValue
        impact
        description
      }
    }
  }
`;

export const LABEL_CASE = /* GraphQL */ `
  mutation LabelCase($id: ID!, $label: FraudLabel!, $notes: String) {
    labelCase(id: $id, label: $label, notes: $notes) {
      id
      status
    }
  }
`;
