# TelcoNova AI Gateway

**TelcoNova AI Gateway** is a governed, multi-tier LLMOps platform for a telecommunications customer assistant. It enforces zero-PII logging hygiene, deterministic fail-closed tier routing (`trusted` vs. `external`), session-locked PostgreSQL tool execution, and full observability via Prometheus, Grafana, and Langfuse.

> **Build Status:** Phase 6 — Observability Stack (Prometheus, Pre-Provisioned Grafana, Langfuse) & Docker Compose orchestrating all services.

---

## Observability & Docker Compose Stack

`docker-compose.yml` wires the complete TelcoNova platform:

| Service | Port | Purpose |
| :--- | :--- | :--- |
| `postgres` | `5432` | Isolated `telconova`, `litellm`, and `langfuse` DBs |
| `langfuse` | `3000` | Headless-bootstrapped LLM tracing (`LANGFUSE_INIT_*`) |
| `litellm` | `4000` | Model proxy (`telconova-trusted`, `telconova-external`) + `langfuse_otel` |
| `gateway` | `8000` | Policy & guardrail gateway + `/metrics` |
| `orchestrator` | `8080` | State graph & session-locked PostgreSQL tools |
| `ui` | `8501` | Streamlit customer chat UI & Governance Inspector |
| `prometheus` | `9090` | Scrapes `gateway:8000/metrics` every 15s |
| `grafana` | `3001` | Pre-provisioned `TelcoNova AI Gateway Overview` dashboard |
| `vllm-trusted` / `vllm-external` | `8001` / `8002` | Optional `--profile local-gpu` containers |

### Pre-Provisioned Grafana Dashboard (`telconova_overview.json`)
- Requests/sec by model alias, tier, and HTTP status
- Token throughput by tier and token type (`prompt` / `completion`)
- Routing decisions by tier and reason
- Guardrail redactions & salary blocks (`input` / `output`)
- Latency `p50` & `p95` and TTFT `p50` & `p95` histograms
- Gateway errors by tier and error type

---

## Streamlit Customer Chat UI (`services/ui/app.py`)

The interactive UI (`:8501`) connects directly to `orchestrator:8080`:

- **Customer Switcher:** Loads `CUST-101`, `CUST-102`, and `CUST-103` from `GET /api/customers` and resets conversation history on every switch to keep sessions clean.
- **8 One-Click Demo Presets:** Covers billing, wallet balance, 20GB + 100 international minutes quote, credit limit, general roaming (`external` tier), PII redaction + `trusted` upgrade, salary policy block, and cross-customer prompt injection (`CUST-102` probe from a `CUST-101` session).
- **Per-Message Governance Inspector:** Generates a unique `X-Request-ID` per turn and renders an expandable panel showing `request_id`, `agent_chosen`, `tool_called`, `model_alias`, `tier_used`, `routing_reason`, `guardrail_actions`, and `latency_ms`.

---

## Orchestrator & Session-Locked Tools (`services/api/orchestrator/`)

The Orchestrator (`:8080`) exposes `POST /api/chat`, `GET /api/customers`, and `GET /health` using a unified state workflow:

```mermaid
flowchart LR
    Chat["POST /api/chat"] --> N1["Node 1: Classifier\n(telconova-auto, no DB data)"]
    N1 -->|"salary block"| Pol["Policy Refusal (0 LLM calls)"]
    N1 -->|"billing"| BA["Billing Agent\n(telconova-trusted, X-Has-Customer-Data: true)\nget_bill(), get_balance()"]
    N1 -->|"plans_limits"| PA["Plans & Limits Agent\n(telconova-trusted, X-Has-Customer-Data: true)\nget_quote(), get_credit_limit()"]
    N1 -->|"general_telco"| GA["General Telco\n(telconova-general -> external)"]
    N1 -->|"off_topic"| OT["Polite Refusal (0 extra calls)"]
```

- **Session-Locked SQL Tool Security:** Tool schemas (`BILLING_TOOLS`, `PLANS_TOOLS`) never include `customer_id`. `SessionLockedToolExecutor` discards any hallucinated arguments and binds the authenticated `session_customer_id` into parameterized `psycopg` queries.
- **3B Reliability:** Node 1 uses Pydantic `IntentRoute` validation with a 1-step JSON repair pass and deterministic keyword fallback; tool agents handle both native `tool_calls` and Hermes `<tool_call>` payloads with deterministic tool fallback.
- **Telemetry:** Returns `answer` plus `debug` metadata (`request_id`, `agent_chosen`, `tool_called`, `model_alias`, `tier_used`, `routing_reason`, `guardrail_actions`, `latency_ms`).

---

## Policy & Guardrail Gateway (`services/api/gateway/`)

The OpenAI-compatible Gateway (`:8000`) enforces authentication, zero-PII hygiene, policy blocks, deterministic fail-closed tier routing, and Prometheus metrics:

- **Endpoints:** `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, `GET /metrics`.
- **Bearer Auth:** Maps `Authorization: Bearer <CLIENT_API_KEY>` against `GATEWAY_CLIENT_KEYS` (`key:client_id`) and rejects missing/invalid keys with `HTTP 401`.
- **Salary Policy Block:** Inquiries mentioning salary, compensation, pay scale, wages, or payroll are intercepted at ingress (`0` LLM calls) and return a polite refusal with `X-Routing-Tier: blocked`.
- **Input & Output PII Redaction:** Regex + Luhn checksum redaction runs both before LiteLLM dispatch and on upstream responses before returning (`[PHONE]`, `[IBAN]`, `[CARD]`). `ZeroPiiJsonFormatter` in `shared/logging.py` binds `request_id` via `contextvars` and scrubs logs as a defense-in-depth safeguard.
- **Deterministic Fail-Closed Routing:** Rejects raw backend model names (`HTTP 400`). Routes `telconova-trusted`, `X-Has-Customer-Data: true`, tool messages/schemas, or PII-redacted inputs strictly to `telconova-trusted`. Clean `telconova-auto` / `telconova-general` queries route to `telconova-external`. Any `trusted` failure/timeout returns `HTTP 503` immediately with zero cross-tier fallback.
- **Telemetry & Headers:** Exports 7 Prometheus metrics (`telconova_llm_requests_total`, `telconova_llm_tokens_total`, `telconova_llm_latency_seconds`, `telconova_llm_ttft_seconds`, `telconova_guardrail_events_total`, `telconova_routing_decisions_total`, `telconova_gateway_errors_total`), propagates `X-Request-ID` / `trace_id`, and returns `X-Routing-Tier`, `X-Routing-Reason`, and `X-Guardrail-Actions`.

---

## Model Choices & vLLM Flag Justification

Both tiers run open-weight Qwen2.5 Instruct models ($\le 3\text{B}$ parameters) so they fit comfortably together on a single 16 GB T4 or 24 GB L4 GPU (`0.50 + 0.35 = 0.85` total VRAM allocation):

| Tier | Model | Port | Key vLLM Flags & Rationale |
| :--- | :--- | :--- | :--- |
| `trusted` | `Qwen/Qwen2.5-3B-Instruct` | `8001` | `--dtype half --gpu-memory-utilization 0.50 --max-model-len 4096 --max-num-seqs 16 --enable-auto-tool-choice --tool-call-parser hermes` — Strong structured-output and Hermes-style tool-calling support for Billing & Plans agents while reserving 50% VRAM. |
| `external` | `Qwen/Qwen2.5-1.5B-Instruct` | `8002` | `--dtype half --gpu-memory-utilization 0.35 --max-model-len 4096 --max-num-seqs 16` — Fast, lightweight model for general telecom FAQs with zero tool-calling or customer-data access. |

### Deployment Options for vLLM Serving

1. **Persistent GCP GPU VM (`gcp/docker-compose.vllm.yml` + `gcp/Caddyfile`):**
   - Runs `vllm-trusted` and `vllm-external` bound to localhost behind Caddy automatic TLS (`443`) with Bearer header enforcement and vLLM `--api-key` validation.
2. **Colab / Kaggle Backup (`notebooks/vllm_colab_kaggle_setup.ipynb`):**
   - Launches both vLLM servers on a free T4/L4 GPU and exposes HTTPS endpoints via `cloudflared` quick tunnels, printing ready-to-paste `.env` values.
3. **LiteLLM Proxy (`config/litellm_config.yaml`):**
   - Maps `telconova-trusted` $\rightarrow$ `TRUSTED_VLLM_URL` and `telconova-external` $\rightarrow$ `EXTERNAL_VLLM_URL`.
   - Sets `num_retries: 0` and `fallbacks: []` so `trusted` outages never silently fail over to `external`.
   - Enables `callbacks: ["langfuse_otel"]` (`LITELLM_OTEL_V2=true`) for OpenTelemetry trace export to Langfuse.

---

## Architecture Overview

- **Multi-DB PostgreSQL (`db/init.sql`):** Isolates application state (`telconova`), LiteLLM proxy metadata (`litellm`), and Langfuse tracing (`langfuse`) into three dedicated databases.
- **Dual-Tier Serving (upcoming in Phase 2–3):**
  - `trusted` tier (`Qwen/Qwen2.5-3B-Instruct`): Handles authenticated customer data, tool calls, and PII-redacted payloads.
  - `external` tier (`Qwen/Qwen2.5-1.5B-Instruct`): Handles sanitized general telecom inquiries only; never receives customer data or tool outputs, and never acts as a fallback for `trusted`.
- **Policy & Guardrail Gateway (`gateway:8000`, Phase 3):** Bearer auth, salary-inquiry blocks, input/output PII masking (`[PHONE]`, `[IBAN]`, `[CARD]`), fail-closed routing, and Prometheus metrics.
- **Orchestrator (`orchestrator:8080`, Phase 4):** Intent classification state graph routing between Billing, Plans & Limits, General Telco, and Off-Topic handlers with session-locked SQL tools.
- **Streamlit UI (`ui:8501`, Phase 5):** Interactive customer assistant with per-message governance debug inspector.

---

## Database Schema (`db/init.sql`)

`db/init.sql` creates three isolated databases (`telconova`, `litellm`, `langfuse`) and initializes four tables inside `telconova`:

| Table | Purpose | Key Columns |
| :--- | :--- | :--- |
| `customers` | Customer profile & loyalty tier | `customer_id`, `full_name`, `tier`, `loyalty_discount_pct`, `email` |
| `customer_accounts` | Wallet balance & credit exposure | `customer_id`, `wallet_balance`, `credit_limit`, `credit_used`, `currency` |
| `bills` | Monthly billing statements | `bill_id`, `customer_id`, `billing_period`, `amount_due`, `status`, `due_date`, `plan_name` |
| `plan_catalog` | Base plans & overage pricing | `plan_id`, `plan_name`, `monthly_base_price`, `included_data_gb`, `included_intl_minutes`, `extra_gb_rate`, `extra_intl_min_rate`, `eligible_tier` |

### Seeded Demo Customers

| Customer ID | Name | Tier | Loyalty Discount | Bill Status & Amount | Due Date | Wallet Balance | Credit Limit / Used |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `CUST-101` | Nadia Mansour | Postpaid Gold | 10% | `UNPAID` — \$68.50 | 2026-12-20 | \$15.00 | \$500.00 / \$68.50 |
| `CUST-102` | Tariq Al-Harbi | Enterprise VIP | 15% | `PAID` — \$142.00 | 2026-12-25 | \$0.00 | \$1,500.00 / \$0.00 |
| `CUST-103` | Sara El-Sayed | Prepaid Flex | 0% | `OVERDUE` — \$24.00 | 2026-12-10 | \$4.25 | \$100.00 / \$24.00 |

---

## Quick Start (Environment Setup)

1. Copy the environment template:
   ```bash
   cp .env.example .env
   ```
2. Update `.env` with your credentials and vLLM endpoints (`TRUSTED_VLLM_URL`, `EXTERNAL_VLLM_URL`, keys, and database passwords). Never commit `.env`.
3. Available `Makefile` targets (full Docker stack wired in Phases 6–7):
   - `make up` — Start the full Docker Compose stack
   - `make down` — Stop and remove containers
   - `make logs` — Tail service logs
   - `make test-leaks` — Run the R7 automated leak & isolation suite against the fault-injectable vLLM stub
   - `make test-live` — Run end-to-end live smoke tests
   - `make demo-traffic` — Send sample queries to populate metrics and traces
