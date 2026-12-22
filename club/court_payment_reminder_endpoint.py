import hmac
import logging
from datetime import timedelta

from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .court_payment_reminders import send_reminders


logger = logging.getLogger(__name__)


def _authorized(request):
    configured_token = settings.COURT_PAYMENT_REMINDER_TOKEN
    if not configured_token:
        return False
    scheme, separator, supplied_token = request.headers.get("Authorization", "").partition(" ")
    return (
        bool(separator)
        and scheme.lower() == "bearer"
        and hmac.compare_digest(supplied_token, configured_token)
    )


@csrf_exempt
@require_POST
def run(request):
    executed_at = timezone.now()
    if not settings.COURT_PAYMENT_REMINDER_TOKEN:
        logger.error("Court payment reminder rejected: token is not configured")
        return JsonResponse(
            {"ok": False, "error": "reminder token is not configured"}, status=503
        )
    if not _authorized(request):
        logger.warning("Court payment reminder rejected: invalid authorization")
        return JsonResponse({"ok": False, "error": "unauthorized"}, status=401)

    target_date = timezone.localdate() + timedelta(days=8)
    try:
        availabilities, recipients, _message, results = send_reminders(target_date)
    except Exception:
        logger.exception(
            "Court payment reminder failed: executed_at=%s target_date=%s",
            executed_at.isoformat(),
            target_date.isoformat(),
        )
        return JsonResponse(
            {
                "ok": False,
                "executed_at": executed_at.isoformat(),
                "target_date": target_date.isoformat(),
                "error": "reminder execution failed",
            },
            status=500,
        )

    status_counts = {"sent": 0, "already_sent": 0, "failed": 0}
    result_details = []
    for recipient, status in results:
        status_counts[status] = status_counts.get(status, 0) + 1
        result_details.append({"recipient_id": recipient.pk, "status": status})

    response = {
        "ok": status_counts["failed"] == 0,
        "executed_at": executed_at.isoformat(),
        "target_date": target_date.isoformat(),
        "target_count": len(availabilities),
        "recipient_count": len(recipients),
        "results": status_counts,
        "details": result_details,
    }
    logger.info(
        "Court payment reminder completed: executed_at=%s target_date=%s "
        "target_count=%d recipient_count=%d results=%s",
        response["executed_at"],
        response["target_date"],
        response["target_count"],
        response["recipient_count"],
        status_counts,
    )
    return JsonResponse(response, status=502 if status_counts["failed"] else 200)
