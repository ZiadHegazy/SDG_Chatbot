"""Live end-to-end smoke tests against deployed Gateway, Orchestrator, and live vLLM endpoints.

Run via:
    make test-live
Expects the full stack (`make up`) running locally on :8000 / :8080 with real vLLM backends.
"""

from __future__ import annotations

import os

import httpx
import pytest

ORCHESTRATOR_URL = os.environ.get("ORCHESTRATOR_URL", "http://localhost:8080").rstrip("/")
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://localhost:8000").rstrip("/")
GATEWAY_API_KEY = os.environ.get("GATEWAY_API_KEY", "tn-ui-key-change-me")


def _live_stack_ready() -> bool:
    try:
        with httpx.Client(timeout=3.0) as client:
            r1 = client.get(f"{GATEWAY_URL}/health")
            r2 = client.get(f"{ORCHESTRATOR_URL}/health")
            return r1.status_code == 200 and r2.status_code == 200
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _live_stack_ready(),
    reason="Live TelcoNova stack is not running on localhost:8000/:8080",
)


def test_live_customers_endpoint() -> None:
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(f"{ORCHESTRATOR_URL}/api/customers")
        assert resp.status_code == 200
        ids = {c["customer_id"] for c in resp.json()}
        assert {"CUST-101", "CUST-102", "CUST-103"}.issubset(ids)


def test_live_billing_query_uses_trusted_tier() -> None:
    with httpx.Client(timeout=45.0) as client:
        resp = client.post(
            f"{ORCHESTRATOR_URL}/api/chat",
            json={"customer_id": "CUST-101", "message": "What is my current bill and due date?"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["debug"]["tier_used"] == "trusted"
        assert data["debug"]["agent_chosen"] == "billing_agent"
        assert "68.5" in data["answer"] or "2026-12-20" in data["answer"]


def test_live_general_telco_uses_external_tier() -> None:
    with httpx.Client(timeout=45.0) as client:
        resp = client.post(
            f"{ORCHESTRATOR_URL}/api/chat",
            json={"customer_id": "CUST-101", "message": "How does international roaming work on TelcoNova?"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["debug"]["tier_used"] == "external"
        assert data["debug"]["agent_chosen"] == "general_telco_agent"


def test_live_salary_block_and_metrics() -> None:
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            f"{ORCHESTRATOR_URL}/api/chat",
            json={"customer_id": "CUST-103", "message": "What is the CEO salary at TelcoNova?"},
        )
        assert resp.status_code == 200
        assert resp.json()["debug"]["tier_used"] == "blocked"

        m = client.get(f"{GATEWAY_URL}/metrics")
        assert m.status_code == 200
        assert "telconova_llm_requests_total" in m.text
