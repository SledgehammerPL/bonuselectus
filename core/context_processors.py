"""Brand shown in templates (Bonus Electus / bonuselectus.org)."""

from django.conf import settings


def site(request):
    name = settings.SITE_NAME
    lead, _, emph = name.partition(" ")
    return {
        "SITE_NAME": name,
        "SITE_NAME_LEAD": lead,
        "SITE_NAME_EMPH": emph or lead,
        "SITE_MARK": settings.SITE_MARK,
        "SITE_DOMAIN": settings.SITE_DOMAIN,
        "GOOGLE_LOGIN_ENABLED": bool(
            settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET
        ),
    }
