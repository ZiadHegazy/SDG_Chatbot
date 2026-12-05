"""Shared Pydantic models for Gateway OpenAI-compatible API and Orchestrator."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    """OpenAI-compatible chat message."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class ChatCompletionRequest(BaseModel):
    """OpenAI-compatible /v1/chat/completions request accepted by the Gateway."""

    model: str = Field(default="telconova-auto")
    messages: list[ChatMessage]
    temperature: float | None = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=512, ge=1, le=4096)
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    stream: bool = False
    response_format: dict[str, Any] | None = None


class OrchestratorChatRequest(BaseModel):
    """Request payload for Orchestrator POST /api/chat."""

    customer_id: str = Field(..., min_length=1, max_length=64)
    message: str = Field(..., min_length=1, max_length=4000)


class DebugMetadata(BaseModel):
    """Per-message governance & routing debug metadata returned to UI/tests."""

    request_id: str
    agent_chosen: str
    tool_called: str | None = None
    model_alias: str
    tier_used: str
    routing_reason: str
    guardrail_actions: list[str] = Field(default_factory=list)
    latency_ms: float
    estimated_cost_usd: float = 0.0


class OrchestratorChatResponse(BaseModel):
    """Response payload for Orchestrator POST /api/chat."""

    answer: str
    debug: DebugMetadata


class CustomerSummary(BaseModel):
    """Customer record exposed for UI customer switcher."""

    customer_id: str
    full_name: str
    tier: str
    loyalty_discount_pct: float
