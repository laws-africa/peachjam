import json
import logging
import uuid
from dataclasses import replace
from datetime import timedelta
from math import exp
from urllib.parse import urlencode

from allauth.account import app_settings
from django.contrib.auth.models import User
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models.functions import Lower, Trim
from django.http import QueryDict
from django.shortcuts import reverse
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _

from peachjam.models.flynote import Flynote
from peachjam_subs.models import Subscription

log = logging.getLogger(__name__)


class KnowledgeBase(models.Model):
    """A corpus available through the knowledge base retrieval API."""

    class Kind(models.TextChoices):
        LEGISLATION = "legislation", _("Legislation")
        JUDGMENTS = "judgments", _("Judgments")

    code = models.SlugField(
        unique=True,
        help_text=_("The identifier in the knowledge base retrieval URL."),
    )
    name = models.CharField(max_length=255)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    country_code = models.CharField(
        max_length=2,
        blank=True,
        validators=[
            RegexValidator(
                r"^[a-z]{2}\Z", _("Enter a two-letter lowercase country code.")
            )
        ],
        help_text=_("Match the FRBR country, including its localities."),
    )
    place_codes = ArrayField(
        models.CharField(
            max_length=100,
            validators=[
                RegexValidator(
                    r"^[a-z]{2}(?:-[a-z0-9]+)*\Z",
                    _("Enter a lowercase FRBR place code."),
                )
            ],
        ),
        default=list,
        blank=True,
        help_text=_(
            "Exact FRBR place codes, separated by commas. For example, za matches the national corpus only."
        ),
    )

    class Meta:
        ordering = ("name", "code")
        verbose_name = _("knowledge base")
        verbose_name_plural = _("knowledge bases")
        permissions = [
            ("retrieve_knowledgebase", "Can use knowledge base retrieval API")
        ]
        constraints = [
            models.CheckConstraint(
                check=~models.Q(country_code="", place_codes=[]),
                name="knowledge_base_has_geographic_scope",
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if not self.country_code and not self.place_codes:
            raise ValidationError(_("Enter a country code or at least one place code."))

    def get_scope_filters(self):
        """Build hard filters from the corpus kind and its geographic scope."""
        from peachjam_search.search_pipeline import FilterClause

        self.clean()
        doctypes = {
            self.Kind.LEGISLATION: "act",
            self.Kind.JUDGMENTS: "judgment",
        }
        if self.kind not in doctypes:
            raise ValidationError({"kind": _("Choose a valid knowledge base kind.")})
        # corpus_kind guides ranking. This filter restricts which documents can be returned.
        filters = [FilterClause("frbr_uri_doctype", "term", doctypes[self.kind])]
        if self.country_code:
            filters.append(FilterClause("frbr_uri_country", "term", self.country_code))
        if self.place_codes:
            filters.append(
                FilterClause("frbr_uri_place", "terms", tuple(self.place_codes))
            )
        return tuple(filters)


class SearchTraceQuerySet(models.QuerySet):
    def for_search_history(self):
        """Select visible, completed, first-page text searches without filters."""
        return (
            self.filter(
                models.Q(field_searches__isnull=True) | models.Q(field_searches={}),
                models.Q(filters__isnull=True) | models.Q(filters={}),
                models.Q(ordering__isnull=True) | models.Q(ordering__in=["", "-score"]),
                kind=SearchTrace.Kind.DOCUMENTS,
                status=SearchTrace.Status.COMPLETED,
                page=1,
                mode="text",
                hidden=False,
            )
            # Query-only value for grouping and matching; not a database field.
            .annotate(history_text=Lower(Trim("search")))
            .exclude(history_text="")
        )


class SearchTrace(models.Model):
    """A search performed by a user."""

    objects = SearchTraceQuerySet.as_manager()

    class Kind(models.TextChoices):
        DOCUMENTS = "documents", "Documents"
        PORTIONS = "portions", "Portions"
        FLYNOTES = "flynotes", "Legal topics"
        KNOWLEDGE_BASE = "knowledge_base", "Knowledge base"

    class Status(models.TextChoices):
        COMPLETED = "completed", "Completed"
        TIMED_OUT = "timed_out", "Timed out"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # this is the name of the search configuration, for tracking changes across versions
    config_version = models.CharField(max_length=50, null=False)
    request_id = models.CharField(max_length=1024, null=True, editable=False)
    previous_search = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, related_name="next_searches"
    )

    user = models.ForeignKey(User, null=True, on_delete=models.CASCADE)
    ip_address = models.CharField(max_length=1024, null=True)
    user_agent = models.CharField(max_length=2048, null=True)

    search = models.CharField(max_length=2048)
    mode = models.CharField(max_length=20, null=False, default="text")
    field_searches = models.JSONField(null=True)
    n_results = models.IntegerField()
    page = models.IntegerField()
    filters = models.JSONField(null=True)
    filters_string = models.CharField(max_length=2048, null=True)
    ordering = models.CharField(max_length=1024, null=True)
    suggestion = models.CharField(max_length=1024, null=True)
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.DOCUMENTS)
    knowledge_base_code = models.SlugField(blank=True, null=True, db_index=False)

    query_clean = models.CharField(max_length=2048, null=True)
    query_clean_n_words = models.IntegerField(null=True)
    query_clean_n_chars = models.IntegerField(null=True)
    query_classification = models.CharField(max_length=50, null=True)
    query_classification_confidence = models.FloatField(null=True)
    query_analysis = models.JSONField(null=True)
    search_profile = models.CharField(max_length=100, null=True)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.COMPLETED
    )
    elasticsearch_query = models.JSONField(null=True)
    error_type = models.CharField(max_length=255, null=True)
    error_message = models.CharField(max_length=2048, null=True)

    hidden = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at",)
        permissions = [
            ("can_debug_search", "Can debug search"),
            ("can_download_search", "Can download search results"),
            ("can_search_portions", "Can use portion search API"),
        ]

    @classmethod
    def truncate_field_value(cls, field_name, value):
        """Trim a string to the maximum length of a model field."""
        if value is None:
            return None
        return value[: cls._meta.get_field(field_name).max_length]

    @classmethod
    def prune(cls, days=180):
        """Delete traces older than 180 days, allowing quarterly analytics refreshes."""
        cutoff = now() - timedelta(days=days)
        log.info(f"Pruning search traces older than {days} days")
        deleted = cls.objects.filter(created_at__lt=cutoff).delete()
        log.info(f"Deleted: {deleted}")

    def get_search_url(self):
        """Re-build a search URL for this trace."""
        params = {"q": self.search}
        params.update(
            {
                k: v
                for k, v in (self.filters or {}).items()
                if k not in {"is_most_recent", "date", "q", "page", "ordering", "mode"}
            }
        )
        # The search page restores date controls from these URL parameters.
        date_range = (self.filters or {}).get("date")
        if date_range:
            if date_range[0]:
                params["date_from"] = date_range[0]
            if date_range[1]:
                params["date_to"] = date_range[1]
        params["page"] = self.page
        if self.ordering:
            params["ordering"] = self.ordering
        if self.mode and self.mode != "text":
            params["mode"] = self.mode
        return reverse("search:search") + "?" + urlencode(params, doseq=True)

    def get_search_debug_url(self):
        """Re-build a search debug URL for this trace."""
        if self.kind == self.Kind.KNOWLEDGE_BASE:
            return None
        if self.kind == self.Kind.PORTIONS:
            portion_inputs = self.filters or {}
            params = {
                "debug_tab": "portions",
                "portion_text": self.search,
                "portion_top_k": portion_inputs.get("top_k", 10),
            }
            for field in ("pre_filters", "filters"):
                if portion_inputs.get(field):
                    params[f"portion_{field}"] = json.dumps(portion_inputs[field])
            return reverse("search:search_debug") + "?" + urlencode(params)

        params = {"search": self.search}
        params.update(
            {k: v for k, v in (self.filters.items() or {}) if k != "is_most_recent"}
        )
        params.update({"page": self.page})
        params.update({"ordering": self.ordering})
        if self.mode and self.mode != "text":
            params["mode"] = self.mode
        for field, value in (self.field_searches or {}).items():
            if value:
                params[f"search__{field}"] = value
        return reverse("search:search_debug") + "?" + urlencode(params, doseq=True)

    def get_result_count_label(self):
        if self.kind in (self.Kind.PORTIONS, self.Kind.KNOWLEDGE_BASE):
            return _("Matching documents in Elasticsearch")
        return _("Number of results")

    def get_query_analysis_json(self):
        """Return query analysis formatted for display in the search trace UI."""
        return json.dumps(self.query_analysis, indent=2, sort_keys=True)


class SearchClick(models.Model):
    """A click on a search result."""

    search_trace = models.ForeignKey(
        SearchTrace, on_delete=models.CASCADE, related_name="clicks"
    )
    frbr_uri = models.CharField(max_length=2048)
    portion = models.CharField(max_length=2048, null=True)
    position = models.IntegerField()
    score = models.FloatField(null=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)

    def save(self, *args, **kwargs):
        self.score = exp(-0.1733 * (self.position - 1))
        super().save(*args, **kwargs)


class SearchFlynoteResult(models.Model):
    """A flynote result rendered as part of a tracked search.

    The result is deliberately independent of the document-search card UI so
    it can also record results shown on the legal topics page in future.
    """

    class Surface(models.TextChoices):
        DOCUMENT_SEARCH_CARD = "document_search_card", "Document search card"
        TOPICS_PAGE_BRANCH = "topics_page_branch", "Topics page branch"
        TOPICS_PAGE_MATCH = "topics_page_match", "Topics page matching topic"

    class Source(models.TextChoices):
        DIRECT_QUERY = "direct_query", "Direct query match"
        DOCUMENT_SUPPORT = "document_support", "Document-supported match"

    class SelectionReason(models.TextChoices):
        DIRECT_NAME_MATCH = "direct_name_match", "Direct name match"
        LEXICAL_DOCUMENT_SUPPORT = (
            "lexical_document_support",
            "Lexical document support",
        )
        STRONG_DOCUMENT_CONVERGENCE = (
            "strong_document_convergence",
            "Strong document convergence",
        )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    search_trace = models.ForeignKey(
        SearchTrace, on_delete=models.CASCADE, related_name="flynote_results"
    )
    flynote = models.ForeignKey(
        Flynote, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    # These fields preserve what was displayed if a topic is later renamed,
    # moved, merged, or removed from the active taxonomy.
    flynote_name = models.CharField(max_length=255)
    flynote_path_labels = models.JSONField()
    position = models.PositiveSmallIntegerField()
    surface = models.CharField(max_length=30, choices=Surface.choices)
    source = models.CharField(max_length=30, choices=Source.choices)
    selection_reason = models.CharField(max_length=40, choices=SelectionReason.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("position",)
        constraints = [
            models.UniqueConstraint(
                fields=("search_trace", "surface", "position"),
                name="unique_search_flynote_result_position",
            ),
            models.UniqueConstraint(
                fields=("search_trace", "surface", "flynote"),
                name="unique_search_flynote_result_flynote",
            ),
        ]


class SearchFlynoteClick(models.Model):
    """The first recorded click on a rendered flynote search result."""

    flynote_result = models.OneToOneField(
        SearchFlynoteResult, on_delete=models.CASCADE, related_name="click"
    )
    created_at = models.DateTimeField(auto_now_add=True)


class SearchEntityResult(models.Model):
    """An entity card rendered as part of a tracked document search."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    search_trace = models.ForeignKey(
        SearchTrace, on_delete=models.CASCADE, related_name="entity_results"
    )
    entity_type = models.CharField(max_length=30)
    entity_id = models.PositiveIntegerField()
    entity_label = models.CharField(max_length=255)
    entity_url = models.CharField(max_length=2048)
    match_type = models.CharField(max_length=30)
    confidence = models.FloatField()
    position = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("position",)
        constraints = [
            models.UniqueConstraint(
                fields=("search_trace", "position"),
                name="unique_search_entity_result_position",
            ),
            models.UniqueConstraint(
                fields=("search_trace", "entity_type", "entity_id"),
                name="unique_search_entity_result_entity",
            ),
        ]


class SearchEntityClick(models.Model):
    """The first recorded click on a rendered entity search result."""

    entity_result = models.OneToOneField(
        SearchEntityResult, on_delete=models.CASCADE, related_name="click"
    )
    created_at = models.DateTimeField(auto_now_add=True)


class SavedSearch(models.Model):
    q = models.CharField(max_length=4098, null=True, blank=True)
    a = models.CharField(max_length=4098, null=True, blank=True)
    filters = models.CharField(max_length=4098, null=True, blank=True)
    note = models.TextField(null=True, blank=True)
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="saved_searches"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    subscription_locked_at = models.DateTimeField(
        _("subscription locked at"), null=True, blank=True
    )
    subscription_lock_expires_at = models.DateTimeField(
        _("subscription lock expires at"), null=True, blank=True
    )

    # TODO: remove this field after back fill since we now use user following last alerted at
    last_alerted_at = models.DateTimeField(null=True, blank=True, auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                check=models.Q(q__isnull=False) | models.Q(a__isnull=False),
                name="at_least_one_field_not_null",
            )
        ]

    def __str__(self):
        s = self.pretty_query()
        f = self.pretty_filters()
        if f:
            s = f"{s} ({f})"
        return s

    @property
    def is_subscription_locked(self):
        return self.subscription_locked_at is not None

    def pretty_query(self):
        s = ""
        if self.a:
            a = json.loads(self.a)
            for query in a:
                condition = query["condition"] if "condition" in query else ""
                if query["fields"][0] == "all":
                    s += f"{condition} {query['text']} in any field "
                else:
                    s += f"{condition} {query['text']} in {query['fields']} "
        else:
            s = self.q

        return s.strip()

    def get_filters_dict(self):
        filters = dict(QueryDict(self.filters).lists())
        filters.pop("q", None)
        filters.pop("a", None)
        filters.pop("page", None)
        return filters

    def pretty_filters(self):
        # get_filters_dict().values() is a list of lists, join the values with commas
        return ", ".join(
            [
                ", ".join(values)
                for key, values in self.get_filters_dict().items()
                if key != "sort"
            ]
        )

    def can_save_more_folders(self):
        sub = Subscription.objects.active_for_user(self.user).first()
        if not sub:
            return False
        limit_reached, _ = sub.check_feature_limit("search_alert_limit")
        return not limit_reached

    def get_sorted_filters_string(self):
        return urlencode(sorted(self.get_filters_dict().items()), doseq=True)

    def clean(self):
        if not self.pk and not self.can_save_more_folders():
            raise ValidationError(_("Search alert limit reached"))

        # sort params alphabetically so that the lookup is consistent
        self.filters = self.get_sorted_filters_string()

    def get_absolute_url(self):
        filters = self.get_filters_dict()
        if self.a:
            filters["a"] = self.a
        else:
            filters["q"] = self.q
        return reverse("search:search") + "?" + urlencode(filters, doseq=True)

    def generate_advanced_search_query(self, criteria):
        a = ""

        for criterion in criteria:
            text = (
                f'"{criterion["text"]}"'
                if criterion.get("exact")
                else criterion.get("text", "")
            )

            if criterion.get("condition") == "AND":
                a += " & "
            elif criterion.get("condition") == "OR":
                a += " | "
            elif criterion.get("condition") == "NOT":
                a += " -"

            a += f"({text})"

        return a.strip()

    def generate_advanced_search_params(self, params):
        # Group criteria by fields
        fields = {}
        for criterion in json.loads(self.a):
            if criterion.get("text"):
                for field in criterion.get("fields", []):
                    fields.setdefault(field, []).append(criterion)

        # Set search params for each field
        for field, criteria in fields.items():
            params[f"search__{field}"] = self.generate_advanced_search_query(criteria)

    def find_new_hits(self):
        from peachjam_search.engine import SearchEngine
        from peachjam_search.forms import SearchForm
        from peachjam_search.serializers import SearchHit

        params = QueryDict("", mutable=True)
        for key, values in self.get_filters_dict().items():
            if isinstance(values, list):
                for value in values:
                    params.appendlist(key, value)  # Append multiple values
            else:
                params[key] = values

        if self.q:
            params["search"] = self.q
        else:
            self.generate_advanced_search_params(params)

        form = SearchForm(params)
        form.is_valid()
        query = replace(form.build_search_query(), page_size=20)
        engine = SearchEngine(query)
        es_response = engine.execute()

        # unpack the hits
        hits = SearchHit.from_es_hits(engine, es_response.hits)
        # fetch document data for hits from the database
        SearchHit.attach_documents(hits, fake_documents=False)
        # only keep those with a document
        hits = [h for h in hits if h.document]
        return hits


class SearchFeedback(models.Model):
    search_trace = models.ForeignKey(
        SearchTrace, on_delete=models.CASCADE, related_name="search_clicks"
    )
    feedback = models.CharField(_("feedback"), max_length=4096, null=False, blank=False)
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.CASCADE)
    name = models.CharField(_("name"), null=True, blank=True, max_length=1024)
    email = models.EmailField(
        null=True,
        blank=True,
        max_length=app_settings.EMAIL_MAX_LENGTH,
        verbose_name=_("email address"),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.created_at}"
