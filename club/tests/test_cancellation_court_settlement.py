from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from club import lesson_execution
from club.court_fee_service import calculate_availability_court_fee
from club.expense_metadata import build_expense_note, parse_expense_note
from club.models import MAIN_COACH_NAMES, CoachAvailability, CoachExpense, Court, RainRefund, Reservation
from club.rain_refund_service import void_rain_refund
from club.settlement_balance_policy import _court_transfer_allocation
from club.settlement_balance_policy import _rain_refund_policy
from club.settlement_models import MonthlySettlement


class CancellationCourtSettlementTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.coaches = [
            User.objects.create_user(
                username=f"main-{index}", full_name=name, role=User.ROLE_COACH
            )
            for index, name in enumerate(MAIN_COACH_NAMES, start=1)
        ]
        self.court = Court.objects.create(
            name="中止精算テストコート",
            is_active=True,
            court_type=Court.COURT_SONO,
        )
        start_at = timezone.make_aware(datetime(2026, 8, 17, 19, 0))
        self.availability = CoachAvailability.objects.create(
            coach=self.coaches[0],
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=2),
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )

    def _refund_input(self):
        return {
            "account_kind": "coach",
            "account_coach": self.coaches[0],
            "account_other": "",
            "collection_coach": self.coaches[1],
            "payer_coach": self.coaches[2],
            "debit_coach": self.coaches[0],
        }

    def _create_cancellation(self):
        with transaction.atomic():
            return lesson_execution._mark_court_expense_refund_pending(
                self.availability,
                changed_by=self.coaches[0],
                refund_input=self._refund_input(),
            )

    def test_cancellation_without_normal_court_expense_uses_automatic_fee(self):
        expense = self._create_cancellation()
        refund = RainRefund.objects.get(availability=self.availability)

        self.assertEqual(
            expense.amount,
            calculate_availability_court_fee(self.availability)["total"],
        )
        self.assertEqual(refund.amount, expense.amount)
        self.assertEqual(refund.booking_account_coach, self.coaches[0])
        self.assertEqual(refund.collection_coach, self.coaches[1])
        self.assertEqual(refund.payer_coach, self.coaches[2])
        self.assertEqual(
            parse_expense_note(expense.note)["record_kind"],
            "cancellation_court_settlement",
        )

    def test_cancellation_uses_advance_override_before_automatic_fee(self):
        self.availability.court_fee_amount = 2200
        self.availability.court_fee_overridden = True
        self.availability.save(update_fields=["court_fee_amount", "court_fee_overridden"])

        expense = self._create_cancellation()
        refund = RainRefund.objects.get(availability=self.availability)

        self.assertEqual(expense.amount, 2200)
        self.assertEqual(refund.amount, 2200)

    def test_existing_actual_expense_is_preferred_to_advance_fee(self):
        self.availability.court_fee_amount = 2200
        self.availability.court_fee_overridden = True
        self.availability.save(update_fields=["court_fee_amount", "court_fee_overridden"])
        actual = CoachExpense.objects.create(
            expense_date=self.availability.start_at.date(),
            category=CoachExpense.CATEGORY_COURT,
            amount=2100,
            created_by=self.coaches[1],
            note=build_expense_note({
                "record_kind": "court_transfer",
                "availability_id": self.availability.pk,
                "approval_status": "approved",
            }),
        )

        cancellation = self._create_cancellation()

        self.assertEqual(cancellation.amount, actual.amount)

    def test_normal_expense_is_retained_and_excluded_after_cancellation(self):
        normal = CoachExpense.objects.create(
            expense_date=self.availability.start_at.date(),
            category=CoachExpense.CATEGORY_COURT,
            amount=2600,
            created_by=self.coaches[1],
            note=build_expense_note(
                {
                    "expense_type": "court_transfer",
                    "approval_status": "approved",
                    "record_kind": "court_transfer",
                    "availability_id": self.availability.pk,
                    "payer_coach_id": self.coaches[1].pk,
                    "using_coach_ids": [self.coaches[0].pk],
                },
                "通常実施用",
            ),
        )

        cancellation = self._create_cancellation()
        normal.refresh_from_db()
        allocation = _court_transfer_allocation(
            [{
                "expense": normal,
                "amount": normal.amount,
                "meta": parse_expense_note(normal.note),
            }],
            eligible_coach_ids=[coach.pk for coach in self.coaches],
            main_coach_ids=[coach.pk for coach in self.coaches],
            excluded_availability_ids={self.availability.pk},
        )

        self.assertNotEqual(normal.pk, cancellation.pk)
        self.assertEqual(parse_expense_note(normal.note)["approval_status"], "approved")
        self.assertEqual(allocation["burden_by_coach"], {})
        self.assertEqual(allocation["reimbursement_by_coach"], {})

    def test_duplicate_submission_reuses_cancellation_record(self):
        first = self._create_cancellation()
        second = self._create_cancellation()

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(RainRefund.objects.filter(availability=self.availability).count(), 1)

    def test_paid_cancellation_clears_prior_unpaid_status(self):
        self.availability.court_payment_status = CoachAvailability.COURT_PAYMENT_UNPAID
        self.availability.save(update_fields=["court_payment_status"])

        self._create_cancellation()

        self.availability.refresh_from_db()
        self.assertEqual(
            self.availability.court_payment_status,
            CoachAvailability.COURT_PAYMENT_UNSET,
        )

    def test_existing_refund_also_clears_stale_unpaid_status(self):
        self._create_cancellation()
        self.availability.court_payment_status = CoachAvailability.COURT_PAYMENT_UNPAID
        self.availability.save(update_fields=["court_payment_status"])

        self._create_cancellation()

        self.availability.refresh_from_db()
        self.assertEqual(
            self.availability.court_payment_status,
            CoachAvailability.COURT_PAYMENT_UNSET,
        )

    def test_voided_refund_can_be_registered_again_through_request_once(self):
        self.coaches[0].is_staff = True
        self.coaches[0].save(update_fields=["is_staff"])
        old_expense = self._create_cancellation()
        old_refund = RainRefund.objects.get(expense=old_expense)
        void_rain_refund(
            old_expense.pk,
            voided_by=self.coaches[0],
            reason="誤登録のため取消",
        )
        self.client.force_login(self.coaches[0])
        post_data = {
            "year": 2026,
            "month": 8,
            "availability_id": self.availability.pk,
            "action": lesson_execution.STATUS_RAIN_CANCELED,
            "cancellation_type": lesson_execution.CANCELLATION_TYPE_RAIN,
            "rain_booking_account": str(self.coaches[0].pk),
            "rain_collection_coach_id": str(self.coaches[1].pk),
            "rain_court_payer_id": str(self.coaches[2].pk),
        }

        response = self.client.post(
            reverse("club:lesson_execution_manage"), post_data, follow=True
        )

        self.assertEqual(response.status_code, 200)
        refunds = list(RainRefund.objects.filter(
            availability=self.availability
        ).order_by("id"))
        self.assertEqual(len(refunds), 2)
        self.assertEqual(refunds[0].pk, old_refund.pk)
        self.assertEqual(refunds[0].status, RainRefund.STATUS_VOIDED)
        self.assertEqual(refunds[0].void_reason, "誤登録のため取消")
        self.assertEqual(refunds[1].status, RainRefund.STATUS_PENDING)
        self.assertNotEqual(refunds[1].expense_id, old_expense.pk)
        self.assertContains(response, "返金待ち")
        policy = _rain_refund_policy(
            2026, 8, [coach.pk for coach in self.coaches]
        )
        self.assertEqual(policy["pending_total"], refunds[1].amount)
        self.assertEqual(policy["refunded_total"], 0)

        self.client.post(reverse("club:lesson_execution_manage"), post_data)
        self.assertEqual(
            RainRefund.objects.filter(availability=self.availability).count(), 2
        )
        self.assertEqual(
            RainRefund.objects.exclude(status=RainRefund.STATUS_VOIDED).filter(
                availability=self.availability
            ).count(),
            1,
        )

        settlement = MonthlySettlement.objects.get(year=2026, month=8)
        settlement.status = MonthlySettlement.STATUS_CLOSED
        settlement.save(update_fields=["status"])
        self.client.post(reverse("club:lesson_execution_manage"), post_data)
        self.assertEqual(
            RainRefund.objects.filter(availability=self.availability).count(), 2
        )

    def test_collector_is_required_independently_of_booking_account(self):
        request = RequestFactory().post(
            "/",
            {
                "rain_booking_account": str(self.coaches[0].pk),
                "rain_court_payer_id": str(self.coaches[2].pk),
            },
        )

        value, error = lesson_execution._rain_refund_input(request)

        self.assertIsNone(value)
        self.assertEqual(error, "回収予定コーチを選択してください。")

    def test_unpaid_input_does_not_require_settlement_parties(self):
        request = RequestFactory().post("/", {"rain_court_payer_id": "unpaid"})

        value, error = lesson_execution._rain_refund_input(request)

        self.assertEqual(error, "")
        self.assertTrue(value["is_unpaid"])
        self.assertIsNone(value["collection_coach"])

    def test_unpaid_cancellation_has_zero_accounting_impact(self):
        automatic_fee = calculate_availability_court_fee(self.availability)["total"]

        with transaction.atomic():
            lesson_execution._mark_unpaid_cancellation(self.availability)

        self.availability.refresh_from_db()
        self.assertGreater(automatic_fee, 0)
        self.assertEqual(
            self.availability.court_payment_status,
            CoachAvailability.COURT_PAYMENT_UNPAID,
        )
        self.assertEqual(CoachExpense.objects.count(), 0)
        self.assertEqual(RainRefund.objects.count(), 0)

    def test_paid_court_transfer_cannot_be_changed_to_unpaid(self):
        CoachExpense.objects.create(
            expense_date=self.availability.start_at.date(),
            category=CoachExpense.CATEGORY_COURT,
            amount=2400,
            created_by=self.coaches[0],
            note=build_expense_note({
                "record_kind": "court_transfer",
                "availability_id": self.availability.pk,
                "approval_status": "approved",
            }),
        )

        with self.assertRaisesMessage(ValidationError, "支払済みのコート代"):
            with transaction.atomic():
                lesson_execution._mark_unpaid_cancellation(self.availability)

        self.availability.refresh_from_db()
        self.assertEqual(
            self.availability.court_payment_status,
            CoachAvailability.COURT_PAYMENT_UNSET,
        )
