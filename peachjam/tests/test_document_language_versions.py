from datetime import date

from countries_plus.models import Country
from django.contrib.auth.models import Permission, User
from django.template.defaultfilters import date as format_date
from django.test import TestCase, override_settings
from django.urls import reverse
from languages_plus.models import Language
from lxml import html

from peachjam.models import Legislation


@override_settings(ROOT_URLCONF="liiweb.urls")
class DocumentLanguageVersionsTest(TestCase):
    fixtures = ["tests/countries", "tests/languages"]

    def setUp(self):
        self.document = self.create_version("en", date(2020, 1, 1))

    def create_version(self, language, version_date, **kwargs):
        fields = {
            "jurisdiction": Country.objects.get(pk="ZA"),
            "frbr_uri_doctype": "act",
            "frbr_uri_date": "2000",
            "frbr_uri_number": "1",
            "title": "Multilingual Act",
            "date": version_date,
            "language": Language.objects.get(pk=language),
            "published": True,
        }
        fields.update(kwargs)
        return Legislation.objects.create(**fields)

    def get_detail(self, document=None):
        document = document or self.document
        response = self.client.get(
            reverse(
                "document_detail",
                kwargs={"frbr_uri": document.expression_frbr_uri.lstrip("/")},
            )
        )
        self.assertEqual(response.status_code, 200)
        return response

    def language_links(self, response):
        return html.fromstring(response.content).xpath(
            '//ul[@aria-labelledby="document-language-dropdown"]//a'
        )

    def test_prefers_same_date_over_newer_and_older_versions(self):
        self.create_version("fr", date(2019, 1, 1))
        matching = self.create_version("fr", self.document.date)
        self.create_version("fr", date(2021, 1, 1))
        self.create_version("en", date(2022, 1, 1))
        user = User.objects.create_user("reader")
        user.user_permissions.add(
            Permission.objects.get(codename="can_view_historical_legislation")
        )
        self.client.force_login(user)

        response = self.get_detail()

        self.assertCountEqual(
            response.context["language_versions"], [self.document, matching]
        )
        links = self.language_links(response)
        self.assertEqual(len(links), 2)
        for link in links:
            self.assertNotIn("—", link.text_content())
        active = [link for link in links if "active" in link.get("class", "")]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].get("hreflang"), "en")

    def test_falls_back_to_latest_published_version_with_date(self):
        self.create_version("fr", date(2018, 1, 1))
        latest = self.create_version("fr", date(2019, 1, 1))
        self.create_version("fr", date(2021, 1, 1), published=False)
        self.create_version("fr", self.document.date, published=False)
        self.create_version("fr", date(2022, 1, 1), frbr_uri_number="2")

        response = self.get_detail()

        self.assertCountEqual(
            response.context["language_versions"], [self.document, latest]
        )
        links = self.language_links(response)
        french = next(link for link in links if link.get("hreflang") == "fr")
        self.assertTrue(french.get("href").endswith(latest.get_absolute_url()))
        self.assertIn(format_date(latest.date), french.text_content())

        # Switching back from the older translation still offers the latest English.
        reverse_response = self.get_detail(latest)
        self.assertCountEqual(
            reverse_response.context["language_versions"], [self.document, latest]
        )

    def test_fallback_can_be_newer_than_current_document(self):
        latest = self.create_version("fr", date(2021, 1, 1))

        response = self.get_detail()

        self.assertCountEqual(
            response.context["language_versions"], [self.document, latest]
        )

    def test_one_language_does_not_show_dropdown(self):
        older = self.create_version("en", date(2019, 1, 1))

        response = self.get_detail()

        self.assertEqual(list(response.context["language_versions"]), [self.document])
        self.assertEqual(self.language_links(response), [])
        self.assertEqual(
            list(response.context["date_versions"]), [self.document, older]
        )

    def test_unpublished_translation_does_not_show_dropdown(self):
        self.create_version("fr", self.document.date, published=False)

        response = self.get_detail()

        self.assertEqual(list(response.context["language_versions"]), [self.document])
        self.assertEqual(self.language_links(response), [])

    def test_historical_page_without_subscription_still_shows_language_dropdown(self):
        self.create_version("en", date(2021, 1, 1))
        translation = self.create_version("fr", date(2019, 1, 1))

        response = self.get_detail()

        self.assertTrue(response.context["subscription_required"])
        self.assertCountEqual(
            response.context["language_versions"], [self.document, translation]
        )
        self.assertEqual(len(self.language_links(response)), 2)
