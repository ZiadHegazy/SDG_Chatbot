"""TelcoNova Orchestrator FastAPI service (:8080)."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, status

from orchestrator.config import OrchestratorSettings, get_settings
from orchestrator.db import CustomerNotFoundError, customer_exists, fetch_all_customers
from orchestrator.graph import run_orchestrator_workflow
from orchestrator.tools import SessionLockedToolExecutor
from shared.logging import get_logger, set_request_id
from shared.schemas import (
    CustomerSummary,
    OrchestratorChatRequest,
    OrchestratorChatResponse,
)

logger = get_logger("telconova.orchestrator.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage shared async HTTP client for Gateway calls."""
    settings = get_settings()
    app.state.http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(settings.gateway_request_timeout_seconds)
    )
    try:
        yield
    finally:
        await app.state.http_client.aclose()


app = FastAPI(
    title="TelcoNova Orchestrator",
    version="0.1.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness/readiness endpoint."""
    return {"status": "ok", "service": "orchestrator"}


@app.get("/api/customers", response_model=list[CustomerSummary])
async def list_customers(
    settings: OrchestratorSettings = Depends(get_settings),
) -> list[CustomerSummary]:
    """Return seeded demo customers for the UI customer selector."""
    rows = fetch_all_customers(settings.telconova_database_url)
    return [
        CustomerSummary(
            customer_id=r["customer_id"],
            full_name=r["full_name"],
            tier=r["tier"],
            loyalty_discount_pct=float(r["loyalty_discount_pct"]),
        )
        for r in rows
    ]


@app.post("/api/chat", response_model=OrchestratorChatResponse)
async def chat(
    body: OrchestratorChatRequest,
    request: Request,
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
    settings: OrchestratorSettings = Depends(get_settings),
) -> OrchestratorChatResponse:
    """Process a customer turn through the state graph with session-locked tools."""
    request_id = (x_request_id or "").strip() or str(uuid.uuid4())
    set_request_id(request_id)

    if not customer_exists(settings.telconova_database_url, body.customer_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown customer_id '{body.customer_id}'.",
        )

    executor = SessionLockedToolExecutor(
        session_customer_id=body.customer_id,
        database_url=settings.telconova_database_url,
    )

    try:
        return await run_orchestrator_workflow(
            http_client=request.app.state.http_client,
            settings=settings,
            request_id=request_id,
            customer_id=body.customer_id,
            user_message=body.message,
            executor=executor,
        )
    except CustomerNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
