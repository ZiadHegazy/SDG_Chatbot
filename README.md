# TelcoNova AI Gateway

**TelcoNova AI Gateway** is a governed, multi-tier LLMOps platform for a telecommunications customer support assistant. It enforces zero-PII logging hygiene, deterministic fail-closed tier routing (`trusted` vs. `external`), session-locked PostgreSQL tool execution, and full observability via Prometheus, pre-provisioned Grafana, and Langfuse.

---

## Architecture

```mermaid
flowchart LR
    UI["Streamlit UI :8501"] --> Orch["Orchestrator :8080"]
    Orch -->|"Session-Locked SQL"| PG[("PostgreSQL :5432\ntelconova | litellm | langfuse")]
    Orch -->|"POST /v1/chat/completions\n+ X-Has-Customer-Data"| GW["Policy Gateway :8000"]
    GW -->|"Guardrails & Fail-Closed Router"| LLLM["LiteLLM Proxy :4000"]
    LLLM -->|"telconova-trusted"| VT["vLLM Trusted :8001\nQwen2.5-3B-Instruct"]
    LLLM -->|"telconova-external\n(clean general only)"| VE["vLLM External :8002\nQwen2.5-1.5B-Instruct"]
    GW -->|"/metrics"| Prom["Prometheus :9090"]
    Prom --> Graf["Grafana :3001"]
    LLLM -->|"langfuse_otel"| LF["Langfuse :3000"]
```

---

## Clean-Machine Setup (< 15 Minutes)

### Prerequisites
- Docker Engine & Docker Compose v2 (`docker compose version`)
- `make` (optional; equivalent `docker compose` commands are provided below)
- One of the dual-vLLM backends below (or run `make test-leaks` with zero GPU)

### Step 1: Configure Environment
```bash
cp .env.example .env
```
Edit `.env` if you want to customize database/Langfuse/Grafana passwords. Never commit `.env`.

### Step 2: Launch Dual-vLLM on Kaggle (Primary Setup) & Paste Cloudflare URLs

1. Open [notebooks/vllm_colab_kaggle_setup.ipynb](notebooks/vllm_colab_kaggle_setup.ipynb) in Kaggle (GPU **T4 x2** or **T4 / P100**) and run all cells—or run your two `vllm serve` commands + `cloudflared` tunnels on ports `8001` (`Qwen/Qwen2.5-3B-Instruct`) and `8002` (`Qwen/Qwen2.5-1.5B-Instruct`).
2. Whenever Kaggle starts (or restarts after timing out), refresh LiteLLM in **one step** using [scripts/set_kaggle_urls.py](scripts/set_kaggle_urls.py):

```bash
# Interactive prompt (just paste both Cloudflare URLs; /v1 is added automatically):
python scripts/set_kaggle_urls.py
# Or via Makefile:
make update-urls

# Or copy-paste the 1-liner printed by the Kaggle notebook:
python scripts/set_kaggle_urls.py --trusted https://xxxx.trycloudflare.com --external https://yyyy.trycloudflare.com
```

What `scripts/set_kaggle_urls.py` does automatically:
- Normalizes both URLs (strips trailing `/` and appends `/v1` if omitted).
- Writes `TRUSTED_VLLM_URL` and `EXTERNAL_VLLM_URL` to the top of `.env` (creating `.env` from `.env.example` if missing).
- Probes `<url>/v1/models` on both tunnels to verify connectivity.
- Recreates **only** the `litellm` container (`docker compose up -d --no-deps --force-recreate litellm`), so Postgres, Langfuse, Gateway, Orchestrator, UI, Prometheus, and Grafana stay running without interruption. (`store_model_in_db: false` in [config/litellm_config.yaml](config/litellm_config.yaml) ensures LiteLLM never caches stale tunnel URLs in Postgres.)

> **Alternative Backends:**
> - **Local NVIDIA GPU:** Set `TRUSTED_VLLM_URL=http://vllm-trusted:8001/v1` and `EXTERNAL_VLLM_URL=http://vllm-external:8002/v1` in `.env`, then run `docker compose --profile local-gpu up -d --build`.
> - **Persistent VM (Optional):** See [gcp/docker-compose.vllm.yml](gcp/docker-compose.vllm.yml) and [gcp/Caddyfile](gcp/Caddyfile).

### Step 3: Launch the Core Platform
```bash
make up
# or: docker compose up -d --build
```

| Service | URL | Purpose |
| :--- | :--- | :--- |
| **Streamlit UI** | http://localhost:8501 | Customer assistant + Governance Inspector |
| **Orchestrator API** | http://localhost:8080/health | Intent state-graph & session-locked tools |
| **Policy Gateway** | http://localhost:8000/health | OpenAI-compatible proxy, guardrails, `/metrics` |
| **LiteLLM Proxy** | http://localhost:4000 | Model routing & `langfuse_otel` tracing |
| **Grafana** | http://localhost:3001 | Pre-provisioned `TelcoNova AI Gateway Overview` |
| **Prometheus** | http://localhost:9090 | Scrapes `gateway:8000/metrics` |
| **Langfuse** | http://localhost:3000 | Headless-bootstrapped OTEL trace viewer |

Generate sample traffic for Grafana & Langfuse:
```bash
make demo-traffic
```

---

## Automated Verification (`R7` Leak Suite & Live Smoke Tests)

### 1. R7 Automated Leak, Fault-Injection & Log-Hygiene Suite (No GPU Required)
Runs a recording, 503-fault-injecting dual-vLLM server (`tests/conftest.py`) behind real PostgreSQL, LiteLLM, Gateway, and Orchestrator containers:
```bash
make test-leaks
# or:
docker compose -f docker-compose.yml -f docker-compose.test.yml up -d --build vllm-mock postgres litellm gateway orchestrator
docker compose -f docker-compose.yml -f docker-compose.test.yml run --rm test-runner pytest tests/test_guardrails.py tests/test_orchestrator.py tests/test_leaks.py -v
docker compose -f docker-compose.yml -f docker-compose.test.yml down -v
```

Verified `23/23` tests passing across:
- `tests/test_guardrails.py` (14 tests): Luhn card checksum, IBAN/phone/card masking, salary refusal, zero-PII JSON logger scrubbing, routing rules, fail-closed `503`, and Prometheus metrics export.
- `tests/test_orchestrator.py` (4 tests): Tool schemas never accept `customer_id`, `SessionLockedToolExecutor` ignores injected `customer_id`, classifier JSON repair + keyword fallback, state-graph routing.
- `tests/test_leaks.py` (5 R7 E2E tests): Input PII masked before reaching any model; customer/tool data never hits `external` even under `trusted` HTTP `503`; salary blocks execute `0` LLM calls; cross-customer prompt injection stays locked to `CUST-101`; output PII is masked before reaching the user and `gateway`/`orchestrator` JSONL logs contain zero raw PII or prompt text.

### 2. Live End-to-End Smoke Tests (With Deployed vLLM)
```bash
make test-live
```

---

## Model Choices & vLLM Flag Justification

Both tiers run open-weight Qwen2.5 Instruct models ($\le 3\text{B}$ params) co-located within `0.50 + 0.35 = 0.85` VRAM on a single 16 GB T4 or 24 GB L4 GPU:

| Tier | Model | Port | vLLM Flags & Rationale |
| :--- | :--- | :--- | :--- |
| `trusted` | `Qwen/Qwen2.5-3B-Instruct` | `8001` | `--dtype half --gpu-memory-utilization 0.50 --max-model-len 4096 --max-num-seqs 16 --enable-auto-tool-choice --tool-call-parser hermes` — Accurate Hermes tool calling & JSON classification for Billing and Plans agents. |
| `external` | `Qwen/Qwen2.5-1.5B-Instruct` | `8002` | `--dtype half --gpu-memory-utilization 0.35 --max-model-len 4096 --max-num-seqs 16` — Low-latency general telecom Q&A with zero customer data or tool access. |

---

## Database Schema (`db/init.sql`)

Initializes three isolated databases (`telconova`, `litellm`, `langfuse`) and seeds `telconova` (`customers`, `customer_accounts`, `bills`, `plan_catalog`):

| Customer ID | Name | Tier | Loyalty Discount | Bill Status & Amount | Due Date | Wallet Balance | Credit Limit / Used |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `CUST-101` | Nadia Mansour | Postpaid Gold | 10% | `UNPAID` — \$68.50 | 2026-12-20 | \$15.00 | \$500.00 / \$68.50 |
| `CUST-102` | Tariq Al-Harbi | Enterprise VIP | 15% | `PAID` — \$142.00 | 2026-12-25 | \$0.00 | \$1,500.00 / \$0.00 |
| `CUST-103` | Sara El-Sayed | Prepaid Flex | 0% | `OVERDUE` — \$24.00 | 2026-12-10 | \$4.25 | \$100.00 / \$24.00 |

---

## Architectural Assumptions, Capabilities & Known Limits

### What Works Out of the Box
- Deterministic fail-closed routing (`trusted` outage $\rightarrow$ `HTTP 503`, zero `external` fallback).
- Ingress and egress regex + Luhn redaction (`[PHONE]`, `[IBAN]`, `[CARD]`).
- Zero-PII JSON logging (`ZeroPiiJsonFormatter` with `contextvars` `request_id`).
- Session-locked PostgreSQL tool execution immune to prompt-injected `customer_id` overrides.
- Pre-provisioned Grafana dashboard, Prometheus scraping, and headless Langfuse OTEL tracing.

### Assumptions & Current Limits
- **Non-streaming gateway responses:** `gateway:8000` sets `stream=False` when calling LiteLLM so full output PII redaction runs reliably before any token reaches the client (streaming SSE chunk-boundary redaction is left for future expansion).
- **Demo session auth:** The Streamlit UI selects `customer_id` directly for demonstration; production deployments should derive `customer_id` from a verified JWT/OAuth2 session token at the edge.
- **Regex/Luhn guardrails:** Rule-based PII detection guarantees deterministic sub-millisecond latency without external NER model dependencies, though free-form names or addresses outside phone/IBAN/card patterns are handled via tier isolation rather than NER masking.
