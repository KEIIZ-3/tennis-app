from .settlement_models import MonthlySettlement


DASHBOARD_SNAPSHOT_KEY = "dashboard_summary"


def _money(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _month_offset(year, month, offset):
    month_index = int(year) * 12 + int(month) - 1 + int(offset)
    return month_index // 12, month_index % 12 + 1


def build_dashboard_summary(result):
    """Build display-only metrics from the canonical settlement result."""
    profit_rows = result.get("monthly_profit_rows", [])
    revenue_total = sum(_money(row.get("revenue_total")) for row in profit_rows)
    expense_total = sum(_money(row.get("expense_total")) for row in profit_rows)
    profit_total = sum(_money(row.get("monthly_profit")) for row in profit_rows)

    return {
        "revenue_total": revenue_total,
        "expense_total": expense_total,
        "profit_total": profit_total,
        "revenue_breakdown": [
            {"label": "レッスン売上", "amount": sum(
                _money(row.get("ticket_revenue"))
                + _money(row.get("cash_revenue"))
                for row in profit_rows
            )},
            {"label": "ガット張り売上", "amount": sum(
                _money(row.get("stringing_revenue")) for row in profit_rows
            )},
            {"label": "Shop利益分配", "amount": sum(
                _money(row.get("shop_revenue")) for row in profit_rows
            )},
        ],
        "expense_breakdown": [
            {"label": "コート代", "amount": sum(
                _money(row.get("court_cost_burden")) for row in profit_rows
            )},
            {"label": "共通経費", "amount": sum(
                _money(row.get("common_expense_burden")) for row in profit_rows
            )},
            {"label": "業務委託コーチ負担", "amount": sum(
                _money(row.get("contractor_burden")) for row in profit_rows
            )},
        ],
    }


def persist_dashboard_summary(result):
    settlement = result["settlement"]
    snapshot = dict(settlement.calculation_snapshot or {})
    summary = build_dashboard_summary(result)
    if (
        not settlement.is_closed
        and snapshot.get(DASHBOARD_SNAPSHOT_KEY) != summary
    ):
        snapshot[DASHBOARD_SNAPSHOT_KEY] = summary
        settlement.calculation_snapshot = snapshot
        settlement.save(update_fields=["calculation_snapshot"])
    return summary


def _saved_dashboard_summary(settlement):
    summary = (settlement.calculation_snapshot or {}).get(
        DASHBOARD_SNAPSHOT_KEY
    )
    if summary or not settlement.is_closed:
        return summary

    # Closed months are immutable. Reuse the existing closed-month loader to
    # obtain the canonical saved coach rows without changing the snapshot.
    from .settlement_service import _calculate_single_month

    return build_dashboard_summary(
        _calculate_single_month(settlement.year, settlement.month)
    )


def _change(current, previous):
    if previous is None:
        return None
    difference = current - previous
    percent = None if previous == 0 else round(difference * 100 / abs(previous), 1)
    return {"difference": difference, "percent": percent}


def _breakdown_rows(rows, colors):
    visible = [dict(row) for row in rows if _money(row.get("amount")) > 0]
    total = sum(_money(row.get("amount")) for row in visible)
    cumulative = 0.0
    for index, row in enumerate(visible):
        row["amount"] = _money(row.get("amount"))
        row["percent"] = round(row["amount"] * 100 / total, 1) if total else 0
        row["color"] = colors[index % len(colors)]
        row["start_percent"] = round(cumulative, 1)
        cumulative += row["percent"]
        row["end_percent"] = 100 if index == len(visible) - 1 else round(cumulative, 1)
    return visible


def build_dashboard_context(result, year, month):
    """Return a read-only 12-month dashboard context from saved settlements."""
    current_summary = persist_dashboard_summary(result)
    first_year, first_month = _month_offset(year, month, -11)
    settlements = MonthlySettlement.objects.filter(
        year__gte=first_year - 1,
        year__lte=int(year),
    )
    saved = {(row.year, row.month): row for row in settlements}

    history = []
    max_amount = 0
    balances = []
    for offset in range(-11, 1):
        row_year, row_month = _month_offset(year, month, offset)
        settlement = saved.get((row_year, row_month))
        summary = None
        if settlement:
            summary = _saved_dashboard_summary(settlement)
        if offset == 0:
            summary = current_summary
            settlement = result["settlement"]
        item = {
            "year": row_year,
            "month": row_month,
            "label": f"{row_month}月" if row_month != 1 else f"{row_year}年1月",
            "has_metrics": bool(summary),
            "revenue": _money(summary.get("revenue_total")) if summary else 0,
            "expense": _money(summary.get("expense_total")) if summary else 0,
            "profit": _money(summary.get("profit_total")) if summary else 0,
            "balance": _money(settlement.closing_balance) if settlement else None,
        }
        max_amount = max(
            max_amount, abs(item["revenue"]), abs(item["expense"]),
            abs(item["profit"]),
        )
        if item["balance"] is not None:
            balances.append(item["balance"])
        history.append(item)

    scale = max(max_amount, 1)
    balance_min = min(balances, default=0)
    balance_max = max(balances, default=0)
    balance_range = max(balance_max - balance_min, 1)
    for item in history:
        item["revenue_height"] = round(abs(item["revenue"]) * 100 / scale, 1)
        item["expense_height"] = round(abs(item["expense"]) * 100 / scale, 1)
        item["profit_height"] = round(abs(item["profit"]) * 100 / scale, 1)
        item["balance_position"] = (
            round((item["balance"] - balance_min) * 100 / balance_range, 1)
            if item["balance"] is not None else None
        )

    previous_year, previous_month = _month_offset(year, month, -1)
    previous = saved.get((previous_year, previous_month))
    previous_summary = _saved_dashboard_summary(previous) if previous else None
    last_year = saved.get((int(year) - 1, int(month)))
    last_year_summary = _saved_dashboard_summary(last_year) if last_year else None

    available = [item for item in history if item["has_metrics"]]
    highest = max(available, key=lambda item: item["revenue"], default=None)
    lowest = min(available, key=lambda item: item["profit"], default=None)
    coach_rows_by_id = {
        getattr(row.get("coach"), "pk", None): row
        for row in result.get("coach_rows", [])
    }
    coach_comparison = []
    for row in result.get("monthly_profit_rows", []):
        coach_id = getattr(row.get("coach"), "pk", None)
        settlement_row = coach_rows_by_id.get(coach_id, {})
        coach_comparison.append({
            "coach_name": row.get("coach_name", "-"),
            "revenue": _money(row.get("revenue_total")),
            "paid": _money(settlement_row.get("salary_paid")),
        })
    coach_scale = max(
        max([max(row["revenue"], row["paid"]) for row in coach_comparison] or [0]),
        1,
    )
    for row in coach_comparison:
        row["revenue_width"] = max(round(row["revenue"] * 100 / coach_scale, 1), 2)
        row["paid_width"] = max(round(row["paid"] * 100 / coach_scale, 1), 2)
    return {
        "dashboard_summary": current_summary,
        "dashboard_history": history,
        "revenue_breakdown": _breakdown_rows(
            current_summary["revenue_breakdown"],
            ("#2563eb", "#60a5fa", "#1d4ed8"),
        ),
        "expense_breakdown": _breakdown_rows(
            current_summary["expense_breakdown"],
            ("#ea580c", "#f59e0b", "#dc2626"),
        ),
        "revenue_previous_change": _change(
            current_summary["revenue_total"],
            _money(previous_summary.get("revenue_total"))
            if previous_summary else None,
        ),
        "revenue_year_change": _change(
            current_summary["revenue_total"],
            _money(last_year_summary.get("revenue_total"))
            if last_year_summary else None,
        ),
        "highest_revenue_month": highest,
        "lowest_profit_month": lowest,
        "dashboard_has_history": len(available) > 1,
        "coach_comparison": coach_comparison,
    }
