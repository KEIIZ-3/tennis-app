from datetime import datetime, timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from club.court_payment_reminders import send_reminders, unpaid_availabilities
from club.models import (
    MAIN_COACH_NAMES,
    CoachAvailability,
    Court,
    CourtBookingInfo,
    CourtPaymentReminderLog,
    Reservation,
    User,
)


class CourtPaymentReminderFixture:
    def setUp(self):
        self.coaches = [
            User.objects.create_user(
                username=f"reminder-coach-{index}", role=User.ROLE_COACH, full_name=name
            )
            for index, name in enumerate(MAIN_COACH_NAMES)
        ]
        self.court = Court.objects.create(name="西猪名公園", is_active=True)
        self.target_date = timezone.localdate() + timedelta(days=8)
        start = timezone.make_aware(datetime.combine(self.target_date, datetime.min.time()).replace(hour=17))
        self.availability = CoachAvailability.objects.create(
            coach=self.coaches[0], court=self.court,
            start_at=start, end_at=start + timedelta(hours=2),
            court_fee_amount=3200, court_fee_overridden=True,
            court_payment_status=CoachAvailability.COURT_PAYMENT_UNPAID,
        )
        CourtBookingInfo.objects.create(
            availability=self.availability, position=1,
            reservation_number="0123456789", booking_account_kind="coach",
            booking_account_coach=self.coaches[0],
        )
        CourtBookingInfo.objects.create(
            availability=self.availability, position=2,
            reservation_number="9876543210", booking_account_kind="coach",
            booking_account_coach=self.coaches[1],
        )


class CourtPaymentReminderTests(CourtPaymentReminderFixture, TestCase):

    def test_filters_zero_unset_and_other_dates(self):
        self.assertEqual(unpaid_availabilities(self.target_date), [self.availability])
        self.availability.court_fee_amount = 0
        self.availability.save(update_fields=["court_fee_amount"])
        self.assertEqual(unpaid_availabilities(self.target_date), [])
        self.availability.court_fee_amount = 3200
        self.availability.court_payment_status = ""
        self.availability.save(update_fields=["court_fee_amount", "court_payment_status"])
        self.assertEqual(unpaid_availabilities(self.target_date), [])

    @patch("club.court_payment_reminders.notify_user_line_only")
    def test_aggregates_sends_once_per_coach_and_is_idempotent(self, notify):
        notify.return_value = {"line": True, "email": False}
        rows, recipients, message, results = send_reminders(self.target_date)
        self.assertEqual(rows, [self.availability])
        self.assertEqual(recipients, self.coaches)
        self.assertIn("0123456789 / 9876543210", message)
        self.assertEqual(notify.call_count, 3)
        self.assertEqual(CourtPaymentReminderLog.objects.count(), 3)
        send_reminders(self.target_date)
        self.assertEqual(notify.call_count, 3)

    @patch("club.court_payment_reminders.notify_user_line_only")
    def test_failed_recipient_is_retried_and_dry_run_never_sends(self, notify):
        notify.side_effect = [
            {"line": True, "email": False},
            {"line": False, "email": False},
            {"line": True, "email": False},
        ]
        send_reminders(self.target_date)
        self.assertEqual(CourtPaymentReminderLog.objects.count(), 2)
        notify.side_effect = None
        notify.return_value = {"line": True, "email": False}
        send_reminders(self.target_date)
        self.assertEqual(notify.call_count, 4)
        self.assertEqual(CourtPaymentReminderLog.objects.count(), 3)
        send_reminders(self.target_date, dry_run=True)
        self.assertEqual(notify.call_count, 4)

    @patch("club.court_payment_reminders.notify_user_line_only")
    def test_command_dry_run(self, notify):
        call_command(
            "send_court_payment_reminders",
            target_date=self.target_date.isoformat(),
            dry_run=True,
        )
        notify.assert_not_called()


@override_settings(COURT_PAYMENT_REMINDER_TOKEN="test-reminder-token")
class CourtPaymentReminderEndpointTests(CourtPaymentReminderFixture, TestCase):
    def _post(self, token="test-reminder-token"):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token is not None else {}
        return self.client.post(reverse("club:court_payment_reminder_job"), **headers)

    def test_rejects_missing_mismatched_and_unconfigured_token(self):
        self.assertEqual(self._post(token=None).status_code, 401)
        self.assertEqual(self._post(token="wrong-token").status_code, 401)
        with override_settings(COURT_PAYMENT_REMINDER_TOKEN=""):
            self.assertEqual(self._post().status_code, 503)

    def test_rejects_non_post_requests(self):
        response = self.client.get(reverse("club:court_payment_reminder_job"))
        self.assertEqual(response.status_code, 405)

    @patch("club.court_payment_reminder_endpoint.send_reminders")
    def test_reports_unexpected_execution_error(self, send_reminders):
        send_reminders.side_effect = RuntimeError("test failure")
        response = self._post()
        self.assertEqual(response.status_code, 500)
        self.assertFalse(response.json()["ok"])
        self.assertEqual(response.json()["error"], "reminder execution failed")

    @patch("club.court_payment_reminders.notify_user_line_only")
    def test_reports_sent_and_duplicate_results(self, notify):
        notify.return_value = {"line": True, "email": False}
        first = self._post()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["target_count"], 1)
        self.assertEqual(first.json()["results"]["sent"], 3)

        second = self._post()
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["results"]["already_sent"], 3)
        self.assertEqual(notify.call_count, 3)

    @patch("club.court_payment_reminders.notify_user_line_only")
    def test_reports_no_targets_without_sending(self, notify):
        self.availability.court_payment_status = CoachAvailability.COURT_PAYMENT_UNSET
        self.availability.save(update_fields=["court_payment_status"])
        response = self._post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["target_count"], 0)
        notify.assert_not_called()

    @patch("club.court_payment_reminders.notify_user_line_only")
    def test_reports_send_failure_and_allows_retry(self, notify):
        notify.return_value = {"line": False, "email": False}
        response = self._post()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["results"]["failed"], 3)
        self.assertEqual(CourtPaymentReminderLog.objects.count(), 0)

        notify.return_value = {"line": True, "email": False}
        retry = self._post()
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["results"]["sent"], 3)
