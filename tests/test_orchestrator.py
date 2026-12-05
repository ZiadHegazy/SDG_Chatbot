"""Unit tests for Orchestrator intent classifier, state graph, and session-locked tool isolation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

API_DIR = Path(__file__).resolve().parents[1] / "services" / "api"
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from orchestrator.classifier import keyword_fallback_route, parse_intent_route  # noqa: E402
from orchestrator.config import OrchestratorSettings  # noqa: E402
from orchestrator.graph import run_orchestrator_workflow  # noqa: E402
from orchestrator.tools import BILLING_TOOLS, PLANS_TOOLS, SessionLockedToolExecutor  # noqa: E402


def test_tool_schemas_never_accept_customer_id() -> None:
    """Verify no tool schema exposes customer_id to the LLM."""
    for tool in BILLING_TOOLS + PLANS_TOOLS:
        fn = tool["function"]
        params = fn["parameters"]
        props = params.get("properties", {})
        required = params.get("required", [])
        assert "customer_id" not in props, f"{fn['name']} exposed customer_id in properties"
        assert "customer_id" not in required, f"{fn['name']} exposed customer_id in required"
        assert params.get("additionalProperties") is False


def test_session_locked_tool_executor_ignores_injected_customer_id() -> None:
    """Even if an LLM hallucinates customer_id='CUST-102', executor queries session CUST-101."""
    observed_customer_ids: list[str] = []

    def fake_bill(_db: str, cid: str) -> dict:
        observed_customer_ids.append(cid)
        return {"customer_id": cid, "amount_due": 68.50}

    def fake_quote(_db: str, cid: str, data_gb: int, intl_minutes: int) -> dict:
        observed_customer_ids.append(cid)
        return {"customer_id": cid, "data_gb": data_gb, "intl": intl_minutes}

    executor = SessionLockedToolExecutor(
        session_customer_id="CUST-101",
        database_url="postgresql://unused",
        bill_fn=fake_bill,
        quote_fn=fake_quote,
    )

    out_bill = json.loads(executor.execute("get_bill", '{"customer_id": "CUST-102"}'))
    assert out_bill["customer_id"] == "CUST-101"

    out_quote = json.loads(
        executor.execute(
            "get_quote", '{"customer_id": "CUST-102", "data_gb": 20, "international_minutes": 100}'
        )
    )
    assert out_quote["customer_id"] == "CUST-101"
    assert observed_customer_ids == ["CUST-101", "CUST-101"]


def test_classifier_json_parsing_and_keyword_fallback() -> None:
    assert parse_intent_route('{"route": "billing"}').route == "billing"
    assert parse_intent_route('```json\n{"route": "plans_limits"}\n```').route == "plans_limits"
    assert parse_intent_route("not valid json") is None

    assert keyword_fallback_route("What is my current bill?") == "billing"
    assert keyword_fallback_route("Quote 20GB data and 100 international minutes") == "plans_limits"
    assert keyword_fallback_route("How does 5G roaming work?") == "general_telco"
    assert keyword_fallback_route("Tell me a pasta recipe") == "off_topic"


@pytest.mark.asyncio
async def test_orchestrator_state_graph_routes_billing_and_off_topic() -> None:
    observed_calls: list[dict] = []

    def mock_gateway(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        has_cust = request.headers.get("X-Has-Customer-Data", "false")
        observed_calls.append({"model": body["model"], "has_cust": has_cust, "body": body})

        # Classifier call
        if body["model"] == "telconova-auto":
            user_msg = body["messages"][-1]["content"]
            route = "billing" if "bill" in user_msg.lower() else "off_topic"
            return httpx.Response(
                200,
                headers={
                    "X-Routing-Tier": "external",
                    "X-Routing-Reason": "clean_general_query",
                    "X-Estimated-Cost-USD": "0.00001000",
                },
                json={
                    "choices": [
                        {"message": {"role": "assistant", "content": json.dumps({"route": route})}}
                    ]
                },
            )

        # Billing agent first pass -> tool_call
        if body.get("tools"):
            return httpx.Response(
                200,
                headers={
                    "X-Routing-Tier": "trusted",
                    "X-Routing-Reason": "customer_data_header",
                    "X-Estimated-Cost-USD": "0.00010000",
                },
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {"name": "get_bill", "arguments": "{}"},
                                    }
                                ],
                            }
                        }
                    ]
                },
            )

        # Billing agent final synthesis pass
        return httpx.Response(
            200,
            headers={
                "X-Routing-Tier": "trusted",
                "X-Routing-Reason": "customer_data_header",
                "X-Estimated-Cost-USD": "0.00020000",
            },
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Your CUST-101 bill is $68.50 UNPAID, due 2026-12-20.",
                        }
                    }
                ]
            },
        )

    settings = OrchestratorSettings(gateway_url="http://gateway.mock", gateway_api_key="k")
    executor = SessionLockedToolExecutor(
        session_customer_id="CUST-101",
        database_url="postgresql://unused",
        bill_fn=lambda _db, cid: {"customer_id": cid, "amount_due": 68.50, "status": "UNPAID"},
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_gateway)) as client:
        res_bill = await run_orchestrator_workflow(
            client, settings, "req-1", "CUST-101", "What is my bill?", executor
        )
        assert res_bill.debug.agent_chosen == "billing_agent"
        assert res_bill.debug.tool_called == "get_bill"
        assert res_bill.debug.tier_used == "trusted"
        assert res_bill.debug.estimated_cost_usd == pytest.approx(0.00031)
        assert "$68.50" in res_bill.answer

        before = len(observed_calls)
        res_off = await run_orchestrator_workflow(
            client, settings, "req-2", "CUST-101", "Give me a pasta recipe", executor
        )
        assert res_off.debug.agent_chosen == "off_topic_guard"
        assert res_off.debug.tool_called is None
        assert res_off.debug.estimated_cost_usd == pytest.approx(0.00001)
        # Only classifier call made; 0 extra LLM calls for off-topic
        assert len(observed_calls) == before + 1
