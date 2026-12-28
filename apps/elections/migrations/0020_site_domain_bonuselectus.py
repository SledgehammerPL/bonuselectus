from django.db import migrations


def set_site_domain(apps, schema_editor):
    Site = apps.get_model("sites", "Site")
    Site.objects.using(schema_editor.connection.alias).update_or_create(
        pk=1,
        defaults={"domain": "bonuselectus.org", "name": "Bonus Electus"},
    )


def restore_example_site(apps, schema_editor):
    Site = apps.get_model("sites", "Site")
    Site.objects.using(schema_editor.connection.alias).filter(pk=1).update(
        domain="example.com",
        name="example.com",
    )


class Migration(migrations.Migration):
    dependencies = [
        ("elections", "0019_candidacy_block"),
        ("sites", "0002_alter_domain_unique"),
    ]

    operations = [
        migrations.RunPython(set_site_domain, restore_example_site),
    ]
