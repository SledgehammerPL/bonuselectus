"""Utrzymuje django.contrib.sites zgodnie z SITE_DOMAIN / SITE_NAME."""

from __future__ import annotations


def sync_site(*, using: str | None = None) -> None:
    from django.conf import settings
    from django.contrib.sites.models import Site

    manager = Site.objects if using is None else Site.objects.using(using)
    manager.update_or_create(
        pk=settings.SITE_ID,
        defaults={
            "domain": settings.SITE_DOMAIN,
            "name": settings.SITE_NAME,
        },
    )


def sync_site_on_migrate(sender, using: str, **kwargs) -> None:
    from django.db.utils import OperationalError, ProgrammingError

    app_name = getattr(sender, "name", "")
    if app_name not in {"django.contrib.sites", "users"}:
        return
    try:
        sync_site(using=using)
    except (OperationalError, ProgrammingError):
        return
