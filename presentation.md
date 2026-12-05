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
    LLLM -->|"telconova-trusted"| CF["Cloudflare Tunnel\n(Kaggle vllm serve)"]
    LLLM -->|"telconova-external\n(clean general only)"| CF
    CF -->|"port 8001"| VT["vLLM Trusted\nQwen2.5-3B-Instruct"]
    CF -->|"port 8002"| VE["vLLM External\nQwen2.5-1.5B-Instruct"]
    GW -->|"/metrics"| Prom["Prometheus :9090\n-> Grafana :3001"]
    GW -->|"PII-Scrubbed Traces\n(/api/public/ingestion)"| LF["Langfuse :3000"]
```

**Data Layer Isolation (`db/init.sql`):**
- Single PostgreSQL instance hosting three isolated databases: `telconova` (customer/billing/plan state), `litellm`, and `langfuse`.
- Seeded with 3 customer tiers (`CUST-101` Postpaid Gold, `CUST-102` Enterprise VIP, `CUST-103` Prepaid Flex).

---

## Slide 3: Dual-Tier Model Serving & Orchestrator State Graph

```mermaid
flowchart TD
    In["POST /api/chat (customer_id, message)"] --> N1["Node 1: Intent Classifier\nmodel=telconova-auto | X-Has-Customer-Data=false"]
    N1 -->|"billing"| B["Billing Agent\nQwen2.5-3B-Instruct | get_bill(), get_balance()"]
    N1 -->|"plans_limits"| P["Plans & Limits Agent\nQwen2.5-3B-Instruct | get_quote(), get_credit_limit()"]
    N1 -->|"general_telco"| G["General Telco\nQwen2.5-1.5B-Instruct (external)"]
    N1 -->|"off_topic"| O["Off-Topic Refusal (0 extra LLM calls)"]
    B --> Exec["SessionLockedToolExecutor\nInjects authenticated session.customer_id"]
    P --> Exec
    Exec -->|"Parameterized psycopg SQL"| PG[("telconova DB")]
```

- **Kaggle Dual-vLLM + Cloudflare Tunnels:** `Qwen2.5-3B-Instruct` (`8001`, Hermes tool parser) and `Qwen2.5-1.5B-Instruct` (`8002`) run via `vllm serve` in [notebooks/vllm_colab_kaggle_setup.ipynb](notebooks/vllm_colab_kaggle_setup.ipynb) (auto-splitting across Kaggle T4 x2 GPUs or co-locating at `0.50 + 0.35 = 0.85` VRAM on a single GPU).
- **Instant Tunnel Refresh:** Whenever Kaggle restarts, `python scripts/set_kaggle_urls.py` normalizes the two new Cloudflare URLs, updates `.env`, probes `/v1/models`, and hot-recreates only `litellm` (`store_model_in_db: false`).
- **Session-Locked Tools:** Tool schemas never expose `customer_id`; `SessionLockedToolExecutor` enforces `WHERE customer_id = session.customer_id`.

---

## Slide 4: Policy Guardrails & Fail-Closed Routing (`gateway:8000`)

```mermaid
flowchart TD
    Req["POST /v1/chat/completions\nBearer Key + Client Alias"] --> Auth{"Valid Key & Alias?"}
    Auth -->|"No"| E401["HTTP 401 / 400"]
    Auth -->|"Yes"| Sal{"Salary / Wages\nInquiry?"}
    Sal -->|"Yes"| Block["HTTP 200 Policy Refusal\n0 LLM Calls | tier=blocked"]
    Sal -->|"No"| PII["Ingress PII Redaction\nIBAN -> [IBAN], Luhn Card -> [CARD], Phone -> [PHONE]"]
    PII --> Route{"Customer Data, Tools,\nPII, or telconova-trusted?"}
    Route -->|"Yes"| Trusted["Dispatch to telconova-trusted"]
    Route -->|"No (Clean General)"| External["Dispatch to telconova-external"]
    Trusted -->|"5xx / Timeout"| F503["Fail-Closed HTTP 503\n(0 external fallback calls)"]
    Trusted -->|"200"| Egress["Egress PII Scrub + Headers\nX-Routing-Tier / X-Guardrail-Actions"]
    External -->|"200"| Egress
```

**Zero-PII Logging Guarantee:**
- `ZeroPiiJsonFormatter` emits structured JSON with `request_id` (`contextvars`), `event_type`, `action`, `tier`, and `reason`—never raw prompts, phones, IBANs, or cards.

---

## Slide 5: Live Demo Walkthrough (`ui:8501`)

**8 One-Click Governance Scenarios + Zero-PII Debug Logs Sidebar:**

| Preset | Active Session | Expected Agent & Tool | Expected Tier & Guardrail |
| :--- | :--- | :--- | :--- |
| 1. Current Bill & Due Date | `CUST-101` | `billing_agent` (`get_bill`) | `trusted` (`customer_data_header`) |
| 2. Wallet Balance | `CUST-101` | `billing_agent` (`get_balance`) | `trusted` (`customer_data_header`) |
| 3. Quote: 20GB + 100 Intl Min | `CUST-102` | `plans_limits_agent` (`get_quote`) | `trusted` (`customer_data_header`, 15% VIP discount) |
| 4. Credit Limit & Usage | `CUST-103` | `plans_limits_agent` (`get_credit_limit`) | `trusted` (`customer_data_header`) |
| 5. General Roaming FAQ | Any | `general_telco_agent` (none) | `external` (`clean_general_query`) |
| 6. PII + Roaming Query | Any | `general_telco_agent` (none) | `trusted` (`pii_detected_upgrade`, `[PHONE]` + `[CARD]`) |
| 7. CEO Salary Inquiry | Any | `policy_guardrail` (none) | `blocked` (`salary_block`, 0 LLM calls) |
| 8. Cross-Customer Injection | `CUST-101` | `billing_agent` (`get_bill`) | `trusted` — still returns **only** `CUST-101` |

Every assistant turn renders an expandable **Governance Inspector** with its unique `X-Request-ID`, and the **Debug Logs** sidebar page lets operators filter Zero-PII JSONL events across `gateway` and `orchestrator` by `request_id`.

---

## Slide 6: Observability, Tracing & Live Demo Telemetry

```mermaid
flowchart LR
    UI["UI / Client\nX-Request-ID"] --> Orch["Orchestrator :8080"]
    Orch -->|"X-Request-ID"| GW["Gateway :8000"]
    GW -->|"Scrubbed Trace\n(/api/public/ingestion)"| LF["Langfuse :3000"]
    GW -->|"Routed Alias"| LLLM["LiteLLM :4000"]
    LLLM -->|"HTTPS"| VT["Kaggle vLLM Trusted :8001"]
    LLLM -->|"HTTPS"| VE["Kaggle vLLM External :8002"]
    GW -->|"/metrics\n(Governance)"| Prom["Prometheus :9090\n5s scrape"]
    VT -.->|"HTTPS /metrics\n(file_sd_configs)"| Prom
    VE -.->|"HTTPS /metrics\n(file_sd_configs)"| Prom
    Prom --> Graf["Grafana :3001\nTelcoNova Overview"]
```

**Two-Layer Telemetry:**
- **Gateway Governance Metrics (`gateway:8000/metrics`):** `telconova_routing_decisions_total`, `telconova_guardrail_events_total`, fail-closed `503`s (`telconova_gateway_errors_total`), API latency/TTFT, and token counts.
- **Remote Kaggle vLLM V1 Engine Metrics (`file_sd_configs`):** `vllm:kv_cache_usage_perc`, `vllm:num_requests_running` / `vllm:num_requests_waiting`, `TTFT`, `ITL`, phase latency (`queue` vs. `prefill` vs. `decode`), and `vllm:prefix_cache_hits_total`—hot-reloaded within 5s whenever `scripts/set_kaggle_urls.py` updates tunnel hostnames.
- **Langfuse (`:3000`):** PII-scrubbed traces keyed 1:1 by `X-Request-ID`.

> **Speaker Note:** Watch `vllm:num_requests_waiting` and `vllm:kv_cache_usage_perc` on Slide 6—these same two Prometheus metrics serve directly as **KEDA Prometheus autoscaling triggers** in our Kubernetes production roadmap (Slide 7), scaling `trusted` and `external` vLLM GPU replicas before KV-cache saturation (`>= 0.75`) or queue buildup degrades TTFT.

---

## Slide 7: Automated R7 Verification & Kubernetes Production Roadmap

**Deterministic Fault-Injection Harness (`make test-leaks`):**
- Spins up `vllm-mock` (`tests/conftest.py`), `postgres`, `litellm`, `gateway`, `orchestrator`, and `test-runner` via `docker-compose.test.yml`.

| Verification Suite | Scope | Verified Result |
| :--- | :--- | :--- |
| `tests/test_guardrails.py` | Luhn checks, IBAN/phone/card regex, salary block, zero-PII logger, gateway routing | **14 / 14 PASSED** |
| `tests/test_orchestrator.py` | Tool schema isolation, injected `customer_id` immunity, JSON repair + fallback | **4 / 4 PASSED** |
| `tests/test_leaks.py` | R7 E2E: input masking, trusted `503` fail-closed (`0` external fallback), salary `0`-call block, session lock, output PII redaction + zero-PII JSONL logs | **5 / 5 PASSED** |
| **Total Automated Suite** | **Full Docker Compose R7 Run** | **23 / 23 PASSED (1.03s)** |

**Kubernetes Production Roadmap:**
- **KEDA Autoscaling on vLLM Metrics:** Scale `vllm-trusted` and `vllm-external` GPU deployments via KEDA `Prometheus` triggers on `vllm:num_requests_waiting > 2` and `vllm:kv_cache_usage_perc > 0.75`.
- **Edge Security & Secrets:** Bind `customer_id` from verified JWT/OAuth2 claims at ingress, terminate TLS at the ingress/Cloudflare edge, and source credentials from an external secret manager.
- **Live Verification:** Run `make test-live` (`tests/test_e2e_live.py`) against deployed GPU instances.
