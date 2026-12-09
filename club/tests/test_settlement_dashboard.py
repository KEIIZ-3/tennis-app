from django.template.loader import get_template
from django.test import SimpleTestCase

from club.settlement_dashboard import build_dashboard_summary


class SettlementDashboardSummaryTests(SimpleTestCase):
    def test_summary_uses_canonical_monthly_profit_rows(self):
        result = build_dashboard_summary({
            "monthly_profit_rows": [
                {
                    "revenue_total": 15000,
                    "expense_total": 2200,
                    "monthly_profit": 12800,
                    "ticket_revenue": 10000,
                    "cash_revenue": 2000,
                    "stringing_revenue": 3000,
                    "shop_revenue": 0,
                    "court_cost_burden": 1000,
                    "common_expense_burden": 700,
                    "contractor_burden": 500,
                },
                {
                    "revenue_total": 5000,
                    "expense_total": 1000,
                    "monthly_profit": 4000,
                    "ticket_revenue": 5000,
                    "cash_revenue": 0,
                    "stringing_revenue": 0,
                    "shop_revenue": 0,
                    "court_cost_burden": 1000,
                    "common_expense_burden": 0,
                    "contractor_burden": 0,
                },
            ]
        })

        self.assertEqual(result["revenue_total"], 20000)
        self.assertEqual(result["expense_total"], 3200)
        self.assertEqual(result["profit_total"], 16800)
        self.assertEqual(result["revenue_breakdown"][0]["amount"], 17000)
        self.assertEqual(result["expense_breakdown"][0]["amount"], 2000)

    def test_empty_month_is_zero_safe(self):
        result = build_dashboard_summary({"monthly_profit_rows": []})

        self.assertEqual(result["revenue_total"], 0)
        self.assertEqual(result["expense_total"], 0)
        self.assertEqual(result["profit_total"], 0)


class SettlementDashboardTemplateTests(SimpleTestCase):
    def test_dashboard_keeps_required_sections_and_responsive_layout(self):
        source = get_template("coach/admin_settlement.html").template.source

        for label in (
            "当月売上合計",
            "当月経費合計",
            "当月利益",
            "月末会社財布残高",
            "月別 売上・経費・利益推移",
            "売上内訳",
            "経費内訳",
            "月末会社財布残高の推移",
            "コーチ別 売上 / 支払済み",
        ):
            self.assertIn(label, source)
        self.assertIn("{% for item in dashboard_history %}", source)
        self.assertIn("@media(max-width:768px)", source)
        self.assertIn("court_cost_expected_unregistered_rows|length", source)
