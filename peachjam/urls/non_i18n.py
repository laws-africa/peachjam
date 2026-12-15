from django.conf import settings
from django.conf.urls.static import static
from django.contrib.sitemaps import views as sitemap_views
from django.urls import include, path

from peachjam.models import Article, EntityProfile, UserProfile
from peachjam.sitemaps import sitemaps
from peachjam.views import HealthView, RobotsView
from peachjam.views.generic_views import CSRFTokenView
from peachjam.views.media import PublicImageView

# these urls do NOT get i18n language prefixes
urlpatterns = [
    path(
        "images/article/<int:pk>",
        PublicImageView.as_view(
            queryset=Article.objects.filter(published=True), field_name="image"
        ),
        name="article_image",
    ),
    path(
        "images/author/<int:pk>",
        PublicImageView.as_view(
            queryset=UserProfile.objects.filter(
                user__articles__published=True
            ).distinct(),
            field_name="photo",
        ),
        name="author_image",
    ),
    path(
        "images/entity/<int:pk>/profile",
        PublicImageView.as_view(model=EntityProfile, field_name="profile_photo"),
        name="entity_profile_image",
    ),
    path(
        "images/entity/<int:pk>/background",
        PublicImageView.as_view(model=EntityProfile, field_name="background_photo"),
        name="entity_background_image",
    ),
    path(
        "sitemap.xml",
        sitemap_views.index,
        {"sitemaps": sitemaps},
        name="sitemap_index",
    ),
    path(
        "sitemaps/<section>.xml",
        sitemap_views.sitemap,
        {"sitemaps": sitemaps},
        name="django.contrib.sitemaps.views.sitemap",
    ),
    path("", include("peachjam.urls.offline")),
    path("feeds/", include("peachjam.urls.feeds")),
    path("api/", include("peachjam_api.urls")),
    path("i18n/", include("peachjam.urls.lang")),
    path("_token", CSRFTokenView.as_view(), name="csrf_token"),
    # uptime probe for external monitors: uncached and outside the language prefix
    path("_health", HealthView.as_view(), name="health"),
    path(
        "robots.txt",
        RobotsView.as_view(
            template_name="peachjam/robots.txt", content_type="text/plain"
        ),
    ),
    # django-markdown-editor for admin area
    path("martor/", include("martor.urls")),
]

if settings.DEBUG:
    import debug_toolbar

    urlpatterns = (
        [
            path("__debug__/", include(debug_toolbar.urls)),
        ]
        + urlpatterns
        + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    )
