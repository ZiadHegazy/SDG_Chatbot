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

## Slide 2: System Architecture & Data Isolation (Draft)

```mermaid
flowchart LR
    UI["Streamlit UI :8501"] --> Orch["Orchestrator :8080"]
    Orch -->|"Session-Locked SQL"| PG[("PostgreSQL\ntelconova DB")]
    Orch -->|"POST /v1/chat/completions\n+ X-Has-Customer-Data"| GW["Policy Gateway :8000"]
    GW -->|"Guardrails & Fail-Closed Router"| LLLM["LiteLLM Proxy :4000"]
    LLLM -->|"trusted tier"| VT["vLLM Trusted :8001\nQwen2.5-3B-Instruct"]
    LLLM -->|"external tier\n(clean general only)"| VE["vLLM External :8002\nQwen2.5-1.5B-Instruct"]
    GW -->|"/metrics"| Prom["Prometheus & Grafana :3001"]
    LLLM -->|"OTEL Traces"| LF["Langfuse :3000"]
```

**Data Layer Isolation (`db/init.sql`):**
- Single PostgreSQL instance hosting three logically isolated databases: `telconova` (customer/billing/plan state), `litellm`, and `langfuse`.
- Seeded with 3 representative customer tiers (`CUST-101` Postpaid Gold, `CUST-102` Enterprise VIP, `CUST-103` Prepaid Flex).
