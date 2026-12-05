"""Structured JSON logger with request_id context propagation and zero-PII scrubbing."""

from __future__ import annotations

import json
import logging
import os
import sys
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from shared.pii import redact_pii

_request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

_ALLOWED_EXTRA_KEYS = frozenset(
    {
        "event_type",
        "action",
        "direction",
        "tier",
        "reason",
        "client_id",
        "model_alias",
        "status_code",
        "latency_ms",
        "agent_chosen",
        "tool_called",
        "error_type",
        "customer_id",
        "guardrail_actions",
    }
)


def set_request_id(request_id: str) -> None:
    """Bind the active request_id to the current async/thread context."""
    _request_id_var.set(request_id)


def get_request_id() -> str:
    """Return the active request_id from contextvars."""
    return _request_id_var.get()


def _scrub_value(value: Any) -> Any:
    """Recursively scrub PII from strings/collections before logging."""
    if isinstance(value, str):
        scrubbed, _ = redact_pii(value)
        return scrubbed
    if isinstance(value, list):
        return [_scrub_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _scrub_value(v) for k, v in value.items()}
    return value


class ZeroPiiJsonFormatter(logging.Formatter):
    """Emit structured JSON log lines while guaranteeing zero raw PII leakage."""

    def format(self, record: logging.LogRecord) -> str:
        scrubbed_message, _ = redact_pii(record.getMessage())
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", None) or get_request_id(),
            "message": scrubbed_message,
        }
        for key in _ALLOWED_EXTRA_KEYS:
            val = getattr(record, key, None)
            if val is not None:
                payload[key] = _scrub_value(val)

        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            scrubbed_exc, _ = redact_pii(exc_text)
            payload["exception"] = scrubbed_exc

        return json.dumps(payload, default=str)


def get_logger(name: str, level: int = logging.INFO) -> logging.Logger:
    """Configure and return a logger using ZeroPiiJsonFormatter."""
    logger = logging.getLogger(name)
    logger.setLevel(level)
    if not logger.handlers:
        formatter = ZeroPiiJsonFormatter()
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)

        log_file = os.environ.get("TELCONOVA_LOG_FILE", "").strip()
        if log_file:
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.FileHandler(log_file, encoding="utf-8")
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
    logger.propagate = False
    return logger
