from datetime import datetime

from django.db.models import QuerySet
from django.db.models.expressions import RawSQL

from apps.chat.models import ChatMessage


def message_page(
    sessions: QuerySet, after: tuple[datetime, int] | None, settled_before: datetime, size: int
) -> QuerySet:
    """The first ``size`` messages after ``after`` in ``(updated_at, id)`` order across the chats of ``sessions``.

    The page is built chat by chat. ``chatmessage_chat_updated_idx`` lets each chat seek to the cursor and read at
    most ``size`` rows, so the cost depends on the team's chats and not on how many messages they hold.
    """
    chats_sql, chats_params = sessions.order_by().values("chat_id").query.sql_with_params()
    after_sql, after_params = "", []
    if after:
        after_sql, after_params = "AND (message.updated_at, message.id) > (%s, %s)", list(after)
    sql = f"""
        SELECT head.id FROM ({chats_sql}) AS chat (id)
        CROSS JOIN LATERAL (
            SELECT message.id, message.updated_at FROM {ChatMessage._meta.db_table} AS message
            WHERE message.chat_id = chat.id AND message.updated_at <= %s {after_sql}
            ORDER BY message.updated_at, message.id
            LIMIT %s
        ) AS head
        ORDER BY head.updated_at, head.id
        LIMIT %s
    """
    params = [*chats_params, settled_before, *after_params, size, size]
    return ChatMessage.objects.filter(id__in=RawSQL(sql, params)).order_by("updated_at", "id")
