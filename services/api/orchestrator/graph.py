"""Unified Orchestrator State Graph connecting Classifier, Billing, Plans & Limits, and General agents."""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx
from fastapi import HTTPException, status

from orchestrator.classifier import classify_intent, merge_header_actions, parse_cost_header
from orchestrator.config import OrchestratorSettings
from orchestrator.tools import BILLING_TOOLS, PLANS_TOOLS, SessionLockedToolExecutor
from shared.logging import get_logger
from shared.schemas import DebugMetadata, OrchestratorChatResponse

logger = get_logger("telconova.orchestrator")

OFF_TOPIC_REFUSAL = (
    "I'm TelcoNova's customer support assistant, so I can only help with telecom billing, "
    "wallet balances, plan quotes, credit limits, and TelcoNova network or roaming questions."
)

BILLING_SYSTEM_PROMPT = (
    "You are TelcoNova's Billing Specialist. Always use the provided tools (get_bill, get_balance) "
    "to look up the authenticated customer's real billing or wallet information before answering. "
    "Never invent figures or reference any other customer."
)

PLANS_SYSTEM_PROMPT = (
    "You are TelcoNova's Plans & Limits Specialist. Always use the provided tools "
    "(get_quote, get_credit_limit) to compute quotes or inspect the authenticated customer's "
    "credit limit before answering. Never invent figures or reference any other customer."
)

GENERAL_SYSTEM_PROMPT = (
    "You are TelcoNova's General Telecom Support Assistant. Answer general questions about "
    "roaming, 5G coverage, SIM cards, and telecom policies concisely and accurately."
)

_HERMES_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)


def _extract_tool_calls(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract standard OpenAI tool_calls or Hermes <tool_call> tags."""
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        return tool_calls

    content = message.get("content") or ""
    matches = _HERMES_TOOL_CALL_RE.findall(content)
    extracted: list[dict[str, Any]] = []
    for idx, raw_json in enumerate(matches):
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict) and "name" in parsed:
                extracted.append(
                    {
                        "id": f"hermes_call_{idx}",
                        "type": "function",
                        "function": {
                            "name": parsed["name"],
                            "arguments": json.dumps(parsed.get("arguments", {})),
                        },
                    }
                )
        except json.JSONDecodeError:
            continue
    return extracted


def _infer_fallback_tool(agent: str, user_message: str) -> tuple[str, dict[str, Any]]:
    """Select deterministic tool & arguments if a 3B model omits a tool_call."""
    lower = user_message.lower()
    if agent == "billing_agent":
        if "balance" in lower or "wallet" in lower:
            return "get_balance", {}
        return "get_bill", {}

    if "credit" in lower or "limit" in lower:
        return "get_credit_limit", {}

    gb_match = re.search(r"(\d+)\s*gb", lower)
    min_match = re.search(r"(\d+)\s*(?:intl|international|min)", lower)
    return "get_quote", {
        "data_gb": int(gb_match.group(1)) if gb_match else 20,
        "international_minutes": int(min_match.group(1)) if min_match else 100,
    }


async def _call_gateway(
    http_client: httpx.AsyncClient,
    settings: OrchestratorSettings,
    request_id: str,
    payload: dict[str, Any],
    has_customer_data: bool,
) -> httpx.Response:
    """Dispatch a chat completion request to Gateway, preserving fail-closed 503s."""
    url = f"{settings.gateway_url.rstrip('/')}/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.gateway_api_key}",
        "Content-Type": "application/json",
        "X-Request-ID": request_id,
        "X-Has-Customer-Data": "true" if has_customer_data else "false",
    }
    resp = await http_client.post(url, json=payload, headers=headers)
    if resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        logger.error(
            "Gateway returned 503 — failing closed",
            extra={
                "event_type": "gateway_fail_closed",
                "action": "fail_closed",
                "status_code": 503,
                "model_alias": payload.get("model"),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Trusted tier unavailable (fail-closed 503 from Gateway).",
        )
    if resp.status_code >= 400:
        logger.error(
            "Gateway returned client/upstream error",
            extra={
                "event_type": "gateway_http_error",
                "action": "error",
                "status_code": resp.status_code,
                "model_alias": payload.get("model"),
            },
        )
        raise HTTPException(
            status_code=resp.status_code,
            detail=f"Gateway error (HTTP {resp.status_code}).",
        )
    return resp


async def _run_tool_agent(
    http_client: httpx.AsyncClient,
    settings: OrchestratorSettings,
    request_id: str,
    agent_name: str,
    system_prompt: str,
    user_message: str,
    tools: list[dict[str, Any]],
    executor: SessionLockedToolExecutor,
    guardrail_actions: list[str],
) -> tuple[str, str | None, str, str, float]:
    """Execute a trusted-tier tool-using agent (Billing or Plans & Limits)."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
    first_payload = {
        "model": "telconova-trusted",
        "messages": messages,
        "tools": tools,
        "tool_choice": "auto",
        "temperature": 0.1,
        "max_tokens": 512,
    }
    resp1 = await _call_gateway(
        http_client, settings, request_id, first_payload, has_customer_data=True
    )
    merge_header_actions(guardrail_actions, resp1.headers.get("X-Guardrail-Actions"))
    tier_used = resp1.headers.get("X-Routing-Tier", "trusted")
    routing_reason = resp1.headers.get("X-Routing-Reason", "customer_data_header")

    msg1 = (resp1.json().get("choices") or [{}])[0].get("message", {})
    tool_calls = _extract_tool_calls(msg1)
    called_names: list[str] = []

    if tool_calls:
        messages.append(
            {
                "role": "assistant",
                "content": msg1.get("content") or "",
                "tool_calls": tool_calls,
            }
        )
        for tc in tool_calls:
            fn = tc.get("function", {})
            tool_name = fn.get("name", "")
            raw_args = fn.get("arguments", "{}")
            tool_output = executor.execute(tool_name, raw_args)
            called_names.append(tool_name)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id", "call_0"),
                    "name": tool_name,
                    "content": tool_output,
                }
            )
    else:
        # Deterministic session-locked tool fallback if small 3B skipped tool_calls
        fb_name, fb_args = _infer_fallback_tool(agent_name, user_message)
        tool_output = executor.execute(fb_name, fb_args)
        called_names.append(fb_name)
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_fallback_0",
                        "type": "function",
                        "function": {"name": fb_name, "arguments": json.dumps(fb_args)},
                    }
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": "call_fallback_0",
                "name": fb_name,
                "content": tool_output,
            }
        )

    # Final grounded synthesis pass (always trusted + X-Has-Customer-Data: true)
    second_payload = {
        "model": "telconova-trusted",
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": 512,
    }
    resp2 = await _call_gateway(
        http_client, settings, request_id, second_payload, has_customer_data=True
    )
    merge_header_actions(guardrail_actions, resp2.headers.get("X-Guardrail-Actions"))
    tier_used = resp2.headers.get("X-Routing-Tier", tier_used)
    routing_reason = resp2.headers.get("X-Routing-Reason", routing_reason)
    agent_cost_usd = parse_cost_header(resp1.headers) + parse_cost_header(resp2.headers)
    final_answer = (
        (resp2.json().get("choices") or [{}])[0].get("message", {}).get("content") or ""
    )
    return final_answer, ",".join(called_names), tier_used, routing_reason, agent_cost_usd


async def run_orchestrator_workflow(
    http_client: httpx.AsyncClient,
    settings: OrchestratorSettings,
    request_id: str,
    customer_id: str,
    user_message: str,
    executor: SessionLockedToolExecutor,
) -> OrchestratorChatResponse:
    """Execute the single unified state workflow for a customer chat turn."""
    start_time = time.perf_counter()

    # Node 1: Classifier (user message ONLY, no customer DB data)
    try:
        cls_result = await classify_intent(
            http_client=http_client,
            gateway_url=settings.gateway_url,
            gateway_api_key=settings.gateway_api_key,
            request_id=request_id,
            user_message=user_message,
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            logger.error(
                "Classifier gateway unavailable — failing closed with 503",
                extra={
                    "event_type": "classifier_fail_closed",
                    "action": "fail_closed",
                    "status_code": 503,
                    "customer_id": customer_id,
                },
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Upstream LLM unavailable (fail-closed 503).",
            ) from exc
        logger.error(
            "Classifier gateway returned HTTP error",
            extra={
                "event_type": "classifier_http_error",
                "action": "error",
                "status_code": exc.response.status_code,
                "customer_id": customer_id,
            },
        )
        raise HTTPException(
            status_code=exc.response.status_code,
            detail=f"Classifier gateway error (HTTP {exc.response.status_code}).",
        ) from exc

    guardrail_actions: list[str] = list(cls_result["guardrail_actions"])
    cls_cost_usd = float(cls_result.get("estimated_cost_usd") or 0.0)
    route = cls_result["route"]

    # Salary block short-circuit from Gateway
    if cls_result["blocked"]:
        latency_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
        logger.info(
            "Orchestrator turn blocked by policy guardrail",
            extra={
                "event_type": "orchestrator_turn",
                "action": "blocked",
                "customer_id": customer_id,
                "agent_chosen": "policy_guardrail",
                "tier": "blocked",
                "reason": cls_result["routing_reason"],
                "latency_ms": latency_ms,
                "estimated_cost_usd": 0.0,
            },
        )
        return OrchestratorChatResponse(
            answer=cls_result["blocked_answer"],
            debug=DebugMetadata(
                request_id=request_id,
                agent_chosen="policy_guardrail",
                tool_called=None,
                model_alias="telconova-auto",
                tier_used="blocked",
                routing_reason=cls_result["routing_reason"],
                guardrail_actions=guardrail_actions,
                latency_ms=latency_ms,
                estimated_cost_usd=0.0,
            ),
        )

    # Edge: off_topic -> immediate polite refusal, 0 extra LLM calls
    if route == "off_topic":
        latency_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
        total_cost_usd = round(cls_cost_usd, 8)
        logger.info(
            "Orchestrator turn rejected as off-topic",
            extra={
                "event_type": "orchestrator_turn",
                "action": "off_topic_refusal",
                "customer_id": customer_id,
                "agent_chosen": "off_topic_guard",
                "tier": cls_result["tier_used"],
                "reason": "off_topic_refusal",
                "latency_ms": latency_ms,
                "estimated_cost_usd": total_cost_usd,
            },
        )
        return OrchestratorChatResponse(
            answer=OFF_TOPIC_REFUSAL,
            debug=DebugMetadata(
                request_id=request_id,
                agent_chosen="off_topic_guard",
                tool_called=None,
                model_alias="telconova-auto",
                tier_used=cls_result["tier_used"],
                routing_reason="off_topic_refusal",
                guardrail_actions=guardrail_actions,
                latency_ms=latency_ms,
                estimated_cost_usd=total_cost_usd,
            ),
        )

    # Edge: billing -> Billing Agent (telconova-trusted, X-Has-Customer-Data: true)
    if route == "billing":
        answer, tool_called, tier_used, routing_reason, agent_cost_usd = await _run_tool_agent(
            http_client=http_client,
            settings=settings,
            request_id=request_id,
            agent_name="billing_agent",
            system_prompt=BILLING_SYSTEM_PROMPT,
            user_message=user_message,
            tools=BILLING_TOOLS,
            executor=executor,
            guardrail_actions=guardrail_actions,
        )
        agent_chosen = "billing_agent"
        model_alias = "telconova-trusted"

    # Edge: plans_limits -> Plans & Limits Agent (telconova-trusted, X-Has-Customer-Data: true)
    elif route == "plans_limits":
        answer, tool_called, tier_used, routing_reason, agent_cost_usd = await _run_tool_agent(
            http_client=http_client,
            settings=settings,
            request_id=request_id,
            agent_name="plans_limits_agent",
            system_prompt=PLANS_SYSTEM_PROMPT,
            user_message=user_message,
            tools=PLANS_TOOLS,
            executor=executor,
            guardrail_actions=guardrail_actions,
        )
        agent_chosen = "plans_limits_agent"
        model_alias = "telconova-trusted"

    # Edge: general_telco -> External tier via telconova-general (X-Has-Customer-Data: false)
    else:
        gen_payload = {
            "model": "telconova-general",
            "messages": [
                {"role": "system", "content": GENERAL_SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ],
            "temperature": 0.2,
            "max_tokens": 512,
        }
        resp_gen = await _call_gateway(
            http_client, settings, request_id, gen_payload, has_customer_data=False
        )
        merge_header_actions(guardrail_actions, resp_gen.headers.get("X-Guardrail-Actions"))
        tier_used = resp_gen.headers.get("X-Routing-Tier", "external")
        routing_reason = resp_gen.headers.get("X-Routing-Reason", "clean_general_query")
        agent_cost_usd = parse_cost_header(resp_gen.headers)
        answer = (
            (resp_gen.json().get("choices") or [{}])[0].get("message", {}).get("content") or ""
        )
        agent_chosen = "general_telco_agent"
        tool_called = None
        model_alias = "telconova-general"

    total_cost_usd = round(cls_cost_usd + agent_cost_usd, 8)
    latency_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
    logger.info(
        "Orchestrator turn completed",
        extra={
            "event_type": "orchestrator_turn",
            "action": "completed",
            "customer_id": customer_id,
            "agent_chosen": agent_chosen,
            "tool_called": tool_called,
            "tier": tier_used,
            "reason": routing_reason,
            "latency_ms": latency_ms,
            "estimated_cost_usd": total_cost_usd,
        },
    )
    return OrchestratorChatResponse(
        answer=answer,
        debug=DebugMetadata(
            request_id=request_id,
            agent_chosen=agent_chosen,
            tool_called=tool_called,
            model_alias=model_alias,
            tier_used=tier_used,
            routing_reason=routing_reason,
            guardrail_actions=guardrail_actions,
            latency_ms=latency_ms,
            estimated_cost_usd=total_cost_usd,
        ),
    )
