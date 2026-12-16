from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("chat", "0033_fold_message_attachment_ids"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="chatmessage",
            index=models.Index(fields=["chat", "updated_at", "id"], name="chatmessage_chat_updated_idx"),
        ),
    ]
