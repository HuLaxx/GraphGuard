"""Standalone analyst GraphQL API: the same schema the scoring API mounts, without the model stack.

    API_KEY=... python -m uvicorn backend.graphql.server:app --port 8000

Local demo and CI only. Queries are unauthenticated; mutations need X-API-Key.
"""
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from strawberry.fastapi import GraphQLRouter

from backend.graphql.resolvers import schema
from backend.graphql.store import CaseStore, StoreUnavailable, get_store, set_store


def create_app(store: Optional[CaseStore] = None) -> FastAPI:
    if store is not None:
        set_store(store)
    app = FastAPI(title="GraphGuard analyst GraphQL API", docs_url=None, redoc_url=None, openapi_url=None)

    def context(request: Request) -> dict:
        return {"request": request}

    app.include_router(GraphQLRouter(schema, context_getter=context), prefix="/graphql")

    @app.get("/health")
    def health() -> JSONResponse:
        try:
            get_store().ping()
        except StoreUnavailable:
            return JSONResponse({"status": "degraded", "store": "down"}, status_code=503)
        return JSONResponse({"status": "healthy", "store": "up"})

    return app


app = create_app()
