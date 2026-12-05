"""TelcoNova Policy & Guardrail Gateway (:8000)."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from gateway.config import GatewaySettings, calculate_request_cost_usd, get_settings
from gateway.guardrails import (
    SALARY_REFUSAL_MESSAGE,
    check_messages_for_salary_block,
    scrub_completion_payload,
    scrub_messages,
)
from gateway.langfuse_client import emit_langfuse_trace
from gateway.metrics import (
    GATEWAY_ERRORS_TOTAL,
    GUARDRAIL_EVENTS_TOTAL,
    LLM_ESTIMATED_COST_USD_TOTAL,
    LLM_LATENCY_SECONDS,
    LLM_REQUESTS_TOTAL,
    LLM_TOKENS_TOTAL,
    LLM_TTFT_SECONDS,
    ROUTING_DECISIONS_TOTAL,
)
from gateway.routing import ALLOWED_CLIENT_ALIASES, resolve_routing
from shared.logging import get_logger, set_request_id
from shared.schemas import ChatCompletionRequest

logger = get_logger("telconova.gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage shared async HTTP client across gateway lifecycle."""
    settings = get_settings()
    app.state.http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(settings.gateway_request_timeout_seconds)
    )
    try:
        yield
    finally:
        await app.state.http_client.aclose()


app = FastAPI(
    title="TelcoNova Policy & Guardrail Gateway",
    version="0.1.0",
    lifespan=lifespan,
)


def _authenticate_client(
    authorization: str | None = Header(default=None),
    settings: GatewaySettings = Depends(get_settings),
) -> str:
    """Validate Bearer API key and return mapped client_id."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed Bearer token",
        )
    token = authorization.removeprefix("Bearer ").strip()
    client_map = settings.parse_client_keys()
    client_id = client_map.get(token)
    if not client_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid client API key",
        )
    return client_id


def _build_refusal_response(request_id: str) -> dict[str, Any]:
    """Build an OpenAI-compatible ChatCompletion response for a policy block."""
    return {
        "id": f"chatcmpl-policy-{request_id[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "policy-guardrail",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": SALARY_REFUSAL_MESSAGE,
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        },
    }


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness/readiness endpoint."""
    return {"status": "ok", "service": "gateway"}


@app.get("/metrics")
async def metrics() -> Response:
    """Expose Prometheus metrics."""
    return PlainTextResponse(generate_latest().decode("utf-8"), media_type=CONTENT_TYPE_LATEST)


@app.get("/v1/models")
async def list_models(
    client_id: str = Depends(_authenticate_client),
) -> dict[str, Any]:
    """Return allowed client routing aliases (never raw backend model IDs)."""
    _ = client_id
    return {
        "object": "list",
        "data": [
            {"id": alias, "object": "model", "owned_by": "telconova"}
            for alias in sorted(ALLOWED_CLIENT_ALIASES)
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    client_id: str = Depends(_authenticate_client),
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
    x_has_customer_data: str | None = Header(default=None, alias="X-Has-Customer-Data"),
    settings: GatewaySettings = Depends(get_settings),
) -> JSONResponse:
    """Apply guardrails, deterministic fail-closed routing, and proxy to LiteLLM."""
    request_id = (x_request_id or "").strip() or str(uuid.uuid4())
    set_request_id(request_id)
    start_time = time.perf_counter()
    start_iso = datetime.now(timezone.utc).isoformat()
    http_client: httpx.AsyncClient = request.app.state.http_client

    if body.model not in ALLOWED_CLIENT_ALIASES:
        GATEWAY_ERRORS_TOTAL.labels(tier="none", error_type="invalid_model_alias").inc()
        LLM_REQUESTS_TOTAL.labels(
            client_id=client_id, model_alias=body.model, tier="none", status="400"
        ).inc()
        logger.warning(
            "Rejected unsupported model alias",
            extra={
                "event_type": "invalid_model_alias",
                "action": "rejected",
                "client_id": client_id,
                "model_alias": body.model,
                "status_code": 400,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported model alias '{body.model}'. Use one of: {sorted(ALLOWED_CLIENT_ALIASES)}",
        )

    # 1. Input Policy Block: Salary / Compensation Inquiries (0 LLM calls)
    if check_messages_for_salary_block(body.messages):
        GUARDRAIL_EVENTS_TOTAL.labels(
            event_type="salary_block", action="blocked", direction="input"
        ).inc()
        ROUTING_DECISIONS_TOTAL.labels(tier="blocked", reason="salary_policy_block").inc()
        LLM_REQUESTS_TOTAL.labels(
            client_id=client_id, model_alias=body.model, tier="blocked", status="200"
        ).inc()
        logger.info(
            "Guardrail triggered: salary inquiry blocked",
            extra={
                "event_type": "salary_block",
                "action": "blocked",
                "direction": "input",
                "client_id": client_id,
                "tier": "blocked",
                "reason": "salary_policy_block",
            },
        )
        if settings.langfuse_host and settings.langfuse_public_key and settings.langfuse_secret_key:
            asyncio.create_task(
                emit_langfuse_trace(
                    settings.langfuse_host,
                    settings.langfuse_public_key,
                    settings.langfuse_secret_key,
                    request_id=request_id,
                    client_id=client_id,
                    model_alias=body.model,
                    upstream_model="policy-guardrail",
                    tier="blocked",
                    routing_reason="salary_policy_block",
                    guardrail_actions=["salary_block"],
                    scrubbed_input=[{"role": "system", "content": "[REDACTED_POLICY_BLOCK]"}],
                    scrubbed_output=SALARY_REFUSAL_MESSAGE,
                    usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    cost_details=(0.0, 0.0, 0.0),
                    start_iso=start_iso,
                    end_iso=datetime.now(timezone.utc).isoformat(),
                )
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=_build_refusal_response(request_id),
            headers={
                "X-Request-ID": request_id,
                "X-Routing-Tier": "blocked",
                "X-Routing-Reason": "salary_policy_block",
                "X-Guardrail-Actions": "salary_block",
                "X-Estimated-Cost-USD": "0.00000000",
            },
        )

    # 2. Input PII Redaction
    scrubbed_messages, input_pii = scrub_messages(body.messages)
    guardrail_actions: list[str] = []
    for pii_type in input_pii:
        action_label = f"input_{pii_type}_redacted"
        guardrail_actions.append(action_label)
        GUARDRAIL_EVENTS_TOTAL.labels(
            event_type=pii_type, action="redacted", direction="input"
        ).inc()
        logger.info(
            "Input PII redacted",
            extra={
                "event_type": pii_type,
                "action": "redacted",
                "direction": "input",
                "client_id": client_id,
            },
        )

    # 3. Deterministic Fail-Closed Routing
    has_customer_data = (x_has_customer_data or "").strip().lower() == "true"
    decision = resolve_routing(
        model_alias=body.model,
        has_customer_data=has_customer_data,
        messages=scrubbed_messages,
        tools=body.tools,
        input_pii_detected=input_pii,
    )
    ROUTING_DECISIONS_TOTAL.labels(tier=decision.tier, reason=decision.reason).inc()
    logger.info(
        "Resolved deterministic routing decision",
        extra={
            "event_type": "routing",
            "action": "routed",
            "tier": decision.tier,
            "reason": decision.reason,
            "client_id": client_id,
            "model_alias": body.model,
        },
    )

    # 4. Build Upstream LiteLLM Payload (non-streaming for full output PII inspection)
    upstream_payload: dict[str, Any] = {
        "model": decision.litellm_model,
        "messages": [m.model_dump(exclude_none=True) for m in scrubbed_messages],
        "temperature": body.temperature,
        "max_tokens": body.max_tokens,
        "stream": False,
        "metadata": {
            "trace_id": request_id,
            "langfuse_trace_id": request_id,
            "client_id": client_id,
            "tier": decision.tier,
            "routing_reason": decision.reason,
        },
    }
    if body.tools is not None:
        upstream_payload["tools"] = body.tools
    if body.tool_choice is not None:
        upstream_payload["tool_choice"] = body.tool_choice
    if body.response_format is not None:
        upstream_payload["response_format"] = body.response_format

    upstream_url = f"{settings.litellm_url.rstrip('/')}/v1/chat/completions"
    upstream_headers = {
        "Authorization": f"Bearer {settings.litellm_master_key}",
        "Content-Type": "application/json",
        "X-Request-ID": request_id,
    }

    try:
        async with http_client.stream(
            "POST", upstream_url, json=upstream_payload, headers=upstream_headers
        ) as upstream_resp:
            ttft_s = time.perf_counter() - start_time
            LLM_TTFT_SECONDS.labels(tier=decision.tier).observe(ttft_s)
            raw_bytes = await upstream_resp.aread()
            upstream_status = upstream_resp.status_code
    except httpx.TimeoutException as exc:
        GATEWAY_ERRORS_TOTAL.labels(tier=decision.tier, error_type="timeout").inc()
        LLM_REQUESTS_TOTAL.labels(
            client_id=client_id, model_alias=body.model, tier=decision.tier, status="503"
        ).inc()
        logger.error(
            "Upstream LLM timeout — failing closed with 503",
            extra={
                "event_type": "upstream_timeout",
                "action": "fail_closed",
                "tier": decision.tier,
                "error_type": type(exc).__name__,
                "status_code": 503,
            },
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": f"Upstream {decision.tier} tier timed out; fail-closed."},
            headers={
                "X-Request-ID": request_id,
                "X-Routing-Tier": decision.tier,
                "X-Routing-Reason": decision.reason,
                "X-Guardrail-Actions": ",".join(guardrail_actions) if guardrail_actions else "none",
                "X-Estimated-Cost-USD": "0.00000000",
            },
        )
    except httpx.RequestError as exc:
        GATEWAY_ERRORS_TOTAL.labels(tier=decision.tier, error_type="connection_error").inc()
        LLM_REQUESTS_TOTAL.labels(
            client_id=client_id, model_alias=body.model, tier=decision.tier, status="503"
        ).inc()
        logger.error(
            "Upstream LLM connection error — failing closed with 503",
            extra={
                "event_type": "upstream_connection_error",
                "action": "fail_closed",
                "tier": decision.tier,
                "error_type": type(exc).__name__,
                "status_code": 503,
            },
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": f"Upstream {decision.tier} tier unreachable; fail-closed."},
            headers={
                "X-Request-ID": request_id,
                "X-Routing-Tier": decision.tier,
                "X-Routing-Reason": decision.reason,
                "X-Guardrail-Actions": ",".join(guardrail_actions) if guardrail_actions else "none",
                "X-Estimated-Cost-USD": "0.00000000",
            },
        )

    if upstream_status >= 500 or upstream_status == 429:
        GATEWAY_ERRORS_TOTAL.labels(
            tier=decision.tier, error_type=f"upstream_http_{upstream_status}"
        ).inc()
        LLM_REQUESTS_TOTAL.labels(
            client_id=client_id, model_alias=body.model, tier=decision.tier, status="503"
        ).inc()
        logger.error(
            "Upstream LLM returned error status — failing closed with 503",
            extra={
                "event_type": "upstream_http_error",
                "action": "fail_closed",
                "tier": decision.tier,
                "status_code": upstream_status,
            },
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": f"Upstream {decision.tier} tier unavailable (HTTP {upstream_status}); fail-closed."
            },
            headers={
                "X-Request-ID": request_id,
                "X-Routing-Tier": decision.tier,
                "X-Routing-Reason": decision.reason,
                "X-Guardrail-Actions": ",".join(guardrail_actions) if guardrail_actions else "none",
                "X-Estimated-Cost-USD": "0.00000000",
            },
        )

    if upstream_status >= 400:
        GATEWAY_ERRORS_TOTAL.labels(
            tier=decision.tier, error_type=f"upstream_http_{upstream_status}"
        ).inc()
        LLM_REQUESTS_TOTAL.labels(
            client_id=client_id, model_alias=body.model, tier=decision.tier, status=str(upstream_status)
        ).inc()
        logger.error(
            "Upstream LLM rejected request",
            extra={
                "event_type": "upstream_http_error",
                "action": "rejected",
                "tier": decision.tier,
                "status_code": upstream_status,
            },
        )
        raise HTTPException(
            status_code=upstream_status,
            detail=f"Upstream rejected request (HTTP {upstream_status}).",
        )

    try:
        upstream_json = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        GATEWAY_ERRORS_TOTAL.labels(tier=decision.tier, error_type="invalid_json").inc()
        LLM_REQUESTS_TOTAL.labels(
            client_id=client_id, model_alias=body.model, tier=decision.tier, status="502"
        ).inc()
        logger.error(
            "Invalid JSON received from upstream LLM",
            extra={
                "event_type": "invalid_json",
                "action": "error",
                "tier": decision.tier,
                "status_code": 502,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Invalid JSON received from upstream LLM",
        ) from exc

    # 5. Output PII Redaction
    scrubbed_response, output_pii = scrub_completion_payload(upstream_json)
    for pii_type in output_pii:
        action_label = f"output_{pii_type}_redacted"
        guardrail_actions.append(action_label)
        GUARDRAIL_EVENTS_TOTAL.labels(
            event_type=pii_type, action="redacted", direction="output"
        ).inc()
        logger.info(
            "Output PII redacted",
            extra={
                "event_type": pii_type,
                "action": "redacted",
                "direction": "output",
                "client_id": client_id,
                "tier": decision.tier,
            },
        )

    # 6. Record Latency & Token Metrics
    elapsed_s = time.perf_counter() - start_time
    LLM_LATENCY_SECONDS.labels(tier=decision.tier).observe(elapsed_s)
    LLM_REQUESTS_TOTAL.labels(
        client_id=client_id, model_alias=body.model, tier=decision.tier, status="200"
    ).inc()

    usage = scrubbed_response.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    if prompt_tokens > 0:
        LLM_TOKENS_TOTAL.labels(tier=decision.tier, token_type="prompt").inc(prompt_tokens)
    if completion_tokens > 0:
        LLM_TOKENS_TOTAL.labels(tier=decision.tier, token_type="completion").inc(completion_tokens)

    in_cost, out_cost, tot_cost = calculate_request_cost_usd(
        decision.tier,
        prompt_tokens,
        completion_tokens,
        settings=settings,
    )
    if tot_cost > 0:
        LLM_ESTIMATED_COST_USD_TOTAL.labels(
            tier=decision.tier, model_alias=body.model
        ).inc(tot_cost)

    if settings.langfuse_host and settings.langfuse_public_key and settings.langfuse_secret_key:
        first_choice_msg = (
            (scrubbed_response.get("choices") or [{}])[0].get("message", {}).get("content")
        )
        asyncio.create_task(
            emit_langfuse_trace(
                settings.langfuse_host,
                settings.langfuse_public_key,
                settings.langfuse_secret_key,
                request_id=request_id,
                client_id=client_id,
                model_alias=body.model,
                upstream_model=decision.litellm_model,
                tier=decision.tier,
                routing_reason=decision.reason,
                guardrail_actions=guardrail_actions,
                scrubbed_input=[m.model_dump(exclude_none=True) for m in scrubbed_messages],
                scrubbed_output=first_choice_msg,
                usage=usage,
                cost_details=(in_cost, out_cost, tot_cost),
                start_iso=start_iso,
                end_iso=datetime.now(timezone.utc).isoformat(),
            )
        )

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=scrubbed_response,
        headers={
            "X-Request-ID": request_id,
            "X-Routing-Tier": decision.tier,
            "X-Routing-Reason": decision.reason,
            "X-Guardrail-Actions": ",".join(guardrail_actions) if guardrail_actions else "none",
            "X-Estimated-Cost-USD": f"{tot_cost:.8f}",
        },
    )
