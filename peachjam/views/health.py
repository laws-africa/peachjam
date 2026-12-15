import logging

from django.db import connection
from django.http import JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

log = logging.getLogger(__name__)


@method_decorator(never_cache, name="dispatch")
class HealthView(View):
    """Cheap uptime probe: 200 when the app can query its database, else 503."""

    def get(self, request, *args, **kwargs):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
        except Exception:
            log.exception("Health check could not query the database")
            return JsonResponse({"status": "error"}, status=503)

        return JsonResponse({"status": "ok"})
