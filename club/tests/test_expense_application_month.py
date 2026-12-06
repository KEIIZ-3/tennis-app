from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse

from club.expense_service import update_ball_expense_application_month
from club.models import CoachExpense
from club.settlement_balance_policy import _approved_monthly_expenses
from club.settlement_models import MonthlySettlement
from club.views import _expense_build_note, _expense_meta_row


class ExpenseApplicationMonthTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(
            username="expense-admin", password="password", is_staff=True
        )
        self.coach = user_model.objects.create_user(
            username="expense-coach", password="password", role="coach"
        )
        self.url = reverse("club:coach_expense_manage")

    def create_expense(self, *, expense_date, amount, category=CoachExpense.CATEGORY_OTHER,
                       start=None, end=None, created_by=None):
        return CoachExpense.objects.create(
            expense_date=expense_date,
            category=category,
            amount=amount,
            settlement_period_start=start,
            settlement_period_end=end,
            created_by=created_by or self.admin,
        )

    def test_canonical_application_month_uses_date_for_normal_and_start_for_ball(self):
        normal = self.create_expense(expense_date=date(2026, 9, 15), amount=100)
        ball = self.create_expense(
            expense_date=date(2026, 9, 15), amount=200,
            category=CoachExpense.CATEGORY_BALL,
            start=date(2026, 8, 1), end=date(2026, 10, 1),
        )

        self.assertEqual(_expense_meta_row(normal)["application_month"], date(2026, 9, 1))
        ball_row = _expense_meta_row(ball)
        self.assertEqual(ball_row["application_month"], date(2026, 8, 1))
        self.assertEqual(ball_row["ball_application_month_label"], "2026年8月")

    @patch("club.views.timezone.localdate", return_value=date(2026, 9, 8))
    def test_history_has_all_existing_application_month_groups_and_totals(self, _localdate):
        for expense_date, amount in (
            (date(2026, 7, 15), 1), (date(2026, 8, 15), 10),
            (date(2026, 9, 15), 20), (date(2026, 10, 15), 30),
            (date(2026, 11, 15), 2),
        ):
            self.create_expense(expense_date=expense_date, amount=amount)
        self.create_expense(
            expense_date=date(2026, 9, 20), amount=40,
            category=CoachExpense.CATEGORY_BALL,
            start=date(2026, 8, 1), end=date(2026, 10, 1),
        )
        self.client.force_login(self.admin)

        response = self.client.get(self.url)
        groups = response.context["expense_month_groups"]

        self.assertEqual([group["month"] for group in groups], [
            date(2026, 11, 1), date(2026, 10, 1), date(2026, 9, 1),
            date(2026, 8, 1), date(2026, 7, 1),
        ])
        self.assertEqual([group["total"] for group in groups], [2, 30, 20, 50, 1])
        self.assertEqual(response.context["current_month_total"], 20)

    @patch("club.views.timezone.localdate", return_value=date(2026, 9, 8))
    def test_history_groups_by_category_in_choice_order_with_subtotals(self, _localdate):
        created = [
            self.create_expense(expense_date=date(2026, 9, 10), amount=5000,
                                category=CoachExpense.CATEGORY_BALL,
                                start=date(2026, 9, 1), end=date(2026, 9, 1)),
            self.create_expense(expense_date=date(2026, 9, 12), amount=3000,
                                category=CoachExpense.CATEGORY_BALL,
                                start=date(2026, 9, 1), end=date(2026, 9, 1)),
            self.create_expense(expense_date=date(2026, 9, 15), amount=2000,
                                category=CoachExpense.CATEGORY_COURT),
            self.create_expense(expense_date=date(2026, 9, 22), amount=2500,
                                category=CoachExpense.CATEGORY_COURT),
            self.create_expense(expense_date=date(2026, 9, 18), amount=1000,
                                category=CoachExpense.CATEGORY_OTHER),
        ]
        self.client.force_login(self.admin)

        response = self.client.get(self.url)
        month_group = response.context["expense_month_groups"][0]
        category_groups = month_group["category_groups"]

        self.assertEqual(
            [group["value"] for group in category_groups],
            [CoachExpense.CATEGORY_COURT, CoachExpense.CATEGORY_BALL,
             CoachExpense.CATEGORY_OTHER],
        )
        self.assertEqual([group["subtotal"] for group in category_groups], [4500, 8000, 1000])
        self.assertEqual(month_group["total"], 13500)
        self.assertEqual(sum(group["subtotal"] for group in category_groups), month_group["total"])
        self.assertEqual(
            [row["expense"].id for row in category_groups[0]["rows"]],
            [created[3].id, created[2].id],
        )
        self.assertEqual(
            [row["expense"].category for group in category_groups for row in group["rows"]],
            [CoachExpense.CATEGORY_COURT] * 2
            + [CoachExpense.CATEGORY_BALL] * 2
            + [CoachExpense.CATEGORY_OTHER],
        )

    @patch("club.views.timezone.localdate", return_value=date(2026, 9, 8))
    def test_legacy_category_filter_omits_empty_months_and_does_not_filter_top_summary(self, _localdate):
        self.create_expense(expense_date=date(2026, 8, 20), amount=5000,
                            category=CoachExpense.CATEGORY_BALL,
                            start=date(2026, 8, 1), end=date(2026, 8, 1))
        self.create_expense(expense_date=date(2026, 9, 20), amount=2000,
                            category=CoachExpense.CATEGORY_COURT)
        self.create_expense(expense_date=date(2026, 10, 20), amount=3000,
                            category=CoachExpense.CATEGORY_BALL,
                            start=date(2026, 10, 1), end=date(2026, 10, 1))
        self.client.force_login(self.admin)

        response = self.client.get(self.url, {"category": CoachExpense.CATEGORY_BALL})
        groups = response.context["expense_month_groups"]

        self.assertEqual(len(groups), 2)
        self.assertEqual([group["total"] for group in groups], [3000, 5000])
        self.assertEqual([len(group["category_groups"]) for group in groups], [1, 1])
        self.assertEqual(response.context["selected_history_category"], CoachExpense.CATEGORY_BALL)
        self.assertEqual(response.context["selected_category_mode"], "include")
        self.assertEqual(response.context["selected_history_categories"], [CoachExpense.CATEGORY_BALL])
        self.assertEqual(response.context["current_month_total"], 2000)
        self.assertContains(response, 'name="categories" value="ball" checked', html=False)

        court_response = self.client.get(self.url, {"category": CoachExpense.CATEGORY_COURT})
        self.assertEqual(
            [group["total"] for group in court_response.context["expense_month_groups"]],
            [2000],
        )

    @patch("club.views.timezone.localdate", return_value=date(2026, 9, 8))
    def test_multiple_include_and_exclude_filters_with_aggregate_subtotals(self, _localdate):
        second_coach = get_user_model().objects.create_user(
            username="filter-coach", full_name="絞込 太郎", role="coach"
        )
        self.create_expense(
            expense_date=date(2026, 9, 10), amount=100,
            category=CoachExpense.CATEGORY_COURT, created_by=self.coach,
        )
        self.create_expense(
            expense_date=date(2026, 9, 11), amount=200,
            category=CoachExpense.CATEGORY_SERVER, created_by=self.coach,
        )
        self.create_expense(
            expense_date=date(2026, 8, 12), amount=300,
            category=CoachExpense.CATEGORY_OTHER, created_by=second_coach,
        )
        self.create_expense(
            expense_date=date(2026, 8, 13), amount=400,
            category=CoachExpense.CATEGORY_BALL, created_by=second_coach,
            start=date(2026, 8, 1), end=date(2026, 8, 1),
        )
        self.client.force_login(self.admin)

        included = self.client.get(self.url, {
            "category_mode": "include",
            "categories": [CoachExpense.CATEGORY_SERVER, CoachExpense.CATEGORY_OTHER],
        })
        self.assertEqual(included.context["history_filtered_count"], 2)
        self.assertEqual(included.context["history_filtered_total"], 500)
        self.assertEqual(
            [row["amount"] for row in included.context["history_category_subtotals"]],
            [200, 300],
        )
        self.assertEqual(
            [row["amount"] for row in included.context["history_registrant_subtotals"]],
            [200, 300],
        )

        excluded = self.client.get(self.url, {
            "category_mode": "exclude",
            "categories": [CoachExpense.CATEGORY_COURT, CoachExpense.CATEGORY_BALL],
        })
        self.assertEqual(excluded.context["history_filtered_count"], 2)
        self.assertEqual(excluded.context["history_filtered_total"], 500)

    @patch("club.views.timezone.localdate", return_value=date(2026, 9, 8))
    def test_dashboard_uses_filtered_accounting_rows_for_every_chart(self, _localdate):
        second_coach = get_user_model().objects.create_user(
            username="dashboard-coach", full_name="集計 花子", role="coach"
        )
        self.create_expense(
            expense_date=date(2025, 12, 10), amount=1000,
            category=CoachExpense.CATEGORY_OTHER, created_by=self.coach,
        )
        self.create_expense(
            expense_date=date(2025, 12, 11), amount=9000,
            category=CoachExpense.CATEGORY_COURT, created_by=self.coach,
        )
        self.create_expense(
            expense_date=date(2026, 1, 10), amount=3000,
            category=CoachExpense.CATEGORY_SERVER, created_by=self.coach,
        )
        self.create_expense(
            expense_date=date(2026, 1, 11), amount=2000,
            category=CoachExpense.CATEGORY_SERVER, created_by=second_coach,
        )
        self.client.force_login(self.admin)

        response = self.client.get(self.url, {
            "category_mode": "exclude",
            "categories": CoachExpense.CATEGORY_COURT,
        })

        self.assertEqual(response.context["history_filtered_total"], 6000)
        self.assertEqual(response.context["dashboard_expense_count"], 3)
        self.assertEqual(response.context["dashboard_average_amount"], 2000)
        self.assertEqual(response.context["dashboard_top_category"]["value"], CoachExpense.CATEGORY_SERVER)
        self.assertEqual(response.context["dashboard_top_category"]["ratio"], 83.3)
        self.assertEqual(
            [(row["month"], row["total"]) for row in response.context["dashboard_month_rows"]],
            [(date(2025, 12, 1), 1000), (date(2026, 1, 1), 5000)],
        )
        self.assertEqual(
            [row["amount"] for row in response.context["dashboard_registrant_rows"]],
            [4000, 2000],
        )

    def test_dashboard_zero_result_has_safe_empty_values(self):
        self.client.force_login(self.admin)

        response = self.client.get(self.url)

        self.assertEqual(response.context["dashboard_expense_count"], 0)
        self.assertEqual(response.context["dashboard_average_amount"], 0)
        self.assertIsNone(response.context["dashboard_top_category"])
        self.assertEqual(response.context["dashboard_category_rows"], [])
        self.assertEqual(response.context["dashboard_month_rows"], [])
        self.assertNotContains(response, "NaN")

    def test_empty_and_invalid_new_category_filters_show_all(self):
        self.create_expense(
            expense_date=date(2026, 9, 10), amount=100,
            category=CoachExpense.CATEGORY_COURT,
        )
        self.create_expense(
            expense_date=date(2026, 9, 11), amount=200,
            category=CoachExpense.CATEGORY_OTHER,
        )
        self.client.force_login(self.admin)

        for params in (
            {"category_mode": "include"},
            {"category_mode": "exclude", "categories": "invalid"},
            {"category_mode": "invalid", "categories": CoachExpense.CATEGORY_COURT},
        ):
            with self.subTest(params=params):
                response = self.client.get(self.url, params)
                self.assertEqual(response.context["selected_category_mode"], "all")
                self.assertEqual(response.context["history_filtered_count"], 2)

    def test_no_match_message_and_update_redirect_preserve_filters(self):
        expense = self.create_expense(
            expense_date=date(2026, 9, 10), amount=100,
            category=CoachExpense.CATEGORY_COURT,
        )
        self.client.force_login(self.admin)
        params = "month=2026-09&created_by=all&category_mode=include&categories=server"

        no_match = self.client.get(f"{self.url}?{params}")
        self.assertEqual(no_match.context["expense_month_groups"], [])
        self.assertContains(no_match, "条件に一致する経費がありません")

        response = self.client.post(f"{self.url}?{params}", {
            "action": "update_meta",
            "expense_id": expense.pk,
            "expense_type": "personal",
            "receipt_status": "none",
            "receipt_check_status": "unchecked",
            "approval_status": "approved",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f"{self.url}?{params}")

    @patch("club.views.timezone.localdate", return_value=date(2026, 9, 8))
    def test_all_and_invalid_category_filters_show_all_categories(self, _localdate):
        self.create_expense(expense_date=date(2026, 9, 10), amount=100,
                            category=CoachExpense.CATEGORY_COURT)
        self.create_expense(expense_date=date(2026, 9, 11), amount=200,
                            category=CoachExpense.CATEGORY_OTHER)
        self.client.force_login(self.admin)

        for category in ("all", "not-a-category"):
            with self.subTest(category=category):
                response = self.client.get(self.url, {"category": category})
                month_group = response.context["expense_month_groups"][0]
                self.assertEqual(response.context["selected_history_category"], "all")
                self.assertEqual(len(month_group["category_groups"]), 2)
                self.assertEqual(month_group["total"], 300)

    @patch("club.views.timezone.localdate", return_value=date(2026, 9, 8))
    def test_rows_with_same_expense_date_use_descending_id(self, _localdate):
        older_id = self.create_expense(
            expense_date=date(2026, 9, 10), amount=100,
            category=CoachExpense.CATEGORY_OTHER,
        )
        newer_id = self.create_expense(
            expense_date=date(2026, 9, 10), amount=200,
            category=CoachExpense.CATEGORY_OTHER,
        )
        self.client.force_login(self.admin)

        response = self.client.get(self.url)
        other_group = response.context["expense_month_groups"][0]["category_groups"][0]
        self.assertEqual(
            [row["expense"].id for row in other_group["rows"]],
            [newer_id.id, older_id.id],
        )

    @patch("club.views.timezone.localdate", return_value=date(2026, 9, 8))
    def test_history_groups_by_registrant_with_accounting_subtotals(self, _localdate):
        second_coach = get_user_model().objects.create_user(
            username="second-coach", full_name="清水 峻平", role="coach"
        )
        self.coach.full_name = "飯塚 研太朗"
        self.coach.save(update_fields=["full_name"])
        self.create_expense(
            expense_date=date(2026, 9, 10), amount=0,
            category=CoachExpense.CATEGORY_COURT, created_by=self.coach,
        )
        self.create_expense(
            expense_date=date(2026, 9, 11), amount=1400,
            category=CoachExpense.CATEGORY_COURT, created_by=self.coach,
        )
        self.create_expense(
            expense_date=date(2026, 9, 12), amount=2600,
            category=CoachExpense.CATEGORY_COURT, created_by=second_coach,
        )
        self.client.force_login(self.admin)

        response = self.client.get(self.url)
        category_group = response.context["expense_month_groups"][0]["category_groups"][0]

        self.assertEqual(
            [group["label"] for group in category_group["registrant_groups"]],
            ["飯塚 研太朗", "清水 峻平"],
        )
        self.assertEqual(
            [group["subtotal"] for group in category_group["registrant_groups"]],
            [1400, 2600],
        )
        self.assertEqual(category_group["subtotal"], 4000)
        self.assertEqual(response.context["expense_month_groups"][0]["total"], 4000)
        self.assertContains(response, "0円")

    @patch("club.views.timezone.localdate", return_value=date(2026, 9, 8))
    def test_month_category_and_registrant_filters_work_together(self, _localdate):
        september = self.create_expense(
            expense_date=date(2026, 9, 10), amount=100,
            category=CoachExpense.CATEGORY_COURT, created_by=self.coach,
        )
        self.create_expense(
            expense_date=date(2026, 9, 11), amount=200,
            category=CoachExpense.CATEGORY_OTHER, created_by=self.coach,
        )
        self.create_expense(
            expense_date=date(2026, 8, 10), amount=300,
            category=CoachExpense.CATEGORY_COURT, created_by=self.admin,
        )
        self.client.force_login(self.admin)

        month_response = self.client.get(self.url, {"month": "2026-09"})
        self.assertEqual(len(month_response.context["expense_month_groups"]), 1)
        self.assertEqual(month_response.context["expense_month_groups"][0]["total"], 300)

        registrant_response = self.client.get(self.url, {"created_by": str(self.coach.pk)})
        self.assertEqual(
            sum(group["total"] for group in registrant_response.context["expense_month_groups"]),
            300,
        )

        combined_response = self.client.get(self.url, {
            "month": "2026-09",
            "category": CoachExpense.CATEGORY_COURT,
            "created_by": str(self.coach.pk),
        })
        groups = combined_response.context["expense_month_groups"]
        self.assertEqual(groups[0]["total"], 100)
        self.assertEqual(groups[0]["category_groups"][0]["rows"][0]["expense"], september)
        self.assertContains(combined_response, '<option value="2026-09" selected>', html=False)
        self.assertContains(combined_response, f'<option value="{self.coach.pk}" selected>', html=False)

    @patch("club.views.timezone.localdate", return_value=date(2026, 9, 8))
    def test_unassigned_and_voided_expenses_remain_visible_but_voided_is_not_totaled(self, _localdate):
        CoachExpense.objects.create(
            expense_date=date(2026, 9, 10),
            category=CoachExpense.CATEGORY_COURT,
            amount=0,
            created_by=None,
        )
        self.create_expense(
            expense_date=date(2026, 9, 11), amount=5000,
            category=CoachExpense.CATEGORY_COURT,
        ).__class__.objects.filter(expense_date=date(2026, 9, 11)).update(
            note=_expense_build_note(
                "取消記録",
                expense_type="personal",
                receipt_status="none",
                receipt_check_status="unchecked",
                approval_status="voided",
            )
        )
        self.client.force_login(self.admin)

        response = self.client.get(self.url)
        month_group = response.context["expense_month_groups"][0]

        self.assertEqual(month_group["total"], 0)
        self.assertEqual(response.context["dashboard_expense_count"], 1)
        self.assertEqual(response.context["dashboard_registrant_rows"][0]["amount"], 0)
        self.assertContains(response, "登録者なし")
        self.assertContains(response, "取消済み")
        self.assertContains(response, "desktop-table-area")
        self.assertContains(response, "mobile-expense-card")

    @patch("club.views.timezone.localdate", return_value=date(2026, 9, 8))
    def test_moving_ball_changes_history_group_and_totals(self, _localdate):
        expense = self.create_expense(
            expense_date=date(2026, 9, 8), amount=7568,
            category=CoachExpense.CATEGORY_BALL,
            start=date(2026, 9, 1), end=date(2026, 9, 1),
        )
        self.client.force_login(self.admin)
        self.client.post(self.url, {
            "action": "update_meta", "expense_id": expense.pk,
            "ball_application_month": "2026-10",
        })

        response = self.client.get(self.url, {"category": CoachExpense.CATEGORY_BALL})
        groups = response.context["expense_month_groups"]
        self.assertEqual([group["total"] for group in groups], [7568])
        self.assertEqual(groups[0]["category_groups"][0]["subtotal"], 7568)

    def test_create_ball_uses_one_application_month_for_both_internal_fields(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.url, data={
            "action": "create", "expense_date": "2026-09-08", "expense_type": "common",
            "category": "ball", "amount": "7568", "receipt_status": "none",
            "receipt_check_status": "unchecked", "approval_status": "approved",
            "ball_application_month": "2026-10",
        })
        self.assertEqual(response.status_code, 302)
        expense = CoachExpense.objects.get()
        self.assertEqual(expense.settlement_period_start, date(2026, 10, 1))
        self.assertEqual(expense.settlement_period_end, date(2026, 10, 1))

    def test_admin_can_move_ball_and_non_admin_post_cannot(self):
        expense = self.create_expense(
            expense_date=date(2026, 9, 8), amount=7568,
            category=CoachExpense.CATEGORY_BALL,
            start=date(2026, 9, 1), end=date(2026, 9, 1),
        )
        payload = {
            "action": "update_meta", "expense_id": expense.pk,
            "ball_application_month": "2026-10",
        }
        self.client.force_login(self.coach)
        self.client.post(self.url, payload)
        expense.refresh_from_db()
        self.assertEqual(expense.settlement_period_start, date(2026, 9, 1))

        self.client.force_login(self.admin)
        self.client.post(self.url, payload)
        expense.refresh_from_db()
        self.assertEqual(expense.settlement_period_start, date(2026, 10, 1))
        self.assertEqual(expense.settlement_period_end, date(2026, 10, 1))

    def test_move_rejects_closed_old_or_new_month_without_database_change(self):
        for closed_month in (9, 10):
            with self.subTest(closed_month=closed_month):
                expense = self.create_expense(
                    expense_date=date(2026, 11, 8), amount=100,
                    category=CoachExpense.CATEGORY_BALL,
                    start=date(2026, 9, 1), end=date(2026, 9, 1),
                )
                MonthlySettlement.objects.create(
                    year=2026, month=closed_month, status=MonthlySettlement.STATUS_CLOSED
                )
                self.client.force_login(self.admin)
                self.client.post(self.url, {
                    "action": "update_meta", "expense_id": expense.pk,
                    "ball_application_month": "2026-10",
                })
                expense.refresh_from_db()
                self.assertEqual(expense.settlement_period_start, date(2026, 9, 1))
                MonthlySettlement.objects.all().delete()
                expense.delete()

    def test_closed_expense_date_does_not_block_application_month_move(self):
        expense = self.create_expense(
            expense_date=date(2026, 7, 25), amount=7568,
            category=CoachExpense.CATEGORY_BALL,
            start=date(2026, 9, 1), end=date(2026, 9, 1),
        )
        july = MonthlySettlement.objects.create(
            year=2026,
            month=7,
            status=MonthlySettlement.STATUS_CLOSED,
            calculation_snapshot={"marker": "unchanged"},
            closing_balance=321,
        )
        MonthlySettlement.objects.create(year=2026, month=9)
        MonthlySettlement.objects.create(year=2026, month=10)
        before_updated_at = july.updated_at
        self.client.force_login(self.admin)

        response = self.client.post(self.url, {
            "action": "update_meta", "expense_id": expense.pk,
            "ball_application_month": "2026-10",
        })

        self.assertEqual(response.status_code, 302)
        expense.refresh_from_db()
        self.assertEqual(expense.settlement_period_start, date(2026, 10, 1))
        self.assertEqual(expense.settlement_period_end, date(2026, 10, 1))
        july.refresh_from_db()
        self.assertEqual(july.status, MonthlySettlement.STATUS_CLOSED)
        self.assertEqual(july.calculation_snapshot, {"marker": "unchanged"})
        self.assertEqual(july.closing_balance, 321)
        self.assertEqual(july.updated_at, before_updated_at)
        september = _approved_monthly_expenses(date(2026, 9, 1), date(2026, 10, 1))
        october = _approved_monthly_expenses(date(2026, 10, 1), date(2026, 11, 1))
        self.assertEqual(september, [])
        self.assertEqual([row["amount"] for row in october], [7568])
        self.assertEqual(sum(row["amount"] for row in september + october), 7568)

    def test_application_month_service_keeps_normal_save_closed_month_protection(self):
        expense = self.create_expense(
            expense_date=date(2026, 7, 25), amount=7568,
            category=CoachExpense.CATEGORY_BALL,
            start=date(2026, 9, 1), end=date(2026, 9, 1),
        )
        MonthlySettlement.objects.create(
            year=2026, month=7, status=MonthlySettlement.STATUS_CLOSED
        )
        with self.assertRaises(ValidationError):
            expense.save(update_fields=["note"])

    def test_service_rejects_non_admin_and_reports_closed_target_month(self):
        expense = self.create_expense(
            expense_date=date(2026, 10, 25), amount=7568,
            category=CoachExpense.CATEGORY_BALL,
            start=date(2026, 10, 1), end=date(2026, 10, 1),
        )
        MonthlySettlement.objects.create(
            year=2026, month=7, status=MonthlySettlement.STATUS_CLOSED
        )
        with self.assertRaises(PermissionDenied):
            update_ball_expense_application_month(
                expense=expense,
                application_month=date(2026, 9, 1),
                user=self.coach,
            )
        self.client.force_login(self.admin)
        response = self.client.post(self.url, {
            "action": "update_meta", "expense_id": expense.pk,
            "ball_application_month": "2026-07",
        }, follow=True)
        self.assertContains(response, "2026年7月は締め済みのため、適用月に指定できません。")
        expense.refresh_from_db()
        self.assertEqual(expense.settlement_period_start, date(2026, 10, 1))

    def test_legacy_ball_is_counted_once_in_start_month(self):
        self.create_expense(
            expense_date=date(2026, 9, 8), amount=7568,
            category=CoachExpense.CATEGORY_BALL,
            start=date(2026, 7, 1), end=date(2026, 9, 1),
        )
        july = _approved_monthly_expenses(date(2026, 7, 1), date(2026, 8, 1))
        august = _approved_monthly_expenses(date(2026, 8, 1), date(2026, 9, 1))
        self.assertEqual([row["amount"] for row in july], [7568])
        self.assertEqual(august, [])
