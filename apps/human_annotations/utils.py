SKIPPED_ITEMS_SESSION_KEY = "annotation_skipped_items"


def forget_skipped_items(request, queue):
    """Clear the user's skip list for `queue`."""
    skipped = dict(request.session.get(SKIPPED_ITEMS_SESSION_KEY, {}))
    skipped.pop(str(queue.pk), None)
    request.session[SKIPPED_ITEMS_SESSION_KEY] = skipped
