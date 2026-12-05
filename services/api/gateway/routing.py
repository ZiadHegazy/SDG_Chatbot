"""Deterministic fail-closed tier routing for the Policy Gateway."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from shared.schemas import ChatMessage

ALLOWED_CLIENT_ALIASES: frozenset[str] = frozenset(
    {"telconova-auto", "telconova-trusted", "telconova-general"}
)

TierName = Literal["trusted", "external"]


@dataclass(frozen=True)
class RoutingDecision:
    """Resolved upstream tier, LiteLLM model alias, and audit reason."""

    tier: TierName
    litellm_model: str
    reason: str


def resolve_routing(
    model_alias: str,
    has_customer_data: bool,
    messages: list[ChatMessage],
    tools: list[dict[str, Any]] | None,
    input_pii_detected: list[str],
) -> RoutingDecision:
    """Determine deterministic routing tier (`trusted` vs `external`).

    Raises ``ValueError`` if ``model_alias`` is not an allowed client alias.
    Never routes customer data, tools, or PII to ``external``.
    """
    if model_alias not in ALLOWED_CLIENT_ALIASES:
        raise ValueError(
            f"Unsupported model alias '{model_alias}'. "
            f"Allowed aliases: {', '.join(sorted(ALLOWED_CLIENT_ALIASES))}."
        )

    if has_customer_data:
        return RoutingDecision(
            tier="trusted",
            litellm_model="telconova-trusted",
            reason="customer_data_header",
        )

    has_tool_context = bool(tools) or any(
        msg.role == "tool" or bool(msg.tool_calls) for msg in messages
    )
    if has_tool_context:
        return RoutingDecision(
            tier="trusted",
            litellm_model="telconova-trusted",
            reason="tool_context_present",
        )

    if input_pii_detected:
        return RoutingDecision(
            tier="trusted",
            litellm_model="telconova-trusted",
            reason="pii_detected_upgrade",
        )

    if model_alias == "telconova-trusted":
        return RoutingDecision(
            tier="trusted",
            litellm_model="telconova-trusted",
            reason="explicit_trusted_alias",
        )

    return RoutingDecision(
        tier="external",
        litellm_model="telconova-external",
        reason="clean_general_query",
    )
