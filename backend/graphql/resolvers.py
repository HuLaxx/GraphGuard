"""GraphQL API for the analyst dashboard (Strawberry).

Two rules the dashboard relies on:

* A failed read or write is a GraphQL error with a stable `extensions.code`. Root query
  fields are nullable, so one failing field does not hide the others.
* A number nobody measured is null. Nothing here returns an invented latency, accuracy,
  currency or case.
"""
import asyncio
import hmac
import os
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, List, Optional

import strawberry
import structlog
from graphql import GraphQLError
from strawberry.types import Info

from backend.graphql.store import CaseNotFound, StoreUnavailable, get_store, parse_timestamp

logger = structlog.get_logger(__name__)

MAX_PAGE = 100
MAX_HOPS = 2
HIGH_AMOUNT = 1000


# ============================================
# Enums
# ============================================

@strawberry.enum
class FraudStatus(Enum):
    PENDING = "PENDING"
    IN_REVIEW = "IN_REVIEW"
    RESOLVED_FRAUD = "RESOLVED_FRAUD"
    RESOLVED_LEGITIMATE = "RESOLVED_LEGITIMATE"
    ESCALATED = "ESCALATED"


@strawberry.enum
class FraudLabel(Enum):
    FRAUD = "FRAUD"
    LEGITIMATE = "LEGITIMATE"
    NEEDS_MORE_INFO = "NEEDS_MORE_INFO"


@strawberry.enum
class Priority(Enum):
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


LABEL_STATUS = {
    FraudLabel.FRAUD: FraudStatus.RESOLVED_FRAUD,
    FraudLabel.LEGITIMATE: FraudStatus.RESOLVED_LEGITIMATE,
    FraudLabel.NEEDS_MORE_INFO: FraudStatus.IN_REVIEW,
}


# ============================================
# Errors and access
# ============================================

def api_error(code: str, message: str) -> GraphQLError:
    return GraphQLError(message, extensions={"code": code})


async def call_store(method: str, *args: Any, **kwargs: Any) -> Any:
    """Run a blocking store call off the event loop and translate its failures."""
    def work() -> Any:
        bound: Callable[..., Any] = getattr(get_store(), method)
        return bound(*args, **kwargs)

    try:
        return await asyncio.to_thread(work)
    except StoreUnavailable:
        raise api_error("STORE_UNAVAILABLE", "The case store is not reachable.") from None
    except CaseNotFound:
        raise api_error("NOT_FOUND", "No matching record.") from None


def require_api_key(info: Info) -> None:
    expected = os.getenv("API_KEY")
    if not expected:
        raise api_error("NOT_CONFIGURED", "Case actions are disabled: the server has no API key.")
    request = info.context.get("request") if info.context else None
    given = (request.headers.get("X-API-Key") if request is not None else None) or ""
    if not hmac.compare_digest(given.encode(), expected.encode()):
        raise api_error("UNAUTHENTICATED", "Case actions need a valid API key.")


# ============================================
# Types
# ============================================

@strawberry.type
class User:
    id: strawberry.ID
    created_at: Optional[datetime] = None
    is_blocked: bool = False


@strawberry.type
class ShapFeature:
    name: str
    value: float
    shap_value: float = strawberry.field(description="Fixed rule weight, not a Shapley value; see `method`.")
    importance: float
    impact: str
    description: str


@strawberry.type
class ShapExplanation:
    transaction_id: strawberry.ID
    method: str = strawberry.field(description="How the features were produced. Always `heuristic-rules` here.")
    prediction_value: float
    features: List[ShapFeature]
    plain_english: str


@strawberry.type
class GraphNode:
    id: strawberry.ID
    type: str
    label: str
    risk_score: float
    is_flagged: bool


@strawberry.type
class GraphEdge:
    source: strawberry.ID
    target: strawberry.ID
    type: str
    amount: Optional[float] = None


@strawberry.type
class TransactionGraph:
    nodes: List[GraphNode]
    edges: List[GraphEdge]
    node_count: int
    edge_count: int


@strawberry.type
class FraudCase:
    id: strawberry.ID
    transaction_id: strawberry.ID
    fraud_score: float
    status: FraudStatus
    priority: Priority
    amount_val: Optional[float]
    currency_code: Optional[str]
    user_id: Optional[str]
    merchant_name: Optional[str]
    assigned_to_id: Optional[str]
    created_at: Optional[datetime]


@strawberry.type
class PageInfo:
    has_next_page: bool
    has_previous_page: bool


@strawberry.type
class FraudQueueConnection:
    items: List[FraudCase]
    total_count: int
    page_info: PageInfo


@strawberry.type
class DashboardMetrics:
    total_transactions: int
    fraud_rate: float = strawberry.field(description="Share of transactions scored at or above the case threshold.")
    auto_approved: int
    auto_declined: int
    pending_review: int
    avg_latency_ms: Optional[float] = strawberry.field(
        default=None, description="Null: not measured by this service.")
    p99_latency_ms: Optional[float] = strawberry.field(
        default=None, description="Null: not measured by this service.")
    model_accuracy: Optional[float] = strawberry.field(
        default=None, description="Null: there are no verified outcomes to measure accuracy against.")


# ============================================
# Mapping
# ============================================

def priority_for(score: float) -> Priority:
    if score > 0.9:
        return Priority.CRITICAL
    return Priority.HIGH if score > 0.8 else Priority.MEDIUM


def to_case(row: dict) -> FraudCase:
    score = float(row["fraud_score"])
    return FraudCase(
        id=strawberry.ID(row["id"]),
        transaction_id=strawberry.ID(row["id"]),
        fraud_score=score,
        status=FraudStatus(row["status"]),
        priority=priority_for(score),
        amount_val=row.get("amount"),
        currency_code=row.get("currency"),
        user_id=row.get("user_id"),
        merchant_name=row.get("merchant_name") or row.get("merchant_id"),
        assigned_to_id=row.get("assigned_to"),
        created_at=parse_timestamp(row.get("timestamp")),
    )


def explain(row: dict) -> ShapExplanation:
    """Describe the case with two transparent rules.

    These are not SHAP values. Verified native TreeSHAP lives in ml/explainability/verified_shap.py
    and is served by the signed case desk.
    """
    features: List[ShapFeature] = []
    reasons: List[str] = []

    amount = row.get("amount")
    if amount is not None:
        high = amount > HIGH_AMOUNT
        features.append(ShapFeature(
            name="Transaction amount", value=float(amount), shap_value=0.4 if high else 0.0, importance=0.4,
            impact="INCREASES" if high else "NEUTRAL",
            description=f"Rule: amounts over {HIGH_AMOUNT} raise risk.",
        ))
        if high:
            reasons.append(f"the amount is over {HIGH_AMOUNT}")

    when = parse_timestamp(row.get("timestamp"))
    if when is not None:
        hour = when.astimezone(timezone.utc).hour
        off_hours = hour < 6 or hour >= 22
        features.append(ShapFeature(
            name="Hour of day (UTC)", value=float(hour), shap_value=0.2 if off_hours else 0.0, importance=0.2,
            impact="INCREASES" if off_hours else "NEUTRAL",
            description="Rule: 22:00 to 06:00 UTC raises risk.",
        ))
        if off_hours:
            reasons.append("it happened between 22:00 and 06:00 UTC")

    summary = "Rule checks: " + " and ".join(reasons) + "." if reasons else "No rule check fired for this transaction."
    return ShapExplanation(
        transaction_id=strawberry.ID(row["id"]), method="heuristic-rules",
        prediction_value=float(row["fraud_score"]), features=features, plain_english=summary)


# ============================================
# Queries
# ============================================

@strawberry.type
class Query:
    @strawberry.field(description="Transactions at or above the case threshold, newest first.")
    async def fraud_queue(
        self, status: Optional[FraudStatus] = None, limit: int = 50, offset: int = 0,
    ) -> Optional[FraudQueueConnection]:
        limit, offset = min(max(limit, 1), MAX_PAGE), max(offset, 0)
        rows, total = await call_store("fraud_queue", status.value if status else None, limit, offset)
        return FraudQueueConnection(
            items=[to_case(row) for row in rows],
            total_count=total,
            page_info=PageInfo(has_next_page=offset + limit < total, has_previous_page=offset > 0),
        )

    @strawberry.field
    async def fraud_case(self, id: strawberry.ID) -> Optional[FraudCase]:
        row = await call_store("case", str(id))
        return to_case(row) if row else None

    @strawberry.field(description="The user's merchants and devices and, at two hops, users who share those devices.")
    async def suspicious_subgraph(self, user_id: strawberry.ID, hops: int = 2) -> Optional[TransactionGraph]:
        graph = await call_store("subgraph", str(user_id), min(max(hops, 1), MAX_HOPS))
        nodes = [GraphNode(**node) for node in graph["nodes"]]
        edges = [GraphEdge(**edge) for edge in graph["edges"]]
        return TransactionGraph(nodes=nodes, edges=edges, node_count=len(nodes), edge_count=len(edges))

    @strawberry.field(description="Rule-based explanation; null when the transaction does not exist.")
    async def shap_explanation(self, transaction_id: strawberry.ID) -> Optional[ShapExplanation]:
        row = await call_store("case", str(transaction_id))
        return explain(row) if row else None

    @strawberry.field
    async def dashboard_metrics(self) -> Optional[DashboardMetrics]:
        counts = await call_store("metrics")
        total = counts["total"]
        return DashboardMetrics(
            total_transactions=total,
            fraud_rate=counts["flagged"] / total if total else 0.0,
            auto_approved=counts["auto_approved"],
            auto_declined=counts["auto_declined"],
            pending_review=counts["pending_review"],
        )


# ============================================
# Mutations
# ============================================

@strawberry.type
class Mutation:
    @strawberry.mutation
    async def label_case(
        self, info: Info, id: strawberry.ID, label: FraudLabel, notes: Optional[str] = None,
    ) -> FraudCase:
        require_api_key(info)
        return to_case(await call_store(
            "update_case", str(id), status=LABEL_STATUS[label].value, label=label.value, notes=notes))

    @strawberry.mutation
    async def escalate_case(self, info: Info, id: strawberry.ID, reason: str) -> FraudCase:
        require_api_key(info)
        return to_case(await call_store(
            "update_case", str(id), status=FraudStatus.ESCALATED.value, escalation_reason=reason))

    @strawberry.mutation
    async def assign_case(self, info: Info, case_id: strawberry.ID, investigator_id: strawberry.ID) -> FraudCase:
        require_api_key(info)
        return to_case(await call_store(
            "update_case", str(case_id), status=FraudStatus.IN_REVIEW.value, assigned_to=str(investigator_id)))

    @strawberry.mutation
    async def block_user(self, info: Info, user_id: strawberry.ID, reason: str) -> User:
        require_api_key(info)
        row = await call_store("block_user", str(user_id), reason)
        return User(id=strawberry.ID(row["id"]), created_at=parse_timestamp(row.get("created_at")),
                    is_blocked=bool(row["is_blocked"]))


schema = strawberry.Schema(query=Query, mutation=Mutation)


def get_schema() -> strawberry.Schema:
    return schema
