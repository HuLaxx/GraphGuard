"""
GraphGuard - legacy FastAPI inference API
=========================================
File: ml/serving/api.py

Feature-store-backed XGBoost scoring API (the "legacy" serving path, separate
from the hash-pinned `pit-v1` scorer in `verified_pit_scorer.py`).

What this module guarantees (and tests in tests/unit/test_legacy_scoring_api.py):

- XGBoost only. The Graph Attention Network (GAT) path from the original spec
  is NOT served: there is no trained, benchmarked GAT artifact and no per-
  transaction subgraph builder. ``GRAPHGUARD_ENABLE_GAT=true`` therefore makes
  start-up fail with an explicit error instead of silently serving XGBoost
  under an "ensemble" label. ``ml/training/gat_model.py`` stays as experimental
  training code only.
- Fail closed: if no model is loaded, ``POST /score`` returns 503. It never
  returns a fabricated default score.
- Optional artifact pin: ``XGB_MODEL_SHA256`` refuses to load a model file with
  a different SHA-256. The served ``model_version`` is ``xgboost-<sha12>``.
- Constant-time API-key comparison; 503 when no key is configured.
- Explanations here are rule-based heuristics (``method="heuristic-rules"``),
  not SHAP. Native TreeSHAP lives in ``ml/explainability/verified_shap.py``.

All evidence for this API is synthetic. Decisions are research labels for an
analyst queue, not automated production decisions.
"""

import hashlib
import hmac
from contextlib import asynccontextmanager
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List

import structlog
import anyio
from pydantic import BaseModel, Field
from fastapi import FastAPI, HTTPException, Depends, BackgroundTasks, Request, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import APIKeyHeader

from ml.serving.feature_cache import FeatureCache
from ml.monitoring.performance_monitoring import (
    get_performance_monitor,
    get_prometheus_metrics,
    get_prometheus_content_type,
    active_requests,
)
from ml.serving.rag.router import router as rag_router
from ml.serving.rag.auto_index import maybe_start_auto_indexing

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Resolved at call time so tests can swap the module-level model context.
    await startup_event()
    yield


app = FastAPI(
    lifespan=lifespan,
    title="GraphGuard Fraud Detection API",
    description="Real-time transaction fraud scoring with explainability",
    version="2.0.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

# Ensure project root is on sys.path for sibling imports (GraphQL schema)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

# CORS middleware
cors_origins_env = os.getenv("CORS_ALLOW_ORIGINS", "http://localhost:3000")
cors_origins = [origin.strip() for origin in cors_origins_env.split(",") if origin.strip()]
if not cors_origins:
    cors_origins = ["*"]
allow_credentials = "*" not in cors_origins

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)

# API key auth
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def api_key_is_valid(api_key: Optional[str]) -> bool:
    expected_key = os.getenv("API_KEY")
    if not expected_key or not api_key:
        return False
    return hmac.compare_digest(api_key.encode("utf-8"), expected_key.encode("utf-8"))


def require_api_key(api_key: Optional[str] = Security(api_key_header)) -> None:
    if not os.getenv("API_KEY"):
        # Fail closed: an unconfigured key never means "open access".
        raise HTTPException(status_code=503, detail="API key not configured")
    if not api_key_is_valid(api_key):
        raise HTTPException(status_code=401, detail="Unauthorized")


# Rate limiting middleware (production). Valid API keys get their own bucket;
# everything else (including made-up keys) shares the caller's IP bucket.
if os.getenv("ENABLE_RATE_LIMITING", "false").lower() == "true":
    from ml.serving.rate_limiter import RateLimitMiddleware
    app.add_middleware(RateLimitMiddleware, api_key_validator=api_key_is_valid)
    logger.info("Rate limiting middleware enabled")


# Optional GraphQL endpoint
try:
    from strawberry.fastapi import GraphQLRouter
    from backend.graphql.resolvers import schema as graphql_schema

    def graphql_context_getter(request: Request) -> dict:
        return {"request": request}

    graphql_app = GraphQLRouter(graphql_schema, context_getter=graphql_context_getter)
    app.include_router(graphql_app, prefix="/graphql")
    logger.info("GraphQL endpoint enabled")
except Exception as e:
    logger.warning("GraphQL endpoint not enabled", error=str(e))

# RAG endpoints
try:
    app.include_router(rag_router)
    logger.info("RAG endpoints enabled")
except Exception as e:
    logger.warning("RAG endpoints not enabled", error=str(e))


# ============================================
# Feature Definitions (Default Ordering)
# ============================================

from ml.serving.legacy_features import (  # noqa: E402  (re-exported for callers)
    DEFAULT_FEATURE_ORDER,
    GRAPH_FEATURES,
    RUNTIME_FEATURES,
    TRANSACTION_FEATURES,
)

EXPLANATION_METHOD = "heuristic-rules"
GAT_FLAG = "GRAPHGUARD_ENABLE_GAT"
_TRUE_VALUES = {"1", "true", "yes", "on"}


class ServingConfigurationError(RuntimeError):
    """Raised at start-up when the requested serving configuration is unsafe or unsupported."""


def gat_requested(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get(GAT_FLAG, "false")).strip().lower() in _TRUE_VALUES


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ============================================
# Request/Response Models (Spec Lines 1914-1929)
# ============================================

class TransactionRequest(BaseModel):
    """Transaction scoring request."""
    transaction_id: str = Field(..., description="Unique transaction ID")
    user_id: str = Field(..., description="User initiating transaction")
    merchant_id: str = Field(..., description="Merchant receiving payment")
    amount: float = Field(..., gt=0, description="Transaction amount")
    currency: str = Field(default="USD", description="Currency code")
    device_id: str = Field(..., description="Device fingerprint")
    ip_address: str = Field(..., description="Client IP address")
    timestamp: Optional[datetime] = Field(default=None, description="Transaction time")


class FeatureContribution(BaseModel):
    """Feature contribution to fraud score."""
    feature: str
    value: float
    importance: float
    impact: str  # 'increases' or 'decreases'


class ExplanationResponse(BaseModel):
    """Rule-based explanation (not SHAP; see verified_shap.py for native TreeSHAP)."""
    method: str = Field(default=EXPLANATION_METHOD, description="How the explanation was produced")
    top_features: List[FeatureContribution]
    graph_reasoning: str
    plain_english: str


class PredictionResponse(BaseModel):
    """Fraud prediction response."""
    transaction_id: str
    fraud_score: float = Field(..., ge=0, le=1)
    decision: str = Field(..., description="AUTO_APPROVE, REVIEW, or AUTO_DECLINE")
    latency_ms: int
    model_version: str
    explanation: ExplanationResponse
    cached: bool = False


class HealthResponse(BaseModel):
    """Health check response."""
    status: str
    model_loaded: bool
    redis_connected: bool
    feast_connected: bool
    version: str


# ============================================
# Dependency Injection
# ============================================

class ModelContext:
    """Container for ML models and connections."""
    
    def __init__(self):
        self.xgb_model = None
        self.model_version: str = "unloaded"
        self.model_sha256: Optional[str] = None
        self.feast_store = None
        self.redis_client = None
        self.feature_cache: Optional[FeatureCache] = None
        self.shap_explainer = None
        self._initialized = False
    
    def initialize(self):
        """Lazy initialization of models."""
        if self._initialized:
            return

        if gat_requested():
            raise ServingConfigurationError(
                f"{GAT_FLAG}=true, but GAT scoring is not supported by this API: there is no "
                "trained and benchmarked GAT artifact and no per-transaction subgraph builder. "
                "Unset the flag to serve the XGBoost model only."
            )

        import redis
        import xgboost as xgb
        
        # Redis
        redis_host = os.getenv('REDIS_HOST', 'localhost')
        redis_port = int(os.getenv('REDIS_PORT', 6379))
        try:
            self.redis_client = redis.Redis(
                host=redis_host,
                port=redis_port,
                decode_responses=True,
                socket_timeout=5
            )
            self.redis_client.ping()
            logger.info("Redis connected", host=redis_host)
        except Exception as e:
            logger.warning("Redis not available", error=str(e))
            self.redis_client = None
        
        # XGBoost model
        model_path = os.getenv('XGB_MODEL_PATH', 'models/xgboost_fraud.json')
        expected_sha = (os.getenv('XGB_MODEL_SHA256') or '').strip().lower() or None
        if os.path.exists(model_path):
            actual_sha = file_sha256(model_path)
            if expected_sha and not hmac.compare_digest(actual_sha, expected_sha):
                raise ServingConfigurationError(
                    f"XGBoost model SHA-256 mismatch for {model_path}: refusing to serve it"
                )
            self.xgb_model = xgb.XGBClassifier()
            self.xgb_model.load_model(model_path)
            self.model_sha256 = actual_sha
            self.model_version = f"xgboost-{actual_sha[:12]}"
            logger.info(
                "XGBoost model loaded", path=model_path, sha256=actual_sha,
                pinned=expected_sha is not None,
            )
        elif expected_sha:
            raise ServingConfigurationError(
                f"XGB_MODEL_SHA256 is pinned but no model exists at {model_path}"
            )
        else:
            logger.warning("XGBoost model not found; /score will return 503", path=model_path)

        # Feast store (optional)
        try:
            from feast import FeatureStore
            default_repo_path = Path(__file__).resolve().parents[2] / 'data-eng' / 'feast' / 'feature_repo'
            repo_path = Path(os.getenv('FEAST_REPO_PATH', str(default_repo_path)))
            if repo_path.exists():
                self.feast_store = FeatureStore(repo_path=str(repo_path))
                logger.info("Feast store loaded", path=str(repo_path))
            else:
                logger.warning("Feast repo not found", path=str(repo_path))
        except Exception as e:
            logger.warning("Feast not available", error=str(e))
            self.feast_store = None

        # Feature cache
        self.feature_cache = FeatureCache(
            redis_client=self.redis_client,
            feast_store=self.feast_store
        )

        self._initialized = True
    
    @property
    def is_ready(self) -> bool:
        return self._initialized and self.xgb_model is not None


# Global model context
model_ctx = ModelContext()


def get_model_context() -> ModelContext:
    """Dependency for model context."""
    if not model_ctx._initialized:
        model_ctx.initialize()
    return model_ctx


def _build_feature_refs(feature_names: List[str]) -> List[str]:
    """Map feature names to Feast feature references."""
    refs = []
    for name in feature_names:
        if name in GRAPH_FEATURES:
            refs.append(f"graph_features:{name}")
        elif name in TRANSACTION_FEATURES:
            refs.append(f"transaction_features:{name}")
    return refs


def _apply_runtime_overrides(
    features: Dict[str, Any],
    request: TransactionRequest
) -> Dict[str, Any]:
    """Apply request-derived features.

    Features that depend on the *current* request (amount ratios, hour, weekday)
    are always derived from the request when their inputs exist, so a stale or
    zero-filled feature-store value can never override them (training/serving skew).
    """
    features['amount'] = request.amount

    mean_7d = features.get('amount_mean_7d')
    std_7d = features.get('amount_std_7d')
    if std_7d and std_7d > 0 and mean_7d is not None:
        features['amount_zscore'] = (request.amount - mean_7d) / std_7d

    merchant_avg = features.get('merchant_avg_amount')
    if merchant_avg and merchant_avg > 0:
        features['amount_vs_merchant_avg'] = request.amount / merchant_avg
    elif features.get('amount_vs_merchant_avg') is None:
        features['amount_vs_merchant_avg'] = 1.0

    if request.timestamp:
        features['hour_of_day'] = request.timestamp.hour
        weekday = request.timestamp.weekday()
        features['day_of_week'] = ((weekday + 1) % 7) + 1

    return features


def _normalize_feature_values(features: Dict[str, Any]) -> Dict[str, float]:
    """Coerce feature values to numeric types with safe defaults."""
    normalized: Dict[str, float] = {}
    for key, value in features.items():
        if value is None:
            normalized[key] = 0.0
        elif isinstance(value, bool):
            normalized[key] = float(int(value))
        else:
            try:
                normalized[key] = float(value)
            except (TypeError, ValueError):
                normalized[key] = 0.0
    return normalized


def _get_feature_order(model) -> List[str]:
    """Get feature order from model if available, otherwise use defaults."""
    if model is not None and hasattr(model, "feature_names_in_"):
        return list(model.feature_names_in_)
    return DEFAULT_FEATURE_ORDER


async def _run_blocking(func, *args, **kwargs):
    """Run blocking I/O in a thread to avoid blocking the event loop."""
    return await anyio.to_thread.run_sync(lambda: func(*args, **kwargs))


# ============================================
# Core Scoring Logic
# ============================================

class ModelUnavailableError(RuntimeError):
    """No model is loaded; callers must not invent a score."""


async def score_with_xgboost(
    features: Dict[str, float],
    ctx: ModelContext
) -> float:
    """Score transaction with XGBoost model. Raises if no model is loaded."""
    if ctx.xgb_model is None:
        raise ModelUnavailableError("XGBoost model is not loaded")

    import numpy as np
    
    feature_order = _get_feature_order(ctx.xgb_model)
    feature_vector = np.array(
        [[features.get(name, 0.0) for name in feature_order]],
        dtype=float
    )
    
    proba = ctx.xgb_model.predict_proba(feature_vector)[0, 1]
    return float(proba)


def make_decision(fraud_score: float) -> str:
    """
    Convert fraud score to decision.
    Reference: Specification.md Lines 1983-1988
    """
    if fraud_score < 0.3:
        return "AUTO_APPROVE"
    elif fraud_score < 0.7:
        return "REVIEW"
    else:
        return "AUTO_DECLINE"


def generate_explanation(
    features: Dict[str, float],
    fraud_score: float
) -> ExplanationResponse:
    """Generate a rule-based explanation.

    The ``importance`` values are fixed rule weights, not model attributions.
    Native TreeSHAP for the verified pit-v1 model is in ml/explainability/verified_shap.py.
    """
    contributions = []
    
    # Identify top contributing features
    if features.get('txn_count_1h', 0) > 5:
        contributions.append(FeatureContribution(
            feature='txn_count_1h',
            value=features.get('txn_count_1h', 0),
            importance=0.3,
            impact='increases'
        ))
    
    if features.get('amount', 0) > 1000:
        contributions.append(FeatureContribution(
            feature='amount',
            value=features.get('amount', 0),
            importance=0.25,
            impact='increases'
        ))
    
    if features.get('device_age_days', 30) < 1:
        contributions.append(FeatureContribution(
            feature='device_age_days',
            value=features.get('device_age_days', 0),
            importance=0.2,
            impact='increases'
        ))
    
    # Plain English explanation
    reasons = []
    if features.get('txn_count_1h', 0) > 5:
        reasons.append(f"high transaction velocity ({int(features.get('txn_count_1h', 0))} in 1h)")
    if features.get('amount', 0) > 1000:
        reasons.append(f"large amount (${features.get('amount', 0):.2f})")
    if features.get('device_age_days', 30) < 1:
        reasons.append("new device")
    
    plain_english = "Flagged due to: " + ", ".join(reasons) if reasons else "Normal transaction"
    
    return ExplanationResponse(
        method=EXPLANATION_METHOD,
        top_features=contributions,
        graph_reasoning=f"PageRank: {features.get('pagerank', 0):.4f}",
        plain_english=plain_english
    )


# ============================================
# API Endpoints
# ============================================

async def startup_event():
    """Initialize models on startup (raises, so the server never binds, on unsafe config)."""
    model_ctx.initialize()
    try:
        maybe_start_auto_indexing()
    except Exception as e:
        logger.warning("RAG auto-index failed to start", error=str(e))
    logger.info("API startup complete", model_version=model_ctx.model_version)


@app.post("/score", response_model=PredictionResponse)
async def score_transaction(
    request: TransactionRequest,
    background_tasks: BackgroundTasks,
    _: None = Depends(require_api_key),
    ctx: ModelContext = Depends(get_model_context)
):
    """
    Score a transaction for fraud risk.
    
    Reference: Specification.md Lines 1931-2014
    """
    start_time = time.time()
    monitor = get_performance_monitor()
    active_requests.inc()

    # 1. Check cache
    cached = False
    latency_s: Optional[float] = None
    record_metrics = False
    model_version = "unknown"
    decision = "REVIEW"
    fraud_score = 0.5
    try:
        if ctx.xgb_model is None:
            raise HTTPException(status_code=503, detail="Model not loaded")

        # The model version is part of the key, so a model swap never serves stale scores.
        cache_key = f"fraud_score:{ctx.model_version}:{request.user_id}:{request.transaction_id}"
        if ctx.redis_client:
            try:
                cached_score = await _run_blocking(ctx.redis_client.get, cache_key)
                if cached_score:
                    cached = True
                    fraud_score = float(cached_score)
                    latency_s = time.time() - start_time
                    latency_ms = int(latency_s * 1000)
                    decision = make_decision(fraud_score)
                    model_version = ctx.model_version
                    record_metrics = True
                    monitor.record_cache_event(True)
                    
                    return PredictionResponse(
                        transaction_id=request.transaction_id,
                        fraud_score=fraud_score,
                        decision=decision,
                        latency_ms=latency_ms,
                        model_version=model_version,
                        explanation=ExplanationResponse(
                            method="cached",
                            top_features=[],
                            graph_reasoning="",
                            plain_english="Cached result"
                        ),
                        cached=True
                    )
                else:
                    monitor.record_cache_event(False)
            except Exception as e:
                logger.warning("Cache read failed", error=str(e))
        
        # 2. Build features (Feast -> cache -> defaults)
        feature_names = [f for f in DEFAULT_FEATURE_ORDER if f not in RUNTIME_FEATURES]
        feature_refs = _build_feature_refs(feature_names)
        features: Dict[str, Any] = {}
        if ctx.feature_cache:
            features.update(
                await _run_blocking(ctx.feature_cache.get_features, request.user_id, feature_refs)
            )

        features = _apply_runtime_overrides(features, request)
        features = _normalize_feature_values(features)

        # Ensure all expected features exist
        for name in DEFAULT_FEATURE_ORDER:
            features.setdefault(name, 0.0)
        
        # 3. Score with XGBoost (the only served model; see module docstring on GAT)
        try:
            fraud_score = await score_with_xgboost(features, ctx)
        except ModelUnavailableError as error:
            raise HTTPException(status_code=503, detail="Model not loaded") from error
        model_version = ctx.model_version

        # 4. Make decision
        decision = make_decision(fraud_score)

        # 5. Generate explanation
        explanation = generate_explanation(features, fraud_score)

        # 6. Cache result
        if ctx.redis_client:
            try:
                await _run_blocking(ctx.redis_client.setex, cache_key, 900, str(fraud_score))  # 15 min TTL
            except Exception as e:
                logger.warning("Cache write failed", error=str(e))
        
        latency_s = time.time() - start_time
        latency_ms = int(latency_s * 1000)
        record_metrics = True
        
        # 7. Log for audit (background task)
        background_tasks.add_task(
            log_prediction,
            request.transaction_id,
            fraud_score,
            decision,
            latency_ms
        )

        # 8. Update metrics (background task)
        background_tasks.add_task(
            update_metrics,
            ctx,
            decision,
            latency_ms,
            fraud_score > 0.7 # Simple high-risk threshold for 'potential fraud'
        )
        
        logger.info(
            "Transaction scored",
            transaction_id=request.transaction_id,
            fraud_score=fraud_score,
            decision=decision,
            latency_ms=latency_ms
        )
        
        return PredictionResponse(
            transaction_id=request.transaction_id,
            fraud_score=fraud_score,
            decision=decision,
            latency_ms=latency_ms,
            model_version=model_version,
            explanation=explanation,
            cached=cached
        )
    finally:
        active_requests.dec()
        if record_metrics:
            if latency_s is None:
                latency_s = time.time() - start_time
            monitor.record_prediction(
                model_version=model_version,
                decision=decision,
                latency=latency_s,
                fraud_score=fraud_score,
            )


@app.get("/health", response_model=HealthResponse)
async def health_check(ctx: ModelContext = Depends(get_model_context)):
    """Health check endpoint."""
    redis_ok = False
    if ctx.redis_client:
        try:
            await _run_blocking(ctx.redis_client.ping)
            redis_ok = True
        except Exception:
            pass

    return HealthResponse(
        status="healthy" if ctx.is_ready else "degraded",
        model_loaded=ctx.xgb_model is not None,
        redis_connected=redis_ok,
        feast_connected=ctx.feast_store is not None,
        version="2.0.0"
    )


@app.get("/metrics")
async def prometheus_metrics():
    """Prometheus metrics endpoint."""
    from starlette.responses import Response

    return Response(
        content=get_prometheus_metrics(),
        media_type=get_prometheus_content_type()
    )


# ============================================
# Background Tasks
# ============================================

async def log_prediction(
    transaction_id: str,
    fraud_score: float,
    decision: str,
    latency_ms: int
):
    """Log prediction for audit trail."""
    logger.info(
        "Audit log",
        transaction_id=transaction_id,
        fraud_score=fraud_score,
        decision=decision,
        latency_ms=latency_ms
    )
    # In production: publish to Kafka for audit trail


async def update_metrics(
    ctx: ModelContext,
    decision: str,
    latency_ms: int,
    is_fraud: bool
):
    """Update dashboard metrics in Redis."""
    if not ctx.redis_client:
        return
        
    try:
        # Use a pipeline for atomicity
        pipe = ctx.redis_client.pipeline()
        
        # global counters
        pipe.incr("metrics:total_transactions")
        
        # decision counters
        if decision == "AUTO_APPROVE":
            pipe.incr("metrics:auto_approved")
        elif decision == "AUTO_DECLINE":
            pipe.incr("metrics:auto_declined")
        elif decision == "REVIEW":
            pipe.incr("metrics:pending_review")
            
        # fraud tracking (based on high score > 0.9 or label)
        if is_fraud:
            pipe.incr("metrics:potential_fraud")
            
        # latency tracking (simple moving average for demo)
        # In prod: use Prometheus histograms
        current_avg = float(ctx.redis_client.get("metrics:avg_latency") or 0.0)
        new_avg = (current_avg * 0.9) + (latency_ms * 0.1)
        pipe.set("metrics:avg_latency", new_avg)
        
        await _run_blocking(pipe.execute)
        
    except Exception as e:
        logger.warning("Failed to update metrics", error=str(e))


# ============================================
# CLI Entry Point
# ============================================

if __name__ == "__main__":
    import uvicorn
    
    uvicorn.run(
        "ml.serving.api:app",
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        workers=int(os.getenv("UVICORN_WORKERS", "1")),
    )
