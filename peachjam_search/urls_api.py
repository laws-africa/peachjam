from django.urls import path

from . import views

urlpatterns = [
    # public-facing API
    path("portions", views.PortionSearchView.as_view(), name="api_portion_search"),
    path(
        "knowledge-bases/<slug:code>/retrieve",
        views.KnowledgeBaseSearchView.as_view(),
        name="api_knowledge_base_retrieve",
    ),
]
