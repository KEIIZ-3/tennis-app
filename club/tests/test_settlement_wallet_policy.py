from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.template.loader import get_template
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from club.models import CoachAvailability, Court, Reservation

from club.settlement_balance_policy import (
    _apply_wallet_policy,
    _automatic_court_cost,
    _ball_expense_amount_for_month,
    _canonical_balance_carry_in_by_coach,
    _build_other_expense_policy,
    _court_transfer_allocation,
    _held_execution_reservations,
    _held_participant_count_by_coach,
    _lighting_start_hour,
    _negative_carry_in_by_coach,
    _rain_refund_policy,
    _reimbursement_balance_carry_in_by_coach,
    _salary_balance_carry_in_by_coach,
    _unpaid_salary_carry_in_by_coach,
    _unregistered_court_cost_rows,
)
from club.settlement_service import matching_active_payment
from club.settlement_coach_calculation import canonical_settlement_balance
from club.settlement_models import (
    CoachMonthlySettlement,
    MonthlySettlement,
    SettlementPayment,
)


class SettlementCarryInDatabaseTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.coaches = [
            User.objects.create_user(
                username=f"carry_coach_{index}", role=User.ROLE_COACH
            )
            for index in range(3)
        ]
        self.july = MonthlySettlement.objects.create(
            year=2026,
            month=7,
            status=MonthlySettlement.STATUS_DRAFT,
        )

    def _row(
        self,
        coach,
        *,
        entitlement,
        unpaid,
        negative_carry=0,
        salary_due=None,
        reimbursement_due=0,
        reimbursement_unpaid=0,
    ):
        return CoachMonthlySettlement.objects.create(
            monthly_settlement=self.july,
            coach=coach,
            salary_due=max(entitlement, 0) if salary_due is None else salary_due,
            salary_unpaid=unpaid,
            reimbursement_due=reimbursement_due,
            reimbursement_unpaid=reimbursement_unpaid,
            calculation_snapshot={
                "wallet_final_entitlement": entitlement,
                "negative_carry": negative_carry,
            },
        )

    def _payment(self, coach, amount, *, reversed=False, payment_type="salary"):
        SettlementPayment.objects.bulk_create([
            SettlementPayment(
                monthly_settlement=self.july,
                coach=coach,
                payment_type=payment_type,
                amount=amount,
                paid_date=date(2026, 7, 31),
                is_reversed=reversed,
            )
        ])

    def test_production_equivalent_draft_month_carries_salary_and_negative_balances(self):
        self._row(self.coaches[0], entitlement=19034, unpaid=19034)
        self._row(
            self.coaches[1], entitlement=-17281, unpaid=0,
            negative_carry=17281,
        )
        self._row(self.coaches[2], entitlement=30781, unpaid=30781)
        coach_ids = [coach.pk for coach in self.coaches]

        self.assertEqual(
            _unpaid_salary_carry_in_by_coach(2026, 8, coach_ids),
            {
                self.coaches[0].pk: 19034,
                self.coaches[1].pk: -17281,
                self.coaches[2].pk: 30781,
            },
        )
        self.assertEqual(
            _negative_carry_in_by_coach(2026, 8, coach_ids),
            {self.coaches[1].pk: 17281},
        )
        self.assertEqual(
            _negative_carry_in_by_coach(2026, 8, coach_ids),
            {self.coaches[1].pk: 17281},
        )

    def test_active_partial_and_full_payments_leave_only_salary_remainder(self):
        self._row(self.coaches[0], entitlement=19034, unpaid=19034)
        self._row(self.coaches[1], entitlement=19034, unpaid=19034)
        self._payment(self.coaches[0], 12000)
        self._payment(self.coaches[1], 19034)

        self.assertEqual(
            _unpaid_salary_carry_in_by_coach(
                2026, 8, [coach.pk for coach in self.coaches]
            ),
            {self.coaches[0].pk: 7034},
        )

    def test_salary_due_remainder_is_carried_without_reimbursement(self):
        self._row(
            self.coaches[0],
            entitlement=29497,
            salary_due=29497,
            unpaid=7497,
        )
        self._payment(self.coaches[0], 22000)

        self.assertEqual(
            _unpaid_salary_carry_in_by_coach(2026, 8, [self.coaches[0].pk]),
            {self.coaches[0].pk: 7497},
        )

    def test_reimbursement_entitlement_is_not_salary_carry(self):
        row = self._row(
            self.coaches[0],
            entitlement=29497,
            salary_due=22000,
            unpaid=0,
            reimbursement_due=7497,
            reimbursement_unpaid=7497,
        )
        self._payment(self.coaches[0], 22000)

        self.assertEqual(
            _unpaid_salary_carry_in_by_coach(2026, 8, [self.coaches[0].pk]),
            {},
        )
        row.refresh_from_db()
        self.assertEqual(row.reimbursement_unpaid, 7497)

    def test_closed_month_uses_saved_salary_due_without_changing_snapshot(self):
        self.july.status = MonthlySettlement.STATUS_CLOSED
        self.july.save(update_fields=["status"])
        row = self._row(
            self.coaches[0],
            entitlement=29497,
            salary_due=22000,
            unpaid=0,
            reimbursement_due=7497,
            reimbursement_unpaid=7497,
        )
        self._payment(self.coaches[0], 22000)
        snapshot = dict(row.calculation_snapshot)

        self.assertEqual(
            _unpaid_salary_carry_in_by_coach(2026, 8, [self.coaches[0].pk]),
            {},
        )
        row.refresh_from_db()
        self.assertEqual(row.calculation_snapshot, snapshot)

    def test_reversed_payment_does_not_reduce_carry(self):
        self._row(self.coaches[0], entitlement=19034, unpaid=7034)
        self._payment(self.coaches[0], 12000, reversed=True)

        self.assertEqual(
            _unpaid_salary_carry_in_by_coach(2026, 8, [self.coaches[0].pk]),
            {self.coaches[0].pk: 19034},
        )

    def test_reimbursement_payment_does_not_reduce_salary_carry(self):
        self._row(self.coaches[0], entitlement=12221, unpaid=221)
        self._payment(self.coaches[0], 12000)
        self._payment(
            self.coaches[0], 3000,
            payment_type=SettlementPayment.PAYMENT_TYPE_REIMBURSEMENT,
        )

        self.assertEqual(
            _unpaid_salary_carry_in_by_coach(2026, 8, [self.coaches[0].pk]),
            {self.coaches[0].pk: 221},
        )

    def test_reimbursement_only_and_reversed_reimbursement_do_not_reduce_salary_carry(self):
        self._row(self.coaches[0], entitlement=12221, unpaid=12221)
        self._payment(
            self.coaches[0], 3000,
            payment_type=SettlementPayment.PAYMENT_TYPE_REIMBURSEMENT,
        )
        self._payment(
            self.coaches[0], 2000, reversed=True,
            payment_type=SettlementPayment.PAYMENT_TYPE_REIMBURSEMENT,
        )

        self.assertEqual(
            _unpaid_salary_carry_in_by_coach(2026, 8, [self.coaches[0].pk]),
            {self.coaches[0].pk: 12221},
        )

    def test_salary_overpayment_is_carried_as_a_negative_balance(self):
        self._row(self.coaches[0], entitlement=10000, unpaid=0)
        self._payment(self.coaches[0], 15000)

        self.assertEqual(
            _salary_balance_carry_in_by_coach(
                2026, 8, [self.coaches[0].pk]
            ),
            {self.coaches[0].pk: -5000},
        )

    def test_zero_salary_due_overpayment_is_carried(self):
        self._row(self.coaches[0], entitlement=0, unpaid=0)
        self._payment(self.coaches[0], 10000)

        self.assertEqual(
            _salary_balance_carry_in_by_coach(
                2026, 8, [self.coaches[0].pk]
            ),
            {self.coaches[0].pk: -10000},
        )

    def test_reimbursement_balances_are_signed_and_separate(self):
        self._row(
            self.coaches[0], entitlement=221, unpaid=221,
            reimbursement_due=16000, reimbursement_unpaid=16000,
        )
        self._row(
            self.coaches[1], entitlement=10000, unpaid=0,
            reimbursement_due=5000, reimbursement_unpaid=0,
        )
        self._payment(self.coaches[0], 12000)
        self._payment(
            self.coaches[1], 8000,
            payment_type=SettlementPayment.PAYMENT_TYPE_REIMBURSEMENT,
        )
        self._payment(
            self.coaches[1], 2000, reversed=True,
            payment_type=SettlementPayment.PAYMENT_TYPE_REIMBURSEMENT,
        )

        coach_ids = [coach.pk for coach in self.coaches]
        self.assertEqual(
            _salary_balance_carry_in_by_coach(2026, 8, coach_ids),
            {self.coaches[0].pk: -11779, self.coaches[1].pk: 10000},
        )
        self.assertEqual(
            _reimbursement_balance_carry_in_by_coach(2026, 8, coach_ids),
            {self.coaches[0].pk: 16000, self.coaches[1].pk: -3000},
        )

    def test_canonical_snapshot_balance_prevents_legacy_negative_double_count(self):
        row = self._row(
            self.coaches[0], entitlement=-5000, unpaid=0,
            negative_carry=5000,
        )
        row.calculation_snapshot.update({"salary_balance": -7000})
        row.save(update_fields=["calculation_snapshot"])

        self.assertEqual(
            _salary_balance_carry_in_by_coach(
                2026, 8, [self.coaches[0].pk]
            ),
            {self.coaches[0].pk: -7000},
        )

    def test_canonical_carry_uses_saved_net_closing_balances(self):
        balances = [4414, 7497, 2663]
        for coach, balance in zip(self.coaches, balances):
            row = self._row(coach, entitlement=balance, unpaid=balance)
            row.calculation_snapshot["closing_compensation_balance"] = balance
            row.save(update_fields=["calculation_snapshot"])

        self.assertEqual(
            _canonical_balance_carry_in_by_coach(
                2026, 8, [coach.pk for coach in self.coaches]
            ),
            {coach.pk: balance for coach, balance in zip(self.coaches, balances)},
        )

    def test_august_combined_payments_leave_expected_september_carries(self):
        august = MonthlySettlement.objects.create(year=2026, month=8)
        final_amounts = [61414, 29497, 64663]
        payments = [57000, 22000, 62000]
        expected = [4414, 7497, 2663]
        for coach, final_amount, payment in zip(
            self.coaches, final_amounts, payments
        ):
            CoachMonthlySettlement.objects.create(
                monthly_settlement=august,
                coach=coach,
                salary_due=max(final_amount, 0),
                calculation_snapshot={"wallet_final_entitlement": final_amount},
            )
            SettlementPayment.objects.bulk_create([SettlementPayment(
                monthly_settlement=august,
                coach=coach,
                payment_type=SettlementPayment.PAYMENT_TYPE_SALARY,
                amount=payment,
                paid_date=date(2026, 8, 29),
            )])

        self.assertEqual(
            _canonical_balance_carry_in_by_coach(
                2026, 9, [coach.pk for coach in self.coaches]
            ),
            {coach.pk: balance for coach, balance in zip(self.coaches, expected)},
        )

    def test_negative_salary_component_is_not_overpayment_when_net_is_positive(self):
        self.assertEqual(
            canonical_settlement_balance(-47596, 52010, 0),
            4414,
        )
        self.assertGreater(canonical_settlement_balance(-5000, 8000, 0), 0)

    def test_canonical_carry_nets_salary_and_reimbursement_components(self):
        row = self._row(
            self.coaches[0], entitlement=4414, unpaid=4414,
            salary_due=0, reimbursement_due=52010,
        )
        row.calculation_snapshot.update({
            "salary_balance": -47596,
            "reimbursement_balance": 52010,
            "closing_compensation_balance": 4414,
        })
        row.save(update_fields=["calculation_snapshot"])

        self.assertEqual(
            _canonical_balance_carry_in_by_coach(2026, 8, [self.coaches[0].pk]),
            {self.coaches[0].pk: 4414},
        )

    def test_canonical_carry_is_negative_only_after_actual_overpayment(self):
        self._row(self.coaches[0], entitlement=10000, unpaid=0)
        self._payment(self.coaches[0], 12000)

        self.assertEqual(
            _canonical_balance_carry_in_by_coach(2026, 8, [self.coaches[0].pk]),
            {self.coaches[0].pk: -2000},
        )


class SettlementWalletCourtCostTests(TestCase):
    def _reservation(self, start_at, end_at, court_count=1):
        return SimpleNamespace(
            start_at=timezone.make_aware(start_at),
            end_at=timezone.make_aware(end_at),
            court_count=court_count,
        )

    def test_lighting_start_hour_by_season(self):
        self.assertEqual(_lighting_start_hour(datetime(2026, 3, 1).date()), 18)
        self.assertEqual(_lighting_start_hour(datetime(2026, 5, 1).date()), 19)
        self.assertEqual(_lighting_start_hour(datetime(2026, 9, 30).date()), 18)
        self.assertEqual(_lighting_start_hour(datetime(2026, 10, 1).date()), 17)
        self.assertEqual(_lighting_start_hour(datetime(2026, 2, 28).date()), 17)

    def test_legacy_ball_expense_uses_full_amount_only_in_start_month(self):
        expense = SimpleNamespace(
            amount=37840,
            expense_date=datetime(2026, 5, 10).date(),
            settlement_period_start=date(2026, 7, 1),
            settlement_period_end=date(2026, 9, 1),
        )
        meta = {}

        july = _ball_expense_amount_for_month(
            expense,
            meta,
            datetime(2026, 7, 1).date(),
            datetime(2026, 8, 1).date(),
        )
        august = _ball_expense_amount_for_month(
            expense,
            meta,
            datetime(2026, 8, 1).date(),
            datetime(2026, 9, 1).date(),
        )
        september = _ball_expense_amount_for_month(
            expense,
            meta,
            datetime(2026, 9, 1).date(),
            datetime(2026, 10, 1).date(),
        )
        october = _ball_expense_amount_for_month(
            expense,
            meta,
            datetime(2026, 10, 1).date(),
            datetime(2026, 11, 1).date(),
        )

        self.assertEqual(july, 37840)
        self.assertIsNone(august)
        self.assertIsNone(september)
        self.assertIsNone(october)

    def test_weekday_two_hour_court_without_lighting(self):
        reservation = self._reservation(
            datetime(2026, 7, 1, 15, 0),
            datetime(2026, 7, 1, 17, 0),
        )

        self.assertEqual(_automatic_court_cost(reservation), 1800)

    def test_weekday_two_hour_court_with_summer_lighting(self):
        reservation = self._reservation(
            datetime(2026, 7, 1, 19, 0),
            datetime(2026, 7, 1, 21, 0),
        )

        self.assertEqual(_automatic_court_cost(reservation), 2600)

    def test_weekend_two_hour_court_with_summer_lighting(self):
        reservation = self._reservation(
            datetime(2026, 7, 4, 19, 0),
            datetime(2026, 7, 4, 21, 0),
        )

        self.assertEqual(_automatic_court_cost(reservation), 3200)

    def test_multiple_courts_are_multiplied(self):
        reservation = self._reservation(
            datetime(2026, 7, 4, 19, 0),
            datetime(2026, 7, 4, 21, 0),
            court_count=2,
        )

        self.assertEqual(_automatic_court_cost(reservation), 6400)

    @patch("club.settlement_models.CoachMonthlySettlement.objects.filter")
    def test_negative_carry_uses_previous_month_regardless_of_status(self, filter_mock):
        filter_mock.return_value.values.return_value = [
            {
                "coach_id": 2,
                "calculation_snapshot": {"negative_carry": 2080},
            }
        ]

        carry = _negative_carry_in_by_coach(2026, 8, [1, 2, 3])

        self.assertEqual(carry, {2: 2080})
        filter_mock.assert_called_once_with(
            monthly_settlement__year=2026,
            monthly_settlement__month=7,
            coach_id__in=[1, 2, 3],
        )
    @patch("club.settlement_models.CoachMonthlySettlement.objects.filter")
    def test_negative_carry_crosses_year_boundary(self, filter_mock):
        filter_mock.return_value.values.return_value = []

        carry = _negative_carry_in_by_coach(2027, 1, [2])

        self.assertEqual(carry, {})
        filter_mock.assert_called_once_with(
            monthly_settlement__year=2026,
            monthly_settlement__month=12,
            coach_id__in=[2],
        )

    @patch("club.settlement_models.SettlementPayment.objects.filter")
    @patch("club.settlement_models.CoachMonthlySettlement.objects.filter")
    def test_unpaid_salary_carry_uses_previous_month_payment_balance(
        self, filter_mock, payment_filter_mock
    ):
        filter_mock.return_value.values.return_value = [
            {
                "monthly_settlement_id": 10,
                "coach_id": 1,
                "salary_due": 221,
                "salary_unpaid": 221,
                "calculation_snapshot": {"wallet_final_entitlement": 7718},
            },
            {
                "monthly_settlement_id": 10,
                "coach_id": 2,
                "salary_due": 100,
                "salary_unpaid": 0,
                "calculation_snapshot": {"wallet_final_entitlement": 100},
            },
        ]
        payment_filter_mock.return_value.values.return_value.annotate.return_value = [
            {"monthly_settlement_id": 10, "coach_id": 2, "total": 100}
        ]

        carry = _unpaid_salary_carry_in_by_coach(2026, 8, [1, 2, 3])

        self.assertEqual(carry, {1: 221})
        filter_mock.assert_called_once_with(
            monthly_settlement__year=2026,
            monthly_settlement__month=7,
            coach_id__in=[1, 2, 3],
        )
        payment_filter_mock.assert_called_once_with(
            monthly_settlement_id__in={10},
            coach_id__in=[1, 2, 3],
            payment_type=SettlementPayment.PAYMENT_TYPE_SALARY,
            is_reversed=False,
        )
    def test_ball_expense_without_target_month_is_not_counted(self):
        expense = SimpleNamespace(
            amount=7568,
            expense_date=datetime(2026, 7, 25).date(),
            settlement_period_start=None,
            settlement_period_end=None,
        )

        self.assertIsNone(
            _ball_expense_amount_for_month(
                expense,
                {},
                datetime(2026, 7, 1).date(),
                datetime(2026, 8, 1).date(),
            )
        )

    def test_future_ball_target_month_is_not_counted_in_past(self):
        expense = SimpleNamespace(
            amount=7568,
            expense_date=datetime(2026, 7, 25).date(),
            settlement_period_start=date(2026, 8, 1),
            settlement_period_end=date(2026, 8, 1),
        )
        meta = {}

        self.assertIsNone(
            _ball_expense_amount_for_month(
                expense,
                meta,
                datetime(2026, 7, 1).date(),
                datetime(2026, 8, 1).date(),
            )
        )
        self.assertEqual(
            _ball_expense_amount_for_month(
                expense,
                meta,
                datetime(2026, 8, 1).date(),
                datetime(2026, 9, 1).date(),
            ),
            7568,
        )

    def test_court_transfer_is_applied_in_wallet_policy(self):
        expense = SimpleNamespace(pk=10)
        allocation = _court_transfer_allocation(
            [
                {
                    "expense": expense,
                    "amount": 1001,
                    "meta": {
                        "record_kind": "court_transfer",
                        "payer_coach_id": "3",
                        "using_coach_ids": [1, "2", 2, 999],
                    },
                }
            ],
            eligible_coach_ids=[1, 2, 3],
        )

        self.assertEqual(allocation["burden_by_coach"], {1: 501, 2: 500})
        self.assertEqual(allocation["reimbursement_by_coach"], {3: 1001})
        self.assertEqual(allocation["expense_ids"], {10})
        self.assertEqual(allocation["total"], 1001)

    def test_company_wallet_court_transfer_has_burden_without_reimbursement(self):
        allocation = _court_transfer_allocation(
            [
                {
                    "expense": SimpleNamespace(pk=14),
                    "amount": 2400,
                    "meta": {
                        "record_kind": "court_transfer",
                        "payer_kind": "company_wallet",
                        "payer_coach_id": None,
                        "payer_coach_name": "会社の財布",
                        "using_coach_ids": [1],
                    },
                }
            ],
            eligible_coach_ids=[1, 2, 3],
        )

        self.assertEqual(allocation["burden_by_coach"], {1: 2400})
        self.assertEqual(allocation["reimbursement_by_coach"], {})
        self.assertEqual(allocation["company_paid_total"], 2400)
        self.assertEqual(allocation["detail_rows"][0]["payer_name"], "会社の財布")

    def test_company_wallet_contractor_court_transfer_is_shared(self):
        allocation = _court_transfer_allocation(
            [{
                "expense": SimpleNamespace(pk=15),
                "amount": 3000,
                "meta": {
                    "record_kind": "court_transfer",
                    "payer_kind": "company_wallet",
                    "using_coach_ids": [4],
                },
            }],
            eligible_coach_ids=[1, 2, 3, 4],
            main_coach_ids=[1, 2, 3],
            contractor_coach_ids=[4],
        )

        self.assertEqual(
            allocation["burden_by_coach"], {1: 1000, 2: 1000, 3: 1000}
        )
        self.assertEqual(allocation["reimbursement_by_coach"], {})
        self.assertEqual(allocation["company_paid_total"], 3000)

    def test_non_transfer_court_expense_is_not_allocated_twice(self):
        allocation = _court_transfer_allocation(
            [
                {
                    "expense": SimpleNamespace(pk=11),
                    "amount": 2400,
                    "meta": {
                        "expense_type": "common",
                        "payer_coach_id": 3,
                        "using_coach_ids": [1, 2],
                    },
                }
            ],
            eligible_coach_ids=[1, 2, 3],
        )

        self.assertEqual(allocation["burden_by_coach"], {})
        self.assertEqual(allocation["reimbursement_by_coach"], {})
        self.assertEqual(allocation["expense_ids"], set())
        self.assertEqual(allocation["total"], 0)

    def test_duplicate_court_transfers_use_only_latest_record(self):
        allocation = _court_transfer_allocation(
            [
                {
                    "expense": SimpleNamespace(pk=10),
                    "amount": 3200,
                    "meta": {
                        "record_kind": "court_transfer",
                        "availability_id": 50,
                        "payer_coach_id": 2,
                        "using_coach_ids": [2],
                    },
                },
                {
                    "expense": SimpleNamespace(pk=11),
                    "amount": 4200,
                    "meta": {
                        "record_kind": "court_transfer",
                        "availability_id": 50,
                        "payer_coach_id": 2,
                        "using_coach_ids": [2],
                    },
                },
            ],
            eligible_coach_ids=[1, 2, 3],
            main_coach_ids=[1, 2, 3],
        )

        self.assertEqual(allocation["burden_by_coach"], {2: 4200})
        self.assertEqual(allocation["reimbursement_by_coach"], {2: 4200})
        self.assertEqual(allocation["total"], 4200)

    def test_rain_canceled_availability_excludes_all_duplicate_court_records(self):
        allocation = _court_transfer_allocation(
            [
                {
                    "expense": SimpleNamespace(pk=20),
                    "amount": 3200,
                    "meta": {
                        "record_kind": "court_transfer",
                        "availability_id": 60,
                        "payer_coach_id": 2,
                        "using_coach_ids": [2],
                    },
                },
                {
                    "expense": SimpleNamespace(pk=21),
                    "amount": 4200,
                    "meta": {
                        "record_kind": "court_transfer",
                        "availability_id": 60,
                        "payer_coach_id": 2,
                        "using_coach_ids": [2],
                    },
                },
            ],
            eligible_coach_ids=[1, 2, 3],
            main_coach_ids=[1, 2, 3],
            excluded_availability_ids={60},
        )

        self.assertEqual(allocation["burden_by_coach"], {})
        self.assertEqual(allocation["reimbursement_by_coach"], {})
        self.assertEqual(allocation["total"], 0)

    @patch("club.settlement_views.SettlementPayment.objects.select_for_update")
    def test_identical_settlement_payment_lookup_prevents_duplicate(
        self,
        select_for_update_mock,
    ):
        existing = SimpleNamespace(pk=99)
        select_for_update_mock.return_value.filter.return_value.first.return_value = (
            existing
        )

        result = matching_active_payment(
            settlement=SimpleNamespace(pk=1),
            coach=SimpleNamespace(pk=2),
            payment_type="salary",
            amount=13865,
            paid_date=date(2026, 7, 25),
            note="7月分",
        )

        self.assertIs(result, existing)
        select_for_update_mock.return_value.filter.assert_called_once_with(
            monthly_settlement=SimpleNamespace(pk=1),
            coach=SimpleNamespace(pk=2),
            payment_type="salary",
            amount=13865,
            paid_date=date(2026, 7, 25),
            note="7月分",
            is_reversed=False,
        )

    @patch("club.settlement_balance_policy._approved_monthly_expenses")
    def test_personal_business_expense_is_excluded_from_payroll(self, expenses_mock):
        expenses_mock.return_value = [
            {
                "expense": SimpleNamespace(pk=20),
                "amount": 14740,
                "payer_id": 1,
                "expense_type": "personal",
                "is_court": False,
            },
            {
                "expense": SimpleNamespace(pk=21),
                "amount": 7800,
                "payer_id": None,
                "expense_type": "common",
                "is_court": False,
            },
        ]

        policy = _build_other_expense_policy(2026, 7, [1, 2, 3])

        self.assertEqual(policy["expense_total"], 7800)
        self.assertEqual(policy["burden_by_coach"], {1: 2600, 2: 2600, 3: 2600})
        self.assertEqual(policy["ball_burden_by_coach"], {})
        self.assertEqual(
            policy["other_burden_by_coach"],
            {1: 2600, 2: 2600, 3: 2600},
        )
        self.assertEqual(policy["reimbursement_by_coach"], {})
        self.assertEqual([row["expense_id"] for row in policy["detail_rows"]], [21])

    @patch("club.settlement_balance_policy._approved_monthly_expenses")
    def test_non_ball_common_expenses_are_split_by_same_profit_ratio(
        self,
        expenses_mock,
    ):
        expenses_mock.return_value = [
            {
                "expense": SimpleNamespace(pk=24, category="server"),
                "amount": 10000,
                "payer_id": 1,
                "expense_type": "common",
                "is_court": False,
            },
            {
                "expense": SimpleNamespace(pk=25, category="other"),
                "amount": 5000,
                "payer_id": 2,
                "expense_type": "common",
                "is_court": False,
            },
        ]

        policy = _build_other_expense_policy(
            2026,
            9,
            [1, 2, 3],
            {1: 100000, 2: 60000, 3: 40000},
        )

        self.assertEqual(policy["burden_by_coach"], {1: 7500, 2: 4500, 3: 3000})
        self.assertEqual(policy["other_burden_by_coach"], policy["burden_by_coach"])
        self.assertEqual(policy["other_reimbursement_by_coach"], {1: 5000, 2: 3500})
        self.assertEqual(policy["reimbursement_total"], 8500)
        self.assertTrue(
            all(
                row["burden_rule"] == "当月利益比例"
                for row in policy["detail_rows"]
            )
        )

    @patch("club.settlement_balance_policy._approved_monthly_expenses")
    def test_ball_expense_is_split_by_profit(self, expenses_mock):
        expenses_mock.return_value = [
            {
                "expense": SimpleNamespace(pk=22, category="ball"),
                "amount": 7801,
                "payer_id": 1,
                "expense_type": "common",
                "is_court": False,
            },
        ]

        policy = _build_other_expense_policy(
            2026,
            7,
            [1, 2, 3],
            {1: 3, 2: 2, 3: 1},
        )

        self.assertEqual(policy["burden_by_coach"], {1: 3901, 2: 2600, 3: 1300})
        self.assertEqual(
            policy["ball_burden_by_coach"],
            {1: 3901, 2: 2600, 3: 1300},
        )
        self.assertEqual(policy["other_burden_by_coach"], {})
        self.assertEqual(policy["ball_reimbursement_by_coach"], {1: 3900})
        self.assertEqual(policy["other_reimbursement_by_coach"], {})
        self.assertEqual(policy["reimbursement_by_coach"], {1: 3900})
        self.assertEqual(policy["reimbursement_total"], 3900)
        self.assertEqual(sum(policy["burden_by_coach"].values()), 7801)
        self.assertEqual(
            policy["detail_rows"][0]["burden_by_coach"],
            policy["ball_burden_by_coach"],
        )
        self.assertEqual(
            policy["detail_rows"][0]["burden_rule"],
            "当月利益比例",
        )

    @patch("club.settlement_balance_policy._approved_monthly_expenses")
    def test_july_ball_expense_7568_uses_profit_ratio(self, expenses_mock):
        expenses_mock.return_value = [
            {
                "expense": SimpleNamespace(pk=23, category="ball"),
                "amount": 7568,
                "payer_id": 1,
                "expense_type": "common",
                "is_court": False,
            },
        ]

        policy = _build_other_expense_policy(
            2026,
            7,
            [1, 2, 3],
            {1: 14, 2: 4, 3: 2},
        )

        self.assertEqual(
            policy["ball_burden_by_coach"],
            {1: 5298, 2: 1514, 3: 756},
        )
        self.assertEqual(policy["ball_reimbursement_by_coach"], {1: 2270})
        self.assertEqual(policy["reimbursement_by_coach"], {1: 2270})
        self.assertEqual(sum(policy["ball_burden_by_coach"].values()), 7568)

    @patch("club.models.RainRefund.objects.filter")
    def test_rain_refund_waits_then_credits_payer_after_confirmation(
        self,
        filter_mock,
    ):
        payer = SimpleNamespace(display_name=lambda: "飯塚研太朗")
        collection = SimpleNamespace(display_name=lambda: "清水峻平")
        pending_refund = SimpleNamespace(
            expense_id=30,
            lesson_date=date(2026, 7, 12),
            amount=2600,
            lesson_label="7月12日レッスン",
            account_name="外部予約サイト",
            collection_coach_id=2,
            collection_coach=collection,
            payer_coach=payer,
            payer_coach_id=1,
            debit_coach_id=2,
            status="pending",
        )
        refunded_refund = SimpleNamespace(
            expense_id=31,
            lesson_date=date(2026, 7, 19),
            amount=3200,
            lesson_label="7月19日レッスン",
            account_name="外部予約サイト",
            collection_coach_id=2,
            collection_coach=collection,
            payer_coach=payer,
            payer_coach_id=1,
            debit_coach_id=2,
            status="refunded",
        )
        filter_mock.return_value.select_related.return_value.order_by.return_value = [
            pending_refund,
            refunded_refund,
        ]

        policy = _rain_refund_policy(2026, 7, [1, 2, 3])

        self.assertEqual(policy["pending_total"], 2600)
        self.assertEqual(policy["burden_by_coach"], {})
        self.assertEqual(policy["reimbursement_by_coach"], {1: 3200})
        self.assertEqual(policy["refunded_total"], 3200)
        self.assertEqual(sum(policy["reimbursement_by_coach"].values()), 3200)

    @patch("club.models.RainRefund.objects.filter")
    def test_company_wallet_rain_refund_is_cash_in_without_coach_reimbursement(
        self,
        filter_mock,
    ):
        refund = SimpleNamespace(
            expense_id=32,
            lesson_date=date(2026, 7, 20),
            amount=2400,
            lesson_label="会社払い雨天中止",
            account_name="予約アカウント",
            collection_coach_id=2,
            collection_coach=SimpleNamespace(display_name=lambda: "回収担当"),
            payer_coach=None,
            payer_coach_id=None,
            debit_coach_id=2,
            status="refunded",
        )
        filter_mock.return_value.select_related.return_value.order_by.return_value = [
            refund
        ]

        policy = _rain_refund_policy(2026, 7, [1, 2, 3])

        self.assertEqual(policy["refunded_total"], 2400)
        self.assertEqual(policy["reimbursement_by_coach"], {})
        self.assertEqual(policy["refunded_rows"][0]["payer_coach_name"], "会社の財布")

    def test_contractor_lesson_court_cost_is_shared_by_main_coaches_once(self):
        allocation = _court_transfer_allocation(
            [
                {
                    "expense": SimpleNamespace(pk=12),
                    "amount": 3000,
                    "meta": {
                        "record_kind": "court_transfer",
                        "payer_coach_id": 1,
                        "using_coach_ids": [4],
                    },
                }
            ],
            eligible_coach_ids=[1, 2, 3, 4],
            main_coach_ids=[1, 2, 3],
            contractor_coach_ids=[4],
        )

        self.assertEqual(allocation["burden_by_coach"], {1: 1000, 2: 1000, 3: 1000})
        self.assertEqual(allocation["reimbursement_by_coach"], {1: 3000})
        self.assertNotIn(4, allocation["burden_by_coach"])
        payer_net = allocation["reimbursement_by_coach"][1] - allocation["burden_by_coach"][1]
        self.assertEqual(payer_net, 2000)

    def test_main_and_contractor_lesson_charges_only_assigned_main_coach(self):
        allocation = _court_transfer_allocation(
            [
                {
                    "expense": SimpleNamespace(pk=13),
                    "amount": 2600,
                    "meta": {
                        "record_kind": "court_transfer",
                        "payer_coach_id": 1,
                        "using_coach_ids": [1, 4],
                    },
                }
            ],
            eligible_coach_ids=[1, 2, 3, 4],
            main_coach_ids=[1, 2, 3],
            contractor_coach_ids=[4],
        )

        self.assertEqual(allocation["burden_by_coach"], {1: 2600})
        self.assertEqual(allocation["reimbursement_by_coach"], {1: 2600})
        self.assertNotIn(4, allocation["burden_by_coach"])
        self.assertEqual(sum(allocation["burden_by_coach"].values()), 2600)

    def test_only_held_execution_slots_are_eligible_once(self):
        start_at = timezone.make_aware(datetime(2026, 7, 4, 19, 0))
        held_first = SimpleNamespace(
            pk=1,
            start_at=start_at,
            fixed_lesson=SimpleNamespace(pk=10),
            availability=None,
        )
        held_duplicate = SimpleNamespace(
            pk=2,
            start_at=start_at,
            fixed_lesson=SimpleNamespace(pk=10),
            availability=None,
        )
        scheduled = SimpleNamespace(
            pk=3,
            start_at=start_at,
            fixed_lesson=None,
            availability=SimpleNamespace(pk=20),
        )

        eligible = _held_execution_reservations(
            [held_first, held_duplicate, scheduled],
            {
                "fixed:10:2026-07-04": {"status": "held"},
                "availability:20": {"status": "scheduled"},
            },
        )

        self.assertEqual(eligible, [held_first])

    @patch(
        "club.settlement_balance_policy."
        "_monthly_execution_reservations_and_status"
    )
    def test_ball_participant_count_uses_finished_non_rain_canceled_lessons(
        self,
        execution_rows_mock,
    ):
        coach_1 = SimpleNamespace(pk=1, role="coach")
        coach_2 = SimpleNamespace(pk=2, role="coach")
        held_member_1 = SimpleNamespace(
            pk=1,
            user_id=101,
            start_at=timezone.make_aware(datetime(2026, 7, 4, 19, 0)),
            fixed_lesson=SimpleNamespace(
                pk=10,
                all_coaches=lambda: [coach_1, coach_2],
            ),
            availability=None,
            substitute_coach=None,
        )
        held_member_2 = SimpleNamespace(
            pk=2,
            user_id=102,
            start_at=timezone.make_aware(datetime(2026, 7, 4, 19, 0)),
            fixed_lesson=SimpleNamespace(
                pk=10,
                all_coaches=lambda: [coach_1, coach_2],
            ),
            availability=None,
            substitute_coach=None,
        )
        scheduled_member = SimpleNamespace(
            pk=3,
            user_id=103,
            start_at=timezone.make_aware(datetime(2026, 7, 5, 19, 0)),
            fixed_lesson=SimpleNamespace(
                pk=11,
                all_coaches=lambda: [coach_1],
            ),
            availability=None,
            substitute_coach=None,
        )
        rain_canceled_member = SimpleNamespace(
            pk=4,
            user_id=104,
            start_at=timezone.make_aware(datetime(2026, 7, 6, 19, 0)),
            fixed_lesson=SimpleNamespace(
                pk=12,
                all_coaches=lambda: [coach_2],
            ),
            availability=None,
            substitute_coach=None,
        )
        execution_rows_mock.return_value = (
            [
                held_member_1,
                held_member_2,
                scheduled_member,
                rain_canceled_member,
            ],
            {
                "fixed:10:2026-07-04": {"status": "held"},
                "fixed:11:2026-07-05": {"status": "scheduled"},
                "fixed:12:2026-07-06": {"status": "rain_canceled"},
            },
        )

        counts = _held_participant_count_by_coach(2026, 7, [1, 2, 3])

        self.assertEqual(counts, {1: 2, 2: 2})
        execution_rows_mock.assert_called_once_with(2026, 7)

    @patch(
        "club.settlement_balance_policy."
        "_monthly_execution_reservations_and_status"
    )
    def test_ball_participant_count_keeps_family_reservations_separate(
        self,
        execution_rows_mock,
    ):
        coach = SimpleNamespace(pk=1, role="coach")
        start_at = timezone.make_aware(datetime(2026, 7, 4, 19, 0))
        fixed_lesson = SimpleNamespace(pk=10, all_coaches=lambda: [coach])
        reservations = [
            SimpleNamespace(
                pk=1,
                user_id=101,
                start_at=start_at,
                fixed_lesson=fixed_lesson,
                availability=None,
                substitute_coach=None,
            ),
            SimpleNamespace(
                pk=2,
                user_id=101,
                start_at=start_at,
                fixed_lesson=fixed_lesson,
                availability=None,
                substitute_coach=None,
            ),
        ]
        execution_rows_mock.return_value = (
            reservations,
            {"fixed:10:2026-07-04": {"status": "held"}},
        )

        counts = _held_participant_count_by_coach(2026, 7, [1])

        self.assertEqual(counts, {1: 2})

    @patch("club.settlement_balance_policy._active_salary_payment_total", return_value=0)
    @patch("club.settlement_balance_policy._active_reimbursement_payment_total", return_value=2000)
    @patch("club.settlement_balance_policy._canonical_balance_carry_in_by_coach", return_value={1: -1859})
    @patch(
        "club.settlement_balance_policy._rain_refund_policy",
        return_value={
            "burden_by_coach": {},
            "reimbursement_by_coach": {},
            "pending_rows": [{"amount": 2600}],
            "pending_total": 2600,
            "refunded_rows": [],
            "refunded_total": 0,
        },
    )
    @patch("club.settlement_balance_policy._build_other_expense_policy")
    @patch("club.settlement_balance_policy._build_court_cost_policy")
    @patch("club.settlement_balance_policy.main_coaches")
    @patch("club.settlement_models.CoachMonthlySettlement.objects.filter")
    def test_unassigned_common_expense_is_not_added_back_to_salary(
        self,
        saved_row_filter,
        main_coaches_mock,
        court_policy_mock,
        other_expense_policy_mock,
        _rain_refund_mock,
        _canonical_carry_mock,
        _reimbursement_payment_mock,
        _salary_payment_mock,
    ):
        coach = SimpleNamespace(pk=1, role="coach")
        main_coaches_mock.return_value = [coach]
        saved_row_filter.return_value.first.return_value = None
        court_policy_mock.return_value = {
            "burden_by_coach": {},
            "reimbursement_by_coach": {},
            "finalized_court_cost_total": 0,
            "court_reimbursement_total": 0,
            "unmatched_expected_total": 0,
            "unused_registered_total": 0,
        }
        other_expense_policy_mock.return_value = {
            "burden_by_coach": {coach.pk: 7800},
            "ball_burden_by_coach": {coach.pk: 3000},
            "other_burden_by_coach": {coach.pk: 4800},
            "ball_reimbursement_by_coach": {coach.pk: 3000},
            "other_reimbursement_by_coach": {},
            "reimbursement_by_coach": {coach.pk: 3000},
            "expense_total": 7800,
        }
        settlement = SimpleNamespace(
            is_closed=False,
            opening_balance=6000,
            closing_balance=0,
            calculation_snapshot={},
            save=MagicMock(),
        )
        result = {
            "settlement": settlement,
            "coach_rows": [
                {
                    "coach": coach,
                    "coach_name": "井上春佳",
                    "is_contractor_coach": False,
                    "ticket_amount": 0,
                    "preopen_paid_amount": 26000,
                    "stringing_amount": 0,
                    "contractor_hourly_pay_amount": 0,
                }
            ],
            "ticket_amount_total": 0,
            "preopen_paid_total": 26000,
            "stringing_total": 0,
        }

        updated = _apply_wallet_policy(result, 2026, 7)
        row = updated["coach_rows"][0]

        self.assertEqual(row["wallet_earned_amount"], 26000)
        self.assertEqual(row["ball_expense_burden"], 3000)
        self.assertEqual(row["ball_expense_reimbursement"], 3000)
        self.assertEqual(row["other_expense_burden"], 4800)
        self.assertEqual(row["common_expense_share"], 7800)
        self.assertEqual(row["wallet_balance_adjustment"], 0)
        self.assertEqual(row["negative_carry_in"], 1859)
        self.assertEqual(row["unpaid_salary_carry_in"], 0)
        self.assertEqual(row["salary_carry_in"], -1859)
        self.assertEqual(row["salary_due"], 16341)
        self.assertEqual(row["reimbursement_due"], 3000)
        self.assertEqual(row["reimbursement_paid"], 2000)
        self.assertEqual(row["raw_salary_balance"], 16341)
        self.assertEqual(row["raw_reimbursement_balance"], 1000)
        self.assertEqual(row["unpaid_salary"], 17341)
        self.assertEqual(row["unpaid_reimbursement"], 0)
        self.assertEqual(updated["cash_out_total"], 2000)
        self.assertEqual(updated["opening_balance"], 6000)
        self.assertEqual(updated["company_balance"], 30000)
        self.assertEqual(
            settlement.calculation_snapshot["company_internal_reserve"],
            6000,
        )
        self.assertEqual(updated["rain_refund_pending_rows"], [{"amount": 2600}])
        self.assertEqual(updated["rain_refund_pending_total"], 2600)
        self.assertEqual(updated["rain_refunded_rows"], [])
        self.assertEqual(updated["rain_refunded_total"], 0)


class SettlementPaymentMeaningDisplayTests(TestCase):
    def test_unregistered_court_cost_rows_use_canonical_details_and_month_url(self):
        later = timezone.make_aware(datetime(2026, 9, 12, 11, 0))
        earlier = timezone.make_aware(datetime(2026, 9, 3, 9, 0))
        policy = {
            "unmatched_expected_total": 5800,
            "detail_rows": [
                {
                    "reservation_id": 12,
                    "availability_id": 112,
                    "date": "2026-09-12",
                    "start_at": later.isoformat(),
                    "end_at": later.replace(hour=13).isoformat(),
                    "court": "Bコート",
                    "lesson_type": "グループ",
                    "coach_names": ["担当B"],
                    "expected_cost": 3400,
                    "is_finalized": False,
                },
                {
                    "reservation_id": 3,
                    "availability_id": 103,
                    "date": "2026-09-03",
                    "start_at": earlier.isoformat(),
                    "end_at": earlier.replace(hour=11).isoformat(),
                    "court": "Aコート",
                    "lesson_type": "一般",
                    "coach_names": ["担当A"],
                    "expected_cost": 2400,
                    "is_finalized": False,
                },
                {
                    "reservation_id": 20,
                    "expected_cost": 1000,
                    "is_finalized": True,
                    "start_at": "2026-09-20T09:00:00+09:00",
                },
            ],
        }

        rows = _unregistered_court_cost_rows(policy, 2026, 9)

        self.assertEqual([row["reservation_id"] for row in rows], [3, 12])
        self.assertEqual(sum(row["expected_cost"] for row in rows), 5800)
        self.assertEqual(rows[0]["court"], "Aコート")
        self.assertEqual(rows[0]["lesson_type"], "一般")
        self.assertEqual(rows[0]["coach_names"], ["担当A"])
        self.assertIn("availability_id=103", rows[0]["registration_url"])
        self.assertNotIn("availability_id=3&", rows[0]["registration_url"])
        self.assertIn("date=2026-09-03", rows[0]["registration_url"])
        self.assertIn("year%3D2026%26month%3D9", rows[0]["registration_url"])

    def test_admin_settlement_has_unregistered_court_cost_cards(self):
        source = get_template("coach/admin_settlement.html").template.source

        self.assertIn("court_cost_expected_unregistered_rows|length", source)
        self.assertIn("row.expected_cost", source)
        self.assertIn("row.registration_url", source)
        self.assertIn("開催枠の確認が必要", source)

    def test_unresolved_occurrence_keeps_detail_without_registration_url(self):
        start = timezone.make_aware(datetime(2026, 9, 3, 9, 0))
        rows = _unregistered_court_cost_rows(
            {
                "detail_rows": [{
                    "reservation_id": 3,
                    "availability_id": None,
                    "date": "2026-09-03",
                    "start_at": start.isoformat(),
                    "end_at": (start + timedelta(hours=2)).isoformat(),
                    "expected_cost": 2400,
                    "is_finalized": False,
                }],
            },
            2026,
            9,
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["registration_url"], "")


class SettlementCourtCostNavigationTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user(
            username="settlement-court-admin",
            password="unused",
            role=User.ROLE_COACH,
            is_staff=True,
        )
        self.coach = User.objects.create_user(
            username="settlement-court-coach",
            password="unused",
            role=User.ROLE_COACH,
        )
        self.court = Court.objects.create(
            name="精算遷移テストコート",
            is_active=True,
        )
        start = timezone.make_aware(datetime(2026, 12, 12, 10, 0))
        self.availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.coach.LEVEL_BEGINNER,
            start_at=start,
            end_at=start + timedelta(hours=1),
            capacity=1,
        )
        self.client.force_login(self.admin)

    def _registration_row(self, reservation_id):
        start = self.availability.start_at
        return _unregistered_court_cost_rows(
            {
                "detail_rows": [{
                    "reservation_id": reservation_id,
                    "availability_id": self.availability.pk,
                    "date": timezone.localtime(start).date().isoformat(),
                    "start_at": start.isoformat(),
                    "end_at": self.availability.end_at.isoformat(),
                    "expected_cost": 900,
                    "is_finalized": False,
                }],
            },
            2026,
            12,
        )[0]

    def test_registration_url_gets_the_linked_occurrence_not_reservation_pk(self):
        unrelated = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.coach.LEVEL_BEGINNER,
            start_at=self.availability.start_at + timedelta(days=1),
            end_at=self.availability.end_at + timedelta(days=1),
            capacity=1,
        )
        row = self._registration_row(unrelated.pk)

        response = self.client.get(row["registration_url"])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["availability"].pk, self.availability.pk)
        self.assertNotEqual(response.context["availability"].pk, unrelated.pk)

    @patch("club.settlement_service.recalculate_monthly_settlement_chain")
    def test_registration_post_returns_to_original_settlement_month(self, recalculate):
        row = self._registration_row(999999)

        response = self.client.post(row["registration_url"], {
            "action": "create_court_transfer",
            "availability_id": self.availability.pk,
            "payer_coach_id": "company_wallet",
            "amount": "900",
            "next": f"{reverse('club:coach_admin_settlement')}?year=2026&month=12",
        })

        self.assertRedirects(
            response,
            f"{reverse('club:coach_admin_settlement')}?year=2026&month=12",
            fetch_redirect_response=False,
        )

    def test_admin_settlement_displays_canonical_settlement_balance(self):
        source = get_template("coach/admin_settlement.html").template.source

        for label in (
            "給与支払済み",
            "立替返金済み",
            "前月精算繰越（＋未払い／－翌月調整）",
            "最終精算残高（＋未払い／－翌月調整）",
        ):
            self.assertIn(label, source)
        self.assertNotIn("<span>支払済み</span>", source)
        self.assertNotIn("<span>未払い</span>", source)

    def test_payroll_summary_final_amount_includes_separate_reimbursement_due(self):
        source = get_template("coach/payroll_summary.html").template.source

        self.assertIn("{{ salary_due|add:reimbursement_due }}円", source)
        self.assertIn("給与未払い＋立替未精算", source)
        self.assertIn("立替返金済み", source)
        self.assertIn("立替未精算", source)
