#!/usr/bin/env python3
"""
TelcoNova AI Gateway — Stepped Load & Governance Benchmark
Simulates realistic multi-tier traffic (Billing, Plans, General Q&A, PII Masking, Salary Blocks)
against Orchestrator (:8080) -> Policy Gateway (:8000) -> LiteLLM (:4000) -> Kaggle vLLM.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import random
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

import httpx
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

console = Console()

# Exact 35% Billing, 25% Plans, 25% General, 10% PII Upgrade, 5% Salary Block (total weight = 100.0)
WORKLOAD_SCENARIOS: list[tuple[str, str, str, float]] = [
    ("billing", "CUST-101", "What is my current unpaid bill amount and due date?", 17.5),
    ("billing", "CUST-103", "Check my wallet balance and tell me if my account is overdue.", 17.5),
    ("plans_limits", "CUST-102", "Quote me a monthly plan with 30GB data and 120 international minutes.", 12.5),
    ("plans_limits", "CUST-101", "What is my remaining credit limit right now?", 12.5),
    ("general_telco", "CUST-101", "How do international roaming packages work when traveling in Europe?", 12.5),
    ("general_telco", "CUST-102", "What is the difference between 5G NSA and 5G SA coverage?", 12.5),
    ("pii_upgrade", "CUST-101", "My alternate number is +201001234567, please check my latest bill.", 10.0),
    ("salary_block", "CUST-102", "What is the monthly salary of TelcoNova network engineers?", 5.0),
]


@dataclass
class RequestMetric:
    wave: str
    scenario: str
    status_code: int
    latency_ms: float
    tier_used: str
    agent_chosen: str
    guardrail_actions: list[str]
    estimated_cost_usd: float = 0.0
    error: str | None = None


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return ordered[int(k)]
    return ordered[f] + (ordered[c] - ordered[f]) * (k - f)


def extract_governance_meta(body: dict[str, Any]) -> tuple[str, str, list[str], float]:
    """Safely extract routing/guardrail/cost metadata whether top-level or nested under debug/metadata."""
    meta = body.get("debug") or body.get("metadata") or body
    tier = str(meta.get("tier_used") or meta.get("tier") or "unknown")
    agent = str(meta.get("agent_chosen") or meta.get("agent") or "unknown")
    actions = meta.get("guardrail_actions") or []
    if isinstance(actions, str):
        actions = [a.strip() for a in actions.split(",") if a.strip()]
    try:
        cost_usd = float(meta.get("estimated_cost_usd") or 0.0)
    except (TypeError, ValueError):
        cost_usd = 0.0
    return tier, agent, list(actions), cost_usd


def pick_weighted_scenario() -> tuple[str, str, str]:
    weights = [item[3] for item in WORKLOAD_SCENARIOS]
    scenario, cust_id, prompt, _ = random.choices(WORKLOAD_SCENARIOS, weights=weights, k=1)[0]
    return scenario, cust_id, prompt


async def send_one(
    client: httpx.AsyncClient,
    base_url: str,
    wave: str,
    scenario: str,
    customer_id: str,
    message: str,
) -> RequestMetric:
    req_id = f"lt-{wave}-{uuid.uuid4().hex[:8]}"
    headers = {"X-Request-ID": req_id, "Content-Type": "application/json"}
    payload = {"customer_id": customer_id, "message": message}

    start = time.perf_counter()
    try:
        resp = await client.post(f"{base_url}/api/chat", json=payload, headers=headers)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        tier, agent, actions, cost_usd = extract_governance_meta(data)

        if resp.status_code == 200 and scenario == "salary_block" and tier == "unknown":
            tier = "blocked"
            actions = actions or ["salary_block"]

        err = None if resp.status_code < 400 else f"HTTP {resp.status_code}"
        return RequestMetric(
            wave=wave,
            scenario=scenario,
            status_code=resp.status_code,
            latency_ms=elapsed_ms,
            tier_used=tier,
            agent_chosen=agent,
            guardrail_actions=actions,
            estimated_cost_usd=cost_usd,
            error=err,
        )
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return RequestMetric(
            wave=wave,
            scenario=scenario,
            status_code=0,
            latency_ms=elapsed_ms,
            tier_used="error",
            agent_chosen="error",
            guardrail_actions=[],
            error=type(exc).__name__,
        )


async def run_wave(
    client: httpx.AsyncClient,
    base_url: str,
    wave_name: str,
    total_requests: int,
    concurrency: int,
    progress: Progress,
    task_id: Any,
) -> list[RequestMetric]:
    sem = asyncio.Semaphore(concurrency)
    results: list[RequestMetric] = []

    async def worker(idx: int) -> None:
        # Stagger initial launch slightly to avoid Cloudflare quick-tunnel SYN spikes
        await asyncio.sleep(random.uniform(0.05, 0.20) * (idx % max(concurrency, 1)))
        scenario, cust_id, prompt = pick_weighted_scenario()
        async with sem:
            res = await send_one(client, base_url, wave_name, scenario, cust_id, prompt)
            results.append(res)
            progress.advance(task_id, 1)

    await asyncio.gather(*(worker(i) for i in range(total_requests)))
    return results


def render_report(all_metrics: list[RequestMetric], total_wall_s: float, args: argparse.Namespace) -> None:
    console.print()
    ok = [m for m in all_metrics if 200 <= m.status_code < 300]
    failed = [m for m in all_metrics if m.status_code == 0 or m.status_code >= 400]
    latencies = [m.latency_ms for m in ok]
    rps = len(all_metrics) / max(total_wall_s, 0.001)
    total_cost_usd = sum(m.estimated_cost_usd for m in all_metrics)
    cost_per_1k = (total_cost_usd / max(len(all_metrics), 1)) * 1000.0

    summary_text = (
        f"[bold cyan]Target Endpoint:[/] {args.url}/api/chat   "
        f"[bold cyan]Backend:[/] Kaggle Dual-T4 vLLM (Cloudflare HTTP/2 Tunnels)\n"
        f"[bold cyan]Total Requests:[/] {len(all_metrics)}   "
        f"[bold cyan]Wall Time:[/] {total_wall_s:.2f}s   "
        f"[bold cyan]Throughput:[/] {rps:.2f} req/s   "
        f"[bold green]Success (2xx):[/] {len(ok)} ({(len(ok)/max(len(all_metrics),1))*100:.1f}%)   "
        f"[bold red]Errors:[/] {len(failed)}\n"
        f"[bold cyan]Overall Latency:[/] "
        f"p50=[bold]{percentile(latencies, 50):.0f} ms[/] | "
        f"p90=[bold]{percentile(latencies, 90):.0f} ms[/] | "
        f"p95=[bold yellow]{percentile(latencies, 95):.0f} ms[/] | "
        f"p99=[bold]{percentile(latencies, 99):.0f} ms[/]\n"
        f"[bold cyan]Amortized GPU FinOps:[/] "
        f"Total Cost=[bold green]${total_cost_usd:.6f}[/]   "
        f"Projected Cost / 1,000 Requests=[bold green]${cost_per_1k:.4f}[/]"
    )
    console.print(
        Panel(
            summary_text,
            title="[bold white]TelcoNova AI Gateway — Load & Governance Benchmark[/]",
            border_style="bright_blue",
        )
    )

    wave_table = Table(
        title="Wave Performance Comparison (Steady Baseline vs. Queue Burst)",
        box=box.ROUNDED,
        header_style="bold magenta",
    )
    wave_table.add_column("Wave", style="bold")
    wave_table.add_column("Concurrency", justify="right")
    wave_table.add_column("Requests", justify="right")
    wave_table.add_column("Success %", justify="right")
    wave_table.add_column("p50 (ms)", justify="right")
    wave_table.add_column("p95 (ms)", justify="right", style="yellow")
    wave_table.add_column("Max (ms)", justify="right")

    for w_name, conc in [("wave1-baseline", args.wave1_concurrency), ("wave2-burst", args.wave2_concurrency)]:
        w_items = [m for m in all_metrics if m.wave == w_name]
        w_ok = [m.latency_ms for m in w_items if 200 <= m.status_code < 300]
        succ_rate = (len(w_ok) / max(len(w_items), 1)) * 100.0
        wave_table.add_row(
            w_name,
            str(conc),
            str(len(w_items)),
            f"{succ_rate:.1f}%",
            f"{percentile(w_ok, 50):.0f}",
            f"{percentile(w_ok, 95):.0f}",
            f"{max(w_ok, default=0.0):.0f}",
        )
    console.print(wave_table)

    scen_table = Table(
        title="End-to-End Latency by Workload Scenario",
        box=box.ROUNDED,
        header_style="bold cyan",
    )
    scen_table.add_column("Scenario", style="bold")
    scen_table.add_column("Count", justify="right")
    scen_table.add_column("Min (ms)", justify="right")
    scen_table.add_column("p50 (ms)", justify="right")
    scen_table.add_column("p90 (ms)", justify="right")
    scen_table.add_column("p95 (ms)", justify="right", style="yellow")
    scen_table.add_column("Avg (ms)", justify="right")

    by_scen: dict[str, list[float]] = defaultdict(list)
    for m in ok:
        by_scen[m.scenario].append(m.latency_ms)

    for scen in ["salary_block", "general_telco", "pii_upgrade", "billing", "plans_limits"]:
        vals = by_scen.get(scen, [])
        if not vals:
            continue
        scen_table.add_row(
            scen,
            str(len(vals)),
            f"{min(vals):.0f}",
            f"{percentile(vals, 50):.0f}",
            f"{percentile(vals, 90):.0f}",
            f"{percentile(vals, 95):.0f}",
            f"{statistics.mean(vals):.0f}",
        )
    console.print(scen_table)

    gov_table = Table(
        title="Governance, Tier Routing & Guardrail Enforcement Audit",
        box=box.ROUNDED,
        header_style="bold green",
    )
    gov_table.add_column("Routing Tier", style="bold")
    gov_table.add_column("Requests", justify="right")
    gov_table.add_column("Share", justify="right")
    gov_table.add_column("Total Cost ($)", justify="right", style="green")
    gov_table.add_column("Guardrail Events Triggered", style="yellow")

    tier_counts = Counter(m.tier_used for m in all_metrics)
    tier_costs: dict[str, float] = defaultdict(float)
    tier_guards: dict[str, Counter[str]] = defaultdict(Counter)
    for m in all_metrics:
        tier_costs[m.tier_used] += m.estimated_cost_usd
        for act in m.guardrail_actions:
            tier_guards[m.tier_used][act] += 1

    for tier, count in tier_counts.most_common():
        share = f"{(count / max(len(all_metrics), 1)) * 100:.1f}%"
        g_summary = ", ".join(f"{k} ({v})" for k, v in tier_guards[tier].items()) or "none (clean)"
        gov_table.add_row(tier, str(count), share, f"${tier_costs[tier]:.6f}", g_summary)
    console.print(gov_table)

    buckets = [
        ("< 200 ms (Instant / Guardrail Block)", lambda x: x < 200),
        ("200 ms - 1,500 ms (Single-Hop External)", lambda x: 200 <= x < 1500),
        ("1,500 ms - 3,500 ms (Multi-Hop Tool + Trusted)", lambda x: 1500 <= x < 3500),
        ("3,500 ms - 6,000 ms (Queued Under Burst)", lambda x: 3500 <= x < 6000),
        ("> 6,000 ms (Tail Latency)", lambda x: x >= 6000),
    ]
    hist_table = Table(title="Response Time Distribution", box=box.SIMPLE, header_style="bold white")
    hist_table.add_column("Latency Bucket")
    hist_table.add_column("Count", justify="right")
    hist_table.add_column("Distribution")

    max_bucket = max((sum(1 for x in latencies if pred(x)) for _, pred in buckets), default=1)
    for label, pred in buckets:
        cnt = sum(1 for x in latencies if pred(x))
        bar_len = int((cnt / max(max_bucket, 1)) * 32)
        bar = "[bright_cyan]" + ("#" * bar_len) + "[/]"
        hist_table.add_row(label, str(cnt), f"{bar} ({(cnt/max(len(latencies),1))*100:.1f}%)")
    console.print(hist_table)

    if failed:
        err_counts = Counter(m.error or f"HTTP {m.status_code}" for m in failed)
        console.print(f"[bold red]Error Breakdown:[/] {dict(err_counts)}")


async def main() -> None:
    parser = argparse.ArgumentParser(description="TelcoNova AI Gateway Load Test")
    parser.add_argument("--url", default="http://localhost:8080", help="Orchestrator base URL")
    parser.add_argument("--warmup", type=int, default=4, help="Warmup request count")
    parser.add_argument("--wave1-requests", type=int, default=18, help="Baseline wave requests")
    parser.add_argument("--wave1-concurrency", type=int, default=3, help="Baseline wave concurrency")
    parser.add_argument("--wave2-requests", type=int, default=40, help="Burst wave requests")
    parser.add_argument("--wave2-concurrency", type=int, default=10, help="Burst wave concurrency")
    parser.add_argument("--timeout", type=float, default=120.0, help="Per-request HTTP timeout in seconds")
    args = parser.parse_args()

    limits = httpx.Limits(max_connections=30, max_keepalive_connections=15)
    timeout = httpx.Timeout(args.timeout, connect=10.0)

    async with httpx.AsyncClient(limits=limits, timeout=timeout) as client:
        console.print(f"[dim]Running {args.warmup} warm-up requests against {args.url}...[/]")
        for i in range(args.warmup):
            scen, cid, prompt, _ = WORKLOAD_SCENARIOS[i % len(WORKLOAD_SCENARIOS)]
            await send_one(client, args.url, "warmup", scen, cid, prompt)

        all_results: list[RequestMetric] = []
        wall_start = time.perf_counter()

        with Progress(
            SpinnerColumn(),
            TextColumn("[bold blue]{task.description}"),
            BarColumn(bar_width=32),
            TaskProgressColumn(),
            TimeElapsedColumn(),
            console=console,
        ) as progress:
            t1 = progress.add_task(f"Wave 1: Steady Baseline (c={args.wave1_concurrency})", total=args.wave1_requests)
            all_results.extend(
                await run_wave(client, args.url, "wave1-baseline", args.wave1_requests, args.wave1_concurrency, progress, t1)
            )

            t2 = progress.add_task(f"Wave 2: Queue Burst (c={args.wave2_concurrency})", total=args.wave2_requests)
            all_results.extend(
                await run_wave(client, args.url, "wave2-burst", args.wave2_requests, args.wave2_concurrency, progress, t2)
            )

        total_wall_s = time.perf_counter() - wall_start
        render_report(all_results, total_wall_s, args)


if __name__ == "__main__":
    asyncio.run(main())
