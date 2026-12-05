"""Lightweight async Langfuse v2 (/api/public/ingestion) trace emitter.

Sends ONLY PII-scrubbed payloads and governance metadata so Langfuse v2
receives full end-to-end traces keyed by `request_id`.
"""

from __future__ import annotations

import base64
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

from shared.logging import get_logger

logger = get_logger("telconova.gateway.langfuse")


async def emit_langfuse_trace(
    langfuse_host: str,
    public_key: str,
    secret_key: str,
    *,
    request_id: str,
    client_id: str,
    model_alias: str,
    upstream_model: str,
    tier: str,
    routing_reason: str,
    guardrail_actions: list[str],
    scrubbed_input: list[dict[str, Any]],
    scrubbed_output: str | None,
    usage: dict[str, Any] | None,
    cost_details: tuple[float, float, float] | None = None,
    start_iso: str,
    end_iso: str,
) -> None:
    """Emit a trace + generation event to Langfuse v2 `/api/public/ingestion`."""
    if not (langfuse_host and public_key and secret_key):
        return

    token = base64.b64encode(f"{public_key}:{secret_key}".encode("utf-8")).decode("ascii")
    url = f"{langfuse_host.rstrip('/')}/api/public/ingestion"
    now_iso = datetime.now(timezone.utc).isoformat()

    prompt_tokens = int((usage or {}).get("prompt_tokens") or 0)
    completion_tokens = int((usage or {}).get("completion_tokens") or 0)
    total_tokens = int((usage or {}).get("total_tokens") or (prompt_tokens + completion_tokens))
    in_cost, out_cost, tot_cost = cost_details or (0.0, 0.0, 0.0)

    metadata = {
        "client_id": client_id,
        "model_alias": model_alias,
        "tier": tier,
        "routing_reason": routing_reason,
        "guardrail_actions": guardrail_actions,
        "estimated_cost_usd": tot_cost,
    }

    batch: list[dict[str, Any]] = [
        {
            "id": str(uuid.uuid4()),
            "timestamp": now_iso,
            "type": "trace-create",
            "body": {
                "id": request_id,
                "name": f"telconova-{tier}",
                "userId": client_id,
                "input": scrubbed_input,
                "output": scrubbed_output,
                "metadata": metadata,
                "tags": [tier, routing_reason, *guardrail_actions],
            },
        },
        {
            "id": str(uuid.uuid4()),
            "timestamp": now_iso,
            "type": "generation-create",
            "body": {
                "id": str(uuid.uuid4()),
                "traceId": request_id,
                "name": f"gateway-{upstream_model}",
                "startTime": start_iso,
                "endTime": end_iso,
                "model": upstream_model,
                "input": scrubbed_input,
                "output": scrubbed_output,
                "usage": {
                    "input": prompt_tokens,
                    "output": completion_tokens,
                    "total": total_tokens,
                    "unit": "TOKENS",
                    "inputCost": in_cost,
                    "outputCost": out_cost,
                    "totalCost": tot_cost,
                },
                "costDetails": {
                    "input": in_cost,
                    "output": out_cost,
                    "total": tot_cost,
                },
                "metadata": metadata,
            },
        },
    ]

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.post(
                url,
                json={"batch": batch},
                headers={
                    "Authorization": f"Basic {token}",
                    "Content-Type": "application/json",
                },
            )
        if resp.status_code >= 400:
            logger.warning(
                "Langfuse ingestion returned non-2xx status",
                extra={"event_type": "langfuse_export", "status_code": resp.status_code},
            )
    except Exception as exc:
        logger.warning(
            "Langfuse ingestion failed (non-fatal)",
            extra={"event_type": "langfuse_export", "error_type": type(exc).__name__},
        )
