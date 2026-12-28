from django.apps import AppConfig


class UsersConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "users"
    verbose_name = "Użytkownicy"

    def ready(self) -> None:
        from django.db.models.signals import post_migrate

        from core.sites import sync_site_on_migrate

        post_migrate.connect(sync_site_on_migrate, dispatch_uid="core.sync_site")
