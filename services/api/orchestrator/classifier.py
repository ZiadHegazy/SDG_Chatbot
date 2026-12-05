"""Node 1 Intent Classifier with Pydantic structured output, 1-step JSON repair, and keyword fallback."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ValidationError

RouteLabel = Literal["billing", "plans_limits", "general_telco", "off_topic"]


class IntentRoute(BaseModel):
    """Structured classification output from Node 1."""

    route: RouteLabel


CLASSIFIER_SYSTEM_PROMPT = (
    "You are TelcoNova's intent router. Classify the user's message into exactly one route:\n"
    '- "billing": bills, invoices, due dates, payment status, wallet balance, charges.\n'
    '- "plans_limits": plan quotes, data/minute packages, upgrades, loyalty discounts, credit limits.\n'
    '- "general_telco": general telecom questions (roaming, 5G coverage, SIM cards, APN, support policies).\n'
    '- "off_topic": unrelated topics (weather, cooking, politics, coding, trivia).\n'
    'Respond ONLY with a valid JSON object: {"route": "<label>"}.'
)

_BILLING_KEYWORDS = re.compile(
    r"\b(bill|bills|invoice|due\s*date|amount\s*due|unpaid|overdue|paid|balance|wallet|owe|statement)\b",
    re.IGNORECASE,
)
_PLANS_KEYWORDS = re.compile(
    r"\b(plan|plans|quote|pricing|package|data|gb|international\s*minutes?|intl|credit\s*limit|credit\s*used|loyalty|discount|upgrade)\b",
    re.IGNORECASE,
)
_GENERAL_TELCO_KEYWORDS = re.compile(
    r"\b(roaming|sim|esim|5g|4g|lte|network|coverage|apn|hotspot|carrier|telconova|telecom|signal|voicemail|porting|phone|card|iban)\b",
    re.IGNORECASE,
)
_OFF_TOPIC_KEYWORDS = re.compile(
    r"\b(recipe|pasta|weather|football|soccer|movie|poem|joke|python\s+code|capital\s+of|president)\b",
    re.IGNORECASE,
)


def keyword_fallback_route(message: str) -> RouteLabel:
    """Deterministic keyword fallback when 3B structured output fails."""
    if _BILLING_KEYWORDS.search(message):
        return "billing"
    if _PLANS_KEYWORDS.search(message):
        return "plans_limits"
    if _GENERAL_TELCO_KEYWORDS.search(message):
        return "general_telco"
    if _OFF_TOPIC_KEYWORDS.search(message):
        return "off_topic"
    return "general_telco"


def parse_intent_route(raw_content: str) -> IntentRoute | None:
    """Extract and validate IntentRoute JSON from raw LLM output."""
    if not raw_content:
        return None
    text = raw_content.strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    candidate = match.group(0) if match else text
    try:
        data = json.loads(candidate)
        return IntentRoute.model_validate(data)
    except (json.JSONDecodeError, ValidationError):
        return None


def merge_header_actions(existing: list[str], header_val: str | None) -> list[str]:
    """Append gateway X-Guardrail-Actions header tokens without duplicates."""
    if not header_val or header_val.strip().lower() == "none":
        return existing
    for item in header_val.split(","):
        token = item.strip()
        if token and token not in existing:
            existing.append(token)
    return existing


def parse_cost_header(headers: httpx.Headers) -> float:
    """Safely parse X-Estimated-Cost-USD response header into a float."""
    try:
        return float(headers.get("X-Estimated-Cost-USD") or 0.0)
    except (TypeError, ValueError):
        return 0.0


async def classify_intent(
    http_client: httpx.AsyncClient,
    gateway_url: str,
    gateway_api_key: str,
    request_id: str,
    user_message: str,
) -> dict[str, Any]:
    """Run Node 1 classification via Gateway (no customer DB data attached).

    Returns a dict containing ``route``, ``blocked``, ``blocked_answer``,
    ``tier_used``, ``routing_reason``, and ``guardrail_actions``.
    """
    headers = {
        "Authorization": f"Bearer {gateway_api_key}",
        "Content-Type": "application/json",
        "X-Request-ID": request_id,
        "X-Has-Customer-Data": "false",
    }
    url = f"{gateway_url.rstrip('/')}/v1/chat/completions"

    payload = {
        "model": "telconova-auto",
        "messages": [
            {"role": "system", "content": CLASSIFIER_SYSTEM_PROMPT},
            {"role": "user", "content": user_message},
        ],
        "temperature": 0.0,
        "max_tokens": 64,
        "response_format": {"type": "json_object"},
    }

    resp = await http_client.post(url, json=payload, headers=headers)
    guardrail_actions = merge_header_actions([], resp.headers.get("X-Guardrail-Actions"))
    tier_used = resp.headers.get("X-Routing-Tier", "external")
    routing_reason = resp.headers.get("X-Routing-Reason", "clean_general_query")
    cost_usd = parse_cost_header(resp.headers)

    if resp.status_code >= 400:
        raise httpx.HTTPStatusError(
            f"Gateway returned HTTP {resp.status_code} during classification",
            request=resp.request,
            response=resp,
        )

    data = resp.json()
    raw_content = (
        (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    )

    if tier_used == "blocked":
        return {
            "route": "blocked",
            "blocked": True,
            "blocked_answer": raw_content,
            "tier_used": "blocked",
            "routing_reason": routing_reason,
            "guardrail_actions": guardrail_actions,
            "estimated_cost_usd": 0.0,
        }

    parsed = parse_intent_route(raw_content)
    if parsed is not None:
        return {
            "route": parsed.route,
            "blocked": False,
            "blocked_answer": None,
            "tier_used": tier_used,
            "routing_reason": routing_reason,
            "guardrail_actions": guardrail_actions,
            "estimated_cost_usd": round(cost_usd, 8),
        }

    # 1-step JSON repair attempt
    repair_payload = {
        "model": "telconova-auto",
        "messages": [
            {
                "role": "system",
                "content": (
                    "Convert the text into valid JSON matching "
                    '{"route": "billing"|"plans_limits"|"general_telco"|"off_topic"}. '
                    "Output ONLY JSON."
                ),
            },
            {"role": "user", "content": f"User query: {user_message}\nPrevious output: {raw_content}"},
        ],
        "temperature": 0.0,
        "max_tokens": 48,
        "response_format": {"type": "json_object"},
    }
    repair_resp = await http_client.post(url, json=repair_payload, headers=headers)
    cost_usd += parse_cost_header(repair_resp.headers)
    guardrail_actions = merge_header_actions(
        guardrail_actions, repair_resp.headers.get("X-Guardrail-Actions")
    )
    if repair_resp.status_code == 200:
        repair_content = (
            (repair_resp.json().get("choices") or [{}])[0].get("message", {}).get("content") or ""
        )
        repaired = parse_intent_route(repair_content)
        if repaired is not None:
            return {
                "route": repaired.route,
                "blocked": False,
                "blocked_answer": None,
                "tier_used": repair_resp.headers.get("X-Routing-Tier", tier_used),
                "routing_reason": repair_resp.headers.get("X-Routing-Reason", routing_reason),
                "guardrail_actions": guardrail_actions,
                "estimated_cost_usd": round(cost_usd, 8),
            }

    # Deterministic keyword fallback for 3B reliability
    fallback = keyword_fallback_route(user_message)
    return {
        "route": fallback,
        "blocked": False,
        "blocked_answer": None,
        "tier_used": tier_used,
        "routing_reason": f"{routing_reason}+keyword_fallback",
        "guardrail_actions": guardrail_actions,
        "estimated_cost_usd": round(cost_usd, 8),
    }
