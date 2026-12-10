from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from club.models import CoachAvailability, Court, FixedLesson, Reservation, User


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
