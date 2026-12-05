# TelcoNova AI Gateway

**TelcoNova AI Gateway** is a governed, multi-tier LLMOps platform for a telecommunications customer assistant. It enforces zero-PII logging hygiene, deterministic fail-closed tier routing (`trusted` vs. `external`), session-locked PostgreSQL tool execution, and full observability via Prometheus, Grafana, and Langfuse.

> **Build Status:** Phase 1 — Repository Foundation, Environment Template & PostgreSQL Schema.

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
