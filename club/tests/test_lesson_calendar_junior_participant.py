from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from club.models import (
    CoachAvailability,
    Court,
    CoachExpense,
    FamilyMember,
    FixedLesson,
    Reservation,
    ReservationParticipant,
    User,
)
from club.expense_metadata import build_expense_note
from tennisclub.settings import env_positive_int_set


class LessonCalendarJuniorParticipantTests(TestCase):
    def setUp(self):
        self.coach = User.objects.create_user(
            username="junior-calendar-coach",
            role=User.ROLE_COACH,
            full_name="飯塚研太朗",
        )
        self.junior = User.objects.create_user(
            username="junior-calendar-member",
            role=User.ROLE_MEMBER,
            full_name="対象ジュニア会員",
        )
        self.other_member = User.objects.create_user(
            username="junior-calendar-other-member",
            role=User.ROLE_MEMBER,
            full_name="同姓ではない一般会員",
        )
        self.family_member_1 = FamilyMember.objects.create(
            parent=self.other_member,
            full_name="family-junior-1",
            member_level=User.LEVEL_BEGINNER,
        )
        self.family_member_2 = FamilyMember.objects.create(
            parent=self.other_member,
            full_name="family-junior-2",
            member_level=User.LEVEL_BEGINNER,
        )
        self.court = Court.objects.create(name="ジュニア表示テストコート")
        self.start_at = (timezone.localtime() + timedelta(days=30)).replace(
            hour=19, minute=0, second=0, microsecond=0
        )
        self.availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_GENERAL,
            start_at=self.start_at,
            end_at=self.start_at + timedelta(hours=2),
            capacity=4,
        )
        self.reservation = Reservation.objects.create(
            user=self.junior,
            coach=self.coach,
            court=self.court,
            availability=self.availability,
            lesson_type=Reservation.LESSON_GENERAL,
            start_at=self.availability.start_at,
            end_at=self.availability.end_at,
            status=Reservation.STATUS_ACTIVE,
        )
        self.url = reverse("club:lesson_calendar")
        self.params = {"year": self.start_at.year, "month": self.start_at.month}

    def _calendar_item(self, response):
        return next(
            row
            for row in response.context["schedule_rows"]
            if row["availability_id"] == str(self.availability.pk)
        )

    def _create_family_reservation(self, family_member, *, status=Reservation.STATUS_ACTIVE):
        reservation = Reservation.objects.create(
            user=self.other_member,
            coach=self.coach,
            court=self.court,
            availability=self.availability,
            lesson_type=Reservation.LESSON_GENERAL,
            start_at=self.availability.start_at,
            end_at=self.availability.end_at,
            status=status,
        )
        ReservationParticipant.objects.create(
            reservation=reservation,
            parent=self.other_member,
            family_member=family_member,
            participant_type="family",
            participant_name=family_member.full_name,
        )
        return reservation

    @override_settings(JUNIOR_PARTICIPANT_USER_ID=None)
    def test_unconfigured_member_id_does_not_guess_from_name(self):
        self.junior.full_name = "土岩さん"
        self.junior.save(update_fields=["full_name"])
        self.client.force_login(self.coach)

        response = self.client.get(self.url, self.params)

        self.assertFalse(self._calendar_item(response)["has_junior_participant"])

    def test_coach_calendar_marks_active_junior_in_month_and_week_views(self):
        self.client.force_login(self.coach)
        with override_settings(JUNIOR_PARTICIPANT_USER_ID=self.junior.pk):
            response = self.client.get(self.url, self.params)

        self.assertTrue(self._calendar_item(response)["has_junior_participant"])
        self.assertContains(response, "オレンジ：ジュニア参加あり（コート料金要確認）")
        self.assertContains(response, "calendar-event coach-blue  coach-attention-orange")
        self.assertContains(response, "schedule-row coach-blue coach-attention-orange")

    def test_coach_calendar_shows_unpaid_in_month_and_week_with_junior_color(self):
        self.availability.court_payment_status = CoachAvailability.COURT_PAYMENT_UNPAID
        self.availability.save(update_fields=["court_payment_status"])
        self.client.force_login(self.coach)

        with override_settings(JUNIOR_PARTICIPANT_USER_ID=self.junior.pk):
            response = self.client.get(self.url, self.params)

        item = self._calendar_item(response)
        self.assertEqual(item["court_payment_label"], "未払い")
        self.assertTrue(item["has_junior_participant"])
        self.assertContains(response, "コート代 未払い", count=2)

    def test_member_calendar_does_not_expose_court_payment_status(self):
        self.availability.court_payment_status = CoachAvailability.COURT_PAYMENT_UNPAID
        self.availability.save(update_fields=["court_payment_status"])
        self.client.force_login(self.other_member)

        response = self.client.get(self.url, self.params)

        self.assertEqual(self._calendar_item(response)["court_payment_label"], "")
        self.assertNotContains(response, "コート代 未払い")

    def test_coach_calendar_uses_canonical_transfer_for_paid_status(self):
        CoachExpense.objects.create(
            expense_date=self.start_at.date(),
            category=CoachExpense.CATEGORY_COURT,
            amount=2400,
            created_by=self.coach,
            note=build_expense_note({
                "record_kind": "court_transfer",
                "availability_id": self.availability.pk,
                "approval_status": "approved",
            }),
        )
        self.client.force_login(self.coach)

        response = self.client.get(self.url, self.params)

        self.assertEqual(self._calendar_item(response)["court_payment_label"], "入金済")
        self.assertContains(response, "コート代 入金済", count=2)

    def test_member_calendar_does_not_expose_junior_indicator_or_legend(self):
        self.client.force_login(self.other_member)
        with override_settings(JUNIOR_PARTICIPANT_USER_ID=self.junior.pk):
            response = self.client.get(self.url, self.params)

        self.assertFalse(self._calendar_item(response)["has_junior_participant"])
        self.assertNotContains(response, "ジュニア参加あり")

    def test_canceled_junior_reservation_restores_existing_color(self):
        self.reservation.status = Reservation.STATUS_CANCELED
        self.reservation.save(update_fields=["status"])
        self.client.force_login(self.coach)
        with override_settings(JUNIOR_PARTICIPANT_USER_ID=self.junior.pk):
            response = self.client.get(self.url, self.params)

        self.assertFalse(self._calendar_item(response)["has_junior_participant"])

    def test_pending_junior_reservation_is_not_treated_as_participating(self):
        self.reservation.status = Reservation.STATUS_PENDING
        self.reservation.save(update_fields=["status"])
        self.client.force_login(self.coach)
        with override_settings(JUNIOR_PARTICIPANT_USER_ID=self.junior.pk):
            response = self.client.get(self.url, self.params)

        self.assertFalse(self._calendar_item(response)["has_junior_participant"])

    def test_fixed_member_active_occurrence_is_marked(self):
        fixed_lesson = FixedLesson.objects.create(
            title="ジュニア固定レッスン",
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_GENERAL,
            start_date=self.start_at.date(),
            weekday=self.start_at.weekday(),
            start_hour=self.start_at.hour,
            weeks_ahead=1,
        )
        self.reservation.delete()
        fixed_lesson.members.add(self.junior)
        self.client.force_login(self.coach)

        with override_settings(JUNIOR_PARTICIPANT_USER_ID=self.junior.pk):
            response = self.client.get(self.url, self.params)

        item = next(
            row
            for row in response.context["schedule_rows"]
            if row["fixed_lesson_id"] == str(fixed_lesson.pk)
        )
        self.assertTrue(item["has_junior_participant"])

    def test_multiple_configured_user_ids_are_marked(self):
        self.client.force_login(self.coach)
        with override_settings(
            JUNIOR_PARTICIPANT_USER_ID=None,
            JUNIOR_PARTICIPANT_USER_IDS={self.other_member.pk, self.junior.pk},
        ):
            response = self.client.get(self.url, self.params)

        self.assertTrue(self._calendar_item(response)["has_junior_participant"])

    def test_each_configured_family_member_is_marked(self):
        self.reservation.delete()
        self.client.force_login(self.coach)
        for family_member in (self.family_member_1, self.family_member_2):
            with self.subTest(family_member=family_member.pk):
                reservation = self._create_family_reservation(family_member)
                with override_settings(
                    JUNIOR_PARTICIPANT_USER_ID=None,
                    JUNIOR_PARTICIPANT_FAMILY_MEMBER_IDS={family_member.pk},
                ):
                    response = self.client.get(self.url, self.params)
                self.assertTrue(self._calendar_item(response)["has_junior_participant"])
                reservation.delete()

    def test_parent_only_reservation_is_not_marked_for_family_member(self):
        self.reservation.delete()
        Reservation.objects.create(
            user=self.other_member,
            coach=self.coach,
            court=self.court,
            availability=self.availability,
            lesson_type=Reservation.LESSON_GENERAL,
            start_at=self.availability.start_at,
            end_at=self.availability.end_at,
            status=Reservation.STATUS_ACTIVE,
        )
        self.client.force_login(self.coach)
        with override_settings(
            JUNIOR_PARTICIPANT_USER_ID=None,
            JUNIOR_PARTICIPANT_FAMILY_MEMBER_IDS={self.family_member_1.pk},
        ):
            response = self.client.get(self.url, self.params)

        self.assertFalse(self._calendar_item(response)["has_junior_participant"])

    def test_canceled_family_member_reservation_is_not_marked(self):
        self.reservation.delete()
        self._create_family_reservation(
            self.family_member_1,
            status=Reservation.STATUS_CANCELED,
        )
        self.client.force_login(self.coach)
        with override_settings(
            JUNIOR_PARTICIPANT_USER_ID=None,
            JUNIOR_PARTICIPANT_FAMILY_MEMBER_IDS={self.family_member_1.pk},
        ):
            response = self.client.get(self.url, self.params)

        self.assertFalse(self._calendar_item(response)["has_junior_participant"])

    def test_user_and_family_member_ids_are_not_interchangeable(self):
        self.reservation.delete()
        self._create_family_reservation(self.family_member_1)
        self.client.force_login(self.coach)
        with override_settings(
            JUNIOR_PARTICIPANT_USER_ID=None,
            JUNIOR_PARTICIPANT_USER_IDS={self.family_member_1.pk},
            JUNIOR_PARTICIPANT_FAMILY_MEMBER_IDS={self.other_member.pk},
        ):
            response = self.client.get(self.url, self.params)

        self.assertFalse(self._calendar_item(response)["has_junior_participant"])

    def test_family_member_indicator_is_hidden_from_members(self):
        self.reservation.delete()
        self._create_family_reservation(self.family_member_1)
        self.client.force_login(self.other_member)
        with override_settings(
            JUNIOR_PARTICIPANT_FAMILY_MEMBER_IDS={self.family_member_1.pk},
        ):
            response = self.client.get(self.url, self.params)

        self.assertFalse(self._calendar_item(response)["has_junior_participant"])

    def test_positive_int_set_ignores_unset_and_invalid_values(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(env_positive_int_set("TEST_JUNIOR_IDS"), frozenset())
        with patch.dict(
            "os.environ",
            {"TEST_JUNIOR_IDS": " 73,invalid,-1,0,4,73,, 5 "},
            clear=True,
        ):
            self.assertEqual(env_positive_int_set("TEST_JUNIOR_IDS"), {4, 5, 73})
