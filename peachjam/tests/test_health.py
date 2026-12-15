from unittest.mock import patch

from django.contrib.sites.models import Site
from django.db import OperationalError
from django.test import TestCase


class HealthViewTests(TestCase):
    def test_healthy_response(self):
        response = self.client.get("/_health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_response_is_never_cached(self):
        response = self.client.get("/_health")

        cache_control = response["Cache-Control"]
        self.assertIn("no-store", cache_control)
        self.assertIn("private", cache_control)
        self.assertNotIn("public", cache_control)

    def test_response_sets_no_cookies(self):
        response = self.client.get("/_health")

        self.assertFalse(response.cookies)

    def test_no_language_redirect(self):
        response = self.client.get("/_health", HTTP_ACCEPT_LANGUAGE="fr")

        self.assertEqual(response.status_code, 200)

    def test_database_failure_returns_503(self):
        # CurrentSiteMiddleware reads the site once per process, then caches it
        Site.objects.get_current()

        with patch(
            "peachjam.views.health.connection.cursor",
            side_effect=OperationalError("connection refused"),
        ):
            with self.assertLogs("peachjam.views.health", level="ERROR"):
                response = self.client.get("/_health")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": "error"})
        self.assertIn("no-store", response["Cache-Control"])
