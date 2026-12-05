"""PostgreSQL access layer for TelcoNova customer and plan records."""

from __future__ import annotations

from typing import Any

import psycopg
from psycopg.rows import dict_row


class CustomerNotFoundError(Exception):
    """Raised when the requested session customer_id does not exist."""


def fetch_all_customers(database_url: str) -> list[dict[str, Any]]:
    """Return all demo customers ordered by customer_id."""
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT customer_id, full_name, tier, loyalty_discount_pct
                FROM customers
                ORDER BY customer_id ASC
                """
            )
            return [dict(row) for row in cur.fetchall()]


def customer_exists(database_url: str, customer_id: str) -> bool:
    """Return True if customer_id exists in the customers table."""
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM customers WHERE customer_id = %s",
                (customer_id,),
            )
            return cur.fetchone() is not None


def query_customer_bill(database_url: str, customer_id: str) -> dict[str, Any]:
    """Fetch the latest bill for the locked session customer_id."""
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.customer_id, c.full_name, c.tier, c.loyalty_discount_pct,
                       b.bill_id, b.billing_period, b.amount_due, b.status,
                       b.due_date::text AS due_date, b.plan_name
                FROM customers c
                JOIN bills b ON c.customer_id = b.customer_id
                WHERE c.customer_id = %s
                ORDER BY b.due_date DESC
                LIMIT 1
                """,
                (customer_id,),
            )
            row = cur.fetchone()
            if not row:
                raise CustomerNotFoundError(f"No bill found for {customer_id}")
            result = dict(row)
            result["amount_due"] = float(result["amount_due"])
            result["loyalty_discount_pct"] = float(result["loyalty_discount_pct"])
            return result


def query_customer_balance(database_url: str, customer_id: str) -> dict[str, Any]:
    """Fetch wallet balance for the locked session customer_id."""
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.customer_id, c.full_name, c.tier,
                       a.wallet_balance, a.currency
                FROM customers c
                JOIN customer_accounts a ON c.customer_id = a.customer_id
                WHERE c.customer_id = %s
                """,
                (customer_id,),
            )
            row = cur.fetchone()
            if not row:
                raise CustomerNotFoundError(f"No account found for {customer_id}")
            result = dict(row)
            result["wallet_balance"] = float(result["wallet_balance"])
            return result


def query_customer_credit_limit(database_url: str, customer_id: str) -> dict[str, Any]:
    """Fetch credit limit and utilization for the locked session customer_id."""
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.customer_id, c.full_name, c.tier,
                       a.credit_limit, a.credit_used, a.currency
                FROM customers c
                JOIN customer_accounts a ON c.customer_id = a.customer_id
                WHERE c.customer_id = %s
                """,
                (customer_id,),
            )
            row = cur.fetchone()
            if not row:
                raise CustomerNotFoundError(f"No credit account found for {customer_id}")
            credit_limit = float(row["credit_limit"])
            credit_used = float(row["credit_used"])
            return {
                "customer_id": row["customer_id"],
                "full_name": row["full_name"],
                "tier": row["tier"],
                "credit_limit": credit_limit,
                "credit_used": credit_used,
                "available_credit": round(credit_limit - credit_used, 2),
                "currency": row["currency"],
            }


def query_plan_quote(
    database_url: str,
    customer_id: str,
    data_gb: int,
    international_minutes: int,
) -> dict[str, Any]:
    """Calculate a personalized plan quote using the locked session customer's loyalty discount."""
    safe_data_gb = max(0, int(data_gb))
    safe_intl_mins = max(0, int(international_minutes))

    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT customer_id, full_name, tier, loyalty_discount_pct
                FROM customers
                WHERE customer_id = %s
                """,
                (customer_id,),
            )
            customer = cur.fetchone()
            if not customer:
                raise CustomerNotFoundError(f"Customer {customer_id} not found")

            cur.execute(
                """
                SELECT plan_id, plan_name, monthly_base_price, included_data_gb,
                       included_intl_minutes, extra_gb_rate, extra_intl_min_rate,
                       eligible_tier, description
                FROM plan_catalog
                ORDER BY monthly_base_price ASC
                """
            )
            plans = cur.fetchall()

    discount_pct = float(customer["loyalty_discount_pct"])
    quotes: list[dict[str, Any]] = []
    for p in plans:
        base = float(p["monthly_base_price"])
        extra_gb = max(0, safe_data_gb - int(p["included_data_gb"]))
        extra_mins = max(0, safe_intl_mins - int(p["included_intl_minutes"]))
        overage = extra_gb * float(p["extra_gb_rate"]) + extra_mins * float(p["extra_intl_min_rate"])
        subtotal = round(base + overage, 2)
        discount_amt = round(subtotal * (discount_pct / 100.0), 2)
        final_total = round(subtotal - discount_amt, 2)
        quotes.append(
            {
                "plan_id": p["plan_id"],
                "plan_name": p["plan_name"],
                "eligible_tier": p["eligible_tier"],
                "monthly_base_price": base,
                "overage_cost": round(overage, 2),
                "subtotal": subtotal,
                "loyalty_discount_pct": discount_pct,
                "discount_amount": discount_amt,
                "estimated_monthly_total": final_total,
                "matches_customer_tier": p["eligible_tier"] == customer["tier"],
            }
        )

    best_value = min(quotes, key=lambda q: q["estimated_monthly_total"])
    tier_match = next((q for q in quotes if q["matches_customer_tier"]), best_value)

    return {
        "customer_id": customer["customer_id"],
        "full_name": customer["full_name"],
        "customer_tier": customer["tier"],
        "loyalty_discount_pct": discount_pct,
        "requested_data_gb": safe_data_gb,
        "requested_international_minutes": safe_intl_mins,
        "recommended_plan": best_value,
        "tier_matched_plan": tier_match,
        "all_options": quotes,
    }
