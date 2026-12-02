from datetime import date

from django.test import TestCase, override_settings
from django.urls import reverse
from languages_plus.models import Language

from peachjam.models import Legislation


@override_settings(ROOT_URLCONF="liiweb.urls")
class SubsidiaryLegislationCountTest(TestCase):
    fixtures = ["tests/countries", "tests/languages", "documents/sample_documents"]

    def setUp(self):
        self.parent = (
            Legislation.objects.filter(title="Divorce Act, 1979")
            .order_by("-date")
            .first()
        )
        self.url_kwargs = {"frbr_uri": self.parent.expression_frbr_uri.lstrip("/")}

    def create_child(self, number, **kwargs):
        fields = {
            "jurisdiction": self.parent.jurisdiction,
            "parent_work": self.parent.work,
            "frbr_uri_doctype": "act",
            "frbr_uri_date": "2020",
            "frbr_uri_number": number,
            "title": f"Subsidiary {number}",
            "date": date(2020, 1, 1),
            "language": Language.objects.get(pk="en"),
            "published": True,
        }
        fields.update(kwargs)
        return Legislation.objects.create(**fields)

    def test_badge_matches_unfiltered_list(self):
        self.create_child("rules")
        latest = self.create_child("rules", date=date(2021, 1, 1))
        self.create_child(
            "rules", date=date(2022, 1, 1), language=Language.objects.get(pk="fr")
        )
        self.create_child("unpublished", published=False)
        fallback = self.create_child(
            "french-only", language=Language.objects.get(pk="fr")
        )

        detail = self.client.get(reverse("document_detail", kwargs=self.url_kwargs))
        listing = self.client.get(
            reverse("legislation_subsidiary", kwargs=self.url_kwargs),
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="children-tab",
        )

        self.assertEqual(detail.status_code, 200)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(detail.context["child_documents_count"], 2)
        self.assertCountEqual(listing.context["documents"], [latest, fallback])

    def test_badge_ignores_list_filters(self):
        self.create_child("rules")
        self.create_child("orders")
        filters = {"q": "Subsidiary rules"}

        detail = self.client.get(
            reverse("document_detail", kwargs=self.url_kwargs), filters
        )
        listing = self.client.get(
            reverse("legislation_subsidiary", kwargs=self.url_kwargs),
            filters,
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="children-tab",
        )

        self.assertEqual(detail.status_code, 200)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(detail.context["child_documents_count"], 2)
        self.assertEqual(len(listing.context["documents"]), 1)

    def test_badge_counts_works_regardless_of_published_expression_language(self):
        self.create_child("rules", published=False)
        self.create_child("rules", language=Language.objects.get(pk="fr"))
        self.create_child(
            "rules", date=date(2021, 1, 1), language=Language.objects.get(pk="fr")
        )

        response = self.client.get(reverse("document_detail", kwargs=self.url_kwargs))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["child_documents_count"], 1)

    def test_unpublished_children_do_not_show_tab(self):
        self.create_child("unpublished", published=False)

        response = self.client.get(reverse("document_detail", kwargs=self.url_kwargs))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["child_documents_count"], 0)
        self.assertNotContains(response, 'data-bs-target="#children-tab"')
