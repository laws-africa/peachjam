import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from elastic_transport import ConnectionTimeout
from elasticsearch_dsl import Search
from elasticsearch_dsl.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate
from tablib import Dataset

from peachjam.models import (
    CoreDocument,
    Flynote,
    FlynoteDocumentCount,
    Judge,
    Judgment,
    Label,
    LeadingAuthority,
    LegalSubject,
    Locality,
    Taxonomy,
)
from peachjam_search.entity_matcher import EntitySearchHit
from peachjam_search.models import (
    SearchEntityClick,
    SearchEntityResult,
    SearchFlynoteClick,
    SearchFlynoteResult,
    SearchTrace,
)
from peachjam_search.search_pipeline import QueryAnalysis, SearchQuery
from peachjam_search.serializers import PortionMetadata, PortionSearchResponseSerializer
from peachjam_search.views.api import PortionSearchView
from peachjam_search.views.search import (
    DocumentSearchView,
    SearchEntityClickViewSet,
    SearchFlynoteClickViewSet,
)


class SearchViewsTest(TestCase):
    fixtures = ["tests/countries", "tests/users", "documents/sample_documents"]

    def setUp(self):
        cache.clear()
        self.user = User.objects.get(username="officer@example.com")
        # ensure user has the correct permission
        self.user.user_permissions.add(
            Permission.objects.get(
                codename="can_download_search",
                content_type=ContentType.objects.get_for_model(SearchTrace),
            ),
            Permission.objects.get(
                codename="can_debug_search",
                content_type=ContentType.objects.get_for_model(SearchTrace),
            ),
        )

    def test_flynote_click_is_idempotent(self):
        trace = SearchTrace.objects.create(
            config_version="test",
            search="wrongful arrest",
            n_results=1,
            page=1,
            filters={},
        )
        result = SearchFlynoteResult.objects.create(
            search_trace=trace,
            flynote_name="Wrongful arrest",
            flynote_path_labels=["Criminal law", "Wrongful arrest"],
            position=1,
            surface=SearchFlynoteResult.Surface.DOCUMENT_SEARCH_CARD,
            source=SearchFlynoteResult.Source.DIRECT_QUERY,
            selection_reason=SearchFlynoteResult.SelectionReason.DIRECT_NAME_MATCH,
        )

        request = APIRequestFactory().post("/", {"flynote_result": str(result.pk)})
        request.id = "test-request"
        response = SearchFlynoteClickViewSet.as_view({"post": "create"})(request)
        self.assertEqual(201, response.status_code)
        self.assertEqual(1, SearchFlynoteClick.objects.count())

        request = APIRequestFactory().post("/", {"flynote_result": str(result.pk)})
        request.id = "test-request"
        response = SearchFlynoteClickViewSet.as_view({"post": "create"})(request)
        self.assertEqual(200, response.status_code)
        self.assertEqual(1, SearchFlynoteClick.objects.count())

        html = render_to_string(
            "peachjam_search/searchtrace_detail.html", {"trace": trace}
        )
        self.assertIn("Flynote results shown", html)
        self.assertIn("Wrongful arrest", html)
        self.assertIn("Direct query match", html)
        self.assertIn("Yes", html)

    def test_entity_click_is_idempotent(self):
        trace = SearchTrace.objects.create(
            config_version="test",
            search="ECOWAS court",
            n_results=1,
            page=1,
            filters={},
        )
        result = SearchEntityResult.objects.create(
            search_trace=trace,
            entity_type="court",
            entity_id=1,
            entity_label="ECOWAS Community Court of Justice",
            entity_url="/court/ecowascj/",
            match_type="exact",
            confidence=1.0,
            position=1,
        )

        for expected_status in (201, 200):
            request = APIRequestFactory().post("/", {"entity_result": str(result.pk)})
            request.id = "test-request"
            response = SearchEntityClickViewSet.as_view({"post": "create"})(request)
            self.assertEqual(expected_status, response.status_code)
        self.assertEqual(1, SearchEntityClick.objects.count())

        html = render_to_string(
            "peachjam_search/searchtrace_detail.html", {"trace": trace}
        )
        self.assertIn("Entity results shown", html)
        self.assertIn("ECOWAS Community Court of Justice", html)
        self.assertIn("Yes", html)

    def test_search_trace_chain_shows_flynote_results_for_each_trace(self):
        first_trace = SearchTrace.objects.create(
            config_version="test",
            search="wrongful arrest",
            n_results=1,
            page=1,
            filters={},
        )
        next_trace = SearchTrace.objects.create(
            config_version="test",
            search="unlawful detention",
            n_results=1,
            page=1,
            filters={},
            previous_search=first_trace,
        )
        for trace, name in (
            (first_trace, "Wrongful arrest"),
            (next_trace, "Unlawful detention"),
        ):
            SearchFlynoteResult.objects.create(
                search_trace=trace,
                flynote_name=name,
                flynote_path_labels=["Criminal law", name],
                position=1,
                surface=SearchFlynoteResult.Surface.DOCUMENT_SEARCH_CARD,
                source=SearchFlynoteResult.Source.DIRECT_QUERY,
                selection_reason=SearchFlynoteResult.SelectionReason.DIRECT_NAME_MATCH,
            )

        html = render_to_string(
            "peachjam_search/searchtrace_detail.html", {"trace": first_trace}
        )

        self.assertEqual(2, html.count("Flynote results shown"))
        self.assertIn("Wrongful arrest", html)
        self.assertIn("Unlawful detention", html)

    @patch("peachjam_search.compiler.RetrieverSearch.execute", autospec=True)
    def test_explain(self, mock_search):
        doc = CoreDocument.objects.first()

        def resp(search):
            return Response(
                search,
                {
                    "_shards": {
                        "failed": 0,
                    },
                    "hits": {
                        "total": {
                            "value": 1,
                        },
                        "hits": [
                            {
                                "_id": str(doc.pk),
                                "_index": search.index,
                                "_score": 10.0,
                                "_source": {
                                    "expression_frbr_uri": doc.expression_frbr_uri,
                                },
                            }
                        ],
                    },
                },
            )

        mock_search.side_effect = resp

        response = self.client.get(reverse("search:search_explain") + "?search=test")
        self.assertEqual(response.status_code, 403)

        self.client.force_login(self.user)
        response = self.client.get(reverse("search:search_explain") + "?search=test")
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-cache", response.headers["Cache-Control"])

    def test_search_debug_permissions(self):
        response = self.client.get(reverse("search:search_debug"))
        self.assertEqual(response.status_code, 302)

        user = User.objects.create_user("debug-denied@example.com")
        self.client.force_login(user)
        response = self.client.get(reverse("search:search_debug"))
        self.assertEqual(response.status_code, 403)

        self.client.force_login(self.user)
        response = self.client.get(reverse("search:search_debug"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Search debug")

    @patch("peachjam_search.compiler.RetrieverSearch.execute", autospec=True)
    def test_document_search_debug(self, mock_search):
        doc = CoreDocument.objects.first()

        def resp(search):
            return Response(
                search,
                {
                    "_shards": {"failed": 0},
                    "hits": {
                        "total": {"value": 1},
                        "hits": [
                            {
                                "_id": str(doc.pk),
                                "_index": search.index,
                                "_score": 10.0,
                                "_source": {
                                    "expression_frbr_uri": doc.expression_frbr_uri,
                                },
                            }
                        ],
                    },
                },
            )

        mock_search.side_effect = resp

        self.client.force_login(self.user)
        response = self.client.post(
            reverse("search:search_debug_documents"),
            {"query_params": "search=test&page=1&ordering=-score"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Elasticsearch query")
        self.assertContains(response, "simple_query_string")
        self.assertContains(response, "&quot;query&quot;: {")
        self.assertNotContains(response, '"redacted_query"')
        self.assertNotContains(response, '"inputs"')
        self.assertContains(response, doc.title)
        self.assertNotContains(response, "&lt;Response:")

    @patch("peachjam_search.views.api.PortionSearchView.load_portion_details")
    @patch("peachjam_search.compiler.RetrieverSearch.execute", autospec=True)
    def test_portion_search_debug(self, mock_search, mock_load_portion_details):
        expression_frbr_uri = "/akn/aa-au/act/charter/2007/elections-democracy-and-governance/eng@2007-01-30"

        def resp(search):
            return Response(
                search,
                {
                    "_shards": {"failed": 0},
                    "hits": {
                        "total": {"value": 1},
                        "hits": [
                            {
                                "_score": 0.2,
                                "_source": {
                                    "expression_frbr_uri": expression_frbr_uri,
                                    "title": "Charter on Democracy, Elections and Governance",
                                    "repealed": False,
                                    "commenced": True,
                                    "principal": True,
                                },
                                "inner_hits": {
                                    "provisions": {
                                        "hits": {
                                            "hits": [
                                                {
                                                    "_score": 0.25,
                                                    "_source": {
                                                        "id": "sec_1",
                                                        "title": "Section 1",
                                                        "parent_ids": ["chp_1"],
                                                        "parent_titles": ["Chapter 1"],
                                                    },
                                                    "highlight": {
                                                        "provisions.body": [
                                                            "Foo <mark>bar</mark> baz"
                                                        ]
                                                    },
                                                }
                                            ]
                                        }
                                    }
                                },
                            }
                        ],
                    },
                },
            )

        mock_search.side_effect = resp

        self.client.force_login(self.user)
        response = self.client.post(
            reverse("search:search_debug_portions"),
            {"text": "example search", "top_k": 5, "filters": '{"principal": true}'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Elasticsearch query")
        self.assertContains(response, "&quot;query&quot;: {")
        self.assertNotContains(response, '"redacted_query"')
        self.assertNotContains(response, '"inputs"')
        self.assertContains(response, "Portions")
        self.assertContains(response, "Foo bar baz")
        self.assertNotContains(response, "&lt;Response:")
        self.assertTrue(mock_load_portion_details.called)

    def test_raw_search_debug_rejects_invalid_json_and_excessive_size(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("search:search_debug_raw"),
            {"query": "{"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid JSON")

        response = self.client.post(
            reverse("search:search_debug_raw"),
            {"query": '{"size": 26, "query": {"match_all": {}}}'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Query size must be 25 or less")

    @patch("peachjam_search.views.search.ElasticsearchSearchCompiler")
    def test_raw_search_debug_executes_against_configured_index(
        self, mock_compiler_cls
    ):
        client = Mock()
        client.search.return_value = {"hits": {"hits": []}}
        mock_compiler_cls.return_value = SimpleNamespace(
            index=["test-index"], client=client
        )

        self.client.force_login(self.user)
        response = self.client.post(
            reverse("search:search_debug_raw"),
            {"query": '{"query": {"match_all": {}}}', "size": 5},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "test-index")
        client.search.assert_called_once_with(
            index=["test-index"], body={"query": {"match_all": {}}, "size": 5}
        )

    def test_search_trace_card_links_to_debug_for_permitted_user(self):
        self.user.is_staff = True
        self.user.save()
        trace = SearchTrace.objects.create(
            user=self.user,
            config_version="test",
            mode="text",
            search="example",
            field_searches={},
            n_results=0,
            page=1,
            filters={},
        )

        self.client.force_login(self.user)
        response = self.client.get(
            reverse("search:search_trace", kwargs={"pk": trace.pk})
        )
        self.assertContains(response, "Debug")
        self.assertContains(response, reverse("search:search_debug"))

    def test_search_page_names_the_topics_it_is_limited_to(self):
        root = Taxonomy.add_root(name="Investment law")
        child = root.add_child(name="Land access")
        Taxonomy.add_root(name="Labour")

        response = self.client.get(
            reverse("search:search"),
            {"q": "lease", "taxonomies": [root.slug, child.slug, "no-such-topic"]},
        )

        self.assertEqual(
            {root.slug: "Investment law", child.slug: "Land access"},
            response.context["labels"]["taxonomies"],
        )
        self.assertEqual(
            {},
            self.client.get(reverse("search:search")).context["labels"]["taxonomies"],
        )

    def test_find_documents_has_staff_debug_entrypoint(self):
        source = (
            Path(__file__).parents[2]
            / "peachjam"
            / "js"
            / "components"
            / "FindDocuments"
            / "index.vue"
        ).read_text()

        self.assertIn("Debug", source)
        self.assertIn("canDebugSearch", source)
        self.assertIn("/search/debug/", source)

    @patch("peachjam_search.compiler.RetrieverSearch.execute", autospec=True)
    def test_download(self, mock_search):
        doc = CoreDocument.objects.first()
        # this tests escaping dodgy chars in xlsx
        doc.title = "Title with \x02 dodgy char"
        doc.save()

        def resp(search):
            return Response(
                search,
                {
                    "_shards": {
                        "failed": 0,
                    },
                    "hits": {
                        "total": {
                            "value": 1,
                        },
                        "hits": [
                            {
                                "_id": str(doc.pk),
                                "_index": "test_eng",
                                "_score": 1.0,
                                "_source": {
                                    "expression_frbr_uri": doc.expression_frbr_uri,
                                },
                            }
                        ],
                    },
                },
            )

        mock_search.side_effect = resp

        response = self.client.get(reverse("search:search_download") + "?search=test")
        self.assertEqual(response.status_code, 403)

        self.client.force_login(self.user)
        response = self.client.get(reverse("search:search_download") + "?search=test")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            response.headers["Content-Type"],
        )
        self.assertIn("no-cache", response.headers["Cache-Control"])

    @patch("peachjam_search.compiler.RetrieverSearch.execute", autospec=True)
    def test_download_resolves_federated_results_by_frbr_uri(self, mock_search):
        search_document = CoreDocument.objects.first()
        colliding_document = CoreDocument.objects.exclude(
            title=search_document.title
        ).first()

        def resp(search):
            return Response(
                search,
                {
                    "_shards": {"failed": 0},
                    "hits": {
                        "total": {"value": 1},
                        "hits": [
                            {
                                "_id": str(colliding_document.pk),
                                "_index": "remote_eng",
                                "_score": 1.0,
                                "_source": {
                                    "expression_frbr_uri": search_document.expression_frbr_uri,
                                },
                            }
                        ],
                    },
                },
            )

        mock_search.side_effect = resp
        self.client.force_login(self.user)

        response = self.client.get(reverse("search:search_download") + "?search=test")

        self.assertEqual(200, response.status_code)
        dataset = Dataset().load(response.content, format="xlsx")
        self.assertEqual(search_document.title, dataset.dict[0]["title"])
        self.assertNotEqual(colliding_document.title, dataset.dict[0]["title"])

    @override_settings(
        PEACHJAM={
            **settings.PEACHJAM,
            "SEARCH_FAKE_DOCUMENTS": True,
        }
    )
    @patch("peachjam_search.compiler.RetrieverSearch.execute", autospec=True)
    def test_download_includes_remote_only_documents(self, mock_search):
        remote_uri = "/akn/xx/act/2026/1/eng@2026-01-01"

        def resp(search):
            return Response(
                search,
                {
                    "_shards": {"failed": 0},
                    "hits": {
                        "total": {"value": 1},
                        "hits": [
                            {
                                "_id": "123",
                                "_index": "remote_eng",
                                "_score": 1.0,
                                "_source": {
                                    "expression_frbr_uri": remote_uri,
                                    "title": "Remote Act",
                                    "nature": "Act",
                                    "date": "2026-01-01",
                                    "language": "English",
                                    "jurisdiction": "Remote jurisdiction",
                                    "labels": ["Featured"],
                                    "authors": ["Remote author"],
                                },
                            }
                        ],
                    },
                },
            )

        mock_search.side_effect = resp
        self.client.force_login(self.user)

        response = self.client.get(reverse("search:search_download") + "?search=test")

        self.assertEqual(200, response.status_code)
        dataset = Dataset().load(response.content, format="xlsx")
        self.assertEqual("Remote Act", dataset.dict[0]["title"])
        self.assertEqual(remote_uri, dataset.dict[0]["expression_frbr_uri"])
        self.assertEqual("Featured", dataset.dict[0]["labels"])
        self.assertEqual("Remote author", dataset.dict[0]["author"])
        self.assertIsNone(dataset.dict[0]["source_url"])

    @override_settings(
        PEACHJAM={
            **settings.PEACHJAM,
            "SEARCH_SEMANTIC": True,
        }
    )
    @patch("peachjam_search.compiler.ElasticsearchSearchCompiler.get_query_embedding")
    @patch("peachjam_search.compiler.RetrieverSearch.execute", autospec=True)
    def test_hybrid_download_expands_retriever_window(
        self, mock_search, mock_get_query_embedding
    ):
        doc = CoreDocument.objects.first()
        mock_get_query_embedding.return_value = [0.1, 0.2]

        def resp(search):
            query = search.to_dict()
            self.assertEqual(
                1000,
                query["retriever"]["rrf"]["rank_window_size"],
            )
            return Response(
                search,
                {
                    "_shards": {
                        "failed": 0,
                    },
                    "hits": {
                        "total": {
                            "value": 1,
                        },
                        "hits": [
                            {
                                "_id": str(doc.pk),
                                "_index": "test_eng",
                                "_score": 1.0,
                                "_source": {
                                    "expression_frbr_uri": doc.expression_frbr_uri,
                                },
                            }
                        ],
                    },
                },
            )

        mock_search.side_effect = resp

        self.client.force_login(self.user)
        response = self.client.get(
            reverse("search:search_download") + "?search=test&mode=hybrid"
        )
        self.assertEqual(response.status_code, 200)

    @patch("peachjam_search.compiler.RetrieverSearch.execute", autospec=True)
    def test_search(self, mock_search):
        documents = list(
            Judgment.objects.filter(court__isnull=False).select_related("court")[:2]
        )

        def resp(search):
            return Response(
                search,
                {
                    "_shards": {
                        "failed": 0,
                    },
                    "hits": {
                        "total": {
                            "value": 0,
                        },
                        "hits": [
                            {
                                "_id": str(doc.pk),
                                "_index": search.index,
                                "_score": 10.0,
                                "_source": {
                                    "expression_frbr_uri": doc.expression_frbr_uri,
                                },
                            }
                            for doc in documents
                        ],
                    },
                },
            )

        mock_search.side_effect = resp

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                reverse("search:search_documents") + "?search=test"
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("max-age=900", response.headers["Cache-Control"])
        self.assertEqual(len(documents), 2)
        for doc in documents:
            self.assertIn(doc.court.name, response.json()["results_html"])
        court_queries = [
            q["sql"]
            for q in queries
            if 'FROM "peachjam_court" WHERE "peachjam_court"."id"' in q["sql"]
        ]
        self.assertEqual(len(court_queries), 1)

    @patch("peachjam_search.compiler.RetrieverSearch.execute", autospec=True)
    def test_search_includes_entity_hits_above_document_hits(self, mock_search):
        doc = CoreDocument.objects.first()

        def resp(search):
            return Response(
                search,
                {
                    "_shards": {
                        "failed": 0,
                    },
                    "hits": {
                        "total": {
                            "value": 1,
                        },
                        "hits": [
                            {
                                "_id": str(doc.pk),
                                "_index": search.index,
                                "_score": 10.0,
                                "_source": {
                                    "expression_frbr_uri": doc.expression_frbr_uri,
                                },
                            }
                        ],
                    },
                },
            )

        mock_search.side_effect = resp

        response = self.client.get(
            reverse("search:search_documents")
            + "?search=ECOWAS%20Community%20Court%20of%20Justice"
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("ECOWAS Community Court of Justice", data["entity_results_html"])
        self.assertIn("Court", data["entity_results_html"])
        self.assertNotIn("ECOWAS Community Court of Justice", data["results_html"])
        self.assertIn(doc.title, data["results_html"])

    def test_entity_hit_does_not_use_document_click_tracking_attributes(self):
        request = RequestFactory().get("/search/?search=test")
        entity_hit = EntitySearchHit(
            entity_type="court",
            type_label="Court",
            entity_id=1,
            label="ECOWAS Community Court of Justice",
            url="/court/ecowascj/",
            match_type="exact",
            confidence=1.0,
        )

        html = render_to_string(
            "peachjam_search/_entity_search_hit.html",
            {
                "request": request,
                "entity_hit": entity_hit,
            },
            request=request,
        )

        self.assertIn("ECOWAS Community Court of Justice", html)
        self.assertNotIn("data-position", html)
        self.assertNotIn("data-frbr-uri", html)
        self.assertIn('data-entity-result-id="None"', html)

    @override_settings(
        PEACHJAM={
            **settings.PEACHJAM,
            "SUMMARISE_USE_FLYNOTE_TREE": True,
            "SHOW_FLYNOTE_TOPICS": True,
        }
    )
    @patch(
        "peachjam_search.views.search.DocumentSearchView.save_search_trace",
        return_value=None,
    )
    @patch("peachjam_search.compiler.RetrieverSearch.execute", autospec=True)
    def test_suggestion_metadata_does_not_change_search_results(
        self, execute, save_trace
    ):
        topic = Flynote.add_root(name="Criminal law")
        FlynoteDocumentCount.objects.create(flynote=topic, count=1)
        judge = Judge.objects.create(name="Justice Jane Mwangi")
        locality = Locality.objects.first()
        documents = list(CoreDocument.objects.filter(published=True)[:2])
        compiled_queries = []

        def response(search):
            compiled_queries.append(search.to_dict())
            return Response(
                search,
                {
                    "_shards": {"failed": 0},
                    "hits": {
                        "total": {"value": len(documents)},
                        "hits": [
                            {
                                "_id": str(document.pk),
                                "_index": search.index,
                                "_score": 10.0 - position,
                                "_source": {
                                    "expression_frbr_uri": document.expression_frbr_uri
                                },
                            }
                            for position, document in enumerate(documents)
                        ],
                    },
                },
            )

        execute.side_effect = response
        examples = (
            (
                "Criminal law",
                "flynote",
                str(topic.pk),
                "flynote_results_html",
                "Criminal law",
            ),
            (
                "ECOWAS Community Court of Justice",
                "court",
                "",
                "entity_results_html",
                "ECOWAS Community Court of Justice",
            ),
            (judge.name, "judge", str(judge.pk), "entity_results_html", judge.name),
            (
                locality.name,
                "locality",
                str(locality.pk),
                "entity_results_html",
                locality.name,
            ),
            (documents[0].title, "document", "", "results_html", documents[0].title),
        )
        for query, suggestion_type, target_id, card_field, label in examples:
            with self.subTest(query=query):
                results = []
                compiled_queries.clear()
                for metadata in (
                    {},
                    {"suggestion": suggestion_type, "suggestion_id": target_id},
                    {"suggestion": "flynote", "suggestion_id": "999999"},
                ):
                    request = RequestFactory().get(
                        reverse("search:search_documents"),
                        {"search": query, **metadata},
                    )
                    request.user = self.user
                    request.id = "test-request"
                    result = DocumentSearchView.as_view()(request)
                    self.assertEqual(200, result.status_code)
                    results.append(json.loads(result.content))
                self.assertIn(label, results[0][card_field])
                self.assertEqual(results[0], results[1])
                self.assertEqual(results[0], results[2])
                self.assertEqual(compiled_queries[0], compiled_queries[1])
                self.assertEqual(compiled_queries[0], compiled_queries[2])

    @patch("peachjam_search.compiler.RetrieverSearch.execute", autospec=True)
    def test_document_suggestion_keeps_ranked_results(self, mock_search):
        selected = CoreDocument.objects.filter(published=True).first()
        other = (
            CoreDocument.objects.filter(published=True)
            .exclude(title=selected.title)
            .first()
        )

        def response(search):
            return Response(
                search,
                {
                    "_shards": {"failed": 0},
                    "hits": {
                        "total": {"value": 2},
                        "hits": [
                            {
                                "_id": str(selected.pk),
                                "_index": search.index,
                                "_score": 10.0,
                                "_source": {
                                    "expression_frbr_uri": selected.expression_frbr_uri
                                },
                            },
                            {
                                "_id": str(other.pk),
                                "_index": search.index,
                                "_score": 9.0,
                                "_source": {
                                    "expression_frbr_uri": other.expression_frbr_uri
                                },
                            },
                        ],
                    },
                },
            )

        mock_search.side_effect = response
        request = RequestFactory().get(
            reverse("search:search_documents"),
            {
                "search": selected.title,
                "suggestion": "document",
            },
        )
        request.user = self.user
        request.id = "test-request"
        result = DocumentSearchView.as_view()(request)

        self.assertEqual(200, result.status_code)
        data = json.loads(result.content)
        self.assertNotIn("selected_document_result_html", data)
        self.assertIn(selected.title, data["results_html"])
        self.assertIn(other.title, data["results_html"])
        self.assertLess(
            data["results_html"].index(selected.title),
            data["results_html"].index(other.title),
        )

    def test_search_trace_without_analysis_keeps_analysis_fields_null(self):
        captured = {}

        def create(**kwargs):
            captured.update(kwargs)
            return SimpleNamespace(id=uuid4())

        request = RequestFactory().get(
            reverse("search:search_documents"),
            {
                "search": "nul\x00search",
                "suggestion": "prefix\x00selected",
            },
            HTTP_USER_AGENT="agent-browser",
        )
        request.user = self.user
        request.id = "none"

        view = DocumentSearchView()
        view.request = request
        engine = SimpleNamespace(
            search_query=SearchQuery(
                query=None,
                field_queries={},
                mode="text",
                filters={},
                facets=[],
                page=1,
                page_size=10,
                ordering="-score",
                explain=False,
            ),
            plan=SimpleNamespace(mode="text", profile=None),
        )

        with patch(
            "peachjam_search.views.search.SearchTrace.objects.create",
            side_effect=create,
        ) as mock_create:
            trace = view.save_search_trace(engine, 1)

        self.assertIsNotNone(trace)
        mock_create.assert_called_once()
        self.assertEqual("nul search", captured["search"])
        self.assertEqual({}, captured["field_searches"])
        self.assertEqual({}, captured["filters"])
        self.assertEqual("prefix selected", captured["suggestion"])
        self.assertEqual("agent-browser", captured["user_agent"])
        self.assertIsNone(captured["query_clean"])
        self.assertIsNone(captured["query_clean_n_chars"])
        self.assertIsNone(captured["query_clean_n_words"])
        self.assertIsNone(captured["query_classification"])
        self.assertIsNone(captured["query_analysis"])
        self.assertIsNone(captured["search_profile"])
        self.assertNotIn("\x00", captured["filters_string"])

    def test_search_trace_uses_pipeline_analysis(self):
        captured = {}

        def create(**kwargs):
            captured.update(kwargs)
            return SimpleNamespace(id=uuid4())

        request = RequestFactory().get(
            reverse("search:search_documents"), {"search": "nul\x00search"}
        )
        request.user = self.user
        request.id = "none"
        view = DocumentSearchView()
        view.request = request
        long_clean_query = "x" * 2100 + "\x00"
        engine = SimpleNamespace(
            search_query=SearchQuery(
                query=None,
                field_queries={},
                mode="text",
                filters={},
                facets=[],
                page=1,
                page_size=10,
                ordering="-score",
                explain=False,
            ),
            analysis=QueryAnalysis(
                raw_query="nul\x00search",
                clean_query=long_clean_query,
                intent="legal_term",
                confidence=0.9,
            ),
            plan=SimpleNamespace(
                mode="text", profile=SimpleNamespace(name="legal_term")
            ),
        )

        with patch(
            "peachjam_search.views.search.SearchTrace.objects.create",
            side_effect=create,
        ):
            view.save_search_trace(engine, 1)

        self.assertEqual("legal_term", captured["query_classification"])
        self.assertEqual("legal_term", captured["search_profile"])
        self.assertEqual(2048, len(captured["query_clean"]))
        self.assertEqual(len(long_clean_query), captured["query_clean_n_chars"])
        self.assertEqual(
            long_clean_query.replace("\x00", " "),
            captured["query_analysis"]["clean_query"],
        )

    def test_search_timeout_records_redacted_elasticsearch_query(self):
        request = RequestFactory().get(
            reverse("search:search_documents"), {"search": "slow query"}
        )
        request.user = self.user
        request.id = "test-request"
        engine = SimpleNamespace(
            search_query=SearchQuery(
                query="slow query",
                field_queries={},
                mode="text",
                filters={},
                facets=[],
                page=1,
                page_size=10,
                ordering="-score",
                explain=False,
            ),
            analysis=QueryAnalysis(raw_query="slow query", clean_query="slow query"),
            plan=SimpleNamespace(mode="text", profile=None),
            build_debug_payload=lambda: {
                "redacted_query": {"match": {"text": "slow query"}}
            },
            execute_search=Mock(side_effect=ConnectionTimeout("timed out")),
        )
        view = DocumentSearchView()
        view.request = request
        view.prepare = Mock(return_value=(None, None, engine))

        with self.assertRaises(ConnectionTimeout):
            view.search(request)

        trace = SearchTrace.objects.get(search="slow query")
        self.assertEqual(SearchTrace.Status.TIMED_OUT, trace.status)
        self.assertEqual({"match": {"text": "slow query"}}, trace.elasticsearch_query)
        self.assertEqual("ConnectionTimeout", trace.error_type)
        self.assertIn("timed out", trace.error_message)

    def test_search_hit_links_open_in_same_tab(self):
        request = RequestFactory().get("/search/?search=test")
        doc = CoreDocument.objects.first()
        hit = {
            "document": doc,
            "position": 1,
            "best_match": False,
            "highlight": {},
            "pages": [
                {
                    "page_num": 3,
                    "highlight": {"pages_body": ["example"]},
                }
            ],
            "provisions": [
                {
                    "id": "sec_1",
                    "title": "Section 1",
                    "highlight": {"provisions_body": ["example"]},
                    "parents": [],
                }
            ],
        }

        html = render_to_string(
            "peachjam_search/_search_hit.html",
            {
                "request": request,
                "hit": hit,
                "show_jurisdiction": False,
                "can_debug": False,
            },
            request=request,
        )

        self.assertNotIn(
            f'target="_blank"\n           href="{doc.get_absolute_url}"',
            html,
        )
        self.assertNotIn(f'target="_blank">{doc.get_absolute_url}#page-3', html)
        self.assertNotIn(f'target="_blank">{doc.get_absolute_url}#sec_1', html)

    def test_search_hit_includes_document_labels(self):
        request = RequestFactory().get("/search/?search=test")
        doc = CoreDocument.objects.first()
        doc.labels.add(
            Label.objects.create(name="Reported", code="reported", level="success")
        )
        hit = {
            "document": doc,
            "position": 1,
            "best_match": False,
            "highlight": {},
            "pages": [],
            "provisions": [],
        }

        html = render_to_string(
            "peachjam_search/_search_hit.html",
            {
                "request": request,
                "hit": hit,
                "show_jurisdiction": False,
                "can_debug": False,
            },
            request=request,
        )

        self.assertIn("Reported", html)
        self.assertIn("badge rounded-pill bg-success", html)

    def test_search_hit_defers_leading_authority_until_before_summary(self):
        request = RequestFactory().get("/search/?search=test")
        document = Judgment.objects.first()
        document.blurb = "Search result summary."
        document.save(update_fields=["blurb"])
        LeadingAuthority.objects.create(
            judgment=document,
            subject=LegalSubject.objects.create(
                name="Plascon-Evans rule",
                subject_type=LegalSubject.DOCTRINE,
            ),
            editorial_note="The leading formulation of the rule.",
            reviewed_on=datetime.date(2026, 8, 1),
            published=True,
        )
        hit = {
            "document": document,
            "position": 1,
            "best_match": False,
            "highlight": {},
            "pages": [],
            "provisions": [],
        }

        html = render_to_string(
            "peachjam_search/_search_hit.html",
            {
                "request": request,
                "hit": hit,
                "show_jurisdiction": False,
                "can_debug": False,
            },
            request=request,
        )

        placeholder = f"leading-authority-listing--{document.pk}"
        self.assertIn(placeholder, html)
        self.assertIn(f'data-leading-authority-document-id="{document.pk}"', html)
        self.assertIn('data-leading-authority-presentation="listing"', html)
        self.assertLess(html.index(placeholder), html.index("Search result summary."))
        self.assertNotIn("Plascon-Evans rule", html)

    def test_search_hit_flynote_preserves_line_breaks(self):
        request = RequestFactory().get("/search/?search=test")
        doc = SimpleNamespace(
            id=1,
            title="Example judgment",
            citation=None,
            alternative_names=None,
            locality=None,
            date="2024-01-01",
            court="High Court",
            author_list=None,
            matter_type=None,
            doc_type="judgment",
            blurb=None,
            flynote="Line one\nLine two",
            flynote_lines=["Line one", "Line two"],
            get_absolute_url=lambda: "/akn/example",
            expression_frbr_uri="/akn/example",
        )
        hit = {
            "document": doc,
            "position": 1,
            "best_match": False,
            "highlight": {},
            "pages": [],
            "provisions": [],
        }

        html = render_to_string(
            "peachjam_search/_search_hit.html",
            {
                "request": request,
                "hit": hit,
                "show_jurisdiction": False,
                "can_debug": False,
            },
            request=request,
        )

        self.assertIn('<ul class="list-unstyled flynotes my-2">', html)
        self.assertRegex(html, r"<li>\s*Line one\s*</li>")
        self.assertRegex(html, r"<li>\s*Line two\s*</li>")


class PortionSearchViewTest(TestCase):
    fixtures = ["tests/countries", "tests/users", "documents/sample_documents"]

    def setUp(self):
        self.request_factory = RequestFactory()

    def build_judgment_portions(self, judgments, top_k=10):
        response = Response(
            Search(),
            {
                "hits": {
                    "hits": [
                        {
                            "_score": 1.0,
                            "_source": {
                                "expression_frbr_uri": judgment.expression_frbr_uri,
                                "title": judgment.title,
                                "frbr_uri_subtype": None,
                            },
                        }
                        for judgment in judgments
                    ]
                }
            },
        )
        view = PortionSearchView()
        view.engine = SimpleNamespace(
            compiler=SimpleNamespace(client="default", index="test")
        )
        request = self.request_factory.get("/api/v1/search/portions")
        view.request = request
        return view.build_portions(response, request, top_k)

    def test_judgment_visibility_and_summaries_load_in_bulk(self):
        judgments = list(Judgment.objects.select_related("court").order_by("pk"))
        self.assertGreaterEqual(len(judgments), 2)
        Judgment.objects.filter(pk__in=[j.pk for j in judgments]).update(
            case_summary="Summary text", issues=["An issue"], held=["A finding"]
        )

        with self.assertNumQueries(2):
            portions = self.build_judgment_portions(judgments)
            results = PortionSearchResponseSerializer({"results": portions}).data[
                "results"
            ]

        self.assertEqual(len(results), len(judgments))
        for result, judgment in zip(results, judgments):
            self.assertEqual(
                result["metadata"]["court"],
                {"name": judgment.court.name, "code": judgment.court.code},
            )
            self.assertEqual(result["metadata"]["neutral_citation"], judgment.mnc)
            self.assertEqual(result["metadata"]["title"], judgment.title)
            self.assertEqual(result["metadata"]["portion_type"], "summary")
            self.assertEqual(
                result["content"]["text"],
                "Summary text\n\nIssues:\n- An issue\n\nHeld:\n- A finding",
            )

    def test_judgment_empty_neutral_citation(self):
        judgment = Judgment.objects.first()
        Judgment.objects.filter(pk=judgment.pk).update(mnc="")
        portions = self.build_judgment_portions([judgment])
        result = PortionSearchResponseSerializer({"results": portions}).data["results"][
            0
        ]
        self.assertIsNone(result["metadata"]["neutral_citation"])
        self.assertIsNotNone(result["metadata"]["court"])

    def test_only_selected_judgments_are_hydrated(self):
        first, second = Judgment.objects.order_by("pk")[:2]
        with patch.object(PortionSearchView, "load_portion_details") as hydrate:
            portions = self.build_judgment_portions([first, second], top_k=1)

        self.assertEqual(len(portions), 1)
        self.assertEqual(
            portions[0].metadata.expression_frbr_uri, first.expression_frbr_uri
        )
        hydrate.assert_called_once_with(portions, {}, {}, [first.expression_frbr_uri])

    def test_stale_hits_for_unpublished_or_missing_judgments_are_omitted(self):
        published, unpublished = list(Judgment.objects.order_by("pk")[:2])
        CoreDocument.objects.filter(pk=unpublished.pk).update(published=False)
        judgment = SimpleNamespace(
            expression_frbr_uri="/akn/za/judgment/zasca/2099/999/eng@2099-01-01",
            title="Missing judgment",
        )
        portions = self.build_judgment_portions([judgment, unpublished, published])
        self.assertEqual(
            [portion.metadata.expression_frbr_uri for portion in portions],
            [published.expression_frbr_uri],
        )

    def test_court_metadata_schema(self):
        schema = PortionMetadata.model_json_schema()
        self.assertEqual(
            schema["properties"]["court"]["anyOf"],
            [{"$ref": "#/$defs/PortionCourt"}, {"type": "null"}],
        )
        court = schema["$defs"]["PortionCourt"]
        self.assertEqual(court["required"], ["name", "code"])
        self.assertEqual(court["properties"]["name"]["type"], "string")
        self.assertEqual(court["properties"]["code"]["type"], "string")

    def test_build_portions_falls_back_to_provision_inner_hits(self):
        expression_frbr_uri = "/akn/aa-au/act/charter/2007/elections-democracy-and-governance/eng@2007-01-30"
        search = Search()
        es_response = Response(
            search,
            {
                "_shards": {"failed": 0},
                "hits": {
                    "hits": [
                        {
                            "_score": 0.2,
                            "_source": {
                                "expression_frbr_uri": expression_frbr_uri,
                                "title": "Charter on Democracy, Elections and Governance",
                                "repealed": False,
                                "commenced": True,
                                "principal": True,
                            },
                            "inner_hits": {
                                "provisions": {
                                    "hits": {
                                        "hits": [
                                            {
                                                "_score": 0.25,
                                                "_source": {
                                                    "id": "sec_1",
                                                    "title": "Section 1",
                                                    "parent_ids": ["chp_1"],
                                                    "parent_titles": ["Chapter 1"],
                                                },
                                                "highlight": {
                                                    "provisions.body": [
                                                        "Foo <mark>bar</mark> baz"
                                                    ]
                                                },
                                            },
                                            {
                                                "_score": 0.1,
                                                "_source": {"id": "sec_2"},
                                            },
                                        ]
                                    }
                                }
                            },
                        }
                    ]
                },
            },
        )

        view = PortionSearchView()
        request = self.request_factory.get("/api/v1/search/portions")
        view.request = request

        with patch.object(view, "load_portion_details") as load_portion_details:
            portions = view.build_portions(es_response, request, top_k=1)

        self.assertEqual(1, len(portions))
        portion = portions[0]
        self.assertEqual("Foo bar baz", portion.content.text)
        result = PortionSearchResponseSerializer({"results": portions}).data["results"][
            0
        ]
        self.assertIsNone(result["metadata"]["court"])
        self.assertIsNone(result["metadata"]["neutral_citation"])
        self.assertEqual("provision", portion.metadata.portion_type)
        self.assertEqual("sec_1", portion.metadata.portion_id)
        self.assertEqual("Section 1", portion.metadata.portion_title)
        self.assertEqual(["chp_1"], portion.metadata.portion_parent_ids)
        self.assertEqual(["Chapter 1"], portion.metadata.portion_parent_titles)
        self.assertEqual(
            request.build_absolute_uri(f"{expression_frbr_uri}#sec_1"),
            portion.metadata.portion_public_url,
        )

        self.assertTrue(load_portion_details.called)
        provisions_to_load = load_portion_details.call_args[0][1]
        self.assertEqual(
            [pid for ids in provisions_to_load.values() for pid in ids], ["sec_1"]
        )

    def test_build_portions_falls_back_to_page_inner_hits(self):
        expression_frbr_uri = "/akn/aa-au/act/charter/2007/elections-democracy-and-governance/eng@2007-01-30"
        search = Search()
        es_response = Response(
            search,
            {
                "_shards": {"failed": 0},
                "hits": {
                    "hits": [
                        {
                            "_score": 0.2,
                            "_source": {
                                "expression_frbr_uri": expression_frbr_uri,
                                "title": "Charter on Democracy, Elections and Governance",
                                "repealed": False,
                                "commenced": True,
                                "principal": True,
                            },
                            "inner_hits": {
                                "pages": {
                                    "hits": {
                                        "hits": [
                                            {
                                                "_score": 0.25,
                                                "_source": {"page_num": 12},
                                                "highlight": {
                                                    "pages.body": [
                                                        "Foo <mark>bar</mark> baz"
                                                    ]
                                                },
                                            }
                                        ]
                                    }
                                }
                            },
                        }
                    ]
                },
            },
        )

        view = PortionSearchView()
        request = self.request_factory.get("/api/v1/search/portions")
        view.request = request

        with patch.object(view, "load_portion_details") as load_portion_details:
            portions = view.build_portions(es_response, request, top_k=10)

        self.assertEqual(1, len(portions))
        portion = portions[0]
        self.assertEqual("Foo bar baz", portion.content.text)
        self.assertEqual("page", portion.metadata.portion_type)
        self.assertEqual("12", portion.metadata.portion_id)
        self.assertEqual(
            request.build_absolute_uri(f"{expression_frbr_uri}#page-12"),
            portion.metadata.portion_public_url,
        )

        self.assertTrue(load_portion_details.called)
        pages_to_load = load_portion_details.call_args[0][2]
        self.assertIn(12, [pid for ids in pages_to_load.values() for pid in ids])


class PortionSearchTraceTest(TestCase):
    fixtures = ["tests/countries", "tests/users"]

    def setUp(self):
        self.api_request_factory = APIRequestFactory()
        self.user = User.objects.get(username="officer@example.com")
        self.user.user_permissions.add(
            Permission.objects.get(
                codename="can_search_portions",
                content_type=ContentType.objects.get_for_model(SearchTrace),
            )
        )

    def api_request(self, data, user=None):
        request = self.api_request_factory.post(
            "/api/v1/search/portions", data, format="json", HTTP_USER_AGENT="api-test"
        )
        if user:
            force_authenticate(request, user=user)
        return request

    @patch.object(PortionSearchView, "build_portions", return_value=[])
    @patch("peachjam_search.views.api.PortionSearchEngine")
    def test_post_records_portion_search_trace(self, mock_engine, mock_build_portions):
        mock_engine.return_value.execute.return_value = SimpleNamespace(
            hits=SimpleNamespace(total=SimpleNamespace(value=12))
        )
        mock_engine.return_value.analysis = QueryAnalysis(
            raw_query="example search",
            clean_query="example search",
            intent="case_name",
            confidence=0.9,
        )
        mock_engine.return_value.plan = SimpleNamespace(
            mode="text", profile=SimpleNamespace(name="case_name")
        )
        request = self.api_request(
            {
                "text": "example search",
                "top_k": 5,
                "pre_filters": {"frbr_doctype": "judgment"},
                "filters": {"principal": True},
            },
            user=self.user,
        )
        request.id = "request-123"

        response = PortionSearchView.as_view()(request)

        self.assertEqual(200, response.status_code)
        self.assertEqual([], response.data["results"])
        trace = SearchTrace.objects.get(pk=response.data["trace_id"])
        self.assertEqual(SearchTrace.Kind.PORTIONS, trace.kind)
        self.assertEqual("example search", trace.search)
        self.assertEqual(12, trace.n_results)
        self.assertEqual("request-123", trace.request_id)
        self.assertEqual("api-test", trace.user_agent)
        self.assertEqual(
            {
                "top_k": 5,
                "pre_filters": {"frbr_doctype": "judgment"},
                "filters": {"principal": True},
            },
            trace.filters,
        )
        self.assertEqual("case_name", trace.query_classification)
        self.assertEqual("case_name", trace.search_profile)
        mock_build_portions.assert_called_once()

    @patch.object(PortionSearchView, "build_portions", return_value=[])
    @patch("peachjam_search.views.api.PortionSearchEngine")
    def test_post_records_zero_result_portion_search(
        self, mock_engine, mock_build_portions
    ):
        mock_engine.return_value.execute.return_value = SimpleNamespace(
            hits=SimpleNamespace(total=SimpleNamespace(value=0))
        )
        mock_engine.return_value.analysis = None
        mock_engine.return_value.plan = SimpleNamespace(mode="text", profile=None)

        response = PortionSearchView.as_view()(
            self.api_request({"text": "no results"}, user=self.user)
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            0, SearchTrace.objects.get(pk=response.data["trace_id"]).n_results
        )
        mock_build_portions.assert_called_once()

    def test_invalid_and_permission_denied_requests_do_not_create_traces(self):
        response = PortionSearchView.as_view()(
            self.api_request({"top_k": 5}, user=self.user)
        )
        self.assertEqual(400, response.status_code)
        self.assertEqual(0, SearchTrace.objects.count())

        response = PortionSearchView.as_view()(self.api_request({"text": "query"}))
        self.assertEqual(403, response.status_code)
        self.assertEqual(0, SearchTrace.objects.count())


class SearchTraceViewTest(TestCase):
    fixtures = ["tests/countries", "tests/users"]

    def setUp(self):
        self.user = User.objects.get(username="officer@example.com")
        self.user.is_staff = True
        self.user.save()
        self.user.user_permissions.add(
            Permission.objects.get(
                codename="can_debug_search",
                content_type=ContentType.objects.get_for_model(SearchTrace),
            )
        )
        self.client.force_login(self.user)

    def make_trace(self, **kwargs):
        data = {
            "config_version": "test",
            "search": "example search",
            "n_results": 1,
            "page": 1,
            "field_searches": {},
            "filters": {},
        }
        data.update(kwargs)
        return SearchTrace.objects.create(**data)

    def test_portion_trace_detail_shows_analysis_and_debug_link(self):
        trace = self.make_trace(
            kind=SearchTrace.Kind.PORTIONS,
            filters={
                "top_k": 5,
                "pre_filters": {"frbr_doctype": "judgment"},
                "filters": {"principal": True},
            },
            query_analysis={"intent": "case_name", "components": {"foo": "bar"}},
        )

        response = self.client.get(
            reverse("search:search_trace", kwargs={"pk": trace.pk})
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Portions")
        self.assertContains(response, "Query analysis")
        self.assertContains(response, "&quot;intent&quot;")
        self.assertContains(response, "debug_tab=portions")
        self.assertNotContains(response, "Try it")
        self.assertContains(response, "Matching documents in Elasticsearch")

    def test_portion_and_knowledge_base_traces_label_index_matches(self):
        self.make_trace(kind=SearchTrace.Kind.PORTIONS, n_results=100)
        kb_trace = self.make_trace(kind=SearchTrace.Kind.KNOWLEDGE_BASE, n_results=3)

        listing = self.client.get(reverse("search:search_traces"))
        self.assertContains(listing, "Matching documents in Elasticsearch", count=2)

        detail = self.client.get(
            reverse("search:search_trace", kwargs={"pk": kb_trace.pk})
        )
        self.assertContains(detail, "Matching documents in Elasticsearch")

    def test_portion_debug_link_prefills_the_portion_form(self):
        trace = self.make_trace(
            kind=SearchTrace.Kind.PORTIONS,
            filters={"top_k": 5, "filters": {"principal": True}},
        )

        response = self.client.get(trace.get_search_debug_url())

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "portion-search-debug-tab")
        self.assertContains(response, 'name="text" value="example search"')
        self.assertContains(response, 'name="top_k" value="5"')
        self.assertContains(response, "&quot;principal&quot;")

    def test_document_trace_keeps_the_existing_debug_url(self):
        trace = self.make_trace()

        self.assertEqual(SearchTrace.Kind.DOCUMENTS, trace.kind)
        self.assertEqual(
            reverse("search:search_debug")
            + "?search=example+search&page=1&ordering=None",
            trace.get_search_debug_url(),
        )
