"""Financial & Operational Insights Phase 1–3 orchestrator."""

from __future__ import annotations

from homestead.config import DEFAULT_BAG_WEIGHT
from homestead.insights.batches_pricing import (
    compute_batch_benchmarks,
    compute_freezer_value,
    compute_mortality_impact,
    compute_price_recommender,
)
from homestead.insights.cashflow_demand import (
    compute_cashflow_seasonality,
    compute_customer_demand,
    compute_egg_monthly_cost,
    compute_enterprise_breakdown,
)
from homestead.insights.feed import collect_all_feed_records, compute_feed_insights
from homestead.insights.herds_fiber import compute_herds_and_fiber_insights


def compute_farm_insights(
    user_id: int,
    *,
    merchant_id: int | None = None,
    year: int | None = None,
    schedules: list[dict] | None = None,
    bag_weight: int = DEFAULT_BAG_WEIGHT,
    tax_books: dict | None = None,
    include_delivery: bool = True,
) -> dict:
    """Compute Phase 1–3 Financial & Operational Insights for Financials -> Insights."""
    uid = int(user_id)
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))
    scheds = schedules or []

    all_feed = collect_all_feed_records(uid, safe_bw)
    feed_data = compute_feed_insights(
        uid,
        year=year,
        all_feed=all_feed,
        bag_weight=safe_bw,
        include_delivery=include_delivery,
    )
    enterprises, untagged_general_spend = compute_enterprise_breakdown(
        uid, merchant_id=merchant_id, year=year, all_feed_records=all_feed
    )
    egg_cost_summary = compute_egg_monthly_cost(uid, year=year)
    batch_benchmarks = compute_batch_benchmarks(scheds, year=year)
    mortality_impact = compute_mortality_impact(scheds, year=year, bag_weight=safe_bw)
    freezer_value = compute_freezer_value(
        uid,
        scheds,
        year=year,
        merchant_id=merchant_id,
        egg_cost_summary=egg_cost_summary,
    )
    price_recommender = compute_price_recommender(
        uid,
        scheds,
        all_feed=all_feed,
        egg_cost_summary=egg_cost_summary,
        bag_weight=safe_bw,
        merchant_id=merchant_id,
    )
    herds_fiber = compute_herds_and_fiber_insights(
        uid, year=year, schedules=scheds
    )
    cashflow = compute_cashflow_seasonality(
        uid,
        merchant_id=merchant_id,
        year=year,
        tax_books=tax_books,
        schedules=scheds,
        bag_weight=safe_bw,
    )
    customer_demand = compute_customer_demand(uid, year=year, schedules=scheds)

    return {
        "bag_weight": safe_bw,
        **feed_data,
        "enterprises": enterprises,
        "untagged_general_spend": untagged_general_spend,
        "egg_cost_summary": egg_cost_summary,
        "batch_benchmarks": batch_benchmarks,
        "mortality_impact": mortality_impact,
        "freezer_value": freezer_value,
        "price_recommender": price_recommender,
        "herds_fiber": herds_fiber,
        "cashflow": cashflow,
        "customer_demand": customer_demand,
    }
