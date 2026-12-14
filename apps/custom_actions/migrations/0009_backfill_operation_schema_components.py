import json

from django.db import migrations


def backfill_components(apps, schema_editor):
    """Versioned operations snapshot a standalone spec that, before 0009, dropped `components`.

    A `$ref` nested inside a resolved schema still pointed into it, so the tool could not be built.
    Copy `components` from the custom action's spec into those snapshots.
    """
    CustomActionOperation = apps.get_model("custom_actions", "CustomActionOperation")
    operations = CustomActionOperation.objects.filter(working_version__isnull=False).select_related("custom_action")
    for operation in operations.iterator(chunk_size=500):
        schema = operation._operation_schema
        if not schema or "components" in schema or "$ref" not in json.dumps(schema):
            continue
        components = (operation.custom_action.api_schema or {}).get("components")
        if not components:
            continue
        schema["components"] = components
        operation._operation_schema = schema
        operation.save(update_fields=["_operation_schema"])


class Migration(migrations.Migration):
    dependencies = [
        ("custom_actions", "0008_drop_operation_assistant_column"),
    ]

    operations = [
        migrations.RunPython(backfill_components, migrations.RunPython.noop, elidable=True),
    ]
