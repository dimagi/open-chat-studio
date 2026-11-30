from collections import Counter
from collections.abc import Generator
from functools import reduce
from operator import or_
from typing import Any

from django.conf import settings
from django.contrib.admin.utils import NestedObjects
from django.core.mail import send_mail
from django.db import models, router, transaction
from django.db.models import Expression, Q
from django.db.models.deletion import get_candidate_relations_to_delete
from django.template.loader import render_to_string
from django.utils.translation import gettext_lazy as _
from field_audit import field_audit
from field_audit.field_audit import get_audited_models


def delete_object_with_auditing_of_related_objects(obj):
    """Deletes the given object and its related objects, auditing the deletion of each object.

    Args:
        obj: The object to delete.
    """

    from field_audit.models import (  # noqa: PLC0415 - init-order: apps.py loads before app registry is ready
        AuditAction,
        AuditingManager,
    )

    collector = NestedObjects(using="default")
    collector.collect([obj])

    models_to_delete = set(collector.data)

    updates_not_part_of_delete = {}
    if collector.field_updates:
        for (field, value), instances_list in collector.field_updates.items():
            model = field.model
            if model in models_to_delete or model._meta.auto_created or model not in get_audited_models():
                continue
            updates_not_part_of_delete[(field, value)] = instances_list

    counter = Counter()
    with transaction.atomic():
        _perform_updates_for_delete(updates_not_part_of_delete)

        for model in _deletion_order(collector.data):
            if model._meta.auto_created:
                continue

            instances = collector.data[model]
            audit_kwargs = {}
            if model in get_audited_models() and isinstance(model._default_manager, AuditingManager):
                audit_kwargs["audit_action"] = AuditAction.AUDIT

            _, stats = model.objects.filter(pk__in=[instance.pk for instance in instances]).delete(**audit_kwargs)
            counter.update(stats)
    return dict(counter)


def _deletion_order(collector_data):
    """Order the collected models so each is safe to delete before the next.

    Reversing ``collector_data`` already respects CASCADE relations, so that is our starting point.
    On top of it we honour PROTECT (and RESTRICT, same effect here) foreign keys: a model that
    PROTECT-references another collected model must be deleted first, otherwise deleting the
    referenced model raises ``ProtectedError``.

    CASCADE foreign keys impose the same referencer-first ordering: deleting the referenced model
    first would cascade-delete the referencer's rows outside its own audited delete. The base order
    already satisfies this, but it is added as an explicit constraint so PROTECT-driven reordering
    cannot violate it.
    """
    base_order = list(reversed(collector_data))

    # on_delete behaviors that require the referencing model's rows to be gone first
    ordering_on_delete = (models.PROTECT, models.RESTRICT, models.CASCADE)

    # must_follow[target] = models that must be deleted before `target`
    must_follow = {model: set() for model in base_order}
    for model in base_order:
        for field in model._meta.concrete_fields:
            if not isinstance(field, models.ForeignKey):
                continue
            if field.remote_field.on_delete not in ordering_on_delete:
                continue
            target = field.related_model
            if target is not model and target in must_follow:
                must_follow[target].add(model)

    # Repeatedly pick the first model in `remaining` whose blockers have all been handled.
    # Since `remaining` is in base order, models keep their original position unless a
    # constraint forces them to wait.
    ordered = []
    done = set()
    remaining = list(base_order)
    while remaining:
        model = next((m for m in remaining if must_follow[m] <= done), None)
        if model is None:
            # A constraint cycle; fall back to base order for what's left.
            ordered.extend(remaining)
            break
        ordered.append(model)
        done.add(model)
        remaining.remove(model)
    return ordered


def _perform_updates_for_delete(updates_not_part_of_delete):
    """Copied from django.db.models.deletion.Collector.delete()
    to perform updates for objects that are not getting deleted but are affected by the delete operation.
    e.g. cascading updates to related objects that are not being deleted."""

    for (field, value), instances_list in updates_not_part_of_delete.items():
        updates = []
        objs = []
        for instances in instances_list:
            if isinstance(instances, models.QuerySet) and instances._result_cache is None:
                updates.append(instances)
            else:
                objs.extend(instances)
        if updates:
            combined_updates = reduce(or_, updates)
            _queryset_update_with_auditing(combined_updates, **{field.name: value})
        if objs:
            from field_audit.models import AuditAction  # noqa: PLC0415 - init-order: loads before app registry

            model = objs[0].__class__
            objects_filter = model.objects.filter(list({obj.pk for obj in objs}))
            objects_filter.update(**{field.name: value}, audit_action=AuditAction.AUDIT)


def _queryset_update_with_auditing(queryset, **kw):
    """
    Copied from `field_audit.models.AuditingQuerySet.update` so that it can be called with querysets
    that are not AuditingQuerySets.
    """
    from field_audit import get_audit_service  # noqa: PLC0415 - init-order: apps.py loads before app registry is ready
    from field_audit.models import AuditEvent  # noqa: PLC0415 - init-order: apps.py loads before app registry is ready

    audit_service = get_audit_service()
    fields_to_update = set(kw.keys())
    audited_fields = set(audit_service.get_field_names(queryset.model))
    fields_to_audit = fields_to_update & audited_fields
    if not fields_to_audit:
        # no audited fields are changing
        return queryset.update(**kw)

    new_values = {field: kw[field] for field in fields_to_audit}
    uses_expressions = any([isinstance(val, Expression) for val in new_values.values()])

    old_values = {}
    values_to_fetch = fields_to_update | {"pk"}
    for value in queryset.values(*values_to_fetch):
        pk = value.pop("pk")
        old_values[pk] = value

    with transaction.atomic(using=queryset.db):
        rows = queryset.update(**kw)
        if uses_expressions:
            # fetch updated values to ensure audit event deltas are accurate
            # after update is performed with expressions
            new_values = {}
            for value in queryset.values(*values_to_fetch):
                pk = value.pop("pk")
                new_values[pk] = value
        else:
            new_values = {pk: new_values for pk in old_values}

        # create and write the audit events _after_ the update succeeds
        request = field_audit.request.get()
        audit_events = []
        for pk, old_values_for_pk in old_values.items():
            audit_event = audit_service.make_audit_event_from_values(
                old_values_for_pk, new_values[pk], pk, queryset.model, request
            )
            if audit_event:
                audit_events.append(audit_event)
        if audit_events:
            AuditEvent.objects.bulk_create(audit_events)
        return rows


def get_related_m2m_objects(objs, exclude: list | None = None) -> dict[Any, list[Any]]:
    """Returns a set of objects related to the given objects through many-to-many relationships.

    Args:
        objs (list): A list of objects to find related objects for.
        exclude (list): A list of objects to exclude from the result.
    """
    related_mapping = {}
    try:
        obj = objs[0]
    except IndexError:
        return related_mapping

    using = router.db_for_write(obj._meta.model)
    model = obj.__class__
    collector = NestedObjects(using=using, origin=objs)
    m2m_models = _get_m2m_related_models(model)
    for related in get_candidate_relations_to_delete(model._meta):
        if related.many_to_many:
            through_model = related.related_model
        else:
            assert related.one_to_many
            through_model = related.related_model

        related_model = m2m_models.get(through_model)
        if not related_model:
            # relation is the reverse side of a normal FK
            continue

        # get the other side of the relationship (the one that is not the origin)
        related_field = next(
            f for f in through_model._meta.get_fields() if f.is_relation and f.related_model == related_model
        )

        field = related.field
        qs = collector.related_objects(through_model, [field], objs)
        if exclude:
            exclude_instances = [instance for instance in exclude if isinstance(instance, related_model)]
            qs = qs.exclude(**{f"{related_field.name}__in": exclude_instances})
        qs = qs.select_related(related_field.name)
        for related_obj in qs:
            target_obj = getattr(related_obj, related_field.name)
            source_obj = getattr(related_obj, field.name)
            related_mapping.setdefault(source_obj, set()).add(target_obj)

    return related_mapping


def _get_m2m_related_models(model):
    m2m_models = {}
    for field in model._meta.get_fields():
        if field.many_to_many:
            through_model = field.through if hasattr(field, "through") else field.remote_field.through
            m2m_models[through_model] = field.related_model
    return m2m_models


def get_related_objects(instance) -> list:
    from apps.pipelines.models import (  # noqa: PLC0415 - circular: pipelines.models→experiments.models→deletion
        Node,
        Pipeline,
    )

    related_objects = []

    for queryset in _get_related_objects_querysets(instance):
        if queryset.model == Node:
            # Report the owning pipelines rather than the nodes themselves. Resolving them
            # through a subquery on the node ids keeps this to a single query (walking
            # ``node.pipeline`` per row costs one each) and dedupes, so a pipeline with
            # several referencing nodes is reported once.
            #
            # ``get_all()`` rather than ``objects``: the default manager hides archived
            # rows, but the ``node.pipeline`` fetch this replaces went through the base
            # manager, so archived pipelines were — and stay — visible to callers.
            queryset = Pipeline.objects.get_all().filter(id__in=queryset.values("pipeline_id"))
        # ``.all()`` normalises the related managers yielded above into querysets.
        related_objects.extend(_with_working_version(queryset.all()))

    return related_objects


def _with_working_version(queryset):
    """``select_related`` the version parent when the model is versioned.

    Callers render each object through its working version, which owns the edit UI
    (see ``service_providers/components/usage_group.html``). Without this, every row
    that is not itself a working version costs an extra query.
    """
    if any(field.name == "working_version" for field in queryset.model._meta.concrete_fields):
        return queryset.select_related("working_version")
    return queryset


def has_related_objects(instance) -> bool:
    return any(queryset.exists() for queryset in _get_related_objects_querysets(instance))


def _get_related_objects_querysets(instance) -> Generator[Any | None, Any]:
    """Every reverse relation that would be touched by deleting ``instance``.

    ``get_candidate_relations_to_delete`` covers the SET_NULL reverse FKs too, so a
    ``Node`` referencing ``instance`` through one of its resource columns arrives here
    without any help from the caller.
    """
    for related in get_candidate_relations_to_delete(instance._meta):
        related_objects = getattr(instance, related.get_accessor_name(), None)
        if related_objects is None:
            continue
        if related.on_delete is models.PROTECT and callable(getattr(related_objects, "get_all", None)):
            # A PROTECT reference blocks deletion whether or not the referencing row is
            # archived, but the default versioned manager hides archived rows. Include them
            # so callers see every row that would make ``delete()`` raise ProtectedError.
            related_objects = related_objects.get_all()
        yield related_objects


def get_related_pipeline_nodes_queryset(instance, fk_field: str, m2m_field: str | None = None) -> models.QuerySet:
    """Live pipeline nodes referencing ``instance``, with no pipeline/experiment-status filtering."""
    from apps.pipelines.models import Node  # noqa: PLC0415 - circular: pipelines.models→experiments.models→deletion

    return Node.objects.filter(_node_reference_filter(instance, fk_field, m2m_field)).distinct()


def get_related_experiment_versions_queryset(instance, fk_field: str, m2m_field: str | None = None) -> models.QuerySet:
    """Live default-published-or-working experiments referencing ``instance`` or any of its versions."""
    from apps.experiments.models import Experiment  # noqa: PLC0415 - circular: experiments.models→deletion

    ids = [*instance.versions.values_list("id", flat=True), instance.id]
    return (
        Experiment.objects.exclude(pipeline=None)
        .filter(_node_reference_filter(ids, fk_field, m2m_field, prefix="pipeline__node__", lookup="__in"))
        .filter(Q(is_default_version=True) | Q(working_version__id__isnull=True))
        .distinct()
    )


def _node_reference_filter(value, fk_field: str, m2m_field: str | None, prefix: str = "", lookup: str = "") -> Q:
    """Match nodes pointing at ``value`` through ``fk_field``, or through ``m2m_field`` when given."""
    query = Q(**{f"{prefix}{fk_field}{lookup}": value})
    if m2m_field:
        query |= Q(**{f"{prefix}{m2m_field}{lookup}": value})
    return query


def has_related_pipeline_references(instance, fk_field: str, m2m_field: str | None = None) -> bool:
    """True if ``instance`` is still referenced and can't be safely archived."""
    if get_related_pipeline_nodes_queryset(instance, fk_field, m2m_field).exists():
        return True
    if instance.is_working_version:
        return get_related_experiment_versions_queryset(instance, fk_field, m2m_field).exists()
    return False


def get_admin_emails_with_delete_permission(team):
    from apps.teams.models import Membership  # noqa: PLC0415 - init-order: apps.py loads before app registry is ready

    return list(
        Membership.objects.filter(team=team, groups__permissions__codename="delete_team").values_list(
            "user__email", flat=True
        )
    )


def send_team_deleted_notification(team_name, admin_emails):
    email_context = {
        "team_name": team_name,
    }
    send_mail(
        subject=_("Team '{}' has been deleted").format(team_name),
        message=render_to_string("teams/email/team_deleted_notification.txt", context=email_context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=admin_emails,
        fail_silently=False,
        html_message=render_to_string("teams/email/team_deleted_notification.html", context=email_context),
    )


def send_team_deletion_scheduled_notification(team, recipient_emails, restore_url):
    email_context = {
        "team_name": team.name,
        "deletion_due_at": team.deletion_due_at,
        "restore_url": restore_url,
    }
    send_mail(
        subject=_("Team '{}' is scheduled for deletion").format(team.name),
        message=render_to_string("teams/email/team_deletion_scheduled_notification.txt", context=email_context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=recipient_emails,
        fail_silently=False,
        html_message=render_to_string("teams/email/team_deletion_scheduled_notification.html", context=email_context),
    )


def chunk_list(lst, chunk_size):
    for i in range(0, len(lst), chunk_size):
        yield lst[i : i + chunk_size]
