#!/usr/bin/env python3
"""Quickly update Kaggle Cloudflare vLLM URLs in `.env` and hot-reload LiteLLM.

Usage (interactive — just paste both URLs when prompted):
    python scripts/set_kaggle_urls.py

Usage (one-liner copy-pasted from Kaggle notebook output):
    python scripts/set_kaggle_urls.py \
        --trusted https://xxxx.trycloudflare.com \
        --external https://yyyy.trycloudflare.com
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = REPO_ROOT / ".env"
ENV_EXAMPLE_PATH = REPO_ROOT / ".env.example"
PROM_TARGETS_PATH = REPO_ROOT / "monitoring" / "prometheus" / "targets" / "vllm_kaggle.json"


def normalize_v1_url(raw_url: str) -> str:
    """Normalize a Cloudflare tunnel URL to end with `/v1`."""
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("URL cannot be empty")
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"
    if not cleaned.endswith("/v1"):
        cleaned = f"{cleaned}/v1"
    return cleaned


def upsert_env_vars(env_file: Path, updates: dict[str, str]) -> None:
    """Update or insert KEY=VALUE lines in `.env` without disturbing other lines."""
    if not env_file.exists():
        if ENV_EXAMPLE_PATH.exists():
            shutil.copyfile(ENV_EXAMPLE_PATH, env_file)
            print(f"Created {env_file.name} from {ENV_EXAMPLE_PATH.name}")
        else:
            env_file.write_text("", encoding="utf-8")

    lines = env_file.read_text(encoding="utf-8").splitlines()
    remaining = dict(updates)
    new_lines: list[str] = []

    for line in lines:
        matched_key = None
        for key in list(remaining.keys()):
            if re.match(rf"^\s*{re.escape(key)}\s*=", line):
                matched_key = key
                break
        if matched_key is not None:
            new_lines.append(f"{matched_key}={remaining.pop(matched_key)}")
        else:
            new_lines.append(line)

    for key, value in remaining.items():
        new_lines.append(f"{key}={value}")

    env_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def read_env_value(env_file: Path, key: str, default: str = "EMPTY") -> str:
    """Read a key from `.env` if present."""
    if not env_file.exists():
        return default
    for line in env_file.read_text(encoding="utf-8").splitlines():
        m = re.match(rf"^\s*{re.escape(key)}\s*=\s*(.*)\s*$", line)
        if m:
            return m.group(1).strip().strip('"').strip("'")
    return default


def probe_vllm_models(label: str, base_v1_url: str, api_key: str) -> bool:
    """Verify `/v1/models` is reachable through the Cloudflare tunnel."""
    url = f"{base_v1_url}/models"
    headers = {}
    if api_key and api_key != "EMPTY":
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            model_ids = [m.get("id") for m in payload.get("data", [])]
            print(f"[OK] {label}: {url} -> models={model_ids}")
            return True
    except urllib.error.HTTPError as exc:
        print(f"[WARN] {label}: {url} returned HTTP {exc.code} (check VLLM_*_KEY if 401)")
        return False
    except Exception as exc:
        print(f"[WARN] {label}: could not reach {url} ({exc})")
        return False


def update_prometheus_targets(
    trusted_url: str,
    external_url: str,
    targets_file: Path = PROM_TARGETS_PATH,
) -> tuple[str, str]:
    """Write bare Cloudflare tunnel hostnames to Prometheus file_sd targets JSON."""
    trusted_host = urllib.parse.urlparse(trusted_url).netloc
    external_host = urllib.parse.urlparse(external_url).netloc
    if not trusted_host or not external_host:
        raise ValueError("Could not extract hostname from trusted or external URL")

    targets_payload = [
        {
            "targets": [trusted_host],
            "labels": {
                "tier": "trusted",
                "model_alias": "telconova-trusted",
                "gpu": "kaggle-t4-0",
            },
        },
        {
            "targets": [external_host],
            "labels": {
                "tier": "external",
                "model_alias": "telconova-external",
                "gpu": "kaggle-t4-1",
            },
        },
    ]
    targets_file.parent.mkdir(parents=True, exist_ok=True)
    targets_file.write_text(json.dumps(targets_payload, indent=2) + "\n", encoding="utf-8")
    print(f"[OK] Updated Prometheus file_sd targets -> {trusted_host}, {external_host}")
    return trusted_host, external_host


def sync_kubernetes_urls(
    trusted_url: str,
    external_url: str,
    trusted_key: str,
    external_key: str,
    namespace: str = "telconova",
    targets_file: Path = PROM_TARGETS_PATH,
) -> int:
    """Patch Kubernetes ConfigMaps & Secret and rollout-restart litellm."""
    targets_json = targets_file.read_text(encoding="utf-8")

    cfg_patch = json.dumps(
        {
            "data": {
                "TRUSTED_VLLM_URL": trusted_url,
                "EXTERNAL_VLLM_URL": external_url,
            }
        }
    )
    prom_patch = json.dumps({"data": {"vllm_kaggle.json": targets_json}})
    sec_patch = json.dumps(
        {
            "data": {
                "VLLM_TRUSTED_KEY": base64.b64encode(trusted_key.encode("utf-8")).decode("ascii"),
                "VLLM_EXTERNAL_KEY": base64.b64encode(external_key.encode("utf-8")).decode("ascii"),
            }
        }
    )

    commands = [
        ["kubectl", "patch", "configmap", "telconova-config", "-n", namespace, "--type=merge", "-p", cfg_patch],
        ["kubectl", "patch", "configmap", "telconova-prometheus-targets", "-n", namespace, "--type=merge", "-p", prom_patch],
        ["kubectl", "patch", "secret", "telconova-secrets", "-n", namespace, "--type=merge", "-p", sec_patch],
        ["kubectl", "rollout", "restart", "deployment/litellm", "-n", namespace],
    ]
    for cmd in commands:
        print(f"Running: {' '.join(cmd[:6])} ...")
        proc = subprocess.run(cmd, cwd=REPO_ROOT)
        if proc.returncode != 0:
            return proc.returncode
    print(f"[OK] Synced Kaggle URLs & restarted deployment/litellm in namespace '{namespace}'")
    return 0


def reload_litellm() -> int:
    """Recreate only the litellm container so it picks up the new `.env` URLs."""
    cmd = ["docker", "compose", "up", "-d", "--no-deps", "--force-recreate", "litellm"]
    print(f"Running: {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=REPO_ROOT)
    return proc.returncode


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Update Kaggle Cloudflare vLLM URLs in .env and reload LiteLLM."
    )
    parser.add_argument("--trusted", help="Trusted vLLM Cloudflare URL (Qwen2.5-3B-Instruct)")
    parser.add_argument("--external", help="External vLLM Cloudflare URL (Qwen2.5-1.5B-Instruct)")
    parser.add_argument("--trusted-key", help="Optional VLLM_TRUSTED_KEY override")
    parser.add_argument("--external-key", help="Optional VLLM_EXTERNAL_KEY override")
    parser.add_argument("--skip-check", action="store_true", help="Skip /v1/models health probe")
    parser.add_argument("--no-reload", action="store_true", help="Only update .env; do not recreate litellm")
    parser.add_argument("--k8s", action="store_true", help="Patch Kubernetes ConfigMaps/Secret & restart litellm")
    parser.add_argument("--namespace", default="telconova", help="Kubernetes namespace (default: telconova)")
    args = parser.parse_args()

    trusted_raw = args.trusted or input("Paste TRUSTED Kaggle Cloudflare URL (port 8001): ")
    external_raw = args.external or input("Paste EXTERNAL Kaggle Cloudflare URL (port 8002): ")

    try:
        trusted_url = normalize_v1_url(trusted_raw)
        external_url = normalize_v1_url(external_raw)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    updates = {
        "TRUSTED_VLLM_URL": trusted_url,
        "EXTERNAL_VLLM_URL": external_url,
    }
    if args.trusted_key:
        updates["VLLM_TRUSTED_KEY"] = args.trusted_key.strip()
    if args.external_key:
        updates["VLLM_EXTERNAL_KEY"] = args.external_key.strip()

    upsert_env_vars(ENV_PATH, updates)
    print(f"Updated {ENV_PATH}:")
    print(f"  TRUSTED_VLLM_URL={trusted_url}")
    print(f"  EXTERNAL_VLLM_URL={external_url}")

    update_prometheus_targets(trusted_url, external_url)

    t_key = read_env_value(ENV_PATH, "VLLM_TRUSTED_KEY", "EMPTY")
    e_key = read_env_value(ENV_PATH, "VLLM_EXTERNAL_KEY", "EMPTY")

    if not args.skip_check:
        probe_vllm_models("trusted", trusted_url, t_key)
        probe_vllm_models("external", external_url, e_key)

    if args.k8s:
        rc = sync_kubernetes_urls(
            trusted_url=trusted_url,
            external_url=external_url,
            trusted_key=t_key,
            external_key=e_key,
            namespace=args.namespace,
        )
        if rc != 0:
            print("Kubernetes sync failed. Ensure kubectl context is active.", file=sys.stderr)
            return rc
    elif not args.no_reload:
        rc = reload_litellm()
        if rc != 0:
            print("LiteLLM reload failed. Ensure Docker is running.", file=sys.stderr)
            return rc
        print("LiteLLM reloaded with the new Kaggle Cloudflare URLs!")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
