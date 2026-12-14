from django.contrib import messages
from django.contrib.auth.mixins import PermissionRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views import View

from apps.teams.mixins import LoginAndTeamRequiredMixin

from ..breadcrumbs import queues_crumbs
from ..forms import build_annotation_form
from ..models import (
    Annotation,
    AnnotationItem,
    AnnotationItemStatus,
    AnnotationQueue,
    AnnotationStatus,
)

SKIPPED_ITEMS_SESSION_KEY = "annotation_skipped_items"


def _get_next_item(queue, user, exclude_ids=()):
    """Get the next item for this user to annotate: oldest pending/in-progress not already reviewed by user."""
    already_annotated = Annotation.objects.filter(
        item__queue=queue,
        reviewer=user,
    ).values_list("item_id", flat=True)

    qs = (
        AnnotationItem.objects.filter(
            queue=queue,
            status__in=[AnnotationItemStatus.PENDING, AnnotationItemStatus.IN_PROGRESS],
        )
        .exclude(id__in=already_annotated)
        .select_related("session__chat", "session__participant", "session__experiment", "message")
        .order_by("created_at")
    )
    if exclude_ids:
        qs = qs.exclude(id__in=exclude_ids)
    return qs.first()


def _get_progress_for_user(queue, user):
    """Get progress info for the current annotator."""
    total = queue.items.count()
    reviewed_by_user = Annotation.objects.filter(item__queue=queue, reviewer=user).count()
    return {"total": total, "reviewed": reviewed_by_user}


def _get_item_display_content(item):
    """Build display content dict for the annotation UI."""
    if item.session_id:
        chat_messages = item.session.chat.messages.order_by("created_at").values_list(
            "message_type",
            "content",
            "created_at",
        )
        session = item.session
        return {
            "type": "session",
            "session_url": session.get_absolute_url(),
            "messages": [
                {"role": role, "content": content, "created_at": created_at}
                for role, content, created_at in chat_messages
            ],
            "participant": session.participant.identifier,
            "participant_data": session.participant_data_from_experiment,
            "session_state": session.state,
        }
    elif item.message_id:
        msg = item.message
        return {
            "type": "message",
            "role": msg.message_type,
            "content": msg.content,
        }
    else:
        raise ValueError(f"AnnotationItem {item.id} has no linked session or message")


def _check_assignee_access(queue, user):
    """Return True if user is allowed to annotate in this queue."""
    if not queue.assignees.exists():
        return True
    return queue.assignees.filter(id=user.id).exists()


def _build_annotations_context(item, user, queue):
    """Build the annotations list for display on the annotate page."""
    schema_fields = queue.ordered_field_names()
    return [
        {
            "annotation_id": ann.id,
            "reviewer": ann.reviewer,
            "created_at": ann.created_at,
            "fields": [(name, ann.data.get(name, "")) for name in schema_fields],
            "can_edit": ann.reviewer_id == user.id,
            "is_authoritative": ann.is_authoritative,
            "authoritative_set_by": ann.authoritative_set_by,
            "authoritative_set_at": ann.authoritative_set_at,
        }
        for ann in item.annotations.filter(status=AnnotationStatus.SUBMITTED)
        .select_related("reviewer", "authoritative_set_by")
        .order_by("created_at")
    ]


def _annotate_crumbs(team_slug, queue):
    return [*queues_crumbs(team_slug, queue), (_("Annotate"), None)]


class AnnotateQueue(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "human_annotations.add_annotation"

    def get(self, request, team_slug: str, pk: int):
        queue = get_object_or_404(AnnotationQueue, id=pk, team=request.team)
        if not _check_assignee_access(queue, request.user):
            messages.error(request, "You are not assigned to this queue.")
            return redirect("human_annotations:queue_detail", team_slug=team_slug, pk=pk)
        item = self._get_next_item_after_skips(queue)

        if item is None:
            messages.info(request, "No more items to annotate in this queue.")
            return redirect("human_annotations:queue_detail", team_slug=team_slug, pk=pk)

        FormClass = build_annotation_form(queue)
        form = FormClass()
        progress = _get_progress_for_user(queue, request.user)
        item_content = _get_item_display_content(item)

        return render(
            request,
            "human_annotations/annotate.html",
            {
                "queue": queue,
                "item": item,
                "form": form,
                "can_annotate": True,
                "progress": progress,
                "item_content": item_content,
                "active_tab": "annotation_queues",
                "breadcrumbs": _annotate_crumbs(request.team.slug, queue),
            },
        )

    def _get_next_item_after_skips(self, queue):
        """Get the next item, serving items the user skipped only after every other item.

        Once only skipped items remain, the skip list is cleared and the user goes round them again,
        starting with the oldest one that was not skipped just now.
        """
        skipped_ids = self._get_skipped_item_ids(queue)
        skip_param = self.request.GET.get("skip")
        just_skipped_id = self._parse_item_id(skip_param)
        if just_skipped_id is not None and just_skipped_id not in skipped_ids:
            skipped_ids.append(just_skipped_id)

        user = self.request.user
        item = _get_next_item(queue, user, exclude_ids=skipped_ids)
        if item is None and skipped_ids:
            skipped_ids = []

            exclude_ids = []
            if just_skipped_id is not None:
                exclude_ids = [just_skipped_id]
            item = _get_next_item(queue, user, exclude_ids=exclude_ids)

            if item is None:
                # Only the item just skipped is left, so show it again
                item = _get_next_item(queue, user)

            if item is not None:
                messages.info(self.request, "You've reached the end of the queue. Showing the items you skipped.")

        self._store_skipped_item_ids(queue, skipped_ids)
        return item

    def _get_skipped_item_ids(self, queue) -> list[int]:
        """The IDs of the items this user has skipped in `queue` since they last went round the queue."""
        skipped_by_queue = self.request.session.get(SKIPPED_ITEMS_SESSION_KEY, {})
        queue_key = str(queue.pk)
        skipped_ids = skipped_by_queue.get(queue_key, [])
        return list(skipped_ids)

    def _store_skipped_item_ids(self, queue, item_ids: list[int]) -> None:
        skipped = dict(self.request.session.get(SKIPPED_ITEMS_SESSION_KEY, {}))
        if item_ids:
            skipped[str(queue.pk)] = item_ids
        else:
            skipped.pop(str(queue.pk), None)
        self.request.session[SKIPPED_ITEMS_SESSION_KEY] = skipped

    @staticmethod
    def _parse_item_id(value) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None


class AnnotateItem(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    """Show annotation form for a specific item (accessed from the items table)."""

    permission_required = "human_annotations.add_annotation"

    def get(self, request, team_slug: str, pk: int, item_pk: int):
        queue = get_object_or_404(AnnotationQueue, id=pk, team=request.team)
        item = get_object_or_404(
            AnnotationItem.objects.select_related(
                "session__chat", "session__participant", "session__experiment", "message"
            ),
            id=item_pk,
            queue=queue,
        )

        can_annotate = _check_assignee_access(queue, request.user)
        already_annotated = Annotation.objects.filter(item=item, reviewer=request.user).exists()
        if already_annotated:
            can_annotate = False

        form = None
        annotations = []
        if can_annotate:
            FormClass = build_annotation_form(queue)
            form = FormClass()
        else:
            annotations = _build_annotations_context(item, request.user, queue)

        progress = _get_progress_for_user(queue, request.user)
        item_content = _get_item_display_content(item)

        return render(
            request,
            "human_annotations/annotate.html",
            {
                "queue": queue,
                "item": item,
                "form": form,
                "can_annotate": can_annotate,
                "annotations": annotations,
                "progress": progress,
                "item_content": item_content,
                "active_tab": "annotation_queues",
                "breadcrumbs": _annotate_crumbs(request.team.slug, queue),
            },
        )


class SubmitAnnotation(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "human_annotations.add_annotation"

    def post(self, request, team_slug: str, pk: int, item_pk: int):
        queue = get_object_or_404(AnnotationQueue, id=pk, team=request.team)
        if not _check_assignee_access(queue, request.user):
            messages.error(request, "You are not assigned to this queue.")
            return redirect("human_annotations:queue_detail", team_slug=team_slug, pk=pk)
        item = get_object_or_404(AnnotationItem, id=item_pk, queue=queue)

        if Annotation.objects.filter(item=item, reviewer=request.user).exists():
            messages.warning(request, "You've already annotated this item.")
            return redirect("human_annotations:annotate_queue", team_slug=team_slug, pk=pk)

        FormClass = build_annotation_form(queue)
        form = FormClass(request.POST)

        if form.is_valid():
            data = {k: v for k, v in form.cleaned_data.items() if v is not None and v != ""}
            try:
                Annotation.objects.create(
                    item=item,
                    team=request.team,
                    reviewer=request.user,
                    data=data,
                    status=AnnotationStatus.SUBMITTED,
                )
                messages.success(request, "Annotation submitted.")
            except IntegrityError:
                messages.warning(request, "You've already annotated this item.")
        else:
            messages.error(request, "Invalid annotation data. Please check the form.")
            item_content = _get_item_display_content(item)
            progress = _get_progress_for_user(queue, request.user)
            return render(
                request,
                "human_annotations/annotate.html",
                {
                    "queue": queue,
                    "item": item,
                    "form": form,
                    "can_annotate": True,
                    "progress": progress,
                    "item_content": item_content,
                    "active_tab": "annotation_queues",
                    "breadcrumbs": _annotate_crumbs(request.team.slug, queue),
                },
            )

        return redirect("human_annotations:annotate_queue", team_slug=team_slug, pk=pk)


class EditAnnotation(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    """Allow the original reviewer to edit their submitted annotation."""

    permission_required = "human_annotations.add_annotation"

    def _get_annotation(self, request, pk, item_pk, annotation_pk):
        annotation = get_object_or_404(
            Annotation.objects.select_related("item__queue"),
            id=annotation_pk,
            item_id=item_pk,
            item__queue_id=pk,
            item__queue__team=request.team,
        )
        if annotation.reviewer_id != request.user.id:
            raise PermissionDenied("You can only edit your own annotations.")
        return annotation.item.queue, annotation.item, annotation

    def get(self, request, team_slug: str, pk: int, item_pk: int, annotation_pk: int):
        queue, item, annotation = self._get_annotation(request, pk, item_pk, annotation_pk)
        FormClass = build_annotation_form(queue)
        form = FormClass(initial=annotation.data)
        item_content = _get_item_display_content(item)
        progress = _get_progress_for_user(queue, request.user)
        return render(
            request,
            "human_annotations/annotate.html",
            {
                "queue": queue,
                "item": item,
                "form": form,
                "can_annotate": True,
                "is_edit": True,
                "annotation": annotation,
                "progress": progress,
                "item_content": item_content,
                "active_tab": "annotation_queues",
                "breadcrumbs": _annotate_crumbs(request.team.slug, queue),
            },
        )

    def post(self, request, team_slug: str, pk: int, item_pk: int, annotation_pk: int):
        queue, item, annotation = self._get_annotation(request, pk, item_pk, annotation_pk)
        FormClass = build_annotation_form(queue)
        form = FormClass(request.POST)
        if form.is_valid():
            data = {k: v for k, v in form.cleaned_data.items() if v is not None and v != ""}
            annotation.data = data
            annotation.save(update_fields=["data", "updated_at"])
            annotation.recompute_queue_aggregates(queue)
            messages.success(request, "Annotation updated.")
            return redirect("human_annotations:annotate_item", team_slug=team_slug, pk=pk, item_pk=item_pk)

        messages.error(request, "Invalid annotation data. Please check the form.")
        item_content = _get_item_display_content(item)
        progress = _get_progress_for_user(queue, request.user)
        return render(
            request,
            "human_annotations/annotate.html",
            {
                "queue": queue,
                "item": item,
                "form": form,
                "can_annotate": True,
                "is_edit": True,
                "annotation": annotation,
                "progress": progress,
                "item_content": item_content,
                "active_tab": "annotation_queues",
                "breadcrumbs": _annotate_crumbs(request.team.slug, queue),
            },
        )


class FlagItem(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "human_annotations.change_annotationitem"

    def post(self, request, team_slug: str, pk: int, item_pk: int):
        queue = get_object_or_404(AnnotationQueue, id=pk, team=request.team)
        with transaction.atomic():
            item = AnnotationItem.objects.select_for_update().get(id=item_pk, queue=queue)
            item.status = AnnotationItemStatus.FLAGGED
            item.flags.append(
                {
                    "user": request.user.get_display_name(),
                    "user_id": request.user.id,
                    "reason": request.POST.get("flag_reason", ""),
                    "timestamp": timezone.now().isoformat(),
                }
            )
            item.save(update_fields=["status", "flags"])
        messages.info(request, "Item flagged for review.")
        redirect_url = redirect("human_annotations:annotate_queue", team_slug=team_slug, pk=pk)
        if request.headers.get("HX-Request"):
            response = HttpResponse(status=204)
            response["HX-Redirect"] = redirect_url.url
            return response
        return redirect_url


class UnflagItem(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "human_annotations.change_annotationitem"

    def post(self, request, team_slug: str, pk: int, item_pk: int):
        queue = get_object_or_404(AnnotationQueue, id=pk, team=request.team)
        with transaction.atomic():
            item = AnnotationItem.objects.select_for_update().get(id=item_pk, queue=queue)
            item.flags = []
            item.status = AnnotationItemStatus.PENDING  # Reset from FLAGGED so update_status recalculates
            item.update_status(save=False)
            item.save(update_fields=["flags", "status"])
        messages.info(request, "Item unflagged.")
        redirect_url = redirect("human_annotations:queue_detail", team_slug=team_slug, pk=pk)
        if request.headers.get("HX-Request"):
            response = HttpResponse(status=204)
            response["HX-Redirect"] = redirect_url.url
            return response
        return redirect_url


class SetAuthoritative(LoginAndTeamRequiredMixin, View):
    """Queue-admin endpoint to mark/unmark an annotation as authoritative.

    Enforces at-most-one-per-item at the application layer too (clears the flag
    on any sibling annotation before setting) so we never trip the partial unique constraint.
    """

    def post(self, request, team_slug: str, pk: int, item_pk: int, annotation_pk: int):
        annotation = get_object_or_404(
            Annotation.objects.select_related("item__queue"),
            id=annotation_pk,
            item_id=item_pk,
            item__queue_id=pk,
            item__queue__team=request.team,
            status=AnnotationStatus.SUBMITTED,
        )
        queue = annotation.item.queue
        value = request.POST.get("value", "false").lower() == "true"

        with transaction.atomic():
            item = AnnotationItem.objects.select_for_update().get(pk=item_pk)
            if value:
                Annotation.objects.filter(item=item, is_authoritative=True).exclude(pk=annotation.pk).update(
                    is_authoritative=False,
                    authoritative_set_by=None,
                    authoritative_set_at=None,
                )
                annotation.is_authoritative = True
                annotation.authoritative_set_by = request.user
                annotation.authoritative_set_at = timezone.now()
            else:
                annotation.is_authoritative = False
                annotation.authoritative_set_by = None
                annotation.authoritative_set_at = None
            annotation.save(
                update_fields=["is_authoritative", "authoritative_set_by", "authoritative_set_at", "updated_at"]
            )
            item.update_status()

        annotation.recompute_queue_aggregates(queue)

        item.refresh_from_db()
        annotations = _build_annotations_context(item, request.user, queue)
        return render(
            request,
            "human_annotations/partials/annotation_list.html",
            {"queue": queue, "item": item, "annotations": annotations},
        )
