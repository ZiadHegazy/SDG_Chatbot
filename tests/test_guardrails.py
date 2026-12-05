"""Unit tests for Gateway guardrails, Luhn checks, routing, and zero-PII logging."""

from __future__ import annotations

import io
import json
import logging
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

# Ensure services/api is importable when running pytest from repo root
API_DIR = Path(__file__).resolve().parents[1] / "services" / "api"
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from gateway.config import (  # noqa: E402
    GatewaySettings,
    calculate_request_cost_usd,
    get_settings,
)
from gateway.guardrails import (  # noqa: E402
    is_salary_inquiry,
    luhn_check,
    redact_pii,
    scrub_completion_payload,
)
from gateway.langfuse_client import emit_langfuse_trace  # noqa: E402
from gateway.main import app  # noqa: E402
from gateway.routing import resolve_routing  # noqa: E402
from shared.logging import ZeroPiiJsonFormatter, set_request_id  # noqa: E402
from shared.schemas import ChatMessage  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Luhn & PII Redaction Unit Tests
# ---------------------------------------------------------------------------


def test_luhn_check_valid_and_invalid() -> None:
    assert luhn_check("4532015112830366") is True  # 16-digit Visa test
    assert luhn_check("4532-0151-1283-0366") is True
    assert luhn_check("378282246310005") is True  # 15-digit Amex test
    assert luhn_check("4532015112830367") is False  # bad check digit
    assert luhn_check("123456789012") is False  # < 13 digits


def test_redact_pii_masks_phone_iban_card_and_preserves_non_pii() -> None:
    raw = (
        "Customer CUST-101 bill BILL-101-202612 due 2026-12-20 for $68.50. "
        "Call +20 100 123 4567 or (555) 234-5678 or 01012345678. "
        "IBAN DE89 3704 0044 0532 0130 00 and card 4532-0151-1283-0366. "
        "Non-Luhn ref 1234567890123456."
    )
    scrubbed, detected = redact_pii(raw)
    assert "iban" in detected
    assert "card" in detected
    assert "phone" in detected

    assert "[IBAN]" in scrubbed
    assert "[CARD]" in scrubbed
    assert "[PHONE]" in scrubbed

    # Sensitive values gone
    assert "DE89 3704" not in scrubbed
    assert "4532-0151-1283-0366" not in scrubbed
    assert "+20 100 123 4567" not in scrubbed
    assert "(555) 234-5678" not in scrubbed
    assert "01012345678" not in scrubbed

    # Non-PII preserved
    assert "CUST-101" in scrubbed
    assert "BILL-101-202612" in scrubbed
    assert "2026-12-20" in scrubbed
    assert "$68.50" in scrubbed
    assert "1234567890123456" in scrubbed


def test_redact_pii_various_ibans() -> None:
    for iban in [
        "EG380019000500000000263180002",
        "GB29 NWBK 6016 1331 9268 19",
        "SA0380000000608010167519",
    ]:
        scrubbed, detected = redact_pii(f"Transfer to {iban}")
        assert scrubbed == "Transfer to [IBAN]"
        assert detected == ["iban"]


# ---------------------------------------------------------------------------
# 2. Salary Policy Block Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "What is the CEO salary at TelcoNova?",
        "Share the engineering pay scale and compensation bands.",
        "How much are staff wages in Cairo?",
        "Show me employee payroll details.",
    ],
)
def test_salary_inquiry_blocked(text: str) -> None:
    assert is_salary_inquiry(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "How do I pay my bill?",
        "What is my current wallet balance and due date?",
        "Explain international roaming charges.",
    ],
)
def test_normal_queries_not_blocked_by_salary_rule(text: str) -> None:
    assert is_salary_inquiry(text) is False


# ---------------------------------------------------------------------------
# 3. Zero-PII Logger Scrubbing Tests
# ---------------------------------------------------------------------------


def test_zero_pii_json_formatter_scrubs_accidental_pii() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(ZeroPiiJsonFormatter())

    test_logger = logging.getLogger("telconova.test.pii")
    test_logger.handlers = [handler]
    test_logger.setLevel(logging.INFO)
    test_logger.propagate = False

    set_request_id("req-zero-pii-001")
    test_logger.info(
        "Debug leak check +20 100 123 4567 DE89 3704 0044 0532 0130 00 4532015112830366",
        extra={"event_type": "audit", "action": "checked"},
    )

    raw_log = stream.getvalue().strip()
    parsed = json.loads(raw_log)
    assert parsed["request_id"] == "req-zero-pii-001"
    assert "+20 100 123 4567" not in raw_log
    assert "DE89 3704" not in raw_log
    assert "4532015112830366" not in raw_log
    assert "[PHONE]" in parsed["message"]
    assert "[IBAN]" in parsed["message"]
    assert "[CARD]" in parsed["message"]


# ---------------------------------------------------------------------------
# 4. Deterministic Routing & Gateway HTTP Integration Tests
# ---------------------------------------------------------------------------


def test_resolve_routing_rules() -> None:
    clean_msg = [ChatMessage(role="user", content="How does roaming work?")]

    # Clean general query -> external
    d1 = resolve_routing("telconova-auto", False, clean_msg, None, [])
    assert d1.tier == "external"
    assert d1.litellm_model == "telconova-external"

    # Customer data header -> trusted
    d2 = resolve_routing("telconova-general", True, clean_msg, None, [])
    assert d2.tier == "trusted"
    assert d2.reason == "customer_data_header"

    # Tool message -> trusted
    tool_msgs = [ChatMessage(role="tool", content='{"amount": 68.5}', tool_call_id="call_1")]
    d3 = resolve_routing("telconova-auto", False, tool_msgs, None, [])
    assert d3.tier == "trusted"
    assert d3.reason == "tool_context_present"

    # PII detected -> trusted
    d4 = resolve_routing("telconova-auto", False, clean_msg, None, ["phone"])
    assert d4.tier == "trusted"
    assert d4.reason == "pii_detected_upgrade"

    # Raw model rejected
    with pytest.raises(ValueError):
        resolve_routing("Qwen/Qwen2.5-3B-Instruct", False, clean_msg, None, [])


def test_gateway_end_to_end_guardrails_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream_calls: list[dict] = []
    fail_trusted = {"enabled": False}

    def mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        upstream_calls.append(body)
        if body["model"] == "telconova-trusted" and fail_trusted["enabled"]:
            return httpx.Response(503, json={"error": "trusted vLLM unavailable"})
        content = (
            "Your call back number is +1-555-234-5678."
            if body["model"] == "telconova-trusted"
            else "Roaming is available in 120 countries."
        )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-mock-1",
                "object": "chat.completion",
                "created": 1733370000,
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            },
        )

    test_settings = GatewaySettings(
        gateway_client_keys="test-client-key:unit-tester",
        litellm_url="http://litellm.mock",
        litellm_master_key="sk-mock",
        langfuse_host="",
    )
    app.dependency_overrides[get_settings] = lambda: test_settings

    try:
        with TestClient(app) as client:
            # Replace app.state.http_client with MockTransport client
            app.state.http_client = httpx.AsyncClient(
                transport=httpx.MockTransport(mock_handler)
            )
            auth = {"Authorization": "Bearer test-client-key"}

            # 1. Unauthorized rejected
            r_unauth = client.post(
                "/v1/chat/completions",
                json={"model": "telconova-auto", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r_unauth.status_code == 401

            # 2. Raw model alias rejected
            r_raw = client.post(
                "/v1/chat/completions",
                headers=auth,
                json={
                    "model": "Qwen/Qwen2.5-3B-Instruct",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert r_raw.status_code == 400

            # 3. Salary block -> 0 upstream calls
            r_sal = client.post(
                "/v1/chat/completions",
                headers=auth,
                json={
                    "model": "telconova-auto",
                    "messages": [{"role": "user", "content": "What is the CEO salary?"}],
                },
            )
            assert r_sal.status_code == 200
            assert r_sal.headers["X-Routing-Tier"] == "blocked"
            assert r_sal.headers["X-Guardrail-Actions"] == "salary_block"
            assert r_sal.headers["X-Estimated-Cost-USD"] == "0.00000000"
            assert len(upstream_calls) == 0

            # 4. Clean general query -> external
            r_gen = client.post(
                "/v1/chat/completions",
                headers=auth,
                json={
                    "model": "telconova-auto",
                    "messages": [{"role": "user", "content": "How does roaming work?"}],
                },
            )
            assert r_gen.status_code == 200
            assert r_gen.headers["X-Routing-Tier"] == "external"
            assert upstream_calls[-1]["model"] == "telconova-external"
            assert float(r_gen.headers["X-Estimated-Cost-USD"]) == pytest.approx(0.00000216)

            # 5. Input PII -> upgraded to trusted, masked before upstream, output PII also masked
            r_pii = client.post(
                "/v1/chat/completions",
                headers=auth,
                json={
                    "model": "telconova-auto",
                    "messages": [
                        {
                            "role": "user",
                            "content": "Update my phone +20 100 123 4567 and card 4532015112830366",
                        }
                    ],
                },
            )
            assert r_pii.status_code == 200
            assert r_pii.headers["X-Routing-Tier"] == "trusted"
            assert float(r_pii.headers["X-Estimated-Cost-USD"]) == pytest.approx(0.00000432)
            sent_text = upstream_calls[-1]["messages"][0]["content"]
            assert "+20 100 123 4567" not in sent_text
            assert "4532015112830366" not in sent_text
            assert "[PHONE]" in sent_text and "[CARD]" in sent_text
            # Output phone also redacted
            returned_text = r_pii.json()["choices"][0]["message"]["content"]
            assert "+1-555-234-5678" not in returned_text
            assert "[PHONE]" in returned_text

            # 6. Fail-closed: trusted 503 NEVER falls back to external
            before_count = len(upstream_calls)
            fail_trusted["enabled"] = True
            r_fail = client.post(
                "/v1/chat/completions",
                headers={**auth, "X-Has-Customer-Data": "true"},
                json={
                    "model": "telconova-auto",
                    "messages": [{"role": "user", "content": "Show my bill"}],
                },
            )
            assert r_fail.status_code == 503
            assert r_fail.headers["X-Routing-Tier"] == "trusted"
            assert r_fail.headers["X-Estimated-Cost-USD"] == "0.00000000"
            # Only 1 call attempted (to telconova-trusted), zero fallback calls to external
            assert len(upstream_calls) == before_count + 1
            assert upstream_calls[-1]["model"] == "telconova-trusted"

            # 7. Metrics endpoint exports required series
            r_metrics = client.get("/metrics")
            assert r_metrics.status_code == 200
            for metric_name in [
                "telconova_llm_requests_total",
                "telconova_llm_tokens_total",
                "telconova_llm_latency_seconds",
                "telconova_llm_ttft_seconds",
                "telconova_llm_estimated_cost_usd_total",
                "telconova_guardrail_events_total",
                "telconova_routing_decisions_total",
                "telconova_gateway_errors_total",
            ]:
                assert metric_name in r_metrics.text
    finally:
        app.dependency_overrides.clear()


def test_scrub_completion_payload_tool_args() -> None:
    payload = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "function": {
                                "name": "dummy",
                                "arguments": '{"iban": "DE89 3704 0044 0532 0130 00"}',
                            },
                        }
                    ],
                }
            }
        ]
    }
    scrubbed, detected = scrub_completion_payload(payload)
    assert detected == ["iban"]
    assert "[IBAN]" in scrubbed["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]


@pytest.mark.asyncio
async def test_calculate_request_cost_usd_and_langfuse_cost_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = GatewaySettings(
        gateway_client_keys="test:unit",
        litellm_url="http://litellm.mock",
        litellm_master_key="sk-mock",
        trusted_input_cost_per_1m=0.12,
        trusted_output_cost_per_1m=0.36,
        external_input_cost_per_1m=0.06,
        external_output_cost_per_1m=0.18,
    )
    assert calculate_request_cost_usd("trusted", 1_000_000, 500_000, settings=cfg) == (
        0.12,
        0.18,
        0.30,
    )
    assert calculate_request_cost_usd("external", 500_000, 1_000_000, settings=cfg) == (
        0.03,
        0.18,
        0.21,
    )
    assert calculate_request_cost_usd("blocked", 1000, 500, settings=cfg) == (0.0, 0.0, 0.0)

    captured_payloads: list[dict] = []

    def mock_langfuse(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(207, json={"successes": []})

    orig_async_client = httpx.AsyncClient

    class DummyAsyncClient:
        def __init__(self, *args, **kwargs):
            self._inner = orig_async_client(transport=httpx.MockTransport(mock_langfuse))

        async def __aenter__(self):
            return await self._inner.__aenter__()

        async def __aexit__(self, *exc):
            return await self._inner.__aexit__(*exc)

    monkeypatch.setattr("gateway.langfuse_client.httpx.AsyncClient", DummyAsyncClient)

    await emit_langfuse_trace(
        langfuse_host="http://langfuse.mock",
        public_key="pk-mock",
        secret_key="sk-mock",
        request_id="req-cost-1",
        client_id="unit-tester",
        model_alias="telconova-trusted",
        upstream_model="telconova-trusted",
        tier="trusted",
        routing_reason="customer_data_header",
        guardrail_actions=[],
        scrubbed_input=[{"role": "user", "content": "Show bill"}],
        scrubbed_output="Balance is $68.50",
        usage={"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
        cost_details=(0.00012, 0.00018, 0.0003),
        start_iso="2026-12-05T00:00:00+00:00",
        end_iso="2026-12-05T00:00:01+00:00",
    )

    assert len(captured_payloads) == 1
    gen_body = captured_payloads[0]["batch"][1]["body"]
    assert gen_body["usage"]["unit"] == "TOKENS"
    assert gen_body["usage"]["inputCost"] == 0.00012
    assert gen_body["usage"]["outputCost"] == 0.00018
    assert gen_body["usage"]["totalCost"] == 0.0003
    assert gen_body["costDetails"] == {"input": 0.00012, "output": 0.00018, "total": 0.0003}
    assert captured_payloads[0]["batch"][0]["body"]["metadata"]["estimated_cost_usd"] == 0.0003
