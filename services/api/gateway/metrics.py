"""Prometheus metric definitions for the TelcoNova Policy Gateway."""

from __future__ import annotations

from prometheus_client import Counter, Histogram

LLM_REQUESTS_TOTAL = Counter(
    "telconova_llm_requests_total",
    "Total LLM requests processed by the gateway",
    ["client_id", "model_alias", "tier", "status"],
)

LLM_TOKENS_TOTAL = Counter(
    "telconova_llm_tokens_total",
    "Total LLM tokens consumed by tier and token type",
    ["tier", "token_type"],
)

LLM_LATENCY_SECONDS = Histogram(
    "telconova_llm_latency_seconds",
    "End-to-end upstream LLM request latency in seconds",
    ["tier"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0),
)

LLM_TTFT_SECONDS = Histogram(
    "telconova_llm_ttft_seconds",
    "Time to upstream response headers in seconds (equals full completion wait in non-streaming mode)",
    ["tier"],
    buckets=(0.02, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

GUARDRAIL_EVENTS_TOTAL = Counter(
    "telconova_guardrail_events_total",
    "Total guardrail blocks and PII redactions triggered",
    ["event_type", "action", "direction"],
)

ROUTING_DECISIONS_TOTAL = Counter(
    "telconova_routing_decisions_total",
    "Total routing decisions made by tier and reason",
    ["tier", "reason"],
)

GATEWAY_ERRORS_TOTAL = Counter(
    "telconova_gateway_errors_total",
    "Total gateway upstream or validation errors by tier and error type",
    ["tier", "error_type"],
)

LLM_ESTIMATED_COST_USD_TOTAL = Counter(
    "telconova_llm_estimated_cost_usd_total",
    "Cumulative amortized GPU CapEx+OpEx cost in USD",
    ["tier", "model_alias"],
)
