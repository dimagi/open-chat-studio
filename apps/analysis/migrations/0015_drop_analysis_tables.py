from django.db import migrations

APP_LABEL = "analysis"


def delete_content_types_and_permissions(apps, schema_editor):
    content_type_model = apps.get_model("contenttypes", "ContentType")
    permission_model = apps.get_model("auth", "Permission")

    content_type_ids = list(content_type_model.objects.filter(app_label=APP_LABEL).values_list("id", flat=True))
    if not content_type_ids:
        return

    permission_model.objects.filter(content_type_id__in=content_type_ids).delete()
    content_type_model.objects.filter(id__in=content_type_ids).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("analysis", "0014_transcriptanalysis_translation_language_and_more"),
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]

    operations = [
        migrations.DeleteModel(name="AnalysisQuery"),
        migrations.DeleteModel(name="TranscriptAnalysis"),
        migrations.RunPython(delete_content_types_and_permissions, migrations.RunPython.noop),
    ]
