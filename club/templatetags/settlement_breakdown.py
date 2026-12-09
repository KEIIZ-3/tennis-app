from datetime import date

from django import template
from django.contrib.auth import get_user_model

from club.models import CoachExpense, RainRefund

register = template.Library()


REIMBURSEMENT_BREAKDOWN_FIELDS = (
    ("court_reimbursement", "コート代立替返還"),
    ("ball_expense_reimbursement", "ボール代立替返還"),
    ("other_expense_reimbursement", "その他経費立替返還"),
    ("rain_refund_reimbursement", "雨天中止コート代返金"),
    ("shop_procurement_reimbursement", "Shop仕入立替返還"),
)


def _money(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


@register.filter
def amount_format(value):
    """Format a settlement amount without requiring an optional Django app."""
    try:
        return f"{int(value or 0):,}"
    except (TypeError, ValueError):
        return "0"


@register.inclusion_tag("coach/_reimbursement_breakdown.html")
def reimbursement_breakdown(row):
    row = row or {}
    items = [
        {"label": label, "amount": _money(row.get(field_name))}
        for field_name, label in REIMBURSEMENT_BREAKDOWN_FIELDS
        if _money(row.get(field_name)) != 0
    ]
    canonical_total = _money(row.get("wallet_reimbursement"))
    breakdown_total = sum(item["amount"] for item in items)
    return {
        "items": items,
        "canonical_total": canonical_total,
        "breakdown_total": breakdown_total,
        "has_mismatch": breakdown_total != canonical_total,
    }


def _split_amount(amount, coach_ids):
    unique_ids = list(dict.fromkeys(coach_id for coach_id in coach_ids if coach_id))
    if not unique_ids:
        return {}
    total = max(_money(amount), 0)
    base, remainder = divmod(total, len(unique_ids))
    return {
        coach_id: base + (1 if index < remainder else 0)
        for index, coach_id in enumerate(unique_ids)
    }


def _display_name(user):
    if not user:
        return "-"
    try:
        return user.display_name()
    except Exception:
        return getattr(user, "username", "-") or "-"


def _date_label(value):
    if not value:
        return "日付不明"
    if isinstance(value, date):
        return value.strftime("%Y/%m/%d")
    text = str(value)
    try:
        return date.fromisoformat(text[:10]).strftime("%Y/%m/%d")
    except (TypeError, ValueError):
        return text[:10] or "日付不明"


def _expense_label(expense):
    if expense is None:
        return "経費情報なし"
    for field_name in ("description", "title", "name", "memo"):
        value = str(getattr(expense, field_name, "") or "").strip()
        if value:
            return value
    try:
        category_label = expense.get_category_display()
    except Exception:
        category_label = ""
    return category_label or f"経費 #{expense.pk}"


def _expense_category_label(expense):
    if expense is None:
        return "その他"
    try:
        label = expense.get_category_display()
    except Exception:
        label = ""
    if label:
        return label
    category = str(getattr(expense, "category", "") or "").strip()
    return "ボール代" if category == "ball" else (category or "その他")


def _common_expense_rows(snapshot, coach_id=None):
    policy = dict(snapshot.get("other_expense_policy") or {})
    detail_rows = list(policy.get("detail_rows") or [])
    expense_ids = {
        _money(detail.get("expense_id"))
        for detail in detail_rows
        if _money(detail.get("expense_id")) > 0
    }
    expense_map = {
        expense.pk: expense
        for expense in CoachExpense.objects.filter(pk__in=expense_ids).select_related(
            "created_by"
        )
    }

    rows = []
    for detail in detail_rows:
        expense_id = _money(detail.get("expense_id"))
        amount = max(_money(detail.get("amount")), 0)
        if expense_id <= 0 or amount <= 0:
            continue

        target_ids = [
            _money(value)
            for value in detail.get("burden_target_ids") or []
            if _money(value) > 0
        ]
        saved_allocations = detail.get("burden_by_coach") or {}
        allocations = {
            _money(target_id): _money(allocated)
            for target_id, allocated in saved_allocations.items()
            if _money(target_id) > 0
        }
        if not allocations:
            allocations = _split_amount(amount, target_ids)
        own_amount = _money(allocations.get(coach_id)) if coach_id else amount
        if coach_id and own_amount <= 0:
            continue

        expense = expense_map.get(expense_id)
        source_year = _money(detail.get("source_year"))
        source_month = _money(detail.get("source_month"))
        if not source_year and expense is not None:
            expense_date = getattr(expense, "expense_date", None)
            source_year = getattr(expense_date, "year", 0)
            source_month = getattr(expense_date, "month", 0)

        rows.append(
            {
                "expense_id": expense_id,
                "date_label": _date_label(getattr(expense, "expense_date", None)),
                "source_month_label": (
                    f"{source_year}年{source_month}月"
                    if source_year and source_month
                    else "対象月不明"
                ),
                "is_history": bool(detail.get("is_july_history")),
                "category_label": _expense_category_label(expense),
                "expense_label": _expense_label(expense),
                "payer_name": _display_name(getattr(expense, "created_by", None)),
                "amount": amount,
                "own_amount": own_amount,
                "burden_rule": detail.get("burden_rule") or "メインコーチ3人で負担",
            }
        )

    rows.sort(
        key=lambda item: (
            item["source_month_label"],
            item["date_label"],
            item["expense_id"],
        )
    )
    return rows, policy


@register.inclusion_tag("coach/_court_cost_breakdown.html")
def court_cost_breakdown(settlement, row):
    coach = row.get("coach") if isinstance(row, dict) else None
    coach_id = getattr(coach, "pk", None)
    if settlement is None or coach_id is None:
        return {
            "court_rows": [],
            "rain_rows": [],
            "common_rows": [],
            "court_total": 0,
            "common_total": 0,
            "rain_refunded_total": 0,
            "rain_pending_total": 0,
        }

    snapshot = dict(getattr(settlement, "calculation_snapshot", None) or {})
    court_policy = dict(snapshot.get("court_policy") or {})
    detail_rows = list(court_policy.get("detail_rows") or [])

    expense_ids = {
        _money(detail.get("expense_id"))
        for detail in detail_rows
        if _money(detail.get("expense_id")) > 0
    }
    expense_map = {
        expense.pk: expense
        for expense in CoachExpense.objects.filter(pk__in=expense_ids)
    }

    user_ids = {
        _money(detail.get("payer_id"))
        for detail in detail_rows
        if _money(detail.get("payer_id")) > 0
    }
    user_map = {
        user.pk: user
        for user in get_user_model().objects.filter(pk__in=user_ids)
    }

    court_rows = []
    for detail in detail_rows:
        target_ids = [
            _money(value)
            for value in detail.get("burden_target_ids") or []
            if _money(value) > 0
        ]
        if coach_id not in target_ids:
            continue

        total_amount = _money(
            detail.get("amount")
            if detail.get("is_court_transfer")
            else detail.get("finalized_cost")
        )
        if total_amount <= 0:
            continue

        own_amount = _money(_split_amount(total_amount, target_ids).get(coach_id))
        if own_amount <= 0:
            continue

        expense = expense_map.get(_money(detail.get("expense_id")))
        payer = user_map.get(_money(detail.get("payer_id")))
        court_rows.append(
            {
                "date_label": _date_label(
                    getattr(expense, "expense_date", None) or detail.get("start_at")
                ),
                "lesson_label": (
                    "登録済みコート代"
                    if detail.get("is_court_transfer")
                    else "実施済みレッスン"
                ),
                "burden_rule": detail.get("burden_rule") or "担当コーチ負担",
                "total_amount": total_amount,
                "own_amount": own_amount,
                "payer_name": _display_name(payer),
            }
        )
    court_rows.sort(key=lambda item: item["date_label"])

    rain_rows = []
    rain_refunded_total = 0
    rain_pending_total = 0
    refunds = (
        RainRefund.objects.filter(
            lesson_date__year=settlement.year,
            lesson_date__month=settlement.month,
        )
        .exclude(status=RainRefund.STATUS_VOIDED)
        .select_related("debit_coach", "payer_coach", "collection_coach")
        .order_by("lesson_date", "id")
    )
    for refund in refunds:
        amount = max(_money(refund.amount), 0)
        if amount <= 0:
            continue
        is_pending = refund.status == RainRefund.STATUS_PENDING
        status_label = "返金予定・精算未反映" if is_pending else "返金済み・精算反映済み"

        if refund.payer_coach_id == coach_id:
            rain_rows.append(
                {
                    "date_label": _date_label(refund.lesson_date),
                    "lesson_label": refund.lesson_label or "雨天中止レッスン",
                    "direction": "plus",
                    "direction_label": "コート代の戻り",
                    "amount": amount,
                    "status_label": status_label,
                    "is_pending": is_pending,
                    "counterparty_name": _display_name(refund.debit_coach),
                }
            )
            if is_pending:
                rain_pending_total += amount
            else:
                rain_refunded_total += amount

        if refund.debit_coach_id == coach_id and refund.debit_coach_id != refund.payer_coach_id:
            rain_rows.append(
                {
                    "date_label": _date_label(refund.lesson_date),
                    "lesson_label": refund.lesson_label or "雨天中止レッスン",
                    "direction": "minus",
                    "direction_label": "返金分の負担",
                    "amount": amount,
                    "status_label": status_label,
                    "is_pending": is_pending,
                    "counterparty_name": _display_name(refund.payer_coach),
                }
            )

    common_rows, common_policy = _common_expense_rows(snapshot, coach_id=coach_id)
    return {
        "court_rows": court_rows,
        "rain_rows": rain_rows,
        "common_rows": common_rows,
        "court_total": sum(item["own_amount"] for item in court_rows),
        "common_total": sum(item["own_amount"] for item in common_rows),
        "rain_refunded_total": rain_refunded_total,
        "rain_pending_total": rain_pending_total,
        "includes_history_through": common_policy.get("includes_history_through") or "",
    }


@register.inclusion_tag("coach/_common_expense_breakdown.html")
def common_expense_breakdown(settlement):
    if settlement is None:
        return {"expense_rows": [], "expense_total": 0}
    snapshot = dict(getattr(settlement, "calculation_snapshot", None) or {})
    rows, policy = _common_expense_rows(snapshot)
    profit_base_by_coach = snapshot.get(
        "common_expense_profit_base_by_coach"
    ) or {}
    total_profit_base = sum(
        _money(value) for value in profit_base_by_coach.values()
    )
    main_coach_ids = snapshot.get("main_coach_ids") or []
    main_coach_names = snapshot.get("main_coach_names") or []
    allocation_bases = []
    for index, coach_id in enumerate(main_coach_ids):
        profit_base = max(
            _money(
                profit_base_by_coach.get(
                    str(coach_id),
                    profit_base_by_coach.get(coach_id),
                )
            ),
            0,
        )
        allocation_bases.append(
            {
                "coach_name": (
                    main_coach_names[index]
                    if index < len(main_coach_names)
                    else str(coach_id)
                ),
                "profit_base": profit_base,
                "rate": (
                    profit_base * 100 / total_profit_base
                    if total_profit_base > 0
                    else (100 / len(main_coach_ids) if main_coach_ids else 0)
                ),
            }
        )
    return {
        "expense_rows": rows,
        "expense_total": sum(item["amount"] for item in rows),
        "includes_history_through": policy.get("includes_history_through") or "",
        "allocation_bases": allocation_bases,
    }
