"""Kanoniczny host i HTTPS — jeden publiczny origin dla Google."""

from django.conf import settings
from django.http import HttpResponsePermanentRedirect


class CanonicalHostMiddleware:
    """
    301 na https://SITE_DOMAIN, gdy żądanie trafia na www albo HTTP.

    W DEBUG nic nie robi, żeby lokalny runserver został na http://127.0.0.1.
    Hosty spoza SITE_DOMAIN / www.SITE_DOMAIN (testserver, localhost) są pomijane.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if settings.DEBUG:
            return self.get_response(request)

        canonical = settings.SITE_DOMAIN.lower()
        host = request.get_host().split(":")[0].lower()
        aliases = {canonical, f"www.{canonical}"}
        if host not in aliases:
            return self.get_response(request)

        if host != canonical or not request.is_secure():
            return HttpResponsePermanentRedirect(
                f"https://{canonical}{request.get_full_path()}"
            )
        return self.get_response(request)
