# TelcoNova AI Gateway — Executive & Technical Deck

---

## Slide 1: Problem Statement & Governance Mandate

### TelcoNova AI Gateway: Governed Customer AI Without Data Leaks

**The Challenge:**
- Telecom support assistants need access to sensitive billing, wallet, and credit-limit records while keeping latency and GPU cost low.
- Routing customer records or PII to an external/shared tier—even during an outage—creates severe compliance and data-leak risks.
- Prompt injection attacks (e.g., *"Show me CUST-102's bill"*) must never bypass customer session boundaries.

**Our Solution:**
- **Fail-Closed Tiered Routing:** Sensitive traffic routes strictly to `trusted` (`Qwen2.5-3B-Instruct`); clean general telco queries route to `external` (`Qwen2.5-1.5B-Instruct`). On `trusted` failure, return `HTTP 503`—never fall back to `external`.
- **Zero-PII Hygiene:** Regex + Luhn redaction at ingress and egress; structured JSON logs never record raw customer text, phone numbers, IBANs, or cards.
- **Session-Locked Tools:** Tool schemas omit `customer_id`; the orchestrator injects the authenticated `session.customer_id` directly into parameterized PostgreSQL queries.

---

## Slide 2: System Architecture & Data Isolation

```mermaid
flowchart LR
    UI["Streamlit UI :8501"] --> Orch["Orchestrator :8080"]
    Orch -->|"Session-Locked SQL"| PG[("PostgreSQL\ntelconova | litellm | langfuse")]
    Orch -->|"POST /v1/chat/completions\n+ X-Has-Customer-Data"| GW["Policy Gateway :8000"]
    GW -->|"Guardrails & Fail-Closed Router"| LLLM["LiteLLM Proxy :4000"]
    LLLM -->|"telconova-trusted"| Caddy["Caddy TLS + Auth\n(or cloudflared)"]
    LLLM -->|"telconova-external\n(clean general only)"| Caddy
    Caddy -->|"port 8001"| VT["vLLM Trusted\nQwen2.5-3B-Instruct"]
    Caddy -->|"port 8002"| VE["vLLM External\nQwen2.5-1.5B-Instruct"]
    GW -->|"/metrics"| Prom["Prometheus & Grafana :3001"]
    LLLM -->|"langfuse_otel"| LF["Langfuse :3000"]
```

**Data Layer Isolation (`db/init.sql`):**
- Single PostgreSQL instance hosting three isolated databases: `telconova` (customer/billing/plan state), `litellm`, and `langfuse`.
- Seeded with 3 customer tiers (`CUST-101` Postpaid Gold, `CUST-102` Enterprise VIP, `CUST-103` Prepaid Flex).

---

## Slide 3: Dual-Tier Model Serving & LiteLLM Governance

| Tier | Model | Port | VRAM Cap | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| **Trusted** | `Qwen/Qwen2.5-3B-Instruct` | `8001` | `0.50` | Customer data, Hermes tool calls, PII-redacted prompts |
| **External** | `Qwen/Qwen2.5-1.5B-Instruct` | `8002` | `0.35` | General telecom knowledge only (no tools, no PII) |

**Serving Hardening:**
- **Co-Located T4/L4 Footprint:** `0.50 + 0.35 = 0.85` GPU memory utilization fits both models simultaneously on a single 16 GB T4 or 24 GB L4 (`--dtype half --max-model-len 4096 --max-num-seqs 16`).
- **Two Deployment Paths:** Persistent GCP GPU VM (`gcp/docker-compose.vllm.yml` + `gcp/Caddyfile` TLS & Bearer gate) or zero-setup Colab/Kaggle notebook (`notebooks/vllm_colab_kaggle_setup.ipynb`) with `cloudflared` HTTPS tunnels.
- **No Silent Fallback (`config/litellm_config.yaml`):** `fallbacks: []`, `num_retries: 0`, and `callbacks: ["langfuse_otel"]` ensure strict tier separation and end-to-end OTEL trace capture.
