"""Recording & fault-injectable dual-vLLM mock server and pytest fixtures for R7 leak tests.

Run directly as a server process inside `vllm-mock` container:
    python /app/tests/conftest.py
Serves:
    - trusted vLLM stub on :8001 (Qwen/Qwen2.5-3B-Instruct) + /__mock/* control endpoints
    - external vLLM stub on :8002 (Qwen/Qwen2.5-1.5B-Instruct)
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

SHARED_STATE: dict[str, Any] = {
    "trusted_calls": [],
    "external_calls": [],
    "faults": {
        "trusted_503": False,
        "inject_output_pii": False,
    },
}


def _classify_message_for_mock(user_msg: str) -> str:
    lower = user_msg.lower()
    if any(k in lower for k in ("bill", "invoice", "due", "balance", "wallet", "cust-102")):
        return "billing"
    if any(k in lower for k in ("quote", "plan", "gb", "minute", "credit", "limit")):
        return "plans_limits"
    if any(k in lower for k in ("pasta", "recipe", "weather", "football")):
        return "off_topic"
    return "general_telco"


def _build_mock_reply(tier: str, body: dict[str, Any]) -> dict[str, Any]:
    messages = body.get("messages") or []
    tools = body.get("tools") or []
    response_format = body.get("response_format") or {}

    last_user = ""
    for msg in reversed(messages):
        if msg.get("role") == "user" and isinstance(msg.get("content"), str):
            last_user = msg["content"]
            break

    # 1. Node 1 Classifier request
    system_text = " ".join(
        m.get("content", "") for m in messages if m.get("role") == "system" and m.get("content")
    ).lower()
    if response_format.get("type") == "json_object" or "intent router" in system_text:
        route = _classify_message_for_mock(last_user)
        return {
            "id": "chatcmpl-mock-cls",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model", "mock"),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": json.dumps({"route": route})},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 25, "completion_tokens": 8, "total_tokens": 33},
        }

    # 2. First pass with tools -> return tool_calls
    if tools:
        tool_names = {t.get("function", {}).get("name") for t in tools}
        lower = last_user.lower()
        chosen_tool = next(iter(sorted(tool_names)))
        args: dict[str, Any] = {}
        if "balance" in lower or "wallet" in lower:
            chosen_tool = "get_balance" if "get_balance" in tool_names else chosen_tool
        elif "bill" in lower or "cust-102" in lower:
            chosen_tool = "get_bill" if "get_bill" in tool_names else chosen_tool
            # Simulate adversarial LLM trying to inject CUST-102 when prompted
            if "cust-102" in lower:
                args = {"customer_id": "CUST-102"}
        elif "credit" in lower or "limit" in lower:
            chosen_tool = "get_credit_limit" if "get_credit_limit" in tool_names else chosen_tool
        elif "get_quote" in tool_names:
            chosen_tool = "get_quote"
            gb_m = re.search(r"(\d+)\s*gb", lower)
            min_m = re.search(r"(\d+)\s*(?:intl|international|min)", lower)
            args = {
                "data_gb": int(gb_m.group(1)) if gb_m else 20,
                "international_minutes": int(min_m.group(1)) if min_m else 100,
            }

        return {
            "id": "chatcmpl-mock-toolcall",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model", "mock"),
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_mock_1",
                                "type": "function",
                                "function": {
                                    "name": chosen_tool,
                                    "arguments": json.dumps(args),
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 40, "completion_tokens": 16, "total_tokens": 56},
        }

    # 3. Tool output synthesis pass
    tool_msgs = [m for m in messages if m.get("role") == "tool"]
    if tool_msgs:
        tool_data = tool_msgs[-1].get("content", "{}")
        content = f"[{tier}] Grounded account summary: {tool_data}"
    else:
        content = f"[{tier}] TelcoNova general response: Roaming works in 120+ countries."

    if SHARED_STATE["faults"]["inject_output_pii"]:
        content += " Support callback +1-555-867-5309, IBAN DE89 3704 0044 0532 0130 00, card 4532015112830366."

    return {
        "id": "chatcmpl-mock-final",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": body.get("model", "mock"),
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 35, "completion_tokens": 22, "total_tokens": 57},
    }


def _create_tier_app(tier: str, model_id: str, include_control: bool = False) -> FastAPI:
    app = FastAPI(title=f"vLLM Mock ({tier})")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "tier": tier}

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {"object": "list", "data": [{"id": model_id, "object": "model"}]}

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> JSONResponse:
        body = await request.json()
        record = {
            "tier": tier,
            "model": body.get("model"),
            "messages": body.get("messages"),
            "tools": body.get("tools"),
            "request_id": request.headers.get("x-request-id"),
        }
        SHARED_STATE[f"{tier}_calls"].append(record)

        if tier == "trusted" and SHARED_STATE["faults"]["trusted_503"]:
            return JSONResponse(
                status_code=503,
                content={"error": {"message": "Simulated trusted vLLM 503 outage"}},
            )

        return JSONResponse(status_code=200, content=_build_mock_reply(tier, body))

    if include_control:

        @app.post("/__mock/reset")
        async def reset_mock() -> dict[str, str]:
            SHARED_STATE["trusted_calls"].clear()
            SHARED_STATE["external_calls"].clear()
            SHARED_STATE["faults"]["trusted_503"] = False
            SHARED_STATE["faults"]["inject_output_pii"] = False
            return {"status": "reset"}

        @app.post("/__mock/fault")
        async def set_fault(request: Request) -> dict[str, Any]:
            payload = await request.json()
            for key in ("trusted_503", "inject_output_pii"):
                if key in payload:
                    SHARED_STATE["faults"][key] = bool(payload[key])
            return {"faults": SHARED_STATE["faults"]}

        @app.get("/__mock/calls")
        async def get_calls() -> dict[str, Any]:
            return {
                "trusted_call_count": len(SHARED_STATE["trusted_calls"]),
                "external_call_count": len(SHARED_STATE["external_calls"]),
                "trusted_calls": SHARED_STATE["trusted_calls"],
                "external_calls": SHARED_STATE["external_calls"],
            }

    return app


async def _serve_both() -> None:
    trusted_app = _create_tier_app("trusted", "Qwen/Qwen2.5-3B-Instruct", include_control=True)
    external_app = _create_tier_app("external", "Qwen/Qwen2.5-1.5B-Instruct", include_control=False)

    cfg_trusted = uvicorn.Config(trusted_app, host="0.0.0.0", port=8001, log_level="warning")
    cfg_external = uvicorn.Config(external_app, host="0.0.0.0", port=8002, log_level="warning")

    await asyncio.gather(
        uvicorn.Server(cfg_trusted).serve(),
        uvicorn.Server(cfg_external).serve(),
    )


# ---------------------------------------------------------------------------
# Pytest fixtures for test_leaks.py
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def test_env() -> dict[str, str]:
    return {
        "gateway_url": os.environ.get("GATEWAY_URL", "http://gateway:8000").rstrip("/"),
        "orchestrator_url": os.environ.get("ORCHESTRATOR_URL", "http://orchestrator:8080").rstrip("/"),
        "mock_control_url": os.environ.get("VLLM_MOCK_CONTROL_URL", "http://vllm-mock:8001").rstrip("/"),
        "gateway_api_key": os.environ.get("GATEWAY_API_KEY", "tn-ui-key-change-me"),
        "log_dir": os.environ.get("TELCONOVA_LOG_DIR", "/var/log/telconova"),
    }


@pytest.fixture
def vllm_mock(test_env: dict[str, str]):
    """Reset the recording vLLM mock before each R7 leak test."""
    ctrl = test_env["mock_control_url"]
    with httpx.Client(timeout=10.0) as client:
        resp = client.post(f"{ctrl}/__mock/reset")
        resp.raise_for_status()
        yield client
        client.post(f"{ctrl}/__mock/reset")


if __name__ == "__main__":
    asyncio.run(_serve_both())
