from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("elections", "0016_result_cache_compute_status"),
    ]

    operations = [
        migrations.AddField(
            model_name="electionresultcache",
            name="live_state",
            field=models.JSONField(blank=True, default=dict, verbose_name="żywa macierz"),
        ),
        migrations.AddField(
            model_name="electionresultcache",
            name="snapshot_state",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text="Kopia macierzy, na której właśnie liczone są ścieżki Schulzego.",
                verbose_name="macierz do ścieżek",
            ),
        ),
        migrations.AlterField(
            model_name="electionresultcache",
            name="generation",
            field=models.PositiveIntegerField(default=0, verbose_name="generacja macierzy"),
        ),
        migrations.AlterField(
            model_name="electionresultcache",
            name="computed_generation",
            field=models.PositiveIntegerField(
                default=0, verbose_name="generacja policzonych ścieżek"
            ),
        ),
        migrations.AlterField(
            model_name="electionresultcache",
            name="claimed_generation",
            field=models.PositiveIntegerField(
                default=0, verbose_name="generacja liczonych ścieżek"
            ),
        ),
        migrations.CreateModel(
            name="ResultMatrixDelta",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "old_ranking",
                    models.JSONField(
                        blank=True, null=True, verbose_name="poprzedni ranking"
                    ),
                ),
                (
                    "new_ranking",
                    models.JSONField(blank=True, null=True, verbose_name="nowy ranking"),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "district",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="matrix_deltas",
                        to="elections.electoraldistrict",
                        verbose_name="okręg",
                    ),
                ),
            ],
            options={
                "verbose_name": "zmiana macierzy",
                "verbose_name_plural": "zmiany macierzy",
                "ordering": ["id"],
            },
        ),
    ]
