"""Input/output guardrails: salary policy block and zero-PII redaction."""

from __future__ import annotations

import copy
import re
from typing import Any

from shared.pii import luhn_check, redact_pii
from shared.schemas import ChatMessage

_SALARY_PATTERN = re.compile(
    r"\b("
    r"salar(?:y|ies)|"
    r"compensation|"
    r"pay\s*-?\s*scale|"
    r"pay\s+band|"
    r"pay\s+grade|"
    r"wages?|"
    r"payroll|"
    r"remuneration|"
    r"hourly\s+rate|"
    r"executive\s+pay|"
    r"staff\s+pay|"
    r"employee\s+pay"
    r")\b",
    re.IGNORECASE,
)

SALARY_REFUSAL_MESSAGE = (
    "I'm sorry, but I cannot assist with salary, compensation, pay scale, or wage inquiries "
    "under TelcoNova's corporate governance policy. I can help you with your telecom bill, "
    "wallet balance, plans, credit limit, or general TelcoNova services."
)


def is_salary_inquiry(text: str) -> bool:
    """Return True if text asks about salaries, compensation, pay scales, or wages."""
    if not text:
        return False
    return bool(_SALARY_PATTERN.search(text))


def check_messages_for_salary_block(messages: list[ChatMessage]) -> bool:
    """Inspect user messages for salary/compensation inquiries."""
    for msg in messages:
        if msg.role == "user" and msg.content and is_salary_inquiry(msg.content):
            return True
    return False


def scrub_messages(messages: list[ChatMessage]) -> tuple[list[ChatMessage], list[str]]:
    """Redact PII from all chat messages before dispatching upstream.

    Returns ``(scrubbed_messages, detected_pii_types)``.
    """
    scrubbed_list: list[ChatMessage] = []
    detected_all: list[str] = []

    for msg in messages:
        cloned = msg.model_copy(deep=True)
        if cloned.content:
            scrubbed_text, detected = redact_pii(cloned.content)
            cloned.content = scrubbed_text
            for item in detected:
                if item not in detected_all:
                    detected_all.append(item)
        scrubbed_list.append(cloned)

    return scrubbed_list, detected_all


def scrub_completion_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Redact PII from an upstream ChatCompletion response before returning to caller."""
    scrubbed = copy.deepcopy(payload)
    detected_all: list[str] = []

    for choice in scrubbed.get("choices", []) or []:
        message = choice.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str) and content:
            new_content, detected = redact_pii(content)
            message["content"] = new_content
            for item in detected:
                if item not in detected_all:
                    detected_all.append(item)
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                fn = tc.get("function") if isinstance(tc, dict) else None
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    new_args, detected = redact_pii(fn["arguments"])
                    fn["arguments"] = new_args
                    for item in detected:
                        if item not in detected_all:
                            detected_all.append(item)

    return scrubbed, detected_all


__all__ = [
    "SALARY_REFUSAL_MESSAGE",
    "check_messages_for_salary_block",
    "is_salary_inquiry",
    "luhn_check",
    "redact_pii",
    "scrub_completion_payload",
    "scrub_messages",
]
