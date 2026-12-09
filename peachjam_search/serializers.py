import dataclasses
from enum import Enum
from typing import List, Optional, Type

from django.conf import settings
from django.utils.html import escape
from drf_spectacular.utils import extend_schema_field
from pydantic import BaseModel, Field, ValidationError
from rest_framework import serializers

from peachjam.models import CoreDocument
from peachjam_ml.embeddings import TEXT_INJECTION_SEPARATOR
from peachjam_search.engine import PortionSearchFilters
from peachjam_search.models import SearchClick, SearchEntityResult, SearchFlynoteResult


@dataclasses.dataclass
class SearchHit:
    es_hit: any
    id: int
    index: str
    score: float
    position: int
    expression_frbr_uri: str
    document: CoreDocument | Type["FakeDocument"] = None
    best_match: bool = False
    highlight: dict = None
    pages: list = None
    provisions: list = None

    class FakeDocument:
        def __init__(self, d):
            self.d = d

        def __getattr__(self, item):
            if item == "author":
                item = "authors"
            return self.d.get(item, None)

        def get_absolute_url(self):
            return self.d.get("expression_frbr_uri", "")

    @classmethod
    def from_es_hits(cls, engine, es_hits):
        # de-duplicate on expression FRBR URI
        seen = set()
        es_hits = [
            hit
            for hit in es_hits
            if hit.expression_frbr_uri not in seen
            and not seen.add(hit.expression_frbr_uri)
        ]

        hits = [cls.from_es_hit(engine, es_hit, i) for i, es_hit in enumerate(es_hits)]

        # determine best match: is the first result's score significantly better than the next?
        # hits may not have scores if results are not ordered by score
        if (
            engine.search_query.page == 1
            and len(hits) > 1
            and hits[0].score
            and hits[1].score
            and hits[0].score / hits[1].score >= 1.2
        ):
            hits[0].best_match = True

        return hits

    @classmethod
    def from_es_hit(cls, engine, es_hit, i):
        return SearchHit(
            es_hit=es_hit,
            id=int(es_hit.meta.id),
            index=es_hit.meta.index,
            score=es_hit.meta.score,
            position=(engine.search_query.page - 1) * engine.search_query.page_size
            + i
            + 1,
            expression_frbr_uri=es_hit.expression_frbr_uri,
        )

    @classmethod
    def attach_documents(cls, hits, fake_documents=None, documents=None):
        """Attach documents by FRBR URI, optionally using preloaded documents."""
        if fake_documents is None:
            fake_documents = settings.PEACHJAM["SEARCH_FAKE_DOCUMENTS"]

        if documents is None:
            documents = list(
                CoreDocument.objects.for_document_table()
                .filter(
                    expression_frbr_uri__in=[hit.expression_frbr_uri for hit in hits]
                )
                .prefetch_related("alternative_names")
            )
        documents = {d.expression_frbr_uri: d for d in documents}
        for hit in hits:
            hit.document = documents.get(hit.expression_frbr_uri)

            # if we're faking documents and this document isn't in the local database, assume it's remote
            # and generate a fake document
            if not hit.document and fake_documents:
                hit.set_fake_document()

    def __post_init__(self):
        self.set_highlight()
        self.set_pages()
        self.set_provisions()

    @property
    def meta(self):
        return self.es_hit.meta

    def set_highlight(self):
        if hasattr(self.meta, "highlight"):
            self.highlight = self.meta.highlight.__dict__["_d_"]
        else:
            self.highlight = {}

        # add text content chunks as content highlights
        if (
            not self.highlight.get("content")
            and hasattr(self.meta, "inner_hits")
            and hasattr(self.meta.inner_hits, "content_chunks")
        ):
            self.highlight["content"] = []
            for chunk in self.meta.inner_hits.content_chunks.hits.hits:
                if chunk._source.type == "text":
                    self.highlight["content"].append(escape(chunk._source.text))
                    # only add one, otherwise it's too long
                    break

    def set_pages(self):
        """Serialize nested page hits and highlights."""
        self.pages = []
        if hasattr(self.meta, "inner_hits"):
            if hasattr(self.meta.inner_hits, "pages"):
                for page in self.meta.inner_hits.pages.hits.hits:
                    info = page._source.to_dict()
                    info["highlight"] = (
                        self.fix_dot_keys(page.highlight.to_dict())
                        if hasattr(page, "highlight")
                        else {}
                    )
                    info["score"] = page._score
                    self.merge_exact_highlights(info["highlight"])
                    self.pages.append(info)

            # merge in page-based content chunks
            if hasattr(self.meta.inner_hits, "content_chunks"):
                for chunk in self.meta.inner_hits.content_chunks.hits.hits:
                    if chunk._source.type == "page":
                        # max pages to return
                        if len(self.pages) >= 2:
                            break
                        info = chunk._source.to_dict()
                        page_num = info["portion"]
                        if page_num not in [p["page_num"] for p in self.pages]:
                            self.pages.append(
                                {
                                    "page_num": page_num,
                                    "highlight": {"pages_body": [escape(info["text"])]},
                                    "score": chunk._score,
                                }
                            )

    def set_provisions(self):
        """Serialize nested provision hits and highlights."""
        self.provisions = []
        # keep track of which provisions (including parents) we've seen, so that we don't, for
        # example, repeat Chapter 7 if Chapter 7, Section 32 is also a hit
        seen = set()
        if hasattr(self.meta, "inner_hits"):
            if hasattr(self.meta.inner_hits, "provisions"):
                for provision in self.meta.inner_hits.provisions.hits.hits:
                    info = provision._source.to_dict()

                    if info["id"] in seen:
                        continue
                    seen.add(info["id"])
                    seen.update(info["parent_ids"])

                    info["highlight"] = (
                        self.fix_dot_keys(provision.highlight.to_dict())
                        if hasattr(provision, "highlight")
                        else {}
                    )
                    self.merge_exact_highlights(info["highlight"])

                    info["parents"] = [
                        {"title": title, "id": id}
                        for title, id in zip(info["parent_titles"], info["parent_ids"])
                    ]

                    self.provisions.append(info)

            # merge in provision-based content chunks
            if hasattr(self.meta.inner_hits, "content_chunks"):
                for chunk in self.meta.inner_hits.content_chunks.hits.hits:
                    if chunk._source.type == "provision":
                        # max provisions to return
                        if len(self.provisions) >= 3:
                            break

                        info = chunk._source.to_dict()
                        if info["portion"] in seen:
                            continue
                        seen.add(info["portion"])
                        if info.get("parent_ids"):
                            seen.update(info["parent_ids"])
                        else:
                            info["parent_ids"] = []
                            info["parent_titles"] = []

                        text = info["text"]
                        if TEXT_INJECTION_SEPARATOR in text:
                            # remove injected text at the start
                            text = text.split(TEXT_INJECTION_SEPARATOR, 1)[1]

                        info["highlight"] = {"provisions_body": [escape(text)]}
                        info["id"] = info["portion"]
                        info["type"] = info["provision_type"]
                        self.provisions.append(info)

    def merge_exact_highlights(self, highlight):
        # fold .exact highlights into the main field to make life easier for the client
        for key, value in list(highlight.items()):
            if key.endswith("_exact"):
                short = key[:-6]
                if short not in highlight:
                    highlight[short] = value
                del highlight[key]

    def fix_dot_keys(self, d):
        """In a dictionary, replace dots in keys with underscores so that they can be referenced in a template."""
        for k, v in list(d.items()):
            if "." in k:
                d[k.replace(".", "_")] = v
        return d

    def set_fake_document(self):
        """Attaches a fake document. This is used when we know elasticsearch results won't be in a local database,
        for example with AfricanLII where it searches remote document indexes."""
        self.document = SearchHit.FakeDocument(self.es_hit.to_dict())

    def as_dict(self):
        return {
            field.name: getattr(self, field.name)
            for field in dataclasses.fields(self)
            if field.name not in ["es_hit"]
        }

    def raw(self):
        data = self.meta.to_dict()
        if "explanation" in data:
            del data["explanation"]
        for key, value in data.get("inner_hits", {}).items():
            # force to_dict
            data["inner_hits"][key] = value.to_dict()
        return data


class SearchClickSerializer(serializers.ModelSerializer):
    class Meta:
        model = SearchClick
        fields = ("frbr_uri", "search_trace", "portion", "position")


class SearchFlynoteClickSerializer(serializers.Serializer):
    flynote_result = serializers.PrimaryKeyRelatedField(
        queryset=SearchFlynoteResult.objects.all()
    )


class SearchEntityClickSerializer(serializers.Serializer):
    entity_result = serializers.PrimaryKeyRelatedField(
        queryset=SearchEntityResult.objects.all()
    )


class PydanticModelField(serializers.Field):
    """Generic DRF field that wraps a Pydantic model. It validates incoming dicts using the model and returns the
    model instance.
    """

    def __init__(self, model_cls, **kwargs):
        assert model_cls is not None, "Pydantic model class is required"
        self.model_cls = model_cls
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        if data in (None, ""):
            return None
        if not isinstance(data, dict):
            raise serializers.ValidationError("Expected a JSON object for this field.")
        try:
            return self.model_cls.model_validate(data)
        except ValidationError as e:
            raise serializers.ValidationError(e.errors())

    def to_representation(self, value):
        if value is None:
            return None
        if isinstance(value, self.model_cls):
            return value.model_dump()
        # handle already-dict case
        return dict(value)


def portion_model_schema(model):
    """Convert the portion models' nullable fields to OpenAPI 3.0."""
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})
    for name, prop in schema["properties"].items():
        if "anyOf" in prop:
            value_schema = next(
                option for option in prop.pop("anyOf") if option.get("type") != "null"
            )
            prop = {**prop, **value_schema, "nullable": True}
        if "$ref" in prop:
            ref_name = prop.pop("$ref").rsplit("/", 1)[-1]
            prop = {**definitions[ref_name], **prop}
        schema["properties"][name] = prop
    return schema


@extend_schema_field(portion_model_schema(PortionSearchFilters))
class PortionSearchFilterField(PydanticModelField):
    pass


class PortionQuerySerializer(serializers.Serializer):
    text = serializers.CharField(help_text="The text to find matching items for")
    top_k = serializers.IntegerField(
        min_value=1, max_value=100, default=10, help_text="Number of results to return"
    )
    filters = PortionSearchFilterField(PortionSearchFilters, required=False)


class PortionSearchRequestSerializer(PortionQuerySerializer):
    pre_filters = PortionSearchFilterField(PortionSearchFilters, required=False)


class PortionContent(BaseModel):
    text: str


class PortionType(str, Enum):
    PAGE = "page"
    PROVISION = "provision"
    TEXT = "text"
    SUMMARY = "summary"


class PortionCourt(BaseModel):
    name: str
    code: str


class PortionMetadata(BaseModel):
    work_frbr_uri: str
    frbr_place: str
    frbr_country: str
    frbr_doctype: str
    frbr_subtype: Optional[str] = None
    # TODO: enable once data is backfilled correctly in ES
    # frbr_actor: Optional[str] = None
    title: str
    court: Optional[PortionCourt] = None
    neutral_citation: Optional[str] = None
    repealed: Optional[bool] = None
    commenced: Optional[bool] = None
    principal: Optional[bool] = None
    blurb: Optional[str] = None
    flynote: Optional[str] = None
    expression_date: str = Field(json_schema_extra={"format": "date"})
    expression_frbr_uri: str
    public_url: str
    portion_type: PortionType
    portion_id: Optional[str] = None
    portion_title: Optional[str] = None
    portion_parent_ids: Optional[List[str]] = None
    portion_parent_titles: Optional[List[str]] = None
    portion_public_url: Optional[str] = None


class PortionHit(BaseModel):
    content: PortionContent
    metadata: PortionMetadata
    score: float


@extend_schema_field(portion_model_schema(PortionContent))
class PortionContentField(PydanticModelField):
    pass


@extend_schema_field(portion_model_schema(PortionMetadata))
class PortionMetadataField(PydanticModelField):
    pass


class PortionHitSerializer(serializers.Serializer):
    content = PortionContentField(PortionContent)
    metadata = PortionMetadataField(PortionMetadata)
    score = serializers.FloatField(
        min_value=0,
        help_text="Opaque relevance score for ranking results (higher is better)",
    )


class KnowledgeBaseResponseSerializer(serializers.Serializer):
    results = PortionHitSerializer(many=True)


class PortionSearchResponseSerializer(KnowledgeBaseResponseSerializer):
    trace_id = serializers.UUIDField(read_only=True)
