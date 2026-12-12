from datetime import datetime

from django.db import connection
from django.db.models import QuerySet

from apps.chat.models import ChatMessage


def message_page_ids(
    sessions: QuerySet, after: tuple[datetime, int] | None, settled_before: datetime, limit: int
) -> tuple[list[int], bool]:
    """Ids of the first ``limit`` messages after ``after`` in ``(updated_at, id)`` order across the chats of
    ``sessions``, and whether more follow.

    The page is built chat by chat, taking at most ``limit + 1`` rows from each, so the cost depends on the
    team's chats and not on the size of the message table.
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
    with connection.cursor() as cursor:
        cursor.execute(sql, [*chats_params, settled_before, *after_params, limit + 1, limit + 1])
        ids = [row[0] for row in cursor.fetchall()]
    return ids[:limit], len(ids) > limit
