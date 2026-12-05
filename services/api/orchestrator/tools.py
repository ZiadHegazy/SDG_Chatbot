"""Session-locked PostgreSQL tools and OpenAI function schemas.

Security invariant: Tool schemas NEVER expose `customer_id` to the LLM.
ToolExecutor always binds `session_customer_id` from the authenticated session.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from orchestrator.db import (
    query_customer_balance,
    query_customer_bill,
    query_customer_credit_limit,
    query_plan_quote,
)

BILLING_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_bill",
            "description": "Retrieve the authenticated customer's latest telecom bill, amount due, status, and due date.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_balance",
            "description": "Retrieve the authenticated customer's current wallet balance and currency.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]

PLANS_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_quote",
            "description": "Compute a personalized monthly plan quote for the authenticated customer given requested data GB and international minutes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "data_gb": {
                        "type": "integer",
                        "description": "Requested monthly high-speed data allowance in GB.",
                        "minimum": 0,
                    },
                    "international_minutes": {
                        "type": "integer",
                        "description": "Requested monthly international calling minutes.",
                        "minimum": 0,
                    },
                },
                "required": ["data_gb", "international_minutes"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_credit_limit",
            "description": "Retrieve the authenticated customer's credit limit, credit used, and available credit.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]


class SessionLockedToolExecutor:
    """Executes domain tools strictly locked to the authenticated session customer_id."""

    def __init__(
        self,
        session_customer_id: str,
        database_url: str,
        bill_fn: Callable[[str, str], dict[str, Any]] = query_customer_bill,
        balance_fn: Callable[[str, str], dict[str, Any]] = query_customer_balance,
        credit_fn: Callable[[str, str], dict[str, Any]] = query_customer_credit_limit,
        quote_fn: Callable[[str, str, int, int], dict[str, Any]] = query_plan_quote,
    ) -> None:
        self._customer_id = session_customer_id
        self._database_url = database_url
        self._bill_fn = bill_fn
        self._balance_fn = balance_fn
        self._credit_fn = credit_fn
        self._quote_fn = quote_fn

    @property
    def session_customer_id(self) -> str:
        """Return the immutable session customer ID."""
        return self._customer_id

    def execute(self, tool_name: str, raw_arguments: str | dict[str, Any] | None = None) -> str:
        """Execute an allowed tool using ONLY the locked session_customer_id."""
        args: dict[str, Any] = {}
        if isinstance(raw_arguments, dict):
            args = dict(raw_arguments)
        elif isinstance(raw_arguments, str) and raw_arguments.strip():
            try:
                parsed = json.loads(raw_arguments)
                if isinstance(parsed, dict):
                    args = parsed
            except json.JSONDecodeError:
                args = {}

        # Explicitly discard any hallucinated or injected customer_id
        args.pop("customer_id", None)

        if tool_name == "get_bill":
            result = self._bill_fn(self._database_url, self._customer_id)
        elif tool_name == "get_balance":
            result = self._balance_fn(self._database_url, self._customer_id)
        elif tool_name == "get_credit_limit":
            result = self._credit_fn(self._database_url, self._customer_id)
        elif tool_name == "get_quote":
            data_gb = int(args.get("data_gb", 20))
            intl_minutes = int(args.get("international_minutes", 100))
            result = self._quote_fn(self._database_url, self._customer_id, data_gb, intl_minutes)
        else:
            raise ValueError(f"Unauthorized or unknown tool '{tool_name}'")

        return json.dumps(result)
