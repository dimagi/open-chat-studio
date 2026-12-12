from django.db import migrations


def clear_auth_provider(apps, schema_editor):
    DocumentSource = apps.get_model("documents", "DocumentSource")
    DocumentSource.objects.filter(is_archived=True, auth_provider__isnull=False).update(auth_provider=None)


class Migration(migrations.Migration):
    dependencies = [
        ("documents", "0022_alter_documentsource_source_type"),
    ]

    operations = [
        migrations.RunPython(clear_auth_provider, migrations.RunPython.noop, elidable=True),
    ]
