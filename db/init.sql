-- =============================================================================
-- TelcoNova AI Gateway — PostgreSQL Multi-DB & Customer Schema Initialization
-- Creates 3 isolated databases (telconova, litellm, langfuse) and seeds
-- demo customer records in `telconova`.
-- =============================================================================

SELECT 'CREATE DATABASE telconova'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'telconova')\gexec

SELECT 'CREATE DATABASE litellm'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'litellm')\gexec

SELECT 'CREATE DATABASE langfuse'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'langfuse')\gexec

\connect telconova

CREATE TABLE IF NOT EXISTS customers (
    customer_id          VARCHAR(32) PRIMARY KEY,
    full_name            VARCHAR(120) NOT NULL,
    tier                 VARCHAR(64) NOT NULL,
    loyalty_discount_pct NUMERIC(5, 2) NOT NULL DEFAULT 0.00,
    email                VARCHAR(160) NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS customer_accounts (
    account_id     SERIAL PRIMARY KEY,
    customer_id    VARCHAR(32) NOT NULL UNIQUE REFERENCES customers(customer_id) ON DELETE CASCADE,
    wallet_balance NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
    credit_limit   NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
    credit_used    NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
    currency       VARCHAR(8) NOT NULL DEFAULT 'USD',
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS bills (
    bill_id        VARCHAR(32) PRIMARY KEY,
    customer_id    VARCHAR(32) NOT NULL REFERENCES customers(customer_id) ON DELETE CASCADE,
    billing_period VARCHAR(32) NOT NULL,
    amount_due     NUMERIC(10, 2) NOT NULL,
    status         VARCHAR(24) NOT NULL CHECK (status IN ('PAID', 'UNPAID', 'OVERDUE')),
    due_date       DATE NOT NULL,
    plan_name      VARCHAR(80) NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS plan_catalog (
    plan_id               VARCHAR(32) PRIMARY KEY,
    plan_name             VARCHAR(80) NOT NULL UNIQUE,
    monthly_base_price    NUMERIC(10, 2) NOT NULL,
    included_data_gb      INTEGER NOT NULL,
    included_intl_minutes INTEGER NOT NULL,
    extra_gb_rate         NUMERIC(6, 2) NOT NULL,
    extra_intl_min_rate   NUMERIC(6, 2) NOT NULL,
    eligible_tier         VARCHAR(64) NOT NULL,
    description           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bills_customer_due ON bills(customer_id, due_date DESC);

-- Seed 3 Demo Customers
INSERT INTO customers (customer_id, full_name, tier, loyalty_discount_pct, email)
VALUES
    ('CUST-101', 'Nadia Mansour',  'Postpaid Gold',  10.00, 'nadia.mansour@example.com'),
    ('CUST-102', 'Tariq Al-Harbi', 'Enterprise VIP', 15.00, 'tariq.alharbi@example.com'),
    ('CUST-103', 'Sara El-Sayed',  'Prepaid Flex',    0.00, 'sara.elsayed@example.com')
ON CONFLICT (customer_id) DO NOTHING;

-- Seed Customer Accounts (Wallet & Credit Limits)
INSERT INTO customer_accounts (customer_id, wallet_balance, credit_limit, credit_used, currency)
VALUES
    ('CUST-101', 15.00,  500.00, 68.50, 'USD'),
    ('CUST-102',  0.00, 1500.00,  0.00, 'USD'),
    ('CUST-103',  4.25,  100.00, 24.00, 'USD')
ON CONFLICT (customer_id) DO NOTHING;

-- Seed Bills
INSERT INTO bills (bill_id, customer_id, billing_period, amount_due, status, due_date, plan_name)
VALUES
    ('BILL-101-202612', 'CUST-101', '2026-12',  68.50, 'UNPAID',  DATE '2026-12-20', 'TelcoNova Gold 25GB'),
    ('BILL-102-202612', 'CUST-102', '2026-12', 142.00, 'PAID',    DATE '2026-12-25', 'TelcoNova Enterprise Unlimited'),
    ('BILL-103-202612', 'CUST-103', '2026-12',  24.00, 'OVERDUE', DATE '2026-12-10', 'TelcoNova Flex 10GB')
ON CONFLICT (bill_id) DO NOTHING;

-- Seed Plan Catalog
INSERT INTO plan_catalog (
    plan_id, plan_name, monthly_base_price, included_data_gb,
    included_intl_minutes, extra_gb_rate, extra_intl_min_rate, eligible_tier, description
)
VALUES
    ('PLAN-FLEX-10', 'TelcoNova Flex 10GB', 24.00, 10, 20, 2.50, 0.25, 'Prepaid Flex',
     'Flexible starter plan with 10GB high-speed data and 20 international minutes.'),
    ('PLAN-GOLD-25', 'TelcoNova Gold 25GB', 48.00, 25, 100, 1.80, 0.18, 'Postpaid Gold',
     'Postpaid plan with 25GB data, 100 international minutes, and roaming pass discounts.'),
    ('PLAN-ENT-UNL', 'TelcoNova Enterprise Unlimited', 120.00, 100, 500, 1.00, 0.10, 'Enterprise VIP',
     'Priority enterprise connectivity with 100GB data, 500 international minutes, and SLA support.')
ON CONFLICT (plan_id) DO NOTHING;
