"""Publiczne robots.txt i sitemap.xml."""

from xml.sax.saxutils import escape

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.urls import reverse


def robots_txt(request: HttpRequest) -> HttpResponse:
    sitemap = f"https://{settings.SITE_DOMAIN}/sitemap.xml"
    body = "\n".join(
        [
            "User-agent: *",
            "Allow: /",
            "Disallow: /admin/",
            "Disallow: /accounts/",
            "Disallow: /dashboard/",
            "Disallow: /vote/",
            "Disallow: /settings/",
            "Disallow: /password-reset/",
            f"Sitemap: {sitemap}",
            "",
        ]
    )
    return HttpResponse(body, content_type="text/plain; charset=utf-8")


def sitemap_xml(request: HttpRequest) -> HttpResponse:
    origin = f"https://{settings.SITE_DOMAIN}"
    urls = [f"{origin}{reverse('home')}"]
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for loc in urls:
        parts.append(f"  <url><loc>{escape(loc)}</loc></url>")
    parts.append("</urlset>")
    parts.append("")
    return HttpResponse("\n".join(parts), content_type="application/xml; charset=utf-8")
