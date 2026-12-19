from datetime import date, datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import admin_dashboard, lesson_execution, settlement_balance_policy
from .admin import StringingOrderAdminForm
from .models import (
    CoachAvailability,
    CoachExpense,
    CourtNumberNoticeHistory,
    Court,
    FamilyMember,
    FixedLesson,
    LessonWaitlist,
    LessonWaitlistParticipant,
    Reservation,
    ReservationParticipant,
    StringingOrder,
    TicketLedger,
    TicketConsumption,
    TicketPurchase,
)
from .settlement_models import MonthlySettlement


class ReservationFlowSmokeTests(TestCase):
    """
    予約導線の最低限の自動デバッグ用テストです。

    目的：
    - lesson-calendar が 500 にならないこと
    - 予約前確認URLが解決できること
    - 会員が通常レッスンを予約できること
    - 業務委託コーチが他コーチ担当レッスンを受講予約できること
    - 業務委託コーチが自分担当レッスンを予約できないこと
    - 2026年7月プレオープンはチケットを消費しないこと
    - 満員時にキャンセル待ち登録できること
    """

    def setUp(self):
        self.User = get_user_model()
        self.client = Client()

        self.court = Court.objects.create(
            name="テストコート",
            is_active=True,
            court_type=Court.COURT_SONO,
        )

        self.member = self._create_user(
            username="member_test",
            role=self.User.ROLE_MEMBER,
            full_name="会員 テスト",
            ticket_balance=0,
        )

        self.coach = self._create_user(
            username="coach_test",
            role=self.User.ROLE_COACH,
            full_name="飯塚 コーチ",
            ticket_balance=0,
        )

        self.contractor = self._create_user(
            username="contractor_test",
            role=self.User.ROLE_CONTRACTOR_COACH,
            full_name="業務委託 コーチ",
            ticket_balance=0,
        )

        self.lesson_date = timezone.localdate() + timedelta(days=7)

    def _create_user(self, *, username, role, full_name, ticket_balance=0):
        user = self.User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="password12345",
        )
        user.role = role
        user.full_name = full_name
        user.phone_number = "09000000000"
        user.is_profile_completed = True
        user.member_level = self.User.LEVEL_BEGINNER
        user.ticket_balance = ticket_balance
        user.save()
        return user

    def _create_fixed_lesson(self, *, coach=None, court=None, lesson_date=None, title="テスト一般レッスン"):
        target_date = lesson_date or self.lesson_date
        return FixedLesson.objects.create(
            title=title,
            coach=coach or self.coach,
            court=court or self.court,
            lesson_type=FixedLesson.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            target_level_2="",
            start_date=target_date,
            weekday=target_date.weekday(),
            start_hour=19,
            capacity=6,
            coach_count=1,
            court_count=1,
            weeks_ahead=1,
            is_active=True,
        )

    def _post_lesson_calendar_reserve(self, *, user, fixed_lesson, lesson_date=None, action="reserve"):
        self.client.force_login(user)
        target_date = lesson_date or self.lesson_date
        return self.client.post(
            reverse("club:lesson_calendar"),
            data={
                "action": action,
                "fixed_lesson_id": str(fixed_lesson.pk),
                "lesson_date": target_date.isoformat(),
                "year": str(target_date.year),
                "month": str(target_date.month),
            },
        )

    def test_private_operation_endpoints_require_login(self):
        endpoints = (
            ("get", reverse("club:stringing_order_detail", args=[999999])),
            ("post", reverse("club:reservation_cancel", args=[999999])),
            ("get", reverse("club:coach_availability_list")),
        )
        for method, url in endpoints:
            with self.subTest(url=url):
                response = getattr(self.client, method)(url)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.url.startswith(reverse("club:login")))

    def test_reservation_confirmation_is_member_only(self):
        self.client.force_login(self.member)
        member_response = self.client.get(reverse("club:reservation_list"))
        self.assertEqual(member_response.status_code, 200)
        self.assertContains(member_response, "予約・キャンセル待ち確認")
        self.assertContains(member_response, "予約確認")

        for user in (self.coach, self.contractor):
            with self.subTest(role=user.role):
                self.client.force_login(user)
                response = self.client.get(reverse("club:reservation_list"))
                self.assertEqual(response.status_code, 403)

    def test_calendar_has_no_direct_cancellation_entry(self):
        start_at = timezone.make_aware(
            datetime.combine(self.lesson_date, datetime.min.time()).replace(hour=10)
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )
        self.client.force_login(self.coach)
        coach_response = self.client.get(
            reverse("club:lesson_calendar"),
            data={"year": self.lesson_date.year, "month": self.lesson_date.month},
        )
        self.assertNotContains(coach_response, "中止を登録")
        self.assertNotContains(coach_response, "calendar-cancel-action")
        self.assertNotContains(coach_response, "cancellation-entry-button")

        execution_response = self.client.get(
            reverse("club:lesson_execution_manage"),
            data={
                "year": self.lesson_date.year,
                "month": self.lesson_date.month,
                "open_rain": availability.pk,
            },
        )
        self.assertEqual(execution_response.context["open_rain_id"], str(availability.pk))
        self.assertContains(execution_response, f'id="lesson-{availability.pk}"')
        self.assertContains(execution_response, "中止時のコート精算情報を入力してください")
        self.assertContains(execution_response, "コート代金")
        self.assertContains(execution_response, "回収者")

        self.client.force_login(self.member)
        member_response = self.client.get(
            reverse("club:lesson_calendar"),
            data={"year": self.lesson_date.year, "month": self.lesson_date.month},
        )
        self.assertNotContains(member_response, "中止を登録")
        forbidden_response = self.client.get(
            reverse("club:lesson_execution_manage"),
            data={"year": self.lesson_date.year, "month": self.lesson_date.month},
        )
        self.assertEqual(forbidden_response.status_code, 403)

    def test_calendar_rows_do_not_expose_dead_cancellation_context(self):
        start_at = timezone.make_aware(
            datetime.combine(self.lesson_date, datetime.min.time()).replace(hour=11)
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )
        settlement = MonthlySettlement.objects.create(
            year=self.lesson_date.year,
            month=self.lesson_date.month,
        )
        self.client.force_login(self.coach)
        url = reverse("club:lesson_calendar")
        query = {"year": self.lesson_date.year, "month": self.lesson_date.month}

        for status in (
            lesson_execution.STATUS_HELD,
            lesson_execution.STATUS_RAIN_CANCELED,
            lesson_execution.STATUS_REFUND_PENDING,
            lesson_execution.STATUS_REFUNDED,
        ):
            with self.subTest(status=status):
                lesson_execution.save_status(
                    settlement,
                    f"availability:{availability.pk}",
                    status,
                    self.coach,
                )
                response = self.client.get(url, data=query)
                row = next(
                    item for item in response.context["schedule_rows"]
                    if str(item["availability_id"]) == str(availability.pk)
                )
                self.assertNotIn("can_register_cancellation", row)
                self.assertNotIn("cancellation_url", row)

    def test_member_list_uses_shared_execution_actions(self):
        start_at = timezone.make_aware(
            datetime.combine(self.lesson_date, datetime.min.time()).replace(hour=12)
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )
        Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            status=Reservation.STATUS_ACTIVE,
        )
        url = reverse("club:lesson_calendar_member_list")
        query = {"availability_id": availability.pk}

        self.client.force_login(self.coach)
        response = self.client.get(url, data=query)
        self.assertContains(response, ">実施登録</button>", html=False)
        self.assertContains(response, ">中止登録</a>", html=False)
        self.assertNotContains(response, ">雨天中止</button>", html=False)
        self.assertContains(response, f"open_rain={availability.pk}")

        settlement = MonthlySettlement.objects.create(
            year=self.lesson_date.year,
            month=self.lesson_date.month,
        )
        lesson_execution.save_status(
            settlement,
            f"availability:{availability.pk}",
            lesson_execution.STATUS_HELD,
            self.coach,
        )
        held_response = self.client.get(url, data=query)
        self.assertContains(held_response, "実施登録を解除")
        self.assertContains(held_response, ">中止登録</a>", html=False)

        lesson_execution.save_status(
            settlement,
            f"availability:{availability.pk}",
            lesson_execution.STATUS_REFUND_PENDING,
            self.coach,
            cancellation_type=lesson_execution.CANCELLATION_TYPE_OTHER,
        )
        canceled_response = self.client.get(url, data=query)
        self.assertContains(canceled_response, "実施状況：中止")
        self.assertNotContains(canceled_response, ">実施登録</button>", html=False)
        self.assertNotContains(canceled_response, ">中止登録</a>", html=False)

    def test_member_list_hides_management_actions_from_member(self):
        start_at = timezone.make_aware(
            datetime.combine(self.lesson_date, datetime.min.time()).replace(hour=13)
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("club:lesson_calendar_member_list"),
            data={"availability_id": availability.pk},
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("中止登録", response.content.decode())

    def test_member_list_query_count_does_not_scale_with_active_participants(self):
        fixed_lesson = self._create_fixed_lesson(title="参加者一覧クエリ回帰")
        start_at, end_at = fixed_lesson._build_datetimes_for_date(self.lesson_date)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=fixed_lesson.lesson_type,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )

        def create_participant(index):
            member = self._create_user(
                username=f"member_list_query_{index}",
                role=self.User.ROLE_MEMBER,
                full_name=f"クエリ会員 {index}",
            )
            reservation = Reservation.objects.create(
                user=member,
                coach=self.coach,
                court=self.court,
                availability=availability,
                fixed_lesson=fixed_lesson,
                lesson_type=fixed_lesson.lesson_type,
                target_level=self.User.LEVEL_BEGINNER,
                start_at=start_at,
                end_at=end_at,
                status=Reservation.STATUS_ACTIVE,
            )
            TicketConsumption.objects.create(
                user=member,
                reservation=reservation,
                fixed_lesson=fixed_lesson,
            )

        create_participant(0)
        self.client.force_login(self.coach)
        url = reverse("club:lesson_calendar_member_list")
        query = {
            "availability_id": availability.pk,
            "fixed_lesson_id": fixed_lesson.pk,
            "lesson_date": self.lesson_date.isoformat(),
        }
        self.client.get(url, query)
        with CaptureQueriesContext(connection) as single_context:
            single_response = self.client.get(url, query)

        for index in range(1, 4):
            create_participant(index)
        with CaptureQueriesContext(connection) as multiple_context:
            multiple_response = self.client.get(url, query)

        self.assertEqual(single_response.status_code, 200)
        self.assertEqual(multiple_response.status_code, 200)
        self.assertEqual(multiple_response.context["active_count"], 4)
        self.assertEqual(len(multiple_context), len(single_context))

    def test_member_list_logs_safe_performance_steps(self):
        start_at = timezone.make_aware(
            datetime.combine(self.lesson_date, datetime.min.time()).replace(hour=14)
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )
        self.client.force_login(self.coach)

        with self.assertLogs("performance", level="INFO") as logs:
            response = self.client.get(
                reverse("club:lesson_calendar_member_list"),
                {"availability_id": availability.pk},
            )

        self.assertEqual(response.status_code, 200)
        output = "\n".join(logs.output)
        for step in (
            "lesson_resolution",
            "active_reservations_load",
            "pending_purchase_reservations",
            "completed_purchase_reservations",
            "pending_reservations_load",
            "participant_snapshot_map",
            "waitlists_load",
            "active_rows_build",
            "ticket_payer_build",
            "execution_status",
            "court_summary",
            "template_render",
            "total",
        ):
            self.assertIn(f"step={step} duration_ms=", output)
        self.assertNotIn("availability_id", output)
        self.assertNotIn(self.member.full_name, output)

    def test_member_can_cancel_own_reservation_from_confirmation(self):
        self.member.ticket_balance = 10
        self.member.save(update_fields=["ticket_balance"])
        fixed_lesson = self._create_fixed_lesson()
        reserve_response = self._post_lesson_calendar_reserve(
            user=self.member,
            fixed_lesson=fixed_lesson,
        )
        self.assertEqual(reserve_response.status_code, 302)
        reservation = Reservation.objects.get(
            user=self.member,
            fixed_lesson=fixed_lesson,
            start_at__date=self.lesson_date,
        )
        self.client.force_login(self.member)

        list_response = self.client.get(reverse("club:reservation_list"))
        self.assertContains(
            list_response,
            reverse("club:reservation_cancel", args=[reservation.pk]),
        )

        cancel_response = self.client.post(
            reverse("club:reservation_cancel", args=[reservation.pk])
        )
        self.assertRedirects(
            cancel_response,
            reverse("club:reservation_detail", args=[reservation.pk]),
            fetch_redirect_response=False,
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.STATUS_CANCELED)

    def test_non_member_cannot_cancel_reservation_from_confirmation(self):
        self.member.ticket_balance = 10
        self.member.save(update_fields=["ticket_balance"])
        fixed_lesson = self._create_fixed_lesson()
        reserve_response = self._post_lesson_calendar_reserve(
            user=self.member,
            fixed_lesson=fixed_lesson,
        )
        self.assertEqual(reserve_response.status_code, 302)
        reservation = Reservation.objects.get(
            user=self.member,
            fixed_lesson=fixed_lesson,
            start_at__date=self.lesson_date,
        )

        for user in (self.coach, self.contractor):
            with self.subTest(role=user.role):
                self.client.force_login(user)
                response = self.client.post(
                    reverse("club:reservation_cancel", args=[reservation.pk])
                )
                self.assertEqual(response.status_code, 403)
                reservation.refresh_from_db()
                self.assertEqual(reservation.status, Reservation.STATUS_ACTIVE)

    def test_fixed_members_at_capacity_are_created_and_shown_in_confirmation(self):
        fixed_lesson = self._create_fixed_lesson(title="定員ちょうどの固定レッスン")
        members = [self.member]
        capacity = fixed_lesson.effective_capacity()
        for index in range(capacity - 1):
            members.append(
                self._create_user(
                    username=f"fixed_capacity_member_{index}",
                    role=self.User.ROLE_MEMBER,
                    full_name=f"固定会員 {index}",
                )
            )
        fixed_lesson.members.set(members)

        self.client.force_login(self.member)
        response = self.client.get(reverse("club:reservation_list"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            Reservation.objects.filter(
                fixed_lesson=fixed_lesson,
                is_fixed_entry=True,
                status=Reservation.STATUS_ACTIVE,
            ).count(),
            capacity,
        )
        self.assertEqual(len(response.context["future_reservation_rows"]), 1)
        reservation = response.context["future_reservation_rows"][0]["reservation"]
        self.assertEqual(reservation.user, self.member)
        self.assertEqual(reservation.fixed_lesson, fixed_lesson)

    def test_canceled_fixed_occurrence_is_not_recreated_on_confirmation_reload(self):
        self.member.ticket_balance = 4
        self.member.save(update_fields=["ticket_balance"])
        fixed_lesson = self._create_fixed_lesson(title="固定予約キャンセル保持")
        fixed_lesson.members.add(self.member)

        self.client.force_login(self.member)
        first_response = self.client.get(reverse("club:reservation_list"))
        self.assertEqual(first_response.status_code, 200)
        reservation = Reservation.objects.get(
            user=self.member,
            fixed_lesson=fixed_lesson,
            start_at__date=self.lesson_date,
        )

        cancel_response = self.client.post(
            reverse("club:reservation_cancel", args=[reservation.pk])
        )
        self.assertEqual(cancel_response.status_code, 302)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.STATUS_CANCELED)

        second_response = self.client.get(reverse("club:reservation_list"))
        self.assertEqual(second_response.status_code, 200)
        self.assertFalse(
            Reservation.objects.filter(
                user=self.member,
                fixed_lesson=fixed_lesson,
                start_at__date=self.lesson_date,
                status=Reservation.STATUS_ACTIVE,
            ).exists()
        )
        self.assertEqual(len(second_response.context["future_reservation_rows"]), 0)

    def test_automatic_fixed_cancellation_is_restored_in_confirmation(self):
        fixed_lesson = self._create_fixed_lesson(title="自動整理後の固定予約")
        fixed_lesson.members.add(self.member)
        fixed_lesson.sync_future_reservations(created_by=self.coach)
        reservation = Reservation.objects.get(
            user=self.member,
            fixed_lesson=fixed_lesson,
            start_at__date=self.lesson_date,
        )
        reservation.cancel(
            created_by=self.coach,
            reason="固定レッスンの開催回数変更による自動整理",
        )
        fixed_lesson.sync_future_reservations(created_by=self.coach)

        self.client.force_login(self.member)
        response = self.client.get(reverse("club:reservation_list"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Reservation.objects.filter(
                user=self.member,
                fixed_lesson=fixed_lesson,
                start_at__date=self.lesson_date,
                status=Reservation.STATUS_ACTIVE,
            ).exists()
        )
        self.assertEqual(len(response.context["future_reservation_rows"]), 1)

    def test_member_canceled_fixed_occurrence_is_not_restored(self):
        fixed_lesson = self._create_fixed_lesson(title="本人取消を保持する固定予約")
        fixed_lesson.members.add(self.member)
        fixed_lesson.sync_future_reservations(created_by=self.coach)
        reservation = Reservation.objects.get(
            user=self.member,
            fixed_lesson=fixed_lesson,
            start_at__date=self.lesson_date,
        )
        reservation.cancel(
            created_by=self.member,
            reason="会員が予約確認画面からキャンセル",
        )

        self.client.force_login(self.member)
        response = self.client.get(reverse("club:reservation_list"))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Reservation.objects.filter(
                user=self.member,
                fixed_lesson=fixed_lesson,
                start_at__date=self.lesson_date,
                status=Reservation.STATUS_ACTIVE,
            ).exists()
        )
        self.assertEqual(len(response.context["future_reservation_rows"]), 0)

    def test_contractor_only_sees_assigned_stringing_orders(self):
        other_contractor = self._create_user(
            username="other_contractor",
            role=self.User.ROLE_CONTRACTOR_COACH,
            full_name="別担当 コーチ",
        )
        own_customer = self._create_user(
            username="own_stringing_customer",
            role=self.User.ROLE_MEMBER,
            full_name="担当 顧客",
        )
        other_customer = self._create_user(
            username="other_stringing_customer",
            role=self.User.ROLE_MEMBER,
            full_name="担当外 顧客",
        )
        StringingOrder.objects.create(
            user=own_customer,
            assigned_coach=self.contractor,
            racket_name="担当ラケット",
            preferred_delivery_time="担当納期",
        )
        StringingOrder.objects.create(
            user=other_customer,
            assigned_coach=other_contractor,
            racket_name="担当外ラケット",
            preferred_delivery_time="担当外納期",
        )

        self.client.force_login(self.contractor)
        response = self.client.get(reverse("club:stringing_order_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "担当ラケット")
        self.assertNotContains(response, "担当外ラケット")
        self.assertNotContains(response, "担当外 顧客")

    def test_contractor_cannot_view_business_revenue_summary(self):
        self.client.force_login(self.contractor)

        response = self.client.get(reverse("club:coach_revenue_summary"))

        self.assertEqual(response.status_code, 403)

    def test_contractor_cannot_view_business_analytics(self):
        self.client.force_login(self.contractor)

        response = self.client.get(reverse("club:analytics_dashboard"))

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse("club:login")))

    def test_contractor_navigation_links_to_own_payroll(self):
        self.client.force_login(self.contractor)

        response = self.client.get(reverse("club:home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("club:coach_payroll_summary"))
        self.assertNotContains(response, reverse("club:coach_revenue_summary"))
        self.assertNotContains(response, reverse("club:coach_admin_settlement"))

    def test_staff_coach_can_switch_payroll_to_another_coach(self):
        self.coach.is_staff = True
        self.coach.save(update_fields=["is_staff"])
        self.client.force_login(self.coach)

        response = self.client.get(
            reverse("club:coach_payroll_summary"),
            data={
                "year": 2026,
                "month": 7,
                "coach_id": self.contractor.pk,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_admin_mode"])
        self.assertEqual(response.context["selected_coach"], self.contractor)
        self.assertEqual(
            response.context["selected_coach_id"],
            str(self.contractor.pk),
        )
        self.assertEqual(response.context["row"]["coach"], self.contractor)

    def test_regular_coach_cannot_switch_payroll_to_another_coach(self):
        self.client.force_login(self.coach)

        response = self.client.get(
            reverse("club:coach_payroll_summary"),
            data={
                "year": 2026,
                "month": 7,
                "coach_id": self.contractor.pk,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["is_admin_mode"])
        self.assertEqual(response.context["selected_coach"], self.coach)
        self.assertEqual(response.context["selected_coach_id"], str(self.coach.pk))

    def test_contractor_cannot_view_other_coach_lesson_members(self):
        fixed_lesson = self._create_fixed_lesson(coach=self.coach)
        fixed_lesson.members.add(self.member)
        self.client.force_login(self.contractor)

        response = self.client.get(
            reverse("club:lesson_calendar_member_list"),
            data={
                "fixed_lesson_id": fixed_lesson.pk,
                "lesson_date": self.lesson_date.isoformat(),
            },
        )

        self.assertEqual(response.status_code, 403)

    def test_contractor_today_lessons_is_limited_to_own_lessons(self):
        own_lesson = self._create_fixed_lesson(
            coach=self.contractor,
            title="業務委託担当レッスン",
        )
        other_lesson = self._create_fixed_lesson(
            coach=self.coach,
            lesson_date=self.lesson_date + timedelta(days=1),
            title="担当外レッスン",
        )
        own_lesson.members.add(self.member)
        other_lesson.members.add(self.member)
        self.client.force_login(self.contractor)

        response = self.client.get(
            reverse("club:coach_today_lessons"),
            data={"days": "14", "coach_id": self.coach.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "業務委託担当レッスン")
        self.assertNotContains(response, "担当外レッスン")
        self.assertEqual(response.context["selected_coach_id"], str(self.contractor.pk))
        self.assertFalse(response.context["is_staff_mode"])

    def test_deleting_fixed_lesson_cancels_reservations_and_generated_slot(self):
        lesson = self._create_fixed_lesson()
        lesson.members.add(self.member)
        lesson.sync_future_reservations(created_by=self.coach)
        reservation = Reservation.objects.get(fixed_lesson=lesson, user=self.member)
        availability_id = reservation.availability_id

        lesson.delete(created_by=self.coach)

        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.STATUS_CANCELED)
        self.assertEqual(reservation.cancellation_reason, "固定レッスン削除による取消")
        self.assertFalse(CoachAvailability.objects.filter(pk=availability_id).exists())

    def test_today_lessons_hides_legacy_orphaned_fixed_lesson_slot(self):
        lesson_date = self.lesson_date
        lesson = self._create_fixed_lesson(
            lesson_date=lesson_date,
            title="削除済み固定レッスン",
        )
        lesson.members.add(self.member)
        lesson.sync_future_reservations(created_by=self.coach)
        availability = CoachAvailability.objects.get(
            reservations__fixed_lesson=lesson,
        )

        # 旧実装の削除後状態（FixedLessonだけ消え、生成枠と予約が残存）を再現する。
        FixedLesson.objects.filter(pk=lesson.pk).delete()
        self.assertTrue(CoachAvailability.objects.filter(pk=availability.pk).exists())

        self.client.force_login(self.coach)
        with patch("club.views.timezone.localdate", return_value=lesson_date):
            response = self.client.get(
                reverse("club:coach_today_lessons"),
                data={"days": "1"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["summary"]["today_lesson_count"], 0)
        self.assertNotContains(response, "削除済み固定レッスン")

    def test_contractor_cannot_execute_other_coach_lesson(self):
        other_court = Court.objects.create(name="担当外実施対象コート")
        own_lesson = self._create_fixed_lesson(
            coach=self.contractor,
            title="業務委託実施対象",
        )
        other_lesson = self._create_fixed_lesson(
            coach=self.coach,
            court=other_court,
            title="担当外実施対象",
        )
        own_start, own_end = own_lesson._build_datetimes_for_date(self.lesson_date)
        other_start, other_end = other_lesson._build_datetimes_for_date(self.lesson_date)
        own_availability = CoachAvailability.objects.create(
            coach=self.contractor,
            court=self.court,
            lesson_type=own_lesson.lesson_type,
            start_at=own_start,
            end_at=own_end,
            capacity=own_lesson.effective_capacity(),
            fixed_lesson_source=own_lesson,
        )
        other_availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=other_court,
            lesson_type=other_lesson.lesson_type,
            start_at=other_start,
            end_at=other_end,
            capacity=other_lesson.effective_capacity(),
            fixed_lesson_source=other_lesson,
        )
        self.client.force_login(self.contractor)

        list_response = self.client.get(
            reverse("club:lesson_execution_manage"),
            data={"year": self.lesson_date.year, "month": self.lesson_date.month},
        )
        visible_availability_ids = {
            row["availability"].pk for row in list_response.context["rows"]
        }
        self.assertIn(own_availability.pk, visible_availability_ids)
        self.assertNotIn(other_availability.pk, visible_availability_ids)

        action_response = self.client.post(
            reverse("club:lesson_execution_manage"),
            data={
                "year": self.lesson_date.year,
                "month": self.lesson_date.month,
                "availability_id": other_availability.pk,
                "action": lesson_execution.STATUS_RAIN_CANCELED,
            },
        )
        self.assertEqual(action_response.status_code, 403)

    def test_lesson_execution_uses_fixed_lesson_reservations_only(self):
        fixed_lesson = self._create_fixed_lesson(title="実施管理対象")
        other_lesson = self._create_fixed_lesson(title="同一物理枠の別レッスン")
        start_at, end_at = fixed_lesson._build_datetimes_for_date(self.lesson_date)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=fixed_lesson.lesson_type,
            start_at=start_at,
            end_at=end_at,
            capacity=fixed_lesson.effective_capacity(),
            fixed_lesson_source=fixed_lesson,
        )
        included = Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            fixed_lesson=fixed_lesson,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            status=Reservation.STATUS_ACTIVE,
        )
        excluded = Reservation.objects.create(
            user=self.contractor,
            coach=self.coach,
            court=self.court,
            availability=availability,
            fixed_lesson=other_lesson,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            status=Reservation.STATUS_ACTIVE,
        )

        reservation_ids = set(
            lesson_execution._reservation_queryset(
                {
                    "availability": availability,
                    "fixed_lesson": fixed_lesson,
                    "lesson_type": Reservation.LESSON_GENERAL,
                    "start_at": start_at,
                    "end_at": end_at,
                }
            ).values_list("pk", flat=True)
        )

        self.assertIn(included.pk, reservation_ids)
        self.assertNotIn(excluded.pk, reservation_ids)

    def test_substitute_contractor_can_rain_cancel_assigned_availability(self):
        start_at = timezone.make_aware(
            datetime.combine(self.lesson_date, datetime.min.time()).replace(hour=10)
        )
        end_at = start_at + timedelta(hours=1)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            substitute_coach=self.contractor,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )
        reservation = Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            substitute_coach=self.contractor,
            court=self.court,
            availability=availability,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            status=Reservation.STATUS_ACTIVE,
        )
        self.client.force_login(self.contractor)

        list_response = self.client.get(reverse("club:coach_availability_list"))
        self.assertEqual(list_response.status_code, 200)
        visible_ids = {
            row["availability"].pk
            for row in list_response.context["availability_rows"]
        }
        self.assertIn(availability.pk, visible_ids)

        action_response = self.client.post(
            reverse("club:coach_availability_list"),
            data={
                "action": "rain_cancel_slot",
                "availability_id": availability.pk,
            },
        )
        self.assertEqual(action_response.status_code, 302)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.STATUS_ACTIVE)
        self.assertIn(
            reverse("club:lesson_execution_manage"),
            action_response["Location"],
        )

    def test_lesson_cancellation_type_distinguishes_calendar_and_reservation_status(self):
        self.coach.full_name = "飯塚研太朗"
        self.coach.save(update_fields=["full_name"])
        self.client.force_login(self.coach)
        payer = settlement_balance_policy.main_coaches()[0]
        for index, (cancellation_type, expected_status, expected_label) in enumerate((
            (lesson_execution.CANCELLATION_TYPE_RAIN, Reservation.STATUS_RAIN_CANCELED, "雨天中止"),
            (lesson_execution.CANCELLATION_TYPE_OTHER, Reservation.STATUS_CANCELED, "中止"),
        )):
            start_at = timezone.make_aware(
                datetime.combine(self.lesson_date, datetime.min.time()).replace(hour=9 + index)
            )
            availability = CoachAvailability.objects.create(
                coach=self.coach,
                court=self.court,
                lesson_type=Reservation.LESSON_PRIVATE,
                target_level=self.User.LEVEL_BEGINNER,
                start_at=start_at,
                end_at=start_at + timedelta(hours=1),
                capacity=1,
                status=CoachAvailability.STATUS_OPEN,
            )
            reservation = Reservation.objects.create(
                user=self.member,
                coach=self.coach,
                court=self.court,
                availability=availability,
                lesson_type=Reservation.LESSON_PRIVATE,
                target_level=self.User.LEVEL_BEGINNER,
                start_at=start_at,
                end_at=start_at + timedelta(hours=1),
                status=Reservation.STATUS_ACTIVE,
            )
            expense_response = self.client.post(
                reverse("club:coach_expense_manage"),
                data={
                    "action": "create_court_transfer",
                    "availability_id": availability.pk,
                    "payer_coach_id": payer.pk,
                    "amount": 1800,
                },
            )
            self.assertEqual(expense_response.status_code, 302)
            settlement = MonthlySettlement.objects.get(
                year=self.lesson_date.year,
                month=self.lesson_date.month,
            )
            lesson_execution.save_status(
                settlement,
                f"availability:{availability.pk}",
                lesson_execution.STATUS_HELD,
                self.coach,
            )

            with patch(
                "club.reservation_notification_service."
                "schedule_occurrence_rain_canceled_notifications"
            ) as schedule_rain_notification:
                response = self.client.post(
                    reverse("club:lesson_execution_manage"),
                    data={
                        "year": self.lesson_date.year,
                        "month": self.lesson_date.month,
                        "availability_id": availability.pk,
                        "action": lesson_execution.STATUS_RAIN_CANCELED,
                        "cancellation_type": cancellation_type,
                        "rain_booking_account": payer.pk,
                        "rain_collection_coach_id": payer.pk,
                        "rain_court_payer_id": payer.pk,
                    },
                )
            if cancellation_type == lesson_execution.CANCELLATION_TYPE_RAIN:
                schedule_rain_notification.assert_called_once_with((reservation.pk,))
            else:
                schedule_rain_notification.assert_not_called()
            self.assertEqual(response.status_code, 302)
            reservation.refresh_from_db()
            self.assertEqual(reservation.status, expected_status)
            settlement.refresh_from_db()
            self.assertEqual(
                lesson_execution.read_status_map(settlement)[
                    f"availability:{availability.pk}"
                ]["status"],
                lesson_execution.STATUS_REFUND_PENDING,
            )

            calendar_response = self.client.get(
                reverse("club:lesson_calendar"),
                data={"year": self.lesson_date.year, "month": self.lesson_date.month},
            )
            item = next(
                row for row in calendar_response.context["schedule_rows"]
                if str(row["availability_id"]) == str(availability.pk)
            )
            self.assertEqual(item["customer_status_label"], expected_label)
            self.assertEqual(item["target_level_label"], expected_label)

    def test_legacy_rain_cancel_without_refund_data_has_recovery_link(self):
        lesson_date = timezone.localdate() - timedelta(days=1)
        start_at = timezone.make_aware(
            datetime.combine(
                lesson_date,
                datetime.min.time(),
            ).replace(hour=10)
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )
        settlement = MonthlySettlement.objects.create(
            year=lesson_date.year,
            month=lesson_date.month,
        )
        Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            status=Reservation.STATUS_RAIN_CANCELED,
            cancellation_reason="雨天中止（旧方式）",
        )

        missing_rows = lesson_execution.missing_rain_refund_rows(
            lesson_date.year,
            lesson_date.month,
        )

        self.assertEqual(len(missing_rows), 1)
        self.assertEqual(
            missing_rows[0]["availability_id"],
            availability.pk,
        )
        self.assertIn(
            f"open_rain={availability.pk}",
            missing_rows[0]["registration_url"],
        )

        self.coach.is_staff = True
        self.coach.save(update_fields=["is_staff"])
        self.client.force_login(self.coach)
        settlement_response = self.client.get(
            reverse("club:coach_admin_settlement"),
            data={"year": lesson_date.year, "month": lesson_date.month},
        )
        self.assertContains(settlement_response, "雨天中止・返金情報未登録")
        self.assertContains(settlement_response, "コート支払者を入力")

        execution_response = self.client.get(
            reverse("club:lesson_execution_manage"),
            data={
                "year": lesson_date.year,
                "month": lesson_date.month,
                "open_rain": availability.pk,
            },
        )
        self.assertContains(execution_response, "中止時のコート精算情報を入力してください")
        self.assertContains(execution_response, "中止・返金情報を登録")

    def test_substitute_contractor_sees_fixed_lesson_weekly(self):
        fixed_lesson = self._create_fixed_lesson(
            coach=self.coach,
            title="代行担当固定レッスン",
        )
        fixed_lesson.members.add(self.member)
        start_at, end_at = fixed_lesson._build_datetimes_for_date(self.lesson_date)
        CoachAvailability.objects.filter(
            coach=self.coach,
            court=self.court,
            lesson_type=fixed_lesson.lesson_type,
            start_at=start_at,
            end_at=end_at,
        ).update(substitute_coach=self.contractor)
        self.client.force_login(self.contractor)

        response = self.client.get(reverse("club:coach_fixed_lesson_weekly"))

        self.assertEqual(response.status_code, 200)
        visible_fixed_lesson_ids = {
            row["fixed_lesson"].pk for row in response.context["fixed_lessons"]
        }
        self.assertIn(fixed_lesson.pk, visible_fixed_lesson_ids)
        self.assertContains(response, self.member.display_name())

    def test_execution_list_tracks_missing_and_no_court_cost(self):
        lesson_date = timezone.localdate() - timedelta(days=1)
        start_at = timezone.make_aware(
            datetime.combine(
                lesson_date,
                datetime.min.time(),
            ).replace(hour=10)
        )
        end_at = start_at + timedelta(hours=1)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )
        Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            status=Reservation.STATUS_ACTIVE,
        )
        self.client.force_login(self.coach)

        held_response = self.client.post(
            reverse("club:lesson_execution_manage"),
            data={
                "year": lesson_date.year,
                "month": lesson_date.month,
                "availability_id": availability.pk,
                "action": lesson_execution.STATUS_HELD,
            },
        )
        self.assertEqual(held_response.status_code, 302)

        pending_response = self.client.get(
            reverse("club:lesson_execution_manage"),
            data={
                "year": lesson_date.year,
                "month": lesson_date.month,
                "pending": "1",
            },
        )
        self.assertEqual(pending_response.status_code, 200)
        self.assertEqual(
            pending_response.context["counts"]["court_unregistered"],
            1,
        )
        self.assertEqual(pending_response.context["visible_row_count"], 1)
        self.assertEqual(
            pending_response.context["rows"][0]["court_status"],
            "unregistered",
        )

        no_cost_response = self.client.post(
            reverse("club:lesson_execution_manage"),
            data={
                "year": lesson_date.year,
                "month": lesson_date.month,
                "availability_id": availability.pk,
                "action": "court_not_required",
                "pending": "1",
            },
        )
        self.assertEqual(no_cost_response.status_code, 302)
        expense = CoachExpense.objects.get(
            category=CoachExpense.CATEGORY_COURT,
            expense_date=lesson_date,
        )
        self.assertEqual(expense.amount, 0)
        self.assertIn('"court_cost_not_required":true', expense.note)

        updated_response = self.client.get(
            reverse("club:lesson_execution_manage"),
            data={
                "year": lesson_date.year,
                "month": lesson_date.month,
            },
        )
        self.assertEqual(updated_response.status_code, 200)
        self.assertEqual(
            updated_response.context["counts"]["court_unregistered"],
            0,
        )
        self.assertEqual(
            updated_response.context["rows"][0]["court_status"],
            "not_required",
        )

    def test_execution_registration_can_be_unheld_and_registered_again(self):
        lesson_date = timezone.localdate() - timedelta(days=1)
        start_at = timezone.make_aware(
            datetime.combine(lesson_date, datetime.min.time()).replace(hour=10)
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )
        Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            status=Reservation.STATUS_ACTIVE,
        )
        self.client.force_login(self.coach)
        url = reverse("club:lesson_execution_manage")
        base_data = {
            "year": lesson_date.year,
            "month": lesson_date.month,
            "availability_id": availability.pk,
        }

        self.client.post(url, data={**base_data, "action": lesson_execution.STATUS_HELD})
        held_page = self.client.get(url, data=base_data)
        self.assertContains(held_page, "実施登録を解除")
        self.assertNotContains(held_page, ">実施登録</button>")

        self.client.post(url, data={**base_data, "action": lesson_execution.ACTION_UNHOLD})
        settlement = MonthlySettlement.objects.get(year=lesson_date.year, month=lesson_date.month)
        slot_key = f"availability:{availability.pk}"
        self.assertEqual(
            lesson_execution.read_status_map(settlement)[slot_key]["status"],
            lesson_execution.STATUS_UNCONFIRMED,
        )
        self.assertEqual(
            settlement_balance_policy._eligible_reservations(lesson_date.year, lesson_date.month),
            [],
        )
        unheld_page = self.client.get(url, data=base_data)
        self.assertContains(unheld_page, ">実施登録</button>", html=False)

        self.client.post(url, data={**base_data, "action": lesson_execution.STATUS_HELD})
        settlement.refresh_from_db()
        self.assertEqual(
            lesson_execution.read_status_map(settlement)[slot_key]["status"],
            lesson_execution.STATUS_HELD,
        )

    def test_canceled_reservation_overrides_stale_held_evidence_everywhere(self):
        lesson_date = timezone.localdate() - timedelta(days=1)
        start_at = timezone.make_aware(
            datetime.combine(lesson_date, datetime.min.time()).replace(hour=19)
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=2),
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )
        Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=2),
            status=Reservation.STATUS_CANCELED,
            canceled_at=timezone.now(),
            cancellation_reason="レッスン中止による自動返却",
        )
        settlement = MonthlySettlement.objects.create(year=lesson_date.year, month=lesson_date.month)
        lesson_execution.save_status(
            settlement,
            f"availability:{availability.pk}",
            lesson_execution.STATUS_HELD,
            self.coach,
        )
        self.client.force_login(self.coach)

        execution_page = self.client.get(
            reverse("club:lesson_execution_manage"),
            data={"year": lesson_date.year, "month": lesson_date.month},
        )
        row = next(
            item for item in execution_page.context["rows"]
            if item["availability"].pk == availability.pk
        )
        self.assertEqual(row["status_label"], "中止")
        self.assertFalse(row["can_mark_held"])
        self.assertNotContains(execution_page, "実施登録を解除")

        calendar_page = self.client.get(
            reverse("club:lesson_calendar"),
            data={"year": lesson_date.year, "month": lesson_date.month},
        )
        calendar_row = next(
            item for item in calendar_page.context["schedule_rows"]
            if str(item["availability_id"]) == str(availability.pk)
        )
        self.assertEqual(calendar_row["customer_status_label"], "中止")
        self.assertEqual(
            settlement_balance_policy._eligible_reservations(lesson_date.year, lesson_date.month),
            [],
        )

    def test_today_lessons_month_view_shows_execution_and_court_status(self):
        lesson_date = timezone.localdate() - timedelta(days=1)
        start_at = timezone.make_aware(
            datetime.combine(
                lesson_date,
                datetime.min.time(),
            ).replace(hour=10)
        )
        end_at = start_at + timedelta(hours=1)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )
        Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            status=Reservation.STATUS_ACTIVE,
        )
        self.client.force_login(self.coach)
        self.client.post(
            reverse("club:lesson_execution_manage"),
            data={
                "year": lesson_date.year,
                "month": lesson_date.month,
                "availability_id": availability.pk,
                "action": lesson_execution.STATUS_HELD,
            },
        )
        CoachExpense.objects.create(
            created_by=self.coach,
            expense_date=lesson_date,
            category=CoachExpense.CATEGORY_COURT,
            amount=1800,
            note=(
                '__EXPENSE_META__{"record_kind":"court_transfer",'
                f'"availability_id":{availability.pk},'
                '"payer_coach_name":"飯塚研太朗"}\n'
            ),
        )

        response = self.client.get(
            reverse("club:coach_today_lessons"),
            data={
                "month": f"{lesson_date:%Y-%m}",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["month_mode"])
        self.assertFalse(response.context["execution_pending_only"])
        self.assertEqual(len(response.context["lesson_rows"]), 1)
        row = response.context["lesson_rows"][0]
        self.assertEqual(row["execution_status"], lesson_execution.STATUS_HELD)
        self.assertEqual(row["court_status"], "registered")
        self.assertEqual(row["court_amount"], 1800)
        self.assertEqual(row["court_payer_name"], "飯塚研太朗")
        self.assertContains(response, "実施済み")
        self.assertContains(response, "コート代：登録済み")
        self.assertContains(response, "支払者：飯塚研太朗")

    def test_substitute_contractor_is_in_dashboard_slot_scope(self):
        fixed_lesson = self._create_fixed_lesson(coach=self.coach)
        start_at, end_at = fixed_lesson._build_datetimes_for_date(self.lesson_date)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            substitute_coach=self.contractor,
            court=self.court,
            lesson_type=fixed_lesson.lesson_type,
            target_level=fixed_lesson.target_level,
            start_at=start_at,
            end_at=end_at,
            capacity=fixed_lesson.capacity,
            status=CoachAvailability.STATUS_OPEN,
        )

        self.assertTrue(
            admin_dashboard._slot_is_in_scope(
                {"fixed_lesson": fixed_lesson, "availability": availability},
                self.contractor,
            )
        )

    def test_contractor_dashboard_hides_global_company_metrics(self):
        StringingOrder.objects.create(
            user=self.member,
            assigned_coach=None,
            racket_name="未割当ラケット",
            preferred_delivery_time="来週末",
        )
        self.client.force_login(self.contractor)

        response = self.client.get(reverse("club:admin_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["stats"]["member_count"])
        self.assertIsNone(response.context["stats"]["low_ticket_member_count"])
        self.assertIsNone(response.context["stats"]["unhandled_stringing_orders"])
        self.assertNotContains(response, "チケット0枚以下")
        self.assertNotContains(response, "未完了のガット張り")
        self.assertNotContains(response, "分析ダッシュボード")
        self.assertNotContains(response, "収支管理")
        self.assertNotContains(response, "月次精算")
        self.assertNotContains(response, "経費・コート代")
        self.assertNotContains(response, "現在の有効会員は")

    def test_dashboard_does_not_double_count_same_normal_and_substitute_coach(self):
        target_date = timezone.localdate() + timedelta(days=1)
        start_at = timezone.make_aware(datetime.combine(target_date, datetime.min.time().replace(hour=10)))
        end_at = start_at + timedelta(hours=1)
        Reservation.objects.create(
            user=self.member,
            coach=self.contractor,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            status=Reservation.STATUS_PENDING,
        )
        Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            substitute_coach=self.contractor,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at + timedelta(hours=1),
            end_at=end_at + timedelta(hours=1),
            status=Reservation.STATUS_PENDING,
        )
        self.client.force_login(self.contractor)

        response = self.client.get(reverse("club:admin_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["stats"]["pending_reservations"], 2)

    def test_contractor_ticket_summary_ignores_coach_id_and_refunded_tickets(self):
        other_member = self._create_user(
            username="other_ticket_member",
            role=self.User.ROLE_MEMBER,
            full_name="担当外 チケット会員",
        )
        target_date = timezone.localdate().replace(day=1)
        start_at = timezone.make_aware(
            datetime.combine(target_date, datetime.min.time().replace(hour=10))
        )
        own_reservation = Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            substitute_coach=self.contractor,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            status=Reservation.STATUS_ACTIVE,
        )
        other_reservation = Reservation.objects.create(
            user=other_member,
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at + timedelta(hours=1),
            end_at=start_at + timedelta(hours=2),
            status=Reservation.STATUS_ACTIVE,
        )
        own_purchase = TicketPurchase.objects.create(
            user=self.member,
            purchase_type=TicketPurchase.PURCHASE_TYPE_SINGLE,
            total_tickets=3,
            remaining_tickets=0,
            unit_price=4000,
        )
        other_purchase = TicketPurchase.objects.create(
            user=other_member,
            purchase_type=TicketPurchase.PURCHASE_TYPE_SINGLE,
            total_tickets=3,
            remaining_tickets=0,
            unit_price=4000,
        )
        TicketConsumption.objects.create(
            user=self.member,
            purchase=own_purchase,
            reservation=own_reservation,
            tickets_used=1,
            unit_price_snapshot=4000,
        )
        TicketConsumption.objects.create(
            user=self.member,
            purchase=own_purchase,
            reservation=own_reservation,
            tickets_used=2,
            unit_price_snapshot=4000,
            refunded_at=timezone.now(),
        )
        TicketConsumption.objects.create(
            user=other_member,
            purchase=other_purchase,
            reservation=other_reservation,
            tickets_used=3,
            unit_price_snapshot=4000,
        )
        self.client.force_login(self.contractor)

        response = self.client.get(
            reverse("club:coach_ticket_summary"),
            data={
                "year": target_date.year,
                "month": target_date.month,
                "coach_id": self.coach.pk,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_coach_id"], str(self.contractor.pk))
        self.assertFalse(response.context["can_select_coach"])
        self.assertEqual(response.context["total_tickets"], 1)
        self.assertEqual(response.context["total_amount"], 4000)
        self.assertContains(response, self.member.display_name())
        self.assertNotContains(response, other_member.display_name())

        self.client.force_login(self.coach)
        normal_coach_response = self.client.get(
            reverse("club:coach_ticket_summary"),
            data={"year": target_date.year, "month": target_date.month},
        )
        self.assertEqual(normal_coach_response.context["total_tickets"], 3)
        self.assertNotContains(normal_coach_response, self.member.display_name())
        self.assertContains(normal_coach_response, other_member.display_name())

    def test_main_coach_can_select_another_coach_in_ticket_summary(self):
        main_coach = self._create_user(
            username="main_ticket_coach",
            role=self.User.ROLE_COACH,
            full_name="飯塚研太朗",
        )
        self.client.force_login(main_coach)

        response = self.client.get(
            reverse("club:coach_ticket_summary"),
            data={"coach_id": self.contractor.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["can_select_coach"])
        self.assertEqual(response.context["selected_coach_id"], str(self.contractor.pk))
        self.assertEqual(response.context["selected_coach"], self.contractor)

    def test_closed_month_blocks_reservation_refund_and_expense_changes(self):
        target_date = timezone.localdate().replace(day=1)
        start_at = timezone.make_aware(
            datetime.combine(target_date, datetime.min.time().replace(hour=10))
        )
        self.member.ticket_balance = 4
        self.member.save(update_fields=["ticket_balance"])
        TicketPurchase.objects.create(
            user=self.member,
            purchase_type=TicketPurchase.PURCHASE_TYPE_SINGLE,
            total_tickets=4,
            remaining_tickets=4,
            unit_price=4000,
        )
        reservation = Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            status=Reservation.STATUS_ACTIVE,
        )
        reservation.consume_tickets(created_by=self.member)
        reservation.refresh_from_db()
        self.assertEqual(reservation.participant_ticket_price_snapshot, 8000)
        existing_expense = CoachExpense.objects.create(
            expense_date=target_date,
            category=CoachExpense.CATEGORY_OTHER,
            amount=1000,
            created_by=self.coach,
        )
        MonthlySettlement.objects.create(
            year=target_date.year,
            month=target_date.month,
            status=MonthlySettlement.STATUS_CLOSED,
        )

        with self.assertRaisesMessage(ValidationError, "締め済みの月"):
            reservation.cancel(created_by=self.member)
        reservation.refresh_from_db()
        self.member.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.STATUS_ACTIVE)
        self.assertIsNone(reservation.ticket_refunded_at)
        self.assertEqual(reservation.participant_ticket_price_snapshot, 8000)
        self.assertEqual(self.member.ticket_balance, 2)

        with self.assertRaisesMessage(ValidationError, "締め済みの月"):
            CoachExpense.objects.create(
                expense_date=target_date,
                category=CoachExpense.CATEGORY_OTHER,
                amount=2000,
                created_by=self.coach,
            )

        existing_expense.amount = 3000
        with self.assertRaisesMessage(ValidationError, "締め済みの月"):
            existing_expense.save(update_fields=["amount"])
        existing_expense.refresh_from_db()
        self.assertEqual(existing_expense.amount, 1000)

    def test_closed_month_court_transfer_endpoint_does_not_create_expense(self):
        self.coach.full_name = "飯塚研太朗"
        self.coach.save(update_fields=["full_name"])
        target_date = timezone.localdate().replace(day=1)
        start_at = timezone.make_aware(
            datetime.combine(target_date, datetime.min.time().replace(hour=10))
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            substitute_coach=self.contractor,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )
        MonthlySettlement.objects.create(
            year=target_date.year,
            month=target_date.month,
            status=MonthlySettlement.STATUS_CLOSED,
        )
        self.client.force_login(self.contractor)

        response = self.client.post(
            reverse("club:coach_expense_manage"),
            data={
                "action": "create_court_transfer",
                "availability_id": availability.pk,
                "payer_coach_id": self.coach.pk,
                "amount": "3000",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(CoachExpense.objects.exists())

    def test_court_transfer_lists_all_main_coaches_as_payer_options(self):
        main_coaches = [
            self._create_user(
                username="main_iizuka",
                role=self.User.ROLE_COACH,
                full_name="飯塚研太朗",
            ),
            self._create_user(
                username="main_shimizu",
                role=self.User.ROLE_COACH,
                full_name="清水峻平",
            ),
            self._create_user(
                username="main_inoue",
                role=self.User.ROLE_COACH,
                full_name="井上春佳",
            ),
        ]
        main_coaches[0].role = self.User.ROLE_MEMBER
        main_coaches[0].is_active = False
        main_coaches[0].save(update_fields=["role", "is_active"])
        main_coaches[1].role = self.User.ROLE_MEMBER
        main_coaches[1].is_active = False
        main_coaches[1].save(update_fields=["role", "is_active"])
        start_at = timezone.make_aware(
            datetime.combine(
                timezone.localdate() + timedelta(days=7),
                datetime.min.time().replace(hour=10),
            )
        )
        availability = CoachAvailability.objects.create(
            coach=main_coaches[2],
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )
        self.client.force_login(main_coaches[2])

        response = self.client.get(
            reverse("club:coach_expense_manage"),
            data={"availability_id": availability.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [coach.full_name for coach in response.context["payer_options"]],
            ["飯塚研太朗", "清水峻平", "井上春佳"],
        )

    def test_new_court_transfer_is_not_reported_as_unregistered_or_unused(self):
        lesson_date = self.lesson_date
        start_at = timezone.make_aware(
            datetime.combine(
                lesson_date,
                datetime.min.time().replace(hour=10),
            )
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )
        reservation = Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            status=Reservation.STATUS_ACTIVE,
        )
        CoachExpense.objects.create(
            created_by=self.coach,
            expense_date=lesson_date,
            category=CoachExpense.CATEGORY_COURT,
            amount=1800,
            note=(
                '__EXPENSE_META__{"expense_type":"court_transfer",'
                '"approval_status":"approved",'
                '"record_kind":"court_transfer",'
                f'"availability_id":{availability.pk},'
                f'"payer_coach_id":{self.coach.pk},'
                f'"using_coach_ids":[{self.coach.pk}]}}\n'
            ),
        )

        with patch.object(
            settlement_balance_policy,
            "_eligible_reservations",
            return_value=[reservation],
        ):
            result = settlement_balance_policy._build_court_cost_policy(
                lesson_date.year,
                lesson_date.month,
                [self.coach.pk],
                [self.coach.pk],
                [],
            )

        self.assertEqual(result["unmatched_expected_total"], 0)
        self.assertEqual(result["unused_registered_total"], 0)
        self.assertEqual(result["finalized_court_cost_total"], 1800)
        self.assertEqual(
            result["reimbursement_by_coach"][self.coach.pk],
            1800,
        )

    def test_legacy_court_expense_superseded_by_new_transfer_is_not_unused(self):
        lesson_date = self.lesson_date
        start_at = timezone.make_aware(
            datetime.combine(
                lesson_date,
                datetime.min.time().replace(hour=10),
            )
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )
        reservation = Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=1),
            status=Reservation.STATUS_ACTIVE,
        )
        slot_key = settlement_balance_policy._slot_key_for_reservation(
            reservation
        )
        CoachExpense.objects.create(
            created_by=self.coach,
            expense_date=lesson_date,
            category=CoachExpense.CATEGORY_COURT,
            amount=1800,
            note=(
                '__EXPENSE_META__{"expense_type":"common",'
                '"approval_status":"approved",'
                f'"court_refund_slot_key":"{slot_key}"}}\n'
            ),
        )
        CoachExpense.objects.create(
            created_by=self.coach,
            expense_date=lesson_date,
            category=CoachExpense.CATEGORY_COURT,
            amount=1800,
            note=(
                '__EXPENSE_META__{"expense_type":"court_transfer",'
                '"approval_status":"approved",'
                '"record_kind":"court_transfer",'
                f'"availability_id":{availability.pk},'
                f'"court_refund_slot_key":"{slot_key}",'
                f'"payer_coach_id":{self.coach.pk},'
                f'"using_coach_ids":[{self.coach.pk}]}}\n'
            ),
        )

        with patch.object(
            settlement_balance_policy,
            "_eligible_reservations",
            return_value=[reservation],
        ):
            result = settlement_balance_policy._build_court_cost_policy(
                lesson_date.year,
                lesson_date.month,
                [self.coach.pk],
                [self.coach.pk],
                [],
            )

        self.assertEqual(result["unmatched_expected_total"], 0)
        self.assertEqual(result["unused_registered_total"], 0)
        self.assertEqual(result["finalized_court_cost_total"], 1800)
        self.assertEqual(result["court_reimbursement_total"], 1800)

    def test_unlinked_legacy_court_expense_is_not_reported_as_unused(self):
        CoachExpense.objects.create(
            created_by=self.coach,
            expense_date=self.lesson_date,
            category=CoachExpense.CATEGORY_COURT,
            amount=5600,
            note=(
                '__EXPENSE_META__{"expense_type":"common",'
                '"approval_status":"approved"}\n'
                "移行前に登録されたコート代"
            ),
        )

        with patch.object(
            settlement_balance_policy,
            "_eligible_reservations",
            return_value=[],
        ):
            result = settlement_balance_policy._build_court_cost_policy(
                self.lesson_date.year,
                self.lesson_date.month,
                [self.coach.pk],
                [self.coach.pk],
                [],
            )

        self.assertEqual(result["unmatched_expected_total"], 0)
        self.assertEqual(result["unused_registered_total"], 0)
        self.assertEqual(result["finalized_court_cost_total"], 0)

    def test_revenue_uses_current_fixed_lesson_coach_for_stale_reservations(self):
        inoue = self._create_user(
            username="inoue_revenue",
            role=self.User.ROLE_COACH,
            full_name="井上春佳",
        )
        kazue = self._create_user(
            username="kazue_revenue",
            role=self.User.ROLE_MEMBER,
            full_name="楊和枝",
        )
        mitsunori = self._create_user(
            username="mitsunori_revenue",
            role=self.User.ROLE_MEMBER,
            full_name="矢野充則",
        )
        lesson_date = date(2026, 7, 16)
        fixed_lesson = self._create_fixed_lesson(
            coach=inoue,
            lesson_date=lesson_date,
            title="7月16日井上コーチレッスン",
        )
        start_at, end_at = fixed_lesson._build_datetimes_for_date(lesson_date)
        availability = CoachAvailability.objects.create(
            coach=inoue,
            court=self.court,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )

        reservations = []
        for member in (kazue, mitsunori):
            reservations.append(
                Reservation.objects.create(
                    user=member,
                    coach=inoue,
                    court=self.court,
                    availability=availability,
                    fixed_lesson=fixed_lesson,
                    lesson_type=Reservation.LESSON_GENERAL,
                    target_level=self.User.LEVEL_BEGINNER,
                    start_at=start_at,
                    end_at=end_at,
                    status=Reservation.STATUS_ACTIVE,
                    payment_status=Reservation.PAYMENT_STATUS_PAID,
                    payment_amount=2000,
                )
            )

        Reservation.objects.filter(pk=reservations[0].pk).update(
            coach=self.coach,
        )
        self.client.force_login(self.coach)

        response = self.client.get(
            reverse("club:coach_revenue_summary"),
            data={"year": 2026, "month": 7},
        )

        self.assertEqual(response.status_code, 200)
        rows_by_coach = {
            row["coach_name"]: row
            for row in response.context["coach_sales_rows"]
        }
        self.assertEqual(rows_by_coach["井上春佳"]["reservation_count"], 2)
        self.assertEqual(rows_by_coach["井上春佳"]["total_amount"], 4000)
        self.assertNotIn(self.coach.display_name(), rows_by_coach)
        self.assertContains(response, "楊和枝")
        self.assertContains(response, "矢野充則")

    def test_revenue_excludes_reservation_from_deleted_fixed_lesson(self):
        lesson_date = date(2026, 7, 19)
        fixed_lesson = self._create_fixed_lesson(
            lesson_date=lesson_date,
            title="削除済み7月19日レッスン",
        )
        start_at, end_at = fixed_lesson._build_datetimes_for_date(lesson_date)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
            note="固定レッスン: 削除済み7月19日レッスン",
        )
        reservation = Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            fixed_lesson=fixed_lesson,
            is_fixed_entry=True,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            status=Reservation.STATUS_ACTIVE,
            payment_status=Reservation.PAYMENT_STATUS_UNPAID,
            payment_amount=2000,
        )

        # 修正前に発生した、固定レッスンだけ削除され予約と生成枠が残る状態。
        FixedLesson.objects.filter(pk=fixed_lesson.pk).delete()
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.STATUS_ACTIVE)
        self.assertIsNone(reservation.fixed_lesson_id)

        self.client.force_login(self.coach)
        response = self.client.get(
            reverse("club:coach_revenue_summary"),
            data={"year": 2026, "month": 7},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["lesson_sales_total"], 0)
        self.assertEqual(response.context["preopen_unpaid_total"], 0)
        self.assertNotContains(response, "削除済み7月19日レッスン")

        payroll_response = self.client.get(
            reverse("club:coach_payroll_summary"),
            data={"year": 2026, "month": 7},
        )
        self.assertEqual(payroll_response.status_code, 200)
        self.assertEqual(
            payroll_response.context["row"]["preopen_unpaid_amount"],
            0,
        )
        self.assertEqual(payroll_response.context["salary_due"], 0)

    def test_revenue_reconciles_paid_unpaid_and_waived_preopen_fees(self):
        lesson_date = date(2026, 7, 16)
        fixed_lesson = self._create_fixed_lesson(lesson_date=lesson_date)
        start_at, end_at = fixed_lesson._build_datetimes_for_date(lesson_date)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )
        statuses = (
            Reservation.PAYMENT_STATUS_PAID,
            Reservation.PAYMENT_STATUS_UNPAID,
            Reservation.PAYMENT_STATUS_WAIVED,
        )
        for index, payment_status in enumerate(statuses):
            member = self._create_user(
                username=f"revenue_status_{index}",
                role=self.User.ROLE_MEMBER,
                full_name=f"集計会員{index}",
            )
            Reservation.objects.create(
                user=member,
                coach=self.coach,
                court=self.court,
                availability=availability,
                fixed_lesson=fixed_lesson,
                lesson_type=Reservation.LESSON_GENERAL,
                target_level=self.User.LEVEL_BEGINNER,
                start_at=start_at,
                end_at=end_at,
                status=Reservation.STATUS_ACTIVE,
                payment_status=payment_status,
                payment_amount=2000,
            )

        self.client.force_login(self.coach)
        response = self.client.get(
            reverse("club:coach_revenue_summary"),
            data={"year": 2026, "month": 7},
        )

        self.assertEqual(response.context["preopen_paid_total"], 2000)
        self.assertEqual(response.context["preopen_unpaid_total"], 2000)
        self.assertEqual(response.context["preopen_waived_total"], 2000)
        self.assertEqual(response.context["preopen_sales_total"], 4000)
        self.assertEqual(response.context["lesson_sales_total"], 4000)
        self.assertEqual(response.context["cash_basis_total"], 2000)

    def test_contractor_cannot_be_assigned_to_stringing_order(self):
        main_coach = self._create_user(
            username="main_stringing_coach",
            role=self.User.ROLE_COACH,
            full_name="清水峻平",
        )
        unlisted_coach = self._create_user(
            username="unlisted_stringing_coach",
            role=self.User.ROLE_COACH,
            full_name="候補外 コーチ",
        )
        non_stringing_main_coach = self._create_user(
            username="non_stringing_main_coach",
            role=self.User.ROLE_COACH,
            full_name="井上春佳",
        )
        order = StringingOrder(
            user=self.member,
            assigned_coach=self.contractor,
            racket_name="テストラケット",
            preferred_delivery_time="来週末",
        )

        with self.assertRaisesMessage(
            ValidationError,
            "ガット張りの担当者には対応可能なコーチを指定してください。",
        ):
            order.full_clean()

        order.assigned_coach = unlisted_coach
        with self.assertRaisesMessage(
            ValidationError,
            "ガット張りの担当者には対応可能なコーチを指定してください。",
        ):
            order.full_clean()

        order.assigned_coach = non_stringing_main_coach
        with self.assertRaisesMessage(
            ValidationError,
            "ガット張りの担当者には対応可能なコーチを指定してください。",
        ):
            order.full_clean()

        assigned_coach_queryset = StringingOrderAdminForm().fields[
            "assigned_coach"
        ].queryset
        self.assertIn(main_coach, assigned_coach_queryset)
        self.assertNotIn(non_stringing_main_coach, assigned_coach_queryset)
        self.assertNotIn(unlisted_coach, assigned_coach_queryset)
        self.assertNotIn(self.contractor, assigned_coach_queryset)

    def test_lesson_calendar_page_does_not_return_500_for_member(self):
        self._create_fixed_lesson()
        self.client.force_login(self.member)

        response = self.client.get(
            reverse("club:lesson_calendar"),
            data={"year": "2026", "month": "7"},
        )

        self.assertEqual(response.status_code, 200)

    def test_lesson_reservation_confirm_url_is_available(self):
        fixed_lesson = self._create_fixed_lesson()
        self.client.force_login(self.member)

        url = reverse("club:lesson_reservation_confirm")
        response = self.client.get(
            url,
            data={
                "fixed_lesson_id": str(fixed_lesson.pk),
                "lesson_date": self.lesson_date.isoformat(),
                "year": "2026",
                "month": "7",
            },
        )

        self.assertNotEqual(response.status_code, 500)

    def test_coach_can_close_and_reopen_recruitment_for_one_lesson(self):
        fixed_lesson = self._create_fixed_lesson(title="募集終了テスト")
        member_list_url = reverse("club:lesson_calendar_member_list")
        params = {
            "fixed_lesson_id": str(fixed_lesson.pk),
            "lesson_date": self.lesson_date.isoformat(),
            "year": str(self.lesson_date.year),
            "month": str(self.lesson_date.month),
        }
        self.client.force_login(self.coach)

        close_response = self.client.post(
            member_list_url,
            data={"action": "close_recruitment"},
            query_params=params,
        )

        self.assertEqual(close_response.status_code, 302)
        availability = CoachAvailability.objects.get(
            start_at__date=self.lesson_date,
            lesson_type=Reservation.LESSON_GENERAL,
        )
        self.assertTrue(availability.is_recruitment_closed)

        closed_page = self.client.get(member_list_url, data=params)
        self.assertContains(closed_page, "参加者募集を終了しています")
        self.assertContains(closed_page, "募集を再開する")
        self.assertContains(closed_page, "btn-recruitment-reopen")
        self.assertContains(closed_page, "↻ 募集を再開する")

        reopen_response = self.client.post(
            member_list_url,
            data={"action": "reopen_recruitment"},
            query_params=params,
        )
        self.assertEqual(reopen_response.status_code, 302)
        availability.refresh_from_db()
        self.assertFalse(availability.is_recruitment_closed)

        reopened_page = self.client.get(member_list_url, data=params)
        self.assertContains(reopened_page, "btn-recruitment-close")

    def test_closed_recruitment_is_visible_and_rejects_direct_reservation(self):
        fixed_lesson = self._create_fixed_lesson(title="顧客募集終了表示テスト")
        start_at, end_at = fixed_lesson._build_datetimes_for_date(self.lesson_date)
        CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=6,
            coach_count=1,
            court_count=1,
            status=CoachAvailability.STATUS_OPEN,
            is_recruitment_closed=True,
        )
        self.client.force_login(self.member)

        calendar_response = self.client.get(
            reverse("club:lesson_calendar"),
            data={
                "year": str(self.lesson_date.year),
                "month": str(self.lesson_date.month),
            },
        )
        self.assertContains(calendar_response, "募集終了")
        self.assertContains(calendar_response, "recruitment-closed-label")

        reserve_response = self._post_lesson_calendar_reserve(
            user=self.member,
            fixed_lesson=fixed_lesson,
        )
        self.assertEqual(reserve_response.status_code, 302)
        self.assertFalse(
            Reservation.objects.filter(
                user=self.member,
                fixed_lesson=fixed_lesson,
                status=Reservation.STATUS_ACTIVE,
            ).exists()
        )

    def test_lesson_execution_only_reads_existing_canonical_availability(self):
        fixed_lesson = self._create_fixed_lesson()
        start_at, end_at = fixed_lesson._build_datetimes_for_date(
            self.lesson_date,
        )
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=fixed_lesson.lesson_type,
            start_at=start_at,
            end_at=end_at,
            capacity=fixed_lesson.effective_capacity(),
            fixed_lesson_source=fixed_lesson,
        )
        availability_count = CoachAvailability.objects.count()

        first = lesson_execution._canonical_availability_for_fixed(
            fixed_lesson,
            start_at,
            end_at,
        )
        second = lesson_execution._canonical_availability_for_fixed(
            fixed_lesson,
            start_at,
            end_at,
        )

        self.assertEqual(first.pk, availability.pk)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(first.court_id, self.court.pk)
        self.assertEqual(first.capacity, fixed_lesson.effective_capacity())
        self.assertEqual(CoachAvailability.objects.count(), availability_count)

    def test_member_can_reserve_regular_preopen_lesson_without_ticket_consumption(self):
        preopen_date = date(2026, 7, 3)
        fixed_lesson = self._create_fixed_lesson(lesson_date=preopen_date)
        mocked_now = timezone.make_aware(datetime(2026, 7, 2, 12, 0))

        with patch("django.utils.timezone.now", return_value=mocked_now):
            response = self._post_lesson_calendar_reserve(
                user=self.member,
                fixed_lesson=fixed_lesson,
                lesson_date=preopen_date,
            )

        self.assertEqual(response.status_code, 302)

        reservation = Reservation.objects.get(user=self.member, fixed_lesson=fixed_lesson)
        self.assertEqual(reservation.status, Reservation.STATUS_ACTIVE)
        self.assertEqual(reservation.tickets_used, 0)

        self.member.refresh_from_db()
        self.assertEqual(self.member.ticket_balance, 0)

    def test_preopen_level_exception_uses_actual_lesson_date(self):
        preopen_date = date(2026, 7, 3)
        fixed_lesson = self._create_fixed_lesson(lesson_date=preopen_date)
        fixed_lesson.target_level = self.User.LEVEL_ADVANCED
        fixed_lesson.save(update_fields=["target_level"])
        mocked_now = timezone.make_aware(datetime(2026, 7, 2, 12, 0))

        with patch("django.utils.timezone.now", return_value=mocked_now):
            response = self._post_lesson_calendar_reserve(
                user=self.member,
                fixed_lesson=fixed_lesson,
                lesson_date=preopen_date,
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(Reservation.objects.filter(user=self.member, fixed_lesson=fixed_lesson).exists())

    def test_preopen_query_parameters_cannot_bypass_level_for_august_lesson(self):
        lesson_date = date(2026, 8, 7)
        fixed_lesson = self._create_fixed_lesson(lesson_date=lesson_date)
        fixed_lesson.target_level = self.User.LEVEL_ADVANCED
        fixed_lesson.save(update_fields=["target_level"])
        mocked_now = timezone.make_aware(datetime(2026, 8, 6, 12, 0))
        self.client.force_login(self.member)

        with patch("django.utils.timezone.now", return_value=mocked_now):
            response = self.client.post(
                reverse("club:lesson_calendar"),
                data={
                    "action": "reserve",
                    "fixed_lesson_id": fixed_lesson.pk,
                    "lesson_date": lesson_date.isoformat(),
                    "year": "2026",
                    "month": "7",
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Reservation.objects.filter(user=self.member, fixed_lesson=fixed_lesson).exists())

    def test_stale_duplicate_cancel_refunds_tickets_only_once(self):
        lesson_date = date(2026, 8, 7)
        self.member.ticket_balance = 10
        self.member.save(update_fields=["ticket_balance"])
        fixed_lesson = self._create_fixed_lesson(lesson_date=lesson_date, title="二重返却防止テスト")
        mocked_now = timezone.make_aware(datetime(2026, 8, 6, 12, 0))

        with patch("django.utils.timezone.now", return_value=mocked_now):
            self._post_lesson_calendar_reserve(
                user=self.member,
                fixed_lesson=fixed_lesson,
                lesson_date=lesson_date,
            )

        first_copy = Reservation.objects.get(user=self.member, fixed_lesson=fixed_lesson)
        stale_copy = Reservation.objects.get(pk=first_copy.pk)
        self.assertTrue(first_copy.cancel(created_by=self.member))
        self.assertFalse(stale_copy.cancel(created_by=self.member))

        self.member.refresh_from_db()
        self.assertEqual(self.member.ticket_balance, 10)
        self.assertEqual(
            TicketLedger.objects.filter(
                reservation=first_copy,
                reason=TicketLedger.REASON_CANCEL_REFUND,
            ).count(),
            1,
        )

    def test_contractor_coach_can_take_other_coach_lesson(self):
        fixed_lesson = self._create_fixed_lesson(
            coach=self.coach,
            title="他コーチ担当レッスン",
        )

        response = self._post_lesson_calendar_reserve(
            user=self.contractor,
            fixed_lesson=fixed_lesson,
        )

        self.assertEqual(response.status_code, 302)

        reservation = Reservation.objects.get(user=self.contractor, fixed_lesson=fixed_lesson)
        self.assertEqual(reservation.status, Reservation.STATUS_ACTIVE)
        self.assertEqual(reservation.coach_id, self.coach.pk)

    def test_contractor_coach_cannot_take_own_lesson(self):
        fixed_lesson = self._create_fixed_lesson(
            coach=self.contractor,
            title="自分担当レッスン",
        )

        response = self._post_lesson_calendar_reserve(
            user=self.contractor,
            fixed_lesson=fixed_lesson,
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            Reservation.objects.filter(
                user=self.contractor,
                fixed_lesson=fixed_lesson,
                status=Reservation.STATUS_ACTIVE,
            ).exists()
        )

    def test_full_lesson_can_accept_waitlist_from_member(self):
        fixed_lesson = self._create_fixed_lesson(title="満員テストレッスン")

        members = []
        for index in range(fixed_lesson.effective_capacity()):
            members.append(
                self._create_user(
                    username=f"full_member_{index}",
                    role=self.User.ROLE_MEMBER,
                    full_name=f"満員 会員{index}",
                    ticket_balance=0,
                )
            )

        fixed_lesson.members.set(members)
        fixed_lesson.sync_future_reservations(created_by=self.coach)

        response = self._post_lesson_calendar_reserve(
            user=self.member,
            fixed_lesson=fixed_lesson,
            action="join_waitlist",
        )

        self.assertEqual(response.status_code, 302)
        waitlist = LessonWaitlist.objects.filter(
                fixed_lesson=fixed_lesson,
                user=self.member,
                status=LessonWaitlist.STATUS_WAITING,
            ).get()
        snapshot = LessonWaitlistParticipant.objects.get(waitlist=waitlist)
        self.assertEqual(snapshot.parent, self.member)
        self.assertEqual(snapshot.participant_type, "self")
        self.assertEqual(snapshot.participant_name, self.member.display_name())

        second_response = self._post_lesson_calendar_reserve(
            user=self.member,
            fixed_lesson=fixed_lesson,
            action="join_waitlist",
        )
        self.assertEqual(second_response.status_code, 302)
        self.assertEqual(
            LessonWaitlist.objects.filter(
                fixed_lesson=fixed_lesson,
                user=self.member,
                status=LessonWaitlist.STATUS_WAITING,
            ).count(),
            1,
        )

    def test_lesson_calendar_get_does_not_resync_or_mutate_fixed_lessons(self):
        self._create_fixed_lesson(title="閲覧時同期禁止テスト")
        with patch.object(FixedLesson, "sync_future_reservations") as sync_mock:
            response = self.client.get(reverse("club:lesson_calendar"))

        self.assertEqual(response.status_code, 200)
        sync_mock.assert_not_called()

    def test_waitlist_promote_rejects_protocol_relative_next_url(self):
        fixed_lesson = self._create_fixed_lesson(title="安全な戻り先テスト")
        start_at, end_at = fixed_lesson._build_datetimes_for_date(self.lesson_date)
        waitlist = LessonWaitlist.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            fixed_lesson=fixed_lesson,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            status=LessonWaitlist.STATUS_CANCELED,
        )
        self.client.force_login(self.coach)

        response = self.client.post(
            reverse("club:lesson_waitlist_promote", args=[waitlist.pk]),
            data={"next": "//attacker.example/redirect"},
        )

        self.assertRedirects(
            response,
            reverse("club:reservation_list"),
            fetch_redirect_response=False,
        )

    def test_waitlist_promote_is_idempotent(self):
        self.member.ticket_balance = 10
        self.member.save(update_fields=["ticket_balance"])
        fixed_lesson = self._create_fixed_lesson(title="二重繰り上げ防止テスト")
        fixed_lesson.sync_future_reservations(created_by=self.coach)
        start_at, end_at = fixed_lesson._build_datetimes_for_date(self.lesson_date)
        waitlist = LessonWaitlist.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            fixed_lesson=fixed_lesson,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
        )
        self.client.force_login(self.coach)
        url = reverse("club:lesson_waitlist_promote", args=[waitlist.pk])

        first_response = self.client.post(url)
        second_response = self.client.post(url)

        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(second_response.status_code, 302)
        self.assertEqual(
            Reservation.objects.filter(
                user=self.member,
                fixed_lesson=fixed_lesson,
                status=Reservation.STATUS_ACTIVE,
            ).count(),
            1,
        )
        waitlist.refresh_from_db()
        self.assertEqual(waitlist.status, LessonWaitlist.STATUS_CONVERTED)

    def test_court_expense_does_not_require_a_lesson(self):
        self.client.force_login(self.coach)

        response = self.client.post(
            reverse("club:coach_expense_manage"),
            data={
                "action": "create",
                "expense_date": timezone.localdate().isoformat(),
                "expense_type": "personal",
                "category": CoachExpense.CATEGORY_COURT,
                "amount": "3000",
                "receipt_status": "none",
                "note": "月次コート代",
            },
        )

        self.assertEqual(response.status_code, 302)
        expense = CoachExpense.objects.get()
        self.assertNotIn("court_refund_slot_key", expense.note)

    def test_two_family_members_can_book_the_same_lesson(self):
        self.member.ticket_balance = 10
        self.member.save(update_fields=["ticket_balance"])
        child_1 = FamilyMember.objects.create(
            parent=self.member,
            full_name="子供 一郎",
            relationship="child",
            member_level=self.User.LEVEL_BEGINNER,
        )
        child_2 = FamilyMember.objects.create(
            parent=self.member,
            full_name="子供 二郎",
            relationship="child",
            member_level=self.User.LEVEL_BEGINNER,
        )
        fixed_lesson = self._create_fixed_lesson(title="家族同時参加テスト")
        start_at, _end_at = fixed_lesson._build_datetimes_for_date(self.lesson_date)
        self.client.force_login(self.member)
        payload = {
            "action": "reserve",
            "fixed_lesson_id": fixed_lesson.pk,
            "lesson_date": self.lesson_date.isoformat(),
            "year": start_at.year,
            "month": start_at.month,
        }

        first = self.client.post(
            reverse("club:lesson_calendar"),
            data={**payload, "participant_key": f"family:{child_1.pk}"},
        )
        second = self.client.post(
            reverse("club:lesson_calendar"),
            data={**payload, "participant_key": f"family:{child_2.pk}"},
        )

        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        reservations = Reservation.objects.filter(
            user=self.member,
            start_at=start_at,
            status=Reservation.STATUS_ACTIVE,
        )
        self.assertEqual(reservations.count(), 2)
        self.assertEqual(
            set(
                ReservationParticipant.objects.filter(
                    reservation__in=reservations,
                ).values_list("family_member_id", flat=True)
            ),
            {child_1.pk, child_2.pk},
        )

    def test_direct_reservation_capacity_uses_active_reservations_not_fixed_members(self):
        fixed_lesson = self._create_fixed_lesson(title="直接保存正本テスト")
        members = [
            self._create_user(
                username=f"capacity_member_{index}",
                role=self.User.ROLE_MEMBER,
                full_name=f"定員 会員{index}",
            )
            for index in range(fixed_lesson.effective_capacity())
        ]
        fixed_lesson.members.set(members)
        start_at, end_at = fixed_lesson._build_datetimes_for_date(
            self.lesson_date,
        )
        availability = CoachAvailability.objects.get(
            coach=self.coach,
            start_at=start_at,
            end_at=end_at,
        )

        # 同期元の固定メンバー設定だけが残り、開催回のReservationがない状態は
        # 満員ではない。単発予約を追加できることを保証する。
        Reservation.objects.filter(
            fixed_lesson=fixed_lesson,
            start_at=start_at,
            end_at=end_at,
        ).update(status=Reservation.STATUS_CANCELED)
        regular_reservation = Reservation.objects.create(
                user=self.member,
                coach=self.coach,
                court=self.court,
                availability=availability,
                fixed_lesson=fixed_lesson,
                lesson_type=Reservation.LESSON_GENERAL,
                target_level=self.User.LEVEL_BEGINNER,
                start_at=start_at,
                end_at=end_at,
                status=Reservation.STATUS_ACTIVE,
        )
        self.assertEqual(regular_reservation.status, Reservation.STATUS_ACTIVE)

        # 有効Reservationが定員に達した場合だけ満員になる。
        for index, member in enumerate(members[1:], start=1):
            Reservation.objects.create(
                user=member,
                coach=self.coach,
                court=self.court,
                availability=availability,
                fixed_lesson=fixed_lesson,
                lesson_type=Reservation.LESSON_GENERAL,
                target_level=self.User.LEVEL_BEGINNER,
                start_at=start_at,
                end_at=end_at,
                status=Reservation.STATUS_ACTIVE,
                cancellation_reason=f"capacity-{index}",
            )
        extra_member = self._create_user(
            username="capacity_extra_member",
            role=self.User.ROLE_MEMBER,
            full_name="定員超過 会員",
        )
        with self.assertRaisesMessage(ValidationError, "このレッスンは満員です"):
            Reservation.objects.create(
                user=extra_member,
                coach=self.coach,
                court=self.court,
                availability=availability,
                fixed_lesson=fixed_lesson,
                lesson_type=Reservation.LESSON_GENERAL,
                target_level=self.User.LEVEL_BEGINNER,
                start_at=start_at,
                end_at=end_at,
                status=Reservation.STATUS_ACTIVE,
            )

    def test_court_number_notice_uses_selected_calendar_lesson_without_dropdown(self):
        lesson_date = timezone.localdate() + timedelta(days=1)
        fixed_lesson = self._create_fixed_lesson(
            lesson_date=lesson_date,
            title="選択対象レッスン",
        )
        start_at, end_at = fixed_lesson._build_datetimes_for_date(lesson_date)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )
        first_member = self._create_user(
            username="line_first",
            role=self.User.ROLE_MEMBER,
            full_name="後藤 会員",
        )
        selected_member = self._create_user(
            username="line_selected",
            role=self.User.ROLE_MEMBER,
            full_name="阿部 会員",
        )
        other_lesson_member = self._create_user(
            username="line_other_lesson",
            role=self.User.ROLE_MEMBER,
            full_name="別枠 会員",
        )
        canceled_member = self._create_user(
            username="line_canceled",
            role=self.User.ROLE_MEMBER,
            full_name="取消済 会員",
        )
        other_fixed_lesson = self._create_fixed_lesson(
            lesson_date=lesson_date,
            title="同時刻の別レッスン",
        )

        def create_reservation(user, target_fixed_lesson):
            return Reservation.objects.create(
                user=user,
                coach=self.coach,
                court=self.court,
                availability=availability,
                fixed_lesson=target_fixed_lesson,
                lesson_type=Reservation.LESSON_GENERAL,
                target_level=self.User.LEVEL_BEGINNER,
                start_at=start_at,
                end_at=end_at,
                status=Reservation.STATUS_ACTIVE,
            )

        create_reservation(first_member, fixed_lesson)
        selected_reservation = create_reservation(selected_member, fixed_lesson)
        canceled_reservation = create_reservation(canceled_member, fixed_lesson)
        canceled_reservation.status = Reservation.STATUS_CANCELED
        canceled_reservation.save(update_fields=["status"])
        create_reservation(other_lesson_member, other_fixed_lesson)

        self.client.force_login(self.coach)
        response = self.client.get(
            reverse("club:court_number_line_notice"),
            data={"slot_id": selected_reservation.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_slot"].pk, selected_reservation.pk)
        self.assertContains(
            response,
            f'name="slot_id" value="{selected_reservation.pk}"',
        )
        self.assertNotContains(response, '<select id="slot_id"')
        self.assertContains(response, "後藤 会員")
        self.assertContains(response, "阿部 会員")
        self.assertNotContains(response, "取消済 会員")
        self.assertNotContains(response, "別枠 会員")

        cache.clear()
        send_data = {
            "slot_id": selected_reservation.pk,
            "court_number": "3コート",
            "note": "テスト連絡",
            "confirm_send": "yes",
            "action": "send",
        }
        with patch(
            "club.court_number_line_notice.deliver_to_users",
            return_value={"line_sent": 1, "email_sent": 1, "failed": 0, "skipped": 0},
        ) as deliver_mock:
            first_send = self.client.post(
                reverse("club:court_number_line_notice"),
                data=send_data,
            )
            duplicate_send = self.client.post(
                reverse("club:court_number_line_notice"),
                data=send_data,
            )

        self.assertEqual(first_send.status_code, 302)
        self.assertEqual(duplicate_send.status_code, 302)
        deliver_mock.assert_called_once()

    def test_court_number_notice_persists_actual_delivery_result_only_after_success(self):
        fixed_lesson = self._create_fixed_lesson(title="送信履歴テスト")
        start_at, end_at = fixed_lesson._build_datetimes_for_date(self.lesson_date)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )
        reservation = Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            fixed_lesson=fixed_lesson,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            status=Reservation.STATUS_ACTIVE,
        )
        payload = {
            "slot_id": reservation.pk,
            "court_number": "3コート",
            "confirm_send": "yes",
            "action": "send",
        }
        self.client.force_login(self.coach)
        cache.clear()

        with patch(
            "club.court_number_line_notice.deliver_to_users",
            return_value={"line_sent": 2, "email_sent": 1, "failed": 1, "skipped": 1},
        ):
            response = self.client.post(reverse("club:court_number_line_notice"), payload)

        self.assertEqual(response.status_code, 302)
        history = CourtNumberNoticeHistory.objects.get()
        self.assertEqual(history.fixed_lesson, fixed_lesson)
        self.assertEqual(history.availability, availability)
        self.assertEqual(history.line_sent_count, 2)
        self.assertEqual(history.email_sent_count, 1)
        self.assertEqual(history.undelivered_count, 2)
        self.assertEqual(history.sent_by, self.coach)

        cache.clear()
        with patch(
            "club.court_number_line_notice.deliver_to_users",
            return_value={"line_sent": 0, "email_sent": 0, "failed": 1, "skipped": 0},
        ):
            self.client.post(
                reverse("club:court_number_line_notice"),
                {**payload, "court_number": "4コート"},
            )
        self.assertEqual(CourtNumberNoticeHistory.objects.count(), 1)

    def test_notice_pages_show_latest_matching_history_only_to_coaches(self):
        fixed_lesson = self._create_fixed_lesson(title="最新履歴表示テスト")
        start_at, end_at = fixed_lesson._build_datetimes_for_date(self.lesson_date)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )
        reservation = Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            fixed_lesson=fixed_lesson,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            status=Reservation.STATUS_ACTIVE,
        )
        for court_number, line_count, email_count in (("1", 1, 0), ("2", 3, 1)):
            CourtNumberNoticeHistory.objects.create(
                availability=availability,
                fixed_lesson=fixed_lesson,
                start_at=start_at,
                end_at=end_at,
                court_number=court_number,
                line_sent_count=line_count,
                email_sent_count=email_count,
                undelivered_count=1,
                sent_by=self.coach,
                message_digest=court_number * 64,
            )
        other_lesson = self._create_fixed_lesson(title="別開催回")
        other_start, other_end = other_lesson._build_datetimes_for_date(self.lesson_date + timedelta(days=7))
        CourtNumberNoticeHistory.objects.create(
            fixed_lesson=other_lesson,
            start_at=other_start,
            end_at=other_end,
            court_number="9",
            line_sent_count=9,
            sent_by=self.coach,
            message_digest="9" * 64,
        )
        params = {
            "fixed_lesson_id": fixed_lesson.pk,
            "lesson_date": self.lesson_date.isoformat(),
        }

        self.client.force_login(self.coach)
        member_page = self.client.get(reverse("club:lesson_calendar_member_list"), params)
        self.assertEqual(member_page.context["latest_notice_history"].line_sent_count, 3)
        self.assertEqual(member_page.context["notice_history_count"], 2)
        self.assertContains(member_page, "LINE 3名 / メール 1名 / 未送信 1名")
        self.assertContains(member_page, "送信履歴 2回")
        notice_page = self.client.get(
            reverse("club:court_number_line_notice"),
            {"slot_id": reservation.pk},
        )
        self.assertContains(notice_page, "前回送信：")
        self.assertContains(notice_page, "LINE 3名")

        self.client.force_login(self.member)
        public_page = self.client.get(reverse("club:lesson_calendar_member_list"), params)
        self.assertNotContains(public_page, "latest-notice-history", status_code=403)

    def test_today_lessons_keeps_same_physical_slot_lessons_separate(self):
        first_lesson = self._create_fixed_lesson(title="同時刻レッスンA")
        second_lesson = self._create_fixed_lesson(title="同時刻レッスンB")
        start_at, end_at = first_lesson._build_datetimes_for_date(self.lesson_date)
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_GENERAL,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=end_at,
            capacity=6,
            status=CoachAvailability.STATUS_OPEN,
        )
        members = [
            self._create_user(
                username=f"parallel_lesson_{index}",
                role=self.User.ROLE_MEMBER,
                full_name=f"別レッスン会員 {index}",
            )
            for index in range(2)
        ]
        for member, fixed_lesson in zip(members, (first_lesson, second_lesson)):
            Reservation.objects.create(
                user=member,
                coach=self.coach,
                court=self.court,
                availability=availability,
                fixed_lesson=fixed_lesson,
                lesson_type=Reservation.LESSON_GENERAL,
                target_level=self.User.LEVEL_BEGINNER,
                start_at=start_at,
                end_at=end_at,
                status=Reservation.STATUS_ACTIVE,
            )

        self.client.force_login(self.coach)
        response = self.client.get(
            reverse("club:coach_today_lessons"),
            {"days": 14},
        )

        matching_rows = [
            row for row in response.context["lesson_rows"]
            if row["fixed_lesson"] in (first_lesson, second_lesson)
        ]
        self.assertEqual(len(matching_rows), 2)
        self.assertEqual(
            {row["fixed_lesson"].pk: row["participant_count"] for row in matching_rows},
            {first_lesson.pk: 1, second_lesson.pk: 1},
        )
        self.assertEqual(
            {
                row["fixed_lesson"].pk: row["participant_rows"][0]["name"]
                for row in matching_rows
            },
            {first_lesson.pk: "別レッスン会員 0", second_lesson.pk: "別レッスン会員 1"},
        )

    def test_today_lessons_query_count_does_not_scale_with_displayed_slots(self):
        month_start = (self.lesson_date + timedelta(days=32)).replace(day=1)
        fixed_lesson = self._create_fixed_lesson(
            lesson_date=month_start,
            title="本日の受付クエリ数テスト",
        )
        self.client.force_login(self.coach)
        url = reverse("club:coach_today_lessons")
        params = {"month": month_start.strftime("%Y-%m")}

        with CaptureQueriesContext(connection) as single_context:
            single_response = self.client.get(url, params)

        fixed_lesson.weeks_ahead = 4
        fixed_lesson.save(update_fields=["weeks_ahead"])
        with CaptureQueriesContext(connection) as multiple_context:
            multiple_response = self.client.get(url, params)

        single_rows = [
            row for row in single_response.context["lesson_rows"]
            if row["fixed_lesson"].pk == fixed_lesson.pk
        ]
        multiple_rows = [
            row for row in multiple_response.context["lesson_rows"]
            if row["fixed_lesson"].pk == fixed_lesson.pk
        ]
        self.assertEqual(len(single_rows), 1)
        self.assertEqual(len(multiple_rows), 4)
        self.assertLessEqual(len(multiple_context), len(single_context) + 1)

    def test_family_participants_are_named_and_guardian_contact_is_not_duplicated(self):
        self.member.ticket_balance = 10
        self.member.save(update_fields=["ticket_balance"])
        children = [
            FamilyMember.objects.create(
                parent=self.member,
                full_name=f"通知対象 子供{index}",
                relationship="child",
                member_level=self.User.LEVEL_BEGINNER,
            )
            for index in range(2)
        ]
        fixed_lesson = self._create_fixed_lesson(title="家族通知テスト")
        start_at, _end_at = fixed_lesson._build_datetimes_for_date(self.lesson_date)
        self.client.force_login(self.member)
        for child in children:
            self.client.post(
                reverse("club:lesson_calendar"),
                data={
                    "action": "reserve",
                    "fixed_lesson_id": fixed_lesson.pk,
                    "lesson_date": self.lesson_date.isoformat(),
                    "year": start_at.year,
                    "month": start_at.month,
                    "participant_key": f"family:{child.pk}",
                },
            )
        reservations = list(
            Reservation.objects.filter(
                user=self.member,
                fixed_lesson=fixed_lesson,
                status=Reservation.STATUS_ACTIVE,
            ).order_by("id")
        )
        self.client.force_login(self.coach)
        preview = self.client.get(
            reverse("club:court_number_line_notice"),
            {"slot_id": reservations[0].pk},
        )
        for child in children:
            self.assertContains(preview, child.full_name)
        self.assertContains(preview, "連絡先：会員 テスト")

        cache.clear()
        with patch(
            "club.court_number_line_notice.deliver_to_users",
            return_value={"line_sent": 1, "email_sent": 0, "failed": 0, "skipped": 0},
        ) as deliver_mock:
            self.client.post(
                reverse("club:court_number_line_notice"),
                data={
                    "slot_id": reservations[0].pk,
                    "court_number": "1コート",
                    "confirm_send": "yes",
                    "action": "send",
                },
            )
        deliver_mock.assert_called_once()
        self.assertEqual(deliver_mock.call_args.kwargs["media"], ("line", "email"))
        self.assertTrue(deliver_mock.call_args.kwargs["email_fallback"])

    def test_refund_record_overrides_stale_unpaid_display_in_execution_and_calendar(self):
        start_at = timezone.make_aware(datetime(2026, 8, 17, 19, 0))
        availability = CoachAvailability.objects.create(
            coach=self.coach,
            court=self.court,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=2),
            capacity=1,
            status=CoachAvailability.STATUS_OPEN,
        )
        reservation = Reservation.objects.create(
            user=self.member,
            coach=self.coach,
            court=self.court,
            availability=availability,
            lesson_type=Reservation.LESSON_PRIVATE,
            target_level=self.User.LEVEL_BEGINNER,
            start_at=start_at,
            end_at=start_at + timedelta(hours=2),
            status=Reservation.STATUS_RAIN_CANCELED,
            canceled_at=timezone.now(),
        )
        refund_input = {
            "account_kind": "coach",
            "account_coach": self.coach,
            "account_other": "",
            "collection_coach": self.coach,
            "payer_coach": self.coach,
            "payer_kind": "coach",
            "debit_coach": self.coach,
        }
        lesson_execution._mark_court_expense_refund_pending(
            availability,
            changed_by=self.coach,
            refund_input=refund_input,
        )
        CoachAvailability.objects.filter(pk=availability.pk).update(
            court_payment_status=CoachAvailability.COURT_PAYMENT_UNPAID
        )
        settlement = MonthlySettlement.objects.create(year=2026, month=8)
        lesson_execution.save_status(
            settlement,
            f"availability:{availability.pk}",
            lesson_execution.STATUS_REFUND_PENDING,
            self.coach,
        )
        self.client.force_login(self.coach)

        execution_page = self.client.get(
            reverse("club:lesson_execution_manage"), {"year": 2026, "month": 8}
        )
        execution_row = next(
            row for row in execution_page.context["rows"]
            if row["availability"].pk == availability.pk
        )
        calendar_page = self.client.get(
            reverse("club:lesson_calendar"), {"year": 2026, "month": 8}
        )
        calendar_row = next(
            row for row in calendar_page.context["schedule_rows"]
            if str(row["availability_id"]) == str(availability.pk)
        )

        self.assertEqual(execution_row["court_status"], "refund_pending")
        self.assertNotEqual(calendar_row["court_payment_label"], "未払い中止・回収不要")
        self.assertNotContains(execution_page, "未払い中止・回収不要")
        self.assertNotContains(calendar_page, "未払い中止・回収不要")
