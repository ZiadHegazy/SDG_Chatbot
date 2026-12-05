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
    VT -->|"HTTPS /metrics (file_sd_configs)"| Prom
    VE -->|"HTTPS /metrics (file_sd_configs)"| Prom
    Prom --> Graf["Grafana :3001"]
    GW -->|"PII-Scrubbed Traces\n(/api/public/ingestion)"| LF["Langfuse :3000"]
```

### Why Two Gateways? (`gateway:8000` Policy Plane vs. `litellm:4000` Model Abstraction Plane)

Separating the **Policy Gateway (`:8000`)** from **LiteLLM Proxy (`:4000`)** decouples **security and compliance policy** from **LLM provider abstraction**. LiteLLM's `config.yaml` is built to route requests based on a static `model` string (`telconova-trusted` vs. `telconova-external`) and manage upstream credentials, timeouts, and retries—it cannot natively inspect custom HTTP headers, scan `tool` role payloads, run Luhn card checksums, or guarantee zero-PII structured logging purely through YAML.

Implementing TelcoNova's guardrails inside a single LiteLLM container would require mounting custom Python `CustomLogger` and `async_pre_call_hook` plugins into LiteLLM, introducing tighter coupling and harder debugging than a clean two-service split.

| Requirement | Pure LiteLLM (`config.yaml` Only) | Policy Gateway (`:8000`) + LiteLLM (`:4000`) |
| :--- | :--- | :--- |
| **Content & Header Routing** | Routes only by `model` name in JSON body; ignores `X-Has-Customer-Data` headers or `tool` message history without custom Python hooks. | Inspects `X-Has-Customer-Data`, `tool` messages, and input PII flags dynamically, upgrading `telconova-auto` / `telconova-general` to `trusted` deterministically. |
| **Luhn Card & Salary Block** | Built-in regex/Presidio guardrails lack custom Luhn checksum validation and domain-specific pre-LLM salary refusal responses. | Executes Luhn-validated `[CARD]`, `[IBAN]`, and `[PHONE]` masking plus pre-LLM salary refusal (`0` model calls) on both ingress and egress. |
| **Zero-PII Log Hygiene** | LiteLLM's default debug logs and Postgres spend tables risk persisting raw prompts if a pre-call hook throws an exception. | `ZeroPiiJsonFormatter` scrubs all stdout/JSONL logs at the formatter level, and LiteLLM only ever receives already-masked text. |
| **Fail-Closed Guarantee** | Misconfigured `fallbacks` or cached DB model state can accidentally spill traffic across tiers during an outage. | Enforces an explicit Python invariant (`trusted` failure $\rightarrow$ immediate `HTTP 503`, zero `external` fallback) with `store_model_in_db: false`. |
| **Custom Governance Metrics** | Exposes generic LiteLLM proxy metrics rather than domain-specific routing reasons and guardrail rule breakdowns. | Exports exact low-cardinality metrics (`telconova_routing_decisions_total{tier, reason}`, `telconova_guardrail_events_total{event_type, action, direction}`). |

#### Five Architectural Reasons This Split Wins in Production

1. **Dynamic Tier Upgrade After Guardrail Inspection:** When a user sends a `telconova-auto` or `telconova-general` request containing a phone number or IBAN, the request is masked *first* and then re-routed from `external` to `trusted` cleanly in FastAPI ([gateway/routing.py](services/api/gateway/routing.py)) rather than fighting LiteLLM's internal router lifecycle.
2. **Defense-in-Depth Against PII Leakage:** Because `gateway:8000` masks `[PHONE]`, `[IBAN]`, and `[CARD]` *before* forwarding the payload to `litellm:4000`, raw customer PII never enters LiteLLM's internal request state, error tracebacks, or Langfuse trace ingestion ([gateway/langfuse_client.py](services/api/gateway/langfuse_client.py)).
3. **Independent Blast Radius & Hot-Reloading:** During Kaggle session restarts, `scripts/set_kaggle_urls.py` recreates **only** `litellm:4000` (`docker compose up -d --no-deps --force-recreate litellm`), leaving `gateway:8000`, its active Prometheus counters, and client connections uninterrupted.
4. **Clean Unit & Fault-Injection Testing (`R7`):** Testing Luhn validation, salary blocks, and `HTTP 503` fail-closed behavior directly against `gateway:8000` verifies compliance invariants in milliseconds without mocking LiteLLM internals.
5. **Proxy Vendor Independence:** Keeping governance in FastAPI means TelcoNova can later swap LiteLLM for another proxy or direct vLLM endpoints without rewriting any guardrail or audit rule.

> **Trade-off Summary:** The split adds ~1–2 ms of localhost hop latency and one lightweight container in exchange for deterministic fail-closed residency enforcement, zero-PII isolation, and clean separation between security policy and model serving.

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

### Default Local Credentials Summary

| Service | Username / Identity | Default Password / Key (`.env`) |
| :--- | :--- | :--- |
| **PostgreSQL (`telconova`, `litellm`, `langfuse`)** | `telconova` | `telconova_db` |
| **Grafana (`http://localhost:3001`)** | `admin` | `grafana_pass` |
| **Langfuse (`http://localhost:3000`)** | `admin@telconova.local` | `langfuse_pass` |
| **Langfuse Project API Keys** | `telconova-gateway` | `pk-lf-telconova-gateway` / `sk-lf-telconova-gateway` |
| **LiteLLM Proxy (`http://localhost:4000`)** | Master Key | `sk-telconova-litellm-master` |
| **Gateway (`http://localhost:8000`)** | `streamlit-ui` / `eval-client` | `tn-ui-client-key` / `tn-eval-client-key` |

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
- Extracts the bare tunnel hostnames and writes `monitoring/prometheus/targets/vllm_kaggle.json` so Prometheus hot-reloads the new HTTPS scrape targets via `file_sd_configs` within 5 seconds (no Prometheus restart required).
- Probes `<url>/v1/models` on both tunnels to verify connectivity.
- Recreates **only** the `litellm` container (`docker compose up -d --no-deps --force-recreate litellm`), so Postgres, Langfuse, Gateway, Orchestrator, UI, Prometheus, and Grafana stay running without interruption. (`store_model_in_db: false` in [config/litellm_config.yaml](config/litellm_config.yaml) ensures LiteLLM never caches stale tunnel URLs in Postgres.)

> **Alternative Backend (Local NVIDIA GPU):** Set `TRUSTED_VLLM_URL=http://vllm-trusted:8001/v1` and `EXTERNAL_VLLM_URL=http://vllm-external:8002/v1` in `.env`, then run `docker compose --profile local-gpu up -d --build`.

### Step 3: Launch the Core Platform
```bash
make up
# or: docker compose up -d --build
```

| Service | URL | Purpose |
| :--- | :--- | :--- |
| **Streamlit UI** | http://localhost:8501 | Customer assistant + Governance Inspector |
| **Orchestrator API** | http://localhost:8080/health | Intent state-graph & session-locked tools |
| **Policy Gateway** | http://localhost:8000/health | OpenAI-compatible proxy, guardrails, `/metrics`, Langfuse trace emitter |
| **LiteLLM Proxy** | http://localhost:4000 | Model routing to Kaggle vLLM tunnels |
| **Grafana** | http://localhost:3001 | Pre-provisioned `TelcoNova AI Gateway Overview` |
| **Prometheus** | http://localhost:9090 | Scrapes `gateway:8000/metrics` and Kaggle vLLM tunnels (`file_sd_configs`) |
| **Langfuse** | http://localhost:3000 | Headless-bootstrapped LLM trace viewer |

Generate sample traffic for Grafana & Langfuse:
```bash
make demo-traffic
```

---

## Observability: Opening Grafana Dashboards & Langfuse Traces

Before inspecting metrics or traces, generate at least a few requests (either via the Streamlit UI at http://localhost:8501 or `make demo-traffic`).

### 1. Grafana (Metrics & Latency Dashboards)

1. **Open Grafana:** Go to **http://localhost:3001** in your browser.
2. **Sign in** using `GRAFANA_ADMIN_USER` and `GRAFANA_ADMIN_PASSWORD` from your `.env` (defaults from `.env.example`):
   - **Username:** `admin`
   - **Password:** `grafana_pass`
3. **Open the Pre-Provisioned Dashboard:**
   - In the left sidebar, click **Dashboards** (grid icon).
   - Expand the **TelcoNova** folder and click **TelcoNova AI Gateway Overview**.
4. **What You Will See (auto-refreshing every 10s):**
   - **Gateway Governance & Proxy Panels (`gateway:8000/metrics`):**
     - *Gateway: Requests by Model Alias & Tier (req/s)* (`telconova_llm_requests_total`)
     - *Gateway: Tokens Consumed by Tier & Type (tok/s)* (`telconova_llm_tokens_total`)
     - *Gateway: Routing Decisions by Tier & Reason* (`telconova_routing_decisions_total`)
     - *Gateway: Guardrail Redactions & Blocks* (`telconova_guardrail_events_total`)
     - *Gateway: End-to-End Proxy Latency p50 & p95 (s)* (`telconova_llm_latency_seconds_bucket`)
     - *Gateway: Upstream Response Time (Headers) p50 & p95 (s)* (`telconova_llm_ttft_seconds_bucket` — non-streaming proxy header wait; use the vLLM panel below for true GPU TTFT)
     - *Gateway: Errors by Tier & Type* (`telconova_gateway_errors_total`)
   - **Kaggle GPU & vLLM Engine Telemetry Row (vLLM V1 Metrics):**
     - *KV-Cache Utilization (%)* (`vllm:kv_cache_usage_perc` with `0.75` warning / `0.90` critical thresholds)
     - *vLLM Active vs. Queued Requests* (`vllm:num_requests_running`, `vllm:num_requests_waiting`)
     - *vLLM Engine TTFT p50 & p95 (s)* (`vllm:time_to_first_token_seconds_bucket`)
     - *Inter-Token Latency / ITL p50 & p95 (s)* (`vllm:inter_token_latency_seconds_bucket`)
     - *vLLM End-to-End Request Latency p95 (s)* (`vllm:e2e_request_latency_seconds_bucket`)
     - *Request Phase Breakdown p95: Queue vs. Prefill vs. Decode (s)* (`vllm:request_queue_time_seconds_bucket`, `vllm:request_prefill_time_seconds_bucket`, `vllm:request_decode_time_seconds_bucket`)
     - *GPU Token Throughput: Prompt vs. Generation (tok/s)* (`vllm:prompt_tokens_total`, `vllm:generation_tokens_total`)
     - *Prefix Cache Hit Ratio (%) & Request Outcomes* (`vllm:prefix_cache_hits_total` / `vllm:prefix_cache_queries_total`, `vllm:request_success_total`)
5. **Tip:** If a panel shows *"No data"*, widen the top-right time picker (e.g., **Last 15 minutes** or **Last 1 hour**) and verify `http://localhost:9090/targets` shows both `telconova-gateway` and `kaggle-vllm` (`trusted` & `external`) as `UP`.

### 2. Langfuse (Per-Request Traces & Generations)

1. **Open Langfuse:** Go to **http://localhost:3000** in your browser.
2. **Sign in** using `LANGFUSE_INIT_USER_EMAIL` and `LANGFUSE_INIT_USER_PASSWORD` from your `.env` (defaults from `.env.example`):
   - **Email:** `admin@telconova.local`
   - **Password:** `langfuse_pass`
3. **Select the Project:**
   - Click on the **TelcoNova** organization / **TelcoNova AI Gateway** project (pre-created automatically via `LANGFUSE_INIT_*`).
4. **View Traces:**
   - In the left sidebar, click **Tracing** $\rightarrow$ **Traces** (or **Generations**).
   - Each chat turn sent through `gateway:8000` appears with:
     - **Trace ID** equal to the `X-Request-ID` shown in the Streamlit **Governance Inspector** (you can paste any `request_id` into the Langfuse search bar to jump straight to that request).
     - **Tags & Metadata:** `tier` (`trusted`, `external`, `blocked`), `routing_reason`, `guardrail_actions`, `client_id`, and `model_alias`.
     - **Input / Output & Tokens:** Strictly PII-scrubbed messages (`[PHONE]`, `[IBAN]`, `[CARD]`) and token counts (`prompt_tokens`, `completion_tokens`, `total_tokens`).

### 3. Concrete Steps to Trace a Failed Request (`request_id`) Across Containers

When the Streamlit UI shows an error (e.g. `Fail-Closed / Error (503)`) or you want to diagnose why a specific request failed:

1. **Quick In-UI Inspection (`Debug Logs` Sidebar Page):**
   - Open **http://localhost:8501** and click **Debug Logs** in the top-left sidebar navigation.
   - Select the request from **Recent Session Requests** or paste any `request_id` into **Search Request ID** to see the chronological `gateway` and `orchestrator` Zero-PII JSON events (`routing`, `redacted`, `fail_closed`, `status_code`, `error_type`).
2. **Trace `gateway` and `orchestrator` logs via CLI:**
   - Copy the `request_id` from the UI error banner (e.g. `request_id=51aea4ba-8ed8-4ef9-87ec-40ee34d5b9a7`) or from the message's **Governance Inspector**.
   - **Windows PowerShell:**
     ```powershell
     docker compose logs gateway orchestrator | Select-String "<request_id>"
     ```
   - **Linux / macOS / Git Bash:**
     ```bash
     docker compose logs gateway orchestrator | grep "<request_id>"
     ```
   - Inspect the JSON log fields returned:
     - `event_type: "routing"` $\rightarrow$ confirms which `tier` (`trusted` / `external`) and `reason` were chosen.
     - `action: "redacted"` $\rightarrow$ confirms which PII type (`phone` / `iban` / `card`) was masked.
     - `action: "fail_closed"` $\rightarrow$ shows `status_code` (`502`, `503`, `429`) or `error_type` (`ConnectError`, `TimeoutException`).
3. **Check `litellm` logs for the upstream root cause:**
   ```bash
   docker compose logs --tail=80 litellm
   ```
   - `BadGatewayError` / `HTTP 502` or `530`: Your Kaggle `vllm serve` or Cloudflare tunnel went down mid-request or expired.
   - `AuthenticationError` / `HTTP 401`: `VLLM_TRUSTED_KEY` or `VLLM_EXTERNAL_KEY` in `.env` does not match the `--api-key` passed to `vllm serve` on Kaggle.
   - `Timeout`: Upstream took longer than `120s`.
   - `ConnectError` on `http://litellm:4000`: `telconova-litellm` was still booting (`docker ps` shows `health: starting`).
4. **Check supporting containers if `orchestrator` or `ui` failed before reaching LiteLLM:**
   ```bash
   docker compose logs --tail=50 postgres ui
   ```
   - `postgres`: Connection or credential mismatch (`telconova_db`).
   - `ui`: Timeout reaching `orchestrator:8080`.
5. **Verify Kaggle Cloudflare tunnels directly:**
   ```bash
   python scripts/set_kaggle_urls.py
   ```
   Or curl `<URL>/v1/models` with `Authorization: Bearer <VLLM_*_KEY>` to confirm both tunnels return `200 OK`.
6. **If the request returned `HTTP 200` (bad/wrong answer instead of an error):**
   - Container logs omit prompt/completion text by design (Zero-PII hygiene). Open **Langfuse** (`http://localhost:3000`) $\rightarrow$ **Tracing $\rightarrow$ Traces**, paste `<request_id>` into the search bar, and inspect the exact scrubbed messages, tool outputs, and model reply.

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
- Pre-provisioned Grafana dashboard, Prometheus scraping (Gateway + Kaggle vLLM `file_sd_configs`), and headless Langfuse v2 trace ingestion.

### Assumptions & Current Limits
- **Non-streaming gateway responses:** `gateway:8000` sets `stream=False` when calling LiteLLM so full output PII redaction runs reliably before any token reaches the client (streaming SSE chunk-boundary redaction is left for future expansion).
- **Demo session auth:** The Streamlit UI selects `customer_id` directly for demonstration; production deployments should derive `customer_id` from a verified JWT/OAuth2 session token at the edge.
- **Regex/Luhn guardrails:** Rule-based PII detection guarantees deterministic sub-millisecond latency without external NER model dependencies, though free-form names or addresses outside phone/IBAN/card patterns are handled via tier isolation rather than NER masking.
