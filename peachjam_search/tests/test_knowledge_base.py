import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator
from elasticsearch_dsl import Search
from elasticsearch_dsl.response import Response
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from peachjam.models import CoreDocument, Judgment
from peachjam_search.classifier import QueryClassifier
from peachjam_search.compiler import RetrieverSearch
from peachjam_search.engine import SearchEngine
from peachjam_search.models import KnowledgeBase, SearchTrace
from peachjam_search.views.api import PortionSearchView

CONTRACT = json.loads(
    Path(__file__).with_name("knowledge_base_contract.json").read_text()
)


class KnowledgeBaseSearchTest(TestCase):
    fixtures = ["tests/countries", "tests/users", "documents/sample_documents"]
    client_class = APIClient

    def setUp(self):
        self.user = User.objects.create_user(username="gateway")
        token = Token.objects.create(user=self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        self.judgments = KnowledgeBase.objects.create(
            code="judgments",
            name="Judgments",
            kind=KnowledgeBase.Kind.JUDGMENTS,
            place_codes=["aa-au"],
        )
        KnowledgeBase.objects.create(
            code="legislation",
            name="Legislation",
            kind=KnowledgeBase.Kind.LEGISLATION,
            place_codes=["aa-au"],
        )

    def grant_retrieval(self):
        self.user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="peachjam_search",
                content_type__model="knowledgebase",
                codename="retrieve_knowledgebase",
            )
        )

    def retrieve(self, code="judgments", data=None):
        return self.client.post(
            reverse("api_knowledge_base_retrieve", kwargs={"code": code}),
            CONTRACT["request"] if data is None else data,
            format="json",
            HTTP_X_REQUEST_ID="test-request",
        )

    def test_authentication_and_retrieval_permission(self):
        self.user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="peachjam_search",
                content_type__model="searchtrace",
                codename="can_search_portions",
            )
        )
        self.assertEqual(self.retrieve().status_code, 403)
        self.grant_retrieval()
        response = self.retrieve(code="legislation", data={"text": ""})
        self.assertEqual(response.status_code, 400)
        self.assertIn("text", response.json())
        self.assertEqual(self.retrieve(code="missing").status_code, 404)
        self.client.credentials()
        self.client.force_login(self.user)
        response = self.retrieve(data={"text": ""})
        self.assertEqual(response.status_code, 400)
        self.assertIn("text", response.json())

    def test_revoking_permission_blocks_retrieval(self):
        self.grant_retrieval()
        self.user.user_permissions.clear()
        self.assertEqual(self.retrieve().status_code, 403)

    def test_admin_can_create_a_knowledge_base(self):
        admin = User.objects.create_superuser(username="kb-admin")
        self.client.credentials()
        self.client.force_login(admin)
        response = self.client.post(
            reverse("admin:peachjam_search_knowledgebase_add"),
            data={
                "code": "admin-legislation",
                "name": "Admin legislation",
                "kind": KnowledgeBase.Kind.LEGISLATION,
                "place_codes": "za-cpt,za-eth,za-jhb",
            },
        )
        self.assertEqual(response.status_code, 302)
        kb = KnowledgeBase.objects.get(code="admin-legislation")
        self.assertEqual(kb.place_codes, ["za-cpt", "za-eth", "za-jhb"])
        doctype, places = kb.get_scope_filters()
        self.assertEqual(
            (doctype.field, doctype.operator, doctype.value),
            ("frbr_uri_doctype", "term", "act"),
        )
        self.assertEqual(places.value, ("za-cpt", "za-eth", "za-jhb"))

    def test_scope_requires_geography(self):
        for places in ([], [""], ["ZA-cpt"]):
            with self.subTest(places=places), self.assertRaises(ValidationError):
                self.judgments.place_codes = places
                self.judgments.full_clean()

    def test_country_scope_includes_localities_without_an_exact_place_filter(self):
        self.judgments.place_codes = []
        self.judgments.country_code = "za"
        self.judgments.full_clean()
        self.assertEqual(
            [
                (clause.field, clause.operator, clause.value)
                for clause in self.judgments.get_scope_filters()
            ],
            [
                ("frbr_uri_doctype", "term", "judgment"),
                ("frbr_uri_country", "term", "za"),
            ],
        )

    def test_rejects_invalid_parameters(self):
        self.grant_retrieval()
        for data, field in [
            ({"text": "test", "top_k": 101}, "top_k"),
            ({"text": ""}, "text"),
            ({"text": "test", "filters": {"frbr_place__in": "aa-au"}}, "filters"),
        ]:
            with self.subTest(field=field):
                response = self.retrieve(data=data)
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())

    def test_shard_failure_keeps_customer_inputs_out_of_logs_and_response(self):
        self.grant_retrieval()
        self.client.raise_request_exception = False
        text = "confidential query"
        place = "private-filter"
        failure = Response(
            Search(),
            {
                "_shards": {
                    "failed": 1,
                    "failures": [
                        {
                            "reason": {
                                "type": "query_shard_exception",
                                "reason": f"{text}, {place}",
                            }
                        }
                    ],
                },
            },
        )
        with (
            patch.object(RetrieverSearch, "execute", return_value=failure),
            self.assertLogs(level="ERROR") as logs,
        ):
            response = self.retrieve(
                data={"text": text, "filters": {"frbr_place": place}}
            )

        self.assertEqual(response.status_code, 500)
        self.assertNotIn(text, response.content.decode())
        self.assertNotIn(place, response.content.decode())
        self.assertIn("ES query failed on 1 shard(s)", "\n".join(logs.output))
        self.assertNotIn(text, "\n".join(logs.output))
        self.assertNotIn(place, "\n".join(logs.output))
        self.assertFalse(SearchTrace.objects.filter(user=self.user).exists())

    def test_search_uses_corpus_and_keeps_published_judgments_without_summaries(self):
        self.grant_retrieval()
        item = CONTRACT["response"]["results"][0]
        expected = item["metadata"]
        judgment = Judgment.objects.get(
            expression_frbr_uri=expected["expression_frbr_uri"]
        )
        Judgment.objects.filter(pk=judgment.pk).update(
            case_summary=item["content"]["text"], case_summary_public=False
        )
        empty = Judgment.objects.exclude(pk=judgment.pk).first()
        Judgment.objects.filter(pk=empty.pk).update(case_summary="", issues=[], held=[])
        hits = [
            {
                "_score": 2.0 if document == empty else 1.0,
                "_source": {
                    "expression_frbr_uri": document.expression_frbr_uri,
                    "title": expected["title"],
                    "frbr_uri_subtype": None,
                },
            }
            for document in (judgment, empty)
        ]
        es_response = Response(
            Search(), {"hits": {"hits": hits, "total": {"value": 12}}}
        )

        with (
            patch.object(
                SearchEngine, "execute_search", autospec=True, return_value=es_response
            ) as execute,
            patch.object(
                QueryClassifier,
                "classify",
                return_value=SimpleNamespace(
                    label=SimpleNamespace(value="act_name"),
                    query_clean="private classified text",
                    confidence=0.9,
                ),
            ),
        ):
            response = self.retrieve(
                data={**CONTRACT["request"], "pre_filters": {"frbr_place": "ke"}}
            )
            self.assertEqual(response.status_code, 200)
            without_summary, with_summary = response.json()["results"]
            self.assertEqual(with_summary, item)
            self.assertEqual(without_summary["content"]["text"], "")
            self.assertEqual(
                without_summary["metadata"]["expression_frbr_uri"],
                empty.expression_frbr_uri,
            )
            engine = execute.call_args.args[0]
            self.assertEqual(engine.search_query.page_size, 15)
            self.assertEqual(engine.analysis.intent_reason, "corpus_incompatible")
            self.assertIsNone(engine.analysis.intent)
            filters = [q.to_dict() for q in engine.compiler.build_hard_filter_queries()]
            self.assertIn({"terms": {"frbr_uri_place": ["aa-au"]}}, filters)
            self.assertIn({"terms": {"frbr_uri_place": ["aa-au", "ke"]}}, filters)
            self.assertNotIn({"term": {"frbr_uri_place": "ke"}}, filters)
            self.assertIn({"term": {"frbr_uri_doctype": "judgment"}}, filters)
            self.assertIn({"term": {"is_most_recent": True}}, filters)
            CoreDocument.objects.filter(pk=judgment.pk).update(published=False)
            self.assertEqual(self.retrieve().json(), {"results": [without_summary]})

        traces = SearchTrace.objects.filter(
            user=self.user, kind=SearchTrace.Kind.KNOWLEDGE_BASE
        )
        self.assertEqual(traces.count(), 2)
        self.assertEqual(list(traces.values_list("n_results", flat=True)), [12, 12])
        trace = traces.first()
        self.assertEqual(trace.knowledge_base_code, self.judgments.code)
        self.assertEqual(trace.config_version, PortionSearchView.config_version)
        self.assertEqual(trace.request_id, "test-request")
        self.assertEqual(trace.query_classification, "act_name")
        self.assertEqual(trace.query_classification_confidence, 0.9)
        self.assertEqual(trace.search_profile, engine.plan.profile.name)
        self.assertEqual(
            trace.query_analysis,
            {"intent": None, "intent_reason": "corpus_incompatible"},
        )
        self.assertEqual(trace.search, "")
        self.assertIsNone(trace.query_clean)
        self.assertIsNone(trace.filters)
        self.assertIsNone(trace.elasticsearch_query)
        self.assertIsNone(trace.get_search_debug_url())

    def test_openapi_describes_the_contract(self):
        schema = SchemaGenerator(urlconf="peachjam_api.urls_public").get_schema(
            public=True
        )
        retrieve_url = reverse(
            "api_knowledge_base_retrieve", kwargs={"code": "example-kb"}
        )
        schema_path = retrieve_url.replace("/example-kb/", "/{code}/")
        operation = schema["paths"][schema_path]["post"]
        components = schema["components"]["schemas"]
        request = components[
            operation["requestBody"]["content"]["application/json"]["schema"][
                "$ref"
            ].split("/")[-1]
        ]
        self.assertEqual(set(request["properties"]), set(CONTRACT["request"]))
        self.assertEqual(request["properties"]["top_k"]["maximum"], 100)
        self.assertIn("frbr_place__in", request["properties"]["filters"]["properties"])
        self.assertEqual(
            set(components["PortionHit"]["properties"]["metadata"]["properties"]),
            set(CONTRACT["response"]["results"][0]["metadata"]),
        )
        metadata = components["PortionHit"]["properties"]["metadata"]["properties"]
        self.assertTrue(metadata["court"]["nullable"])
        self.assertEqual(metadata["expression_date"]["format"], "date")
