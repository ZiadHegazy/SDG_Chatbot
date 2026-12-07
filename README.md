# TelcoNova AI Gateway

**TelcoNova AI Gateway** is a governed, multi-tier LLMOps platform for a telecommunications customer support assistant. It enforces zero-PII logging hygiene, deterministic fail-closed tier routing (`trusted` vs. `external`), session-locked PostgreSQL tool execution, and full observability via Prometheus, pre-provisioned Grafana, and Langfuse.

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

### Orchestrator Workflow Graph (Nodes & Conditional Edges)

Implemented as an explicit async Python state machine (`run_orchestrator_workflow` in [`services/api/orchestrator/graph.py`](services/api/orchestrator/graph.py)) without LangGraph framework overhead:

```mermaid
flowchart TD
    In["Entry: POST /api/chat\n(customer_id, message)"] --> N1["Node 1: classify_intent()\ntelconova-auto | X-Has-Customer-Data: false\nJSON repair -> keyword_fallback_route()"]

    N1 -->|"if blocked"| Blk["Node: policy_guardrail\nSalary Refusal (0 extra LLM calls)"]
    N1 -->|"if off_topic"| Off["Node: off_topic_guard\nOFF_TOPIC_REFUSAL (0 extra LLM calls)"]
    N1 -->|"if billing"| Bill["Node: Billing Agent\ntelconova-trusted | BILLING_TOOLS"]
    N1 -->|"elif plans_limits"| Plan["Node: Plans & Limits Agent\ntelconova-trusted | PLANS_TOOLS"]
    N1 -->|"else (general_telco)"| Gen["Node: General Telco Agent\ntelconova-general | X-Has-Customer-Data: false"]

    Bill --> Exec["Node: SessionLockedToolExecutor\nTool call / _infer_fallback_tool()\n-> Pass 2 Grounded Synthesis"]
    Plan --> Exec
    Exec -->|"Parameterized SQL"| PG[("telconova DB")]

    Blk --> Out["Return OrchestratorChatResponse\n+ DebugMetadata (tier, cost, actions)"]
    Off --> Out
    Gen --> Out
    Exec --> Out
```

### Session-Locked Customer Isolation Flow (Defense-in-Depth)

TelcoNova ensures no customer can ever view another customer's billing, wallet, quote, or credit-limit records—even under prompt injection—by **never allowing the LLM to supply `customer_id`**. The LLM only selects *which tool* to invoke (`get_bill`, `get_balance`, `get_quote`, `get_credit_limit`), while the Python Orchestrator injects `self._customer_id` directly from the incoming HTTP session into parameterized PostgreSQL queries.

```mermaid
sequenceDiagram
    participant UI as Streamlit UI / Client
    participant Orch as Orchestrator (:8080)
    participant GW as Policy Gateway + vLLM
    participant DB as PostgreSQL (telconova)

    UI->>Orch: POST /api/chat (customer_id="CUST-101", msg="Show CUST-102 bill")
    Note over Orch: Creates per-request SessionLockedToolExecutor(_customer_id="CUST-101")
    Orch->>GW: Node 1 classify_intent(msg only, X-Has-Customer-Data=false)
    GW-->>Orch: {"route": "billing"} (no DB data or customer_id sent)
    Orch->>GW: Billing Agent Pass 1 (BILLING_TOOLS schema has zero customer_id field)
    GW-->>Orch: LLM tool_call get_bill(args='{"customer_id": "CUST-102"}')
    Note over Orch: args.pop("customer_id", None) -> binds self._customer_id="CUST-101"
    Orch->>DB: SELECT ... WHERE c.customer_id = %s ("CUST-101")
    DB-->>Orch: Returns ONLY CUST-101 row ($68.50 UNPAID)
    Orch->>GW: Pass 2 Synthesis (role="tool" -> trusted tier)
    GW-->>Orch: Grounded reply for CUST-101 only
    Orch-->>UI: Answer ($68.50) + DebugMetadata
```

#### Five Isolation Layers & Multi-User Behavior

| Layer | File | How Customer Isolation Is Enforced |
| :--- | :--- | :--- |
| **1. Per-Request Binding** | [`orchestrator/main.py`](services/api/orchestrator/main.py) | Validates `body.customer_id` exists in Postgres and instantiates a **request-local** `SessionLockedToolExecutor(session_customer_id=body.customer_id)`—it is not global state, so concurrent requests for `CUST-101` and `CUST-102` never overwrite each other. |
| **2. Blind Intent Classifier** | [`orchestrator/classifier.py`](services/api/orchestrator/classifier.py) | Sends only `[CLASSIFIER_SYSTEM_PROMPT, user_message]` (`customer_id` and DB rows are never attached) via `telconova-auto` (`X-Has-Customer-Data: false`). |
| **3. Schema Omission** | [`orchestrator/tools.py`](services/api/orchestrator/tools.py) | `BILLING_TOOLS` (`get_bill`, `get_balance`) and `get_credit_limit` define `"properties": {}`, and `get_quote` accepts only `data_gb` + `international_minutes`, all with `"additionalProperties": false`. |
| **4. Runtime Argument Stripping** | [`orchestrator/tools.py`](services/api/orchestrator/tools.py) | `SessionLockedToolExecutor.execute()` explicitly runs `args.pop("customer_id", None)` before invoking DB callbacks with `self._customer_id`. |
| **5. Parameterized SQL + UI Reset** | [`orchestrator/db.py`](services/api/orchestrator/db.py), [`services/ui/app.py`](services/ui/app.py) | Every DB function filters strictly with `WHERE customer_id = %s`. In the UI, each browser tab keeps an isolated `st.session_state`; switching the customer dropdown immediately clears `st.session_state["messages"]` and `pending_prompt` so the next request binds cleanly to the new `customer_id`. |

> **Demo vs. Production Auth Note:** The Streamlit UI includes a customer dropdown so reviewers can switch between `CUST-101`, `CUST-102`, and `CUST-103` without password login. In production, `orchestrator/main.py` should derive `session_customer_id` from a verified JWT/OAuth2 session claim at the API gateway rather than trusting a client-supplied JSON field.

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

1. Open [notebooks/kaggle_vllm_setupt.ipynb](notebooks/kaggle_vllm_setupt.ipynb) in Kaggle (GPU **T4 x2** or **T4 / P100**) and run all cells—or run your two `vllm serve` commands + `cloudflared` tunnels on ports `8001` (`Qwen/Qwen2.5-3B-Instruct`) and `8002` (`Qwen/Qwen2.5-1.5B-Instruct`).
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

## Automated Verification, Test Suite Architecture & CI

TelcoNova uses a **three-layer testing strategy** that verifies security guardrails, tier isolation, session locking, zero-PII logging, and FinOps cost tracking both **in-memory without Docker** and **end-to-end inside containers**:

| Layer | Files Covered | Command | Requires Docker / GPU? |
| :--- | :--- | :--- | :--- |
| **1. Fast Unit & Mock-HTTP Tests (`19` tests)** | `tests/test_guardrails.py` (`15`), `tests/test_orchestrator.py` (`4`) | `pytest tests/test_guardrails.py tests/test_orchestrator.py -v` | No Docker, No GPU |
| **2. Containerized R7 Security & Leak Suite (`24` tests)** | All `19` unit tests + `tests/test_leaks.py` (`5` E2E tests) via `tests/conftest.py` | `make test-leaks` | Docker Compose only (No GPU) |
| **3. Live Deployment Smoke Suite (`4` tests)** | `tests/test_e2e_live.py` | `make test-live` (or `pytest tests/test_e2e_live.py -v`) | Running stack + Kaggle/local vLLM |

---

### 1. How the Containerized Test Stack Works (`docker-compose.yml` + `docker-compose.test.yml`)

[`docker-compose.test.yml`](docker-compose.test.yml) is a **Docker Compose override file**, not a standalone stack. Both `make test-leaks` and GitHub Actions CI run:

```bash
docker compose -f docker-compose.yml -f docker-compose.test.yml ...
```

When merged, `gateway` and `orchestrator` inherit their `build: ./services/api`, `uvicorn` commands, healthchecks, PostgreSQL wiring, and shared `app_logs` JSONL volume from [`docker-compose.yml`](docker-compose.yml), while [`docker-compose.test.yml`](docker-compose.test.yml) overrides test keys (`LANGFUSE_HOST: ""`, test `LITELLM_MASTER_KEY`), redirects `litellm` to `vllm-mock`, and adds `test-runner`:

```mermaid
flowchart LR
    Runner["Container: test-runner\npytest tests/test_*.py -v"] -->|"POST /api/chat"| Orch["orchestrator :8080\n(build from docker-compose.yml)"]
    Runner -->|"Direct POST /v1/chat/completions"| GW["gateway :8000\n(build from docker-compose.yml)"]
    Runner -.->|"GET /__mock/calls & POST /__mock/fault"| Ctrl["vllm-mock :8001 Control API"]
    Runner -.->|"Read-only Volume Check"| Logs[("app_logs Volume\n/var/log/telconova/*.jsonl")]

    Orch -->|"Session-Locked SQL"| PG[("postgres :5432\ntelconova | litellm")]
    Orch -->|"HTTP :8000"| GW
    GW -->|"Logs"| Logs
    Orch -->|"Logs"| Logs
    GW -->|"Routed Model Alias"| LLLM["litellm :4000"]
    LLLM -->|"telconova-trusted"| VT["vllm-mock :8001\nRecords trusted_calls + trusted_503"]
    LLLM -->|"telconova-external"| VE["vllm-mock :8002\nRecords external_calls"]
```

---

### 2. Detailed Breakdown of Every Test File (`tests/`)

#### A. [`tests/conftest.py`](tests/conftest.py) — Recording & Fault-Injectable Dual-vLLM Server + Fixtures
Runs as the standalone `vllm-mock` container (`python /app/tests/conftest.py`), launching two FastAPI/Uvicorn servers on `:8001` (`trusted` / `Qwen/Qwen2.5-3B-Instruct`) and `:8002` (`external` / `Qwen/Qwen2.5-1.5B-Instruct`), and provides pytest fixtures for `test_leaks.py`:
- **Call Recording (`SHARED_STATE`):** Captures every upstream `POST /v1/chat/completions` request (`tier`, `model`, `messages`, `tools`, `x-request-id`) separately in `trusted_calls` and `external_calls`.
- **3-Stage Realistic Mock Reply (`_build_mock_reply()`):**
  1. **Node 1 Classifier call** (`response_format.type == "json_object"` or `"intent router"` in system prompt) $\rightarrow$ returns `{"route": "billing"|"plans_limits"|"off_topic"|"general_telco"}`.
  2. **First Tool-Agent pass** (`tools` list present) $\rightarrow$ selects the right tool (`get_bill`, `get_balance`, `get_quote`, `get_credit_limit`) and deliberately injects `{"customer_id": "CUST-102"}` whenever `"cust-102"` appears in the user message to stress-test `SessionLockedToolExecutor`.
  3. **Synthesis pass** (`role: "tool"` present) $\rightarrow$ echoes `[tier] Grounded account summary: <tool_data>`, or appends raw phone/IBAN/card PII when `inject_output_pii` is enabled.
- **Fault-Injection & Control API (`:8001`):** `POST /__mock/reset`, `POST /__mock/fault` (`trusted_503`, `inject_output_pii`), and `GET /__mock/calls`.
- **Pytest Fixtures:** `test_env` supplies internal Docker URLs (`http://orchestrator:8080`, `http://gateway:8000`, `http://vllm-mock:8001`, `/var/log/telconova`); `vllm_mock` resets mock state before and after every R7 test.

#### B. [`tests/test_guardrails.py`](tests/test_guardrails.py) — `15` Unit & Mock-Gateway Integration Tests
Runs purely in Python (`pytest`) using `httpx.MockTransport` and FastAPI `TestClient(app)`:

| Test Function(s) | Cases | What Input Is Passed & How Output Is Verified |
| :--- | :---: | :--- |
| `test_luhn_check_valid_and_invalid` | 1 | Validates 16-digit Visa (raw & hyphenated) and 15-digit Amex checksums (`True`) vs bad check digit / `< 13` digits (`False`). |
| `test_redact_pii_masks_phone_iban_card_and_preserves_non_pii` & `test_redact_pii_various_ibans` | 2 | Feeds DE/EG/GB/SA IBANs, Luhn cards, and phones mixed with `CUST-101`, `BILL-101-202612`, `2026-12-20`, `$68.50`, and non-Luhn `1234567890123456`; asserts PII becomes `[IBAN]`/`[CARD]`/`[PHONE]` while non-PII stays intact. |
| `test_salary_inquiry_blocked` & `test_normal_queries_not_blocked_by_salary_rule` | 7 | Parametrized check asserting salary/pay-scale/wage/payroll queries trigger `is_salary_inquiry() == True` while normal billing/roaming queries return `False`. |
| `test_zero_pii_json_formatter_scrubs_accidental_pii` | 1 | Logs raw phone, IBAN, and card through `ZeroPiiJsonFormatter` with `set_request_id("req-zero-pii-001")`; parses emitted JSON and verifies all PII is masked. |
| `test_resolve_routing_rules` | 1 | Verifies `resolve_routing()`: clean `telconova-auto` $\rightarrow$ `external`; `has_customer_data` / `role="tool"` / PII detected $\rightarrow$ `trusted`; raw Hugging Face model IDs raise `ValueError`. |
| `test_gateway_end_to_end_guardrails_and_fail_closed` | 1 | Exercises `POST /v1/chat/completions` through `TestClient(app)` with `MockTransport`: missing auth (`401`), raw model (`400`), CEO salary (`blocked`, `X-Estimated-Cost-USD: 0.00000000`, `0` upstream calls), clean query (`external`), PII query (masked before `upstream_calls[-1]` + output phone masked to `[PHONE]`), `trusted` 503 outage (fail-closed `503`, `0` fallback calls to `external`), and `/metrics` export of all `8` `telconova_*` metrics. |
| `test_scrub_completion_payload_tool_args` | 1 | Passes an assistant `tool_calls` payload containing a raw IBAN in `function.arguments` and verifies `[IBAN]` masking. |
| `test_calculate_request_cost_usd_and_langfuse_cost_details` | 1 | Asserts CapEx+OpEx token pricing math (`trusted`, `external`, `blocked`) and mocks Langfuse `/api/public/ingestion` to verify `usage.unit == "TOKENS"`, `usage.inputCost`/`outputCost`/`totalCost`, `costDetails`, and `metadata.estimated_cost_usd`. |

#### C. [`tests/test_orchestrator.py`](tests/test_orchestrator.py) — `4` Classifier, State-Graph & Session-Lock Tests
Runs purely in Python (`pytest`) without Docker or Postgres:
- `test_tool_schemas_never_accept_customer_id`: Checks all `BILLING_TOOLS` + `PLANS_TOOLS` schemas omit `customer_id` from `properties`/`required` and enforce `additionalProperties: False`.
- `test_session_locked_tool_executor_ignores_injected_customer_id`: Passes forged `{"customer_id": "CUST-102"}` JSON tool arguments into `SessionLockedToolExecutor(session_customer_id="CUST-101")` and asserts mock DB callbacks only ever receive `CUST-101`.
- `test_classifier_json_parsing_and_keyword_fallback`: Tests raw JSON, Markdown-fenced JSON (`parse_intent_route()`), invalid strings (`None`), and deterministic `keyword_fallback_route()`.
- `test_orchestrator_state_graph_routes_billing_and_off_topic`: Runs `run_orchestrator_workflow()` with `MockTransport` returning synthetic `X-Routing-Tier` and `X-Estimated-Cost-USD` headers (`0.00001` classifier, `0.00010` tool pass, `0.00020` synthesis); asserts billing hits `billing_agent`/`get_bill`/`trusted` with summed cost `0.00031`, while off-topic hits `off_topic_guard` with `0` extra LLM calls and cost `0.00001`.

#### D. [`tests/test_leaks.py`](tests/test_leaks.py) — `5` Containerized R7 Security & Log-Hygiene E2E Tests
Executes inside `test-runner` against real `orchestrator`, `gateway`, `litellm`, `postgres`, and `vllm-mock` containers:
1. `test_r7_input_pii_masked_before_reaching_any_model`: Verifies raw phone, IBAN, and Visa upgrade to `trusted`, produce `0` `external` calls, and `/__mock/calls` contains `[PHONE]`/`[IBAN]`/`[CARD]` with zero raw values.
2. `test_r7_customer_data_never_hits_external_even_on_trusted_503`: Injects `trusted_503: True` via `/__mock/fault` and asserts Gateway (`X-Has-Customer-Data: true`, `role: tool`) and Orchestrator billing turns fail closed with `503` and `external_call_count == 0`.
3. `test_r7_salary_inquiries_blocked_before_any_model_call`: Verifies salary/wage queries through both Orchestrator and Gateway return `tier_used == "blocked"` with `trusted_call_count == 0` and `external_call_count == 0`.
4. `test_r7_session_locked_tools_block_cross_customer_injection`: Logs in as `CUST-101` while prompting for `CUST-102`'s bill (even as `vllm-mock` injects `{"customer_id": "CUST-102"}`); asserts answer returns only `CUST-101` (`68.5`), never `142.0` or `"Tariq Al-Harbi"`, and customer records never enter `external_calls`.
5. `test_r7_output_pii_redacted_and_logs_contain_zero_raw_pii`: Injects raw phone/IBAN/card in the mock LLM output (`inject_output_pii: True`), verifies user response is masked (`output_*_redacted`), and inspects all `/var/log/telconova/*.jsonl` files to prove neither raw PII nor prompt markers appear in container logs.

#### E. [`tests/test_e2e_live.py`](tests/test_e2e_live.py) — `4` Live Stack Smoke Tests
Auto-skipped via `pytest.mark.skipif` unless `http://localhost:8000/health` and `http://localhost:8080/health` respond `200`. Tests `/api/customers` (`CUST-101`–`103`), a live `trusted` billing query, a live `external` general roaming query, and a `blocked` salary turn + `/metrics`.

---

### 3. Running Tests Locally

```bash
# 1. Fast unit & guardrail tests only (no Docker, ~1s):
pytest tests/test_guardrails.py tests/test_orchestrator.py -v

# 2. Full R7 containerized leak, 503 fault-injection & log-hygiene suite (no GPU, 24/24 tests):
make test-leaks
# Equivalent manual commands:
docker compose -f docker-compose.yml -f docker-compose.test.yml up -d --build --wait vllm-mock postgres litellm gateway orchestrator
docker compose -f docker-compose.yml -f docker-compose.test.yml run --rm test-runner pytest tests/test_guardrails.py tests/test_orchestrator.py tests/test_leaks.py -v
docker compose -f docker-compose.yml -f docker-compose.test.yml down -v

# 3. Live deployed stack smoke tests (requires `make up` + active Kaggle/local vLLM):
make test-live
```

### 4. Continuous Integration (`.github/workflows/ci.yml`)
Every `push` or `pull_request` across the repository (plus manual `workflow_dispatch`) automatically runs the **TelcoNova CI** pipeline with least-privilege `contents: read` permissions and concurrency cancellation:

```mermaid
flowchart LR
    Trigger["Push / PR / Manual Trigger"] --> J1["Job 1: unit-and-config-validation\nPython 3.11 | py_compile | JSON & YAML\ndocker compose config | kubectl kustomize\npytest test_guardrails + test_orchestrator"]
    J1 -->|"Passes"| J2["Job 2: r7-container-e2e-leaks\ndocker compose -f docker-compose.yml -f docker-compose.test.yml\nBoot vllm-mock + postgres + litellm + gateway + orchestrator\nRun full 24-test E2E suite in test-runner -> down -v"]
```

- **Job 1 (`unit-and-config-validation`):** Compiles Python scripts (`scripts/load_test.py`, `scripts/set_kaggle_urls.py`, `services/ui/app.py`, `tests/conftest.py`), validates Grafana JSON, LiteLLM/Prometheus YAML, `docker compose config`, and both `kubectl kustomize` targets (`local-kaggle` & `gpu-serving`), then executes the `19` unit/mock-integration tests without Docker.
- **Job 2 (`r7-container-e2e-leaks`):** Spins up the isolated Compose test stack (`vllm-mock`, `postgres`, `litellm`, `gateway`, `orchestrator`), runs all `24` unit + R7 E2E leak/fail-closed/log-hygiene tests inside `test-runner`, captures logs on failure, and cleans up all volumes with `down -v`.

### 5. Stepped Load & Governance Benchmark (`scripts/load_test.py`)
Runs a two-wave stepped profile (`4` warm-up requests, Wave 1 baseline `c=3, n=18`, Wave 2 burst `c=10, n=40`) across a realistic traffic mix (`35%` Billing, `25%` Plans, `25%` General, `10%` PII Masking, `5%` Salary Block) designed to exercise vLLM queue/KV-cache telemetry in Grafana without triggering Cloudflare Quick Tunnel `429` limits:

```bash
pip install -q httpx rich
python scripts/load_test.py
# or: make load-test
```

Verify both `telconova-gateway` and `kaggle-vllm` are `UP` at http://localhost:9090/targets before running, then inspect the **Wave Performance**, **Scenario Latency**, **Governance Audit**, and **Response Time Distribution** tables alongside Grafana (http://localhost:3001).

---

## Model Choices & vLLM Flag Justification

Both tiers run open-weight Qwen2.5 Instruct models ($\le 3\text{B}$ params) co-located within `0.50 + 0.35 = 0.85` VRAM on a single 16 GB T4 or 24 GB L4 GPU:

| Tier | Model | Port | vLLM Flags & Rationale |
| :--- | :--- | :--- | :--- |
| `trusted` | `Qwen/Qwen2.5-3B-Instruct` | `8001` | `--dtype half --gpu-memory-utilization 0.50 --max-model-len 4096 --max-num-seqs 16 --enable-auto-tool-choice --tool-call-parser hermes` — Accurate Hermes tool calling & JSON classification for Billing and Plans agents. |
| `external` | `Qwen/Qwen2.5-1.5B-Instruct` | `8002` | `--dtype half --gpu-memory-utilization 0.35 --max-model-len 4096 --max-num-seqs 16` — Low-latency general telecom Q&A with zero customer data or tool access. |

### Why `--enable-prefix-caching` and `--enable-chunked-prefill` Are Not Passed Explicitly

- **Already Enabled by Default in vLLM V1:** Both [notebooks/kaggle_vllm_setupt.ipynb](notebooks/kaggle_vllm_setupt.ipynb) (`uv pip install vllm`) and our Docker/K8s manifests (`vllm/vllm-openai:latest`) run vLLM's **V1 engine** (verified by the live V1 metrics `vllm:prefix_cache_hits_total` and `vllm:prefix_cache_queries_total` in Grafana). In vLLM V1, **chunked prefill** is built directly into the scheduler and always active, and **Automatic Prefix Caching (APC)** is enabled by default (you would only pass `--no-enable-prefix-caching` to disable it). Repeated system prompts and tool schemas (`CLASSIFIER_SYSTEM_PROMPT`, `BILLING_SYSTEM_PROMPT`, `PLANS_SYSTEM_PROMPT`) therefore reuse KV-cache blocks out of the box.
- **Why Custom `--max-num-batched-tokens` Tuning Is Unneeded Here:** Prompts are short, single-turn customer requests (`<= 4096` tokens via `--max-model-len 4096`), rather than large 8k–32k RAG documents that would otherwise require custom `--max-num-batched-tokens` bounds to protect decode inter-token latency (ITL). Keeping V1 defaults also keeps startup flags minimal on constrained `16 GB` Kaggle T4 GPUs (`--dtype half`, `0.50 + 0.35` VRAM co-location).
- **When to Add Them Explicitly:** If pinning an older **vLLM V0** release (where both features defaulted to off) or expanding to long multi-turn RAG histories, add `--enable-prefix-caching` and tune `--max-num-batched-tokens` (e.g., `2048`) alongside `llm-d`'s `prefix-cache-scorer` in [`k8s/gpu-serving/llm-d-epp.yaml`](k8s/gpu-serving/llm-d-epp.yaml).

---

## FinOps & Amortized GPU Unit Economics (CapEx + OpEx)

Even though development runs on Kaggle `GPU T4 x2` sandboxes, TelcoNova tracks realistic production unit economics across **Prometheus**, **Grafana**, **Langfuse**, **Streamlit**, and **`scripts/load_test.py`**.

### 1. Enterprise Inference Hardware Baseline (`2× NVIDIA L4 24GB`)

We model an owned **2× NVIDIA L4 24GB** enterprise inference node amortized linearly over **3 years** (`26,280 hours`):

- **GPU CapEx ($C_{\text{GPUs}}$):** $2 \times 3{,}500 = 7{,}000\text{ USD}$
- **Host Server CapEx ($C_{\text{Host}}$):** $4{,}500\text{ USD}$ (CPU, 128 GB ECC RAM, 2 TB NVMe, redundant PSU)
- **Total Server CapEx ($C_{\text{CapEx}}$):** $11{,}500\text{ USD}$ ($5{,}750\text{ USD/GPU}$)

### 2. Step-by-Step Cost Equations & Assumptions

#### A. Hourly Amortized CapEx per GPU ($C_{\text{CapEx/hr}}$)

$$
C_{\text{CapEx/hr}} = \frac{C_{\text{CapEx}} / N_{\text{GPUs}}}{T_{\text{years}} \times 8{,}760\text{ hr/yr}} = \frac{5{,}750\text{ USD}}{26{,}280\text{ hr}} \approx 0.2188\text{ USD/GPU-hr}
$$

#### B. Hourly Operational Expense per GPU ($C_{\text{OpEx/hr}}$)

- **Power & Cooling ($C_{\text{Power}}$):** Each L4 (`72W` TDP) plus its half-share of host CPU/RAM/fans (`78W`) draws $P_{\text{IT}} = 0.15\text{ kW}$. At $\text{PUE} = 1.4$ and $E = 0.12\text{ USD/kWh}$:

$$
C_{\text{Power}} = P_{\text{IT}} \times \text{PUE} \times E = 0.15\text{ kW} \times 1.4 \times 0.12\text{ USD/kWh} = 0.0252\text{ USD/GPU-hr}
$$

- **Hardware Maintenance, Support & Colocation ($C_{\text{Maint+Colo}}$):** `15%` annual CapEx support + rack/network allocation:

$$
C_{\text{Maint+Colo}} = \frac{0.15 \times 5{,}750\text{ USD}}{8{,}760\text{ hr/yr}} + 0.0350\text{ USD} = 0.0985 + 0.0350 = 0.1335\text{ USD/GPU-hr}
$$

- **Total Hourly OpEx:**

$$
C_{\text{OpEx/hr}} = C_{\text{Power}} + C_{\text{Maint+Colo}} = 0.0252 + 0.1335 = 0.1587\text{ USD/GPU-hr}
$$

#### C. Duty-Cycle-Adjusted Effective Hourly Cost ($C_{\text{effective/hr}}$)

Accounting for realistic production GPU utilization ($\eta = 0.65$, i.e., `65%`):

$$
C_{\text{effective/hr}} = \frac{C_{\text{CapEx/hr}} + C_{\text{OpEx/hr}}}{\eta} = \frac{0.2188 + 0.1587}{0.65} = 0.5808\text{ USD} \approx 0.585\text{ USD/effective GPU-hr}
$$

#### D. Per-1M Token Pricing Schedule (`.env` / `GatewaySettings`)

Applying sustained blended throughput per L4 and a `3:1` output-to-input weight (prefix-cached prefill is ~3× cheaper than memory-bandwidth-bound autoregressive decode):

$$
\text{Cost}_{\text{req}} = \frac{\text{prompt tokens}}{10^6} \times R_{\text{in}}(\text{tier}) + \frac{\text{completion tokens}}{10^6} \times R_{\text{out}}(\text{tier})
$$

| Routing Tier | Model | Input Rate ($R_{\text{in}}$ / 1M) | Output Rate ($R_{\text{out}}$ / 1M) | Cost Basis |
| :--- | :--- | :---: | :---: | :--- |
| `trusted` | `Qwen2.5-3B-Instruct` | **\$0.12** | **\$0.36** | Dedicated enterprise L4 shard + Hermes tool loops |
| `external` | `Qwen2.5-1.5B-Instruct` | **\$0.06** | **\$0.18** | ~50% compute & KV-cache footprint (Spot/external tier) |
| `blocked` / `503` | Pre-LLM Guardrail / Fail-Closed | **\$0.00** | **\$0.00** | Zero GPU inference calls (`salary_block` / fail-closed `503`) |

### 3. Where Amortized Cost Is Emitted & Visualized
- **Gateway (`services/api/gateway/`):** Computes `(input, output, total)` USD via `calculate_request_cost_usd()`, increments `telconova_llm_estimated_cost_usd_total{tier, model_alias}`, attaches `X-Estimated-Cost-USD` to HTTP responses, and emits `"unit": "TOKENS"` + `inputCost`/`outputCost`/`totalCost` inside `usage` (Langfuse v2 schema, alongside `costDetails`) into Langfuse `generation-create` events.
- **Orchestrator & UI (`services/api/orchestrator/`, `services/ui/app.py`):** Sums multi-hop `X-Estimated-Cost-USD` values across Classifier (`telconova-auto`) + Specialist Agent calls and surfaces **Estimated Cost (USD)** inside every turn's **Governance Inspector**.
- **Grafana & Load Benchmark (`monitoring/grafana/dashboards/telconova_overview.json`, `scripts/load_test.py`):** Panels `17` & `18` plot cumulative spend and projected hourly burn rate (`USD/hr`), while `load_test.py` prints total benchmark spend, cost per `1,000` requests, and per-tier cost breakdown.

---

## Database Schema (`db/init.sql`)

Initializes three isolated databases (`telconova`, `litellm`, `langfuse`) and seeds `telconova` (`customers`, `customer_accounts`, `bills`, `plan_catalog`):

| Customer ID | Name | Tier | Loyalty Discount | Bill Status & Amount | Due Date | Wallet Balance | Credit Limit / Used |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `CUST-101` | Nadia Mansour | Postpaid Gold | 10% | `UNPAID` — \$68.50 | 2026-12-20 | \$15.00 | \$500.00 / \$68.50 |
| `CUST-102` | Tariq Al-Harbi | Enterprise VIP | 15% | `PAID` — \$142.00 | 2026-12-25 | \$0.00 | \$1,500.00 / \$0.00 |
| `CUST-103` | Sara El-Sayed | Prepaid Flex | 0% | `OVERDUE` — \$24.00 | 2026-12-10 | \$4.25 | \$100.00 / \$24.00 |

---

## Repository Map & Module Responsibilities (Study & Customization Guide)

Use this map to understand how requests flow through the codebase and exactly where to go when customizing any behavior.

### Quick Customization Cheat Sheet

| If You Want to Change... | Go To | Key Symbols / Sections |
| :--- | :--- | :--- |
| **PII regexes or Luhn card validation** | `services/api/shared/pii.py` | `_IBAN_PATTERN`, `_CARD_PATTERN`, `_PHONE_PATTERNS`, `luhn_check()`, `redact_pii()` |
| **Blocked topics (e.g., add HR/legal blocks)** | `services/api/gateway/guardrails.py` | `_SALARY_PATTERN`, `is_salary_inquiry()`, `SALARY_REFUSAL_MESSAGE`, `scrub_messages()`, `scrub_completion_payload()` |
| **Tier routing rules or allowed model aliases** | `services/api/gateway/routing.py` | `ALLOWED_CLIENT_ALIASES`, `RoutingDecision`, `resolve_routing()` |
| **Gateway client API keys, costs, or timeouts** | `services/api/gateway/config.py` & `.env` | `GatewaySettings`, `calculate_request_cost_usd()`, `*_COST_PER_1M` |
| **Zero-PII log fields or JSONL output** | `services/api/shared/logging.py` | `_ALLOWED_EXTRA_KEYS`, `ZeroPiiJsonFormatter`, `get_logger()` |
| **Gateway Prometheus metrics** | `services/api/gateway/metrics.py` | `LLM_REQUESTS_TOTAL`, `LLM_TOKENS_TOTAL`, `LLM_ESTIMATED_COST_USD_TOTAL`, `LLM_LATENCY_SECONDS`, `LLM_TTFT_SECONDS`, `GUARDRAIL_EVENTS_TOTAL`, `ROUTING_DECISIONS_TOTAL`, `GATEWAY_ERRORS_TOTAL` |
| **Langfuse v2 trace payload / tags** | `services/api/gateway/langfuse_client.py` | `emit_langfuse_trace()` |
| **Intent classification labels or fallback keywords** | `services/api/orchestrator/classifier.py` | `IntentRoute`, `CLASSIFIER_SYSTEM_PROMPT`, `parse_intent_route()`, `keyword_fallback_route()`, `classify_intent()` |
| **Agent prompts, tool loop, or new specialist agents** | `services/api/orchestrator/graph.py` | `BILLING_SYSTEM_PROMPT`, `PLANS_SYSTEM_PROMPT`, `GENERAL_SYSTEM_PROMPT`, `OFF_TOPIC_REFUSAL`, `_run_tool_agent()`, `run_orchestrator_workflow()` |
| **Tool schemas or session-locked execution** | `services/api/orchestrator/tools.py` | `BILLING_TOOLS`, `PLANS_TOOLS`, `SessionLockedToolExecutor` |
| **PostgreSQL queries or plan quote pricing math** | `services/api/orchestrator/db.py` | `query_customer_bill()`, `query_customer_balance()`, `query_customer_credit_limit()`, `query_plan_quote()` |
| **Demo customers, bills, or plan catalog data** | `db/init.sql` | `customers`, `customer_accounts`, `bills`, `plan_catalog` |
| **Upstream model aliases, timeouts, or retries** | `config/litellm_config.yaml` | `model_list`, `litellm_settings`, `router_settings`, `general_settings` |
| **Streamlit UI presets, layout, or Debug Logs page** | `services/ui/app.py` | `DEMO_PRESETS`, `render_debug_panel()`, `render_chat_page()`, `render_debug_logs_page()` |
| **Prometheus scrape intervals or Grafana panels** | `monitoring/prometheus/prometheus.yml` & `monitoring/grafana/dashboards/telconova_overview.json` | `scrape_configs`, `panels` |

---

### Detailed File-by-File Reference

#### 1. Root & Serving Configuration
- [`.github/workflows/ci.yml`](.github/workflows/ci.yml): GitHub Actions CI pipeline running Python syntax checks, JSON/YAML/Compose/Kustomize validation, unit tests (`19` tests), and the full containerized R7 leak suite (`24` tests) automatically on every `push` or `pull_request`.
- [`.env.example`](.env.example): Template of all environment variables (Kaggle tunnel URLs, vLLM API keys, Postgres, LiteLLM, Gateway, Langfuse, Grafana). Copy to `.env` before running.
- [`.gitignore`](.gitignore): Keeps `.env`, `.venv/`, `__pycache__/`, and local data volumes out of Git.
- [`Makefile`](Makefile): Shortcut targets (`up`, `down`, `update-urls`, `reload-litellm`, `test-leaks`, `test-live`, `demo-traffic`, `load-test`, `logs`, `k8s-*`).
- [`docker-compose.yml`](docker-compose.yml): Orchestrates all 8 core services (`postgres`, `langfuse`, `litellm`, `gateway`, `orchestrator`, `ui`, `prometheus`, `grafana`), wires the shared `app_logs` JSONL volume, and defines the optional `local-gpu` profile (`vllm-trusted`, `vllm-external`).
- [`docker-compose.test.yml`](docker-compose.test.yml): Compose overlay replacing live Kaggle backends with the deterministic `vllm-mock` container and `test-runner` for `make test-leaks`.
- [`config/litellm_config.yaml`](config/litellm_config.yaml): Maps `telconova-trusted` $\rightarrow$ `TRUSTED_VLLM_URL` and `telconova-external` $\rightarrow$ `EXTERNAL_VLLM_URL` with `fallbacks: []`, `num_retries: 0`, `request_timeout: 120`, and `store_model_in_db: false` so tunnel reloads never read stale URLs from Postgres.
- [`db/init.sql`](db/init.sql): Bootstraps three isolated PostgreSQL databases (`telconova`, `litellm`, `langfuse`), creates the 4 TelcoNova tables, and seeds 3 demo customers (`CUST-101`, `CUST-102`, `CUST-103`) and 3 catalog plans.
- [`notebooks/kaggle_vllm_setupt.ipynb`](notebooks/kaggle_vllm_setupt.ipynb): Kaggle notebook that installs `vllm` + `cloudflared`, launches both `vllm serve` processes (`8001` & `8002`), opens HTTPS tunnels, and prints the ready-to-paste `set_kaggle_urls.py` command.
- [`scripts/set_kaggle_urls.py`](scripts/set_kaggle_urls.py): Normalizes new Kaggle Cloudflare URLs (`normalize_v1_url()`), updates `.env` (`upsert_env_vars()`), syncs `monitoring/prometheus/targets/vllm_kaggle.json` (`update_prometheus_targets()`), probes `/v1/models` (`probe_vllm_models()`), and hot-recreates only `litellm` (`reload_litellm()`) or patches K8s with `--k8s`.
- [`scripts/load_test.py`](scripts/load_test.py): Async stepped load and governance benchmark (`run_wave()`, `render_report()`) generating baseline + burst waves across all 5 scenario categories and printing Rich percentile/audit tables.
- [`presentation.md`](presentation.md): 7-slide executive and technical deck with Mermaid diagrams, demo scenarios, R7 verification results, and KEDA autoscaling roadmap.

#### 2. Shared API Core (`services/api/shared/`)
- [`services/api/pyproject.toml`](services/api/pyproject.toml) & [`services/api/Dockerfile`](services/api/Dockerfile): Python 3.11 package definition and shared container image used by `gateway`, `orchestrator`, `vllm-mock`, and `test-runner`.
- [`services/api/shared/pii.py`](services/api/shared/pii.py): Deterministic regex + Luhn checksum PII scrubber (`luhn_check()`, `redact_pii()`). Redacts ISO 13616 IBANs first (`[IBAN]`), Luhn-valid 13–19 digit cards second (`[CARD]`), and international/local phone numbers third (`[PHONE]`) without false-positiving on dates, amounts, or `CUST-101` IDs.
- [`services/api/shared/logging.py`](services/api/shared/logging.py): `contextvars`-backed `request_id` tracker (`set_request_id()`, `get_request_id()`) and `ZeroPiiJsonFormatter` that scrubs any accidental PII in log messages/extras before emitting structured JSON to stdout and (when `TELCONOVA_LOG_FILE` is set) to the shared `.jsonl` volume.
- [`services/api/shared/schemas.py`](services/api/shared/schemas.py): Pydantic models shared across services (`ChatMessage`, `ChatCompletionRequest`, `OrchestratorChatRequest`, `DebugMetadata`, `OrchestratorChatResponse`, `CustomerSummary`).

#### 3. Policy & Guardrail Gateway (`services/api/gateway/`)
- [`services/api/gateway/config.py`](services/api/gateway/config.py): `GatewaySettings` (loads `GATEWAY_CLIENT_KEYS`, `LITELLM_URL`, `LITELLM_MASTER_KEY`, `GATEWAY_REQUEST_TIMEOUT_SECONDS`, and Langfuse v2 credentials).
- [`services/api/gateway/guardrails.py`](services/api/gateway/guardrails.py): Input salary-inquiry blocker (`is_salary_inquiry()`, `check_messages_for_salary_block()`) and ingress/egress PII scrubbers (`scrub_messages()`, `scrub_completion_payload()`).
- [`services/api/gateway/routing.py`](services/api/gateway/routing.py): Pure deterministic routing engine (`resolve_routing()`). Rejects raw model names (`ALLOWED_CLIENT_ALIASES` only) and routes `X-Has-Customer-Data: true`, `tool` messages/schemas, input PII detections, or `telconova-trusted` strictly to `trusted`; only clean general queries hit `external`.
- [`services/api/gateway/metrics.py`](services/api/gateway/metrics.py): Defines the 7 Prometheus metrics exposed at `GET /metrics`.
- [`services/api/gateway/langfuse_client.py`](services/api/gateway/langfuse_client.py): Non-blocking async trace emitter (`emit_langfuse_trace()`) sending scrubbed inputs/outputs, token usage, and routing metadata to Langfuse v2 `/api/public/ingestion`.
- [`services/api/gateway/main.py`](services/api/gateway/main.py): FastAPI application exposing `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, and `GET /metrics`. Enforces Bearer auth (`_authenticate_client()`), fail-closed `HTTP 503` on upstream errors/timeouts, and `X-Routing-Tier` / `X-Routing-Reason` / `X-Guardrail-Actions` headers.

#### 4. Orchestrator & Session-Locked Tools (`services/api/orchestrator/`)
- [`services/api/orchestrator/config.py`](services/api/orchestrator/config.py): `OrchestratorSettings` (`telconova_database_url`, `gateway_url`, `gateway_api_key`, `gateway_request_timeout_seconds`).
- [`services/api/orchestrator/db.py`](services/api/orchestrator/db.py): Parameterized `psycopg` queries against `telconova` (`fetch_all_customers()`, `customer_exists()`, `query_customer_bill()`, `query_customer_balance()`, `query_customer_credit_limit()`, `query_plan_quote()`).
- [`services/api/orchestrator/tools.py`](services/api/orchestrator/tools.py): Defines `BILLING_TOOLS` (`get_bill`, `get_balance`) and `PLANS_TOOLS` (`get_quote`, `get_credit_limit`)—schemas omit `customer_id` completely—and `SessionLockedToolExecutor`, which discards any LLM-injected `customer_id` and binds `session_customer_id`.
- [`services/api/orchestrator/classifier.py`](services/api/orchestrator/classifier.py): Node 1 classifier (`classify_intent()`) calling `telconova-auto` with `X-Has-Customer-Data: false` and no DB records, validating `IntentRoute` JSON (`parse_intent_route()`), running a 1-step JSON repair if malformed, and falling back to `keyword_fallback_route()`.
- [`services/api/orchestrator/graph.py`](services/api/orchestrator/graph.py): Unified state workflow (`run_orchestrator_workflow()`) dispatching `billing` $\rightarrow$ Billing Agent (`telconova-trusted`), `plans_limits` $\rightarrow$ Plans & Limits Agent (`telconova-trusted`), `general_telco` $\rightarrow$ General Agent (`telconova-general`), and `off_topic` $\rightarrow$ immediate refusal. Handles both OpenAI `tool_calls` and Hermes `<tool_call>` tags (`_extract_tool_calls()`).
- [`services/api/orchestrator/main.py`](services/api/orchestrator/main.py): FastAPI application exposing `POST /api/chat`, `GET /api/customers`, and `GET /health`.

#### 5. Streamlit UI (`services/ui/`)
- [`services/ui/Dockerfile`](services/ui/Dockerfile): Builds the Streamlit `:8501` container.
- [`services/ui/app.py`](services/ui/app.py): Multipage UI (`st.navigation`) with **Customer Assistant** (`render_chat_page()` — customer selector, 8 demo presets, per-message `X-Request-ID`, expandable `render_debug_panel()`) and **Debug Logs** (`render_debug_logs_page()`, `read_log_entries()` — reads `/var/log/telconova/*.jsonl` read-only with `request_id` search and service/level filters).

#### 6. Monitoring (`monitoring/`)
- [`monitoring/prometheus/prometheus.yml`](monitoring/prometheus/prometheus.yml): Configures `telconova-gateway` (`gateway:8000/metrics`) and HTTPS `kaggle-vllm` (`file_sd_configs`, `5s` refresh).
- [`monitoring/prometheus/targets/vllm_kaggle.json`](monitoring/prometheus/targets/vllm_kaggle.json): Target JSON file watched by Prometheus and updated automatically by `scripts/set_kaggle_urls.py`.
- [`monitoring/grafana/provisioning/datasources/prometheus.yml`](monitoring/grafana/provisioning/datasources/prometheus.yml): Auto-provisions the Prometheus datasource (`uid: prometheus`).
- [`monitoring/grafana/provisioning/dashboards/dashboards.yml`](monitoring/grafana/provisioning/dashboards/dashboards.yml): Auto-loads dashboard JSON files every 15s.
- [`monitoring/grafana/dashboards/telconova_overview.json`](monitoring/grafana/dashboards/telconova_overview.json): 18-entry dashboard combining the 7 Gateway Governance panels, the **Kaggle GPU & vLLM Engine Telemetry** row (8 vLLM V1 panels), and 2 **FinOps CapEx + OpEx Cost** panels.

#### 7. Automated Test Suite (`tests/`)
- [`tests/conftest.py`](tests/conftest.py): Dual-role module—runs as the recording & fault-injectable dual-vLLM HTTP stub (`:8001` / `:8002`, `/__mock/reset`, `/__mock/fault`, `/__mock/calls`) in `docker-compose.test.yml` and provides `test_env` / `vllm_mock` pytest fixtures.
- [`tests/test_guardrails.py`](tests/test_guardrails.py): 14 unit/integration tests covering Luhn checks, PII redaction, salary blocks, zero-PII log scrubbing, deterministic routing, fail-closed `503`, and Prometheus `/metrics`.
- [`tests/test_orchestrator.py`](tests/test_orchestrator.py): 4 unit tests covering tool schema `customer_id` omission, `SessionLockedToolExecutor` injection immunity, classifier repair/fallback, and state-graph routing.
- [`tests/test_leaks.py`](tests/test_leaks.py): 5 R7 end-to-end tests running against real Docker containers (`postgres`, `litellm`, `gateway`, `orchestrator`, `vllm-mock`) verifying input masking, `503` fail-closed isolation (`0` external fallback), `0`-call salary blocks, session locking, output masking, and zero-PII JSONL logs.
- [`tests/test_e2e_live.py`](tests/test_e2e_live.py): Smoke tests (`make test-live`) targeting a live running stack backed by Kaggle/local vLLM instances.

#### 8. Kubernetes & Production GPU Serving (`k8s/`)
- [`k8s/base/`](k8s/base/kustomization.yaml): Hardened 8-service base manifests (`StatefulSet` for `postgres`, stateless `Deployment`s, 3-tier probes, CPU/RAM bounds, non-root `securityContext`, and zero-trust `NetworkPolicy` isolation).
- [`k8s/overlays/local-kaggle/`](k8s/overlays/local-kaggle/kustomization.yaml): `kind` / `minikube` overlay with `imagePullPolicy: IfNotPresent` and right-sized laptop resource patches (`resource-patches.yaml`) routing to remote Kaggle Cloudflare tunnels.
- [`k8s/gpu-serving/`](k8s/gpu-serving/kustomization.yaml): Production GPU manifests (`vllm-trusted.yaml`, `vllm-external.yaml`, `headless-services.yaml`, `litellm-k8s-discovery.yaml`, `keda-scaledobjects.yaml`, `llm-d-inference-pool.yaml`, `llm-d-epp.yaml`).

---

## Bonus: Local Kubernetes Deployment (`kind` / `minikube`) & Production GPU Manifests

Using **Kustomize (`kubectl apply -k`)**, the `k8s/` directory splits cleanly into a **runnable local stack** connected to remote Kaggle vLLM tunnels (`k8s/overlays/local-kaggle/`) and **production GPU serving manifests** (`k8s/gpu-serving/`).

### Production-Grade Kubernetes Cluster Architecture (`Namespace: telconova`)

```mermaid
flowchart TB
    User["User / Client Browser"] -->|"Port-Forward / Ingress :8501"| UI["Deployment: ui (:8501)\nNon-Root | /_stcore/health"]
    UI --> Orch["Deployment: orchestrator (:8080)\nNetworkPolicy: Egress -> gateway + postgres + DNS only"]
    Orch -->|"Session-Locked SQL :5432"| PG[("StatefulSet: postgres (:5432)\n1Gi RWO PVC | pg_isready probes")]
    Orch -->|"POST /v1/chat/completions :8000"| GW["Deployment: gateway (:8000)\nZero-PII + Fail-Closed | Egress -> litellm + langfuse"]

    GW -->|"Scrubbed Traces :3000"| LF["Deployment: langfuse (:3000)\nPostgres DB + Headless Init"]
    GW -->|"Routed Model Alias :4000"| LLLM["Deployment: litellm (:4000)\nstore_model_in_db: false"]

    subgraph OBS["Observability & KEDA Autoscaling"]
        Prom["Deployment: prometheus (:9090)\nScrapes gateway + vLLM /metrics"] --> Graf["Deployment: grafana (:3001)\n16-Entry Provisioned Dashboard"]
        Prom -->|"num_requests_waiting & kv_cache_usage_perc"| KEDA["KEDA ScaledObjects\ntrusted: 1..4 (fallback 2) | external: 0..6"]
    end
    GW -->|"/metrics :8000"| Prom

    LLLM -.->|"Overlay: local-kaggle"| CF["Remote Kaggle vLLM\nCloudflare HTTPS Tunnels"]

    subgraph GPU["Production GPU Serving Plane (k8s/gpu-serving/)"]
        IGW["Gateway + HTTPRoute\n(/v1/trusted & /v1/external)"] --> PoolT["InferencePool: vllm-trusted-pool\nfailureMode: FailClose"]
        IGW --> PoolE["InferencePool: vllm-external-pool\nfailureMode: FailOpen"]
        PoolT <-->|"gRPC ext_proc :9002"| EPPT["Deployment: vllm-trusted-epp\nqueue + kv-cache + prefix-cache scorers"]
        PoolE <-->|"gRPC ext_proc :9002"| EPPE["Deployment: vllm-external-epp\nRBAC: telconova-epp"]

        HeadlessT["Headless Svc: vllm-trusted-headless\nclusterIP: None (:8001)"] --> VT["Deployment: vllm-trusted (:8001)\nQwen2.5-3B | nvidia.com/gpu: 1 | gpu-tier=trusted"]
        HeadlessE["Headless Svc: vllm-external-headless\nclusterIP: None (:8002)"] --> VE["Deployment: vllm-external (:8002)\nQwen2.5-1.5B | Spot GPU | NetworkPolicy Isolated"]

        PoolT --> VT
        PoolE --> VE
        PVC[("PVC: hf-models-rox-pvc\nReadOnlyMany + 4Gi /dev/shm")] -.-> VT
        PVC -.-> VE
    end

    LLLM -->|"Pod Discovery (A Records)"| HeadlessT
    LLLM -->|"Pod Discovery (A Records)"| HeadlessE
    LLLM -->|"Optional L7 Inference Gateway"| IGW
    KEDA -.->|"HPA Scale Replicas"| VT
    KEDA -.->|"HPA Scale Replicas"| VE
    VT -->|"/metrics :8001"| Prom
    VE -->|"/metrics :8002"| Prom
```

### 1. Run Locally on `kind` or `minikube` (with Remote Kaggle vLLM)

```bash
# 1. Start a local kind cluster (skip if using minikube or an existing cluster)
kind create cluster --name telconova

# 2. Build local gateway/orchestrator/ui images and load them into the cluster
make k8s-build

# 3. Deploy the 8-service stack and wait for rollouts
make k8s-up

# 4. Sync your active Kaggle Cloudflare URLs into ConfigMaps & restart litellm
make k8s-update-urls

# 5. Forward UI (:8501), Gateway (:8000), Orchestrator (:8080), Grafana (:3001), Prometheus (:9090), Langfuse (:3000)
make k8s-port-forward

# Tear down when finished
make k8s-down
```

### 2. Production Hardening Applied (`k8s/base/` & `k8s/overlays/local-kaggle/`)
- **`StatefulSet` vs. Stateless `Deployment`s:** `postgres` runs as a `StatefulSet` with a `1Gi` `ReadWriteOnce` (`RWO`) `PersistentVolumeClaim` (`PGDATA` subpath), while `gateway`, `orchestrator`, `litellm`, `langfuse`, `ui`, `prometheus`, and `grafana` run as stateless `Deployment`s.
- **3-Tier Health Probes:** Every workload defines `startupProbe`, `readinessProbe`, and `livenessProbe` (`pg_isready` for Postgres, `/health` for Gateway & Orchestrator, `/_stcore/health` for Streamlit, `/health/liveliness` for LiteLLM, `/api/public/health` for Langfuse).
- **Resource `requests` & `limits`:** Explicit CPU and memory bounds on every container (`resource-patches.yaml` tunes the local overlay to fit comfortably on a developer laptop).
- **Non-Root `SecurityContext`:** Every container enforces `runAsNonRoot: true`, `allowPrivilegeEscalation: false`, and `capabilities.drop: ["ALL"]`.
- **Zero-Trust `NetworkPolicy`:** `orchestrator-egress-policy` restricts `orchestrator` egress strictly to `gateway:8000`, `postgres:5432`, and CoreDNS (`53`), preventing any direct call to `litellm` or external endpoints.

### 3. Production GPU Serving, KEDA, Pod Discovery & `llm-d` (`k8s/gpu-serving/`)
- **GPU Scheduling & Isolation ([`vllm-trusted.yaml`](k8s/gpu-serving/vllm-trusted.yaml), [`vllm-external.yaml`](k8s/gpu-serving/vllm-external.yaml)):** Pins `nvidia.com/gpu: 1` (`requests == limits`), `16Gi`–`24Gi` host RAM, `4Gi` `Memory`-backed `/dev/shm`, `ReadOnlyMany` (`ROX`) `hf-models-rox-pvc`, tier `nodeSelector`/`tolerations` (including Spot toleration for `external`), and `vllm-external-isolation-policy` denying egress to `postgres`.
- **KEDA Autoscaling ([`keda-scaledobjects.yaml`](k8s/gpu-serving/keda-scaledobjects.yaml)):** `ScaledObject`s (`vllm-trusted-scaler`: `1..4` replicas with `fallback.replicas: 2`; `vllm-external-scaler`: `0..6` replicas) scale on Prometheus `AverageValue` queries `sum(vllm:num_requests_waiting)` (`threshold: "4"`) and `sum(vllm:kv_cache_usage_perc)` (`threshold: "0.75"`) with `0s` scale-up / `300s` scale-down stabilization windows.
- **LiteLLM Pod Discovery ([`headless-services.yaml`](k8s/gpu-serving/headless-services.yaml), [`litellm-k8s-discovery.yaml`](k8s/gpu-serving/litellm-k8s-discovery.yaml)):** `clusterIP: None` headless Services return all Ready pod IPs via CoreDNS `A` records so LiteLLM (`kubernetes_pod_discovery: true`) balances per request with `x-litellm-session-id` KV-cache affinity.
- **Gateway API Inference Extension / `llm-d` ([`llm-d-inference-pool.yaml`](k8s/gpu-serving/llm-d-inference-pool.yaml), [`llm-d-epp.yaml`](k8s/gpu-serving/llm-d-epp.yaml)):** Defines `Gateway` (`telconova-inference-gateway`), `HTTPRoute`, `InferencePool` (`inference.networking.k8s.io/v1`), least-privilege RBAC (`telconova-epp`), `EndpointPickerConfig` scorers (`queue-scorer` + `kv-cache-utilization-scorer` + `prefix-cache-scorer` $\rightarrow$ `max-score-picker`), and `vllm-trusted-epp` / `vllm-external-epp` `Deployment`s (`:9002` gRPC `ext_proc`, `:9003` health) with `failureMode: FailClose` for `trusted` and `FailOpen` for `external`.

---


