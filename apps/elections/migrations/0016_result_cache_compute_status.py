from django.db import migrations, models


def mark_stale_as_computing(apps, schema_editor):
    Cache = apps.get_model("elections", "ElectionResultCache")
    Cache.objects.filter(is_stale=True).update(status="computing")


class Migration(migrations.Migration):
    dependencies = [
        ("elections", "0015_rename_placeholder_email_domain"),
    ]

    operations = [
        migrations.AddField(
            model_name="electionresultcache",
            name="status",
            field=models.CharField(
                choices=[("ready", "gotowy"), ("computing", "obliczanie")],
                db_index=True,
                default="ready",
                max_length=16,
                verbose_name="status",
            ),
        ),
        migrations.AddField(
            model_name="electionresultcache",
            name="generation",
            field=models.PositiveIntegerField(default=0, verbose_name="generacja"),
        ),
        migrations.AddField(
            model_name="electionresultcache",
            name="computed_generation",
            field=models.PositiveIntegerField(
                default=0, verbose_name="wyliczona generacja"
            ),
        ),
        migrations.AddField(
            model_name="electionresultcache",
            name="claimed_generation",
            field=models.PositiveIntegerField(
                default=0, verbose_name="generacja w toku"
            ),
        ),
        migrations.AddField(
            model_name="electionresultcache",
            name="lock_token",
            field=models.CharField(
                blank=True, default="", max_length=64, verbose_name="blokada"
            ),
        ),
        migrations.AddField(
            model_name="electionresultcache",
            name="locked_at",
            field=models.DateTimeField(
                blank=True, null=True, verbose_name="blokada od"
            ),
        ),
        migrations.RunPython(mark_stale_as_computing, migrations.RunPython.noop),
    ]
