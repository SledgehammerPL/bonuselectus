from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from core.seo import robots_txt, sitemap_xml
from elections.views import manifest

admin.site.site_header = settings.SITE_NAME
admin.site.site_title = settings.SITE_NAME
admin.site.index_title = "Administracja"


urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/", include("allauth.urls")),
    path("robots.txt", robots_txt, name="robots_txt"),
    path("sitemap.xml", sitemap_xml, name="sitemap_xml"),
    path("", manifest, name="home"),
    path("", include("elections.urls")),
    path("", include("users.urls")),
]
