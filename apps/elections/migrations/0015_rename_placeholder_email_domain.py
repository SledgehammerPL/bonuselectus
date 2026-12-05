from django.db import migrations


def rename_domains(apps, schema_editor):
    schema_editor.execute(
        """
        UPDATE auth_user
        SET email = replace(email, '@selectio.local', '@bonuselectus.local')
        WHERE email LIKE '%%@selectio.local'
        """
    )
    schema_editor.execute(
        """
        UPDATE auth_user
        SET email = replace(email, '@selectio.test', '@bonuselectus.test')
        WHERE email LIKE '%%@selectio.test'
        """
    )


def restore_domains(apps, schema_editor):
    schema_editor.execute(
        """
        UPDATE auth_user
        SET email = replace(email, '@bonuselectus.local', '@selectio.local')
        WHERE email LIKE '%%@bonuselectus.local'
        """
    )
    schema_editor.execute(
        """
        UPDATE auth_user
        SET email = replace(email, '@bonuselectus.test', '@selectio.test')
        WHERE email LIKE '%%@bonuselectus.test'
        """
    )


class Migration(migrations.Migration):
    dependencies = [
        ("elections", "0014_voterprofile_approval"),
    ]

    operations = [
        migrations.RunPython(rename_domains, restore_domains),
    ]
