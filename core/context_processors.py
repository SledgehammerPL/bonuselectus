"""Brand shown in templates (Bonus Electus / bonuselectus.org)."""

from django.conf import settings


def _voters_word(count: int) -> str:
    if count == 1:
        return "głosujący"
    return "głosujących"


def site(request):
    from elections.services.results import voters_who_voted_count

    name = settings.SITE_NAME
    lead, _, emph = name.partition(" ")
    voted = voters_who_voted_count()
    return {
        "SITE_NAME": name,
        "SITE_NAME_LEAD": lead,
        "SITE_NAME_EMPH": emph or lead,
        "SITE_DOMAIN": settings.SITE_DOMAIN,
        "canonical_url": f"https://{settings.SITE_DOMAIN}{request.path}",
        "GOOGLE_LOGIN_ENABLED": bool(
            settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET
        ),
        "VOTERS_WHO_VOTED": voted,
        "VOTERS_WHO_VOTED_WORD": _voters_word(voted),
    }
