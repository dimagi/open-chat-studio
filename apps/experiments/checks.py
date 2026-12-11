"""System checks for `VersionSpec` declarations, run by `manage.py check` under the `models` tag."""

from django.apps import apps
from django.core import checks
from django.core.exceptions import FieldDoesNotExist

from .versioning import Member, OwnedSet, Reference, Strategy, VersionsMixin, VersionSpec

FAMILY_COLUMNS = ("working_version", "is_archived")
# Models that predate the check; each leaves this set when it gets the columns or a spec clones it privately.
KNOWN_WITHOUT_FAMILY_COLUMNS = frozenset({"custom_actions.customactionoperation", "events.eventaction"})


@checks.register(checks.Tags.models)
def check_version_specs(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    messages: list[checks.CheckMessage] = []
    for spec_cls in VersionSpec.registry.values():
        messages.extend(check_spec(spec_cls))
    messages.extend(check_versioned_models())
    return messages


def check_spec(spec_cls: type[VersionSpec]) -> list[checks.CheckMessage]:
    """E001 to E004 for one spec: its members, its identity and its model all have to exist and agree."""
    label = spec_cls.Meta.model
    try:
        model = apps.get_model(label)
    except (LookupError, ValueError):
        return [_error(spec_cls, f"Meta.model {label!r} does not resolve to a model", "E004")]

    fields = model._meta.get_fields()
    forward = {field.name: field for field in fields if not (field.is_relation and field.auto_created)}
    accessors = {field.get_accessor_name() for field in fields if field.is_relation and field.auto_created} - {None}
    messages: list[checks.CheckMessage] = []

    identity = frozenset(getattr(spec_cls.Meta, "identity_fields", ()))
    regenerated = dict(getattr(spec_cls.Meta, "regenerated_fields", {}))
    for attribute, names in (("identity_fields", identity), ("regenerated_fields", regenerated.keys())):
        messages.extend(
            _error(spec_cls, f"Meta.{attribute} names {name!r}, which is not a field of {label}", "E004")
            for name in sorted(names - forward.keys())
        )
    messages.extend(
        _error(
            spec_cls,
            f"Meta.regenerated_fields names {name!r}, which is not in Meta.identity_fields, so it would be "
            "regenerated on every snapshot and copied back by a revert",
            "E004",
        )
        for name in sorted((regenerated.keys() & forward.keys()) - identity)
    )

    for member in spec_cls.members:
        messages.extend(_check_member_names(spec_cls, member, label, forward, accessors))

    declared = {member.name for member in spec_cls.members}
    for field in model._meta.concrete_fields:
        target = field.related_model
        references = field.many_to_one or field.one_to_one
        if not (references and isinstance(target, type) and issubclass(target, VersionsMixin)):
            continue
        if field.name in identity or field.name in declared:
            continue
        messages.append(
            _error(
                spec_cls,
                f"{label}.{field.name} points at the versioned model {target._meta.label} but no member "
                "declares how it travels, so a working id would be cloned into every snapshot",
                "E002",
            )
        )

    provided: set[str] = set()
    for member in spec_cls.members:
        messages.extend(
            _error(spec_cls, f"{member.name} reads {key!r}, which no earlier member provides", "E003")
            for key in member.reads
            if key not in provided
        )
        if member.provides:
            provided.add(member.provides)
    return messages


def _check_member_names(spec_cls, member: Member, label: str, forward: dict, accessors: set[str]) -> list:
    if isinstance(member, Reference):
        field = forward.get(member.name)
        if field is None or not (field.many_to_one or field.one_to_one):
            return [
                _error(spec_cls, f"{member.name} is declared a Reference but is not a foreign key of {label}", "E001")
            ]
        return []
    if isinstance(member, OwnedSet):
        return [
            _error(spec_cls, f"{member.name} covers {accessor!r}, which is not a related accessor of {label}", "E001")
            for accessor in member.accessors
            if accessor not in accessors
        ]
    unimplemented = [
        operation
        for operation in ("publish", "copy", "revert")
        if getattr(type(member), operation) is getattr(Member, operation)
    ]
    if unimplemented:
        return [
            _error(
                spec_cls,
                f"{member.name} is a {type(member).__name__} that does not implement {', '.join(unimplemented)}; "
                "declare a Reference or an OwnedSet",
                "E001",
            )
        ]
    if member.name not in forward and member.name not in accessors:
        return [_error(spec_cls, f"{member.name} is not a field or related accessor of {label}", "E001")]
    return []


def check_versioned_models() -> list[checks.CheckMessage]:
    """W001: a versioned model without the family columns, unless a spec clones it privately."""
    privately_cloned = {
        _referenced_label(spec_cls.Meta.model, member.name)
        for spec_cls in VersionSpec.registry.values()
        for member in spec_cls.members
        if isinstance(member, Reference) and member.strategy is Strategy.PRIVATE_CLONE
    }
    messages: list[checks.CheckMessage] = []
    for model in apps.get_models():
        exempt = privately_cloned | KNOWN_WITHOUT_FAMILY_COLUMNS
        if not issubclass(model, VersionsMixin) or model._meta.label_lower in exempt:
            continue
        present = {field.name for field in model._meta.concrete_fields}
        missing = [column for column in FAMILY_COLUMNS if column not in present]
        if missing:
            messages.append(
                checks.Warning(
                    f"{model._meta.label} mixes in VersionsMixin without {', '.join(missing)}, which the "
                    "inherited archive and family helpers read",
                    obj=model,
                    id="versioning.W001",
                )
            )
    return messages


def _referenced_label(model_label: str, field_name: str) -> str | None:
    """The label of the model `field_name` points at; None for a declaration `check_spec` has already reported."""
    try:
        return apps.get_model(model_label)._meta.get_field(field_name).related_model._meta.label_lower
    except (LookupError, ValueError, FieldDoesNotExist, AttributeError):
        return None


def _error(spec_cls, message: str, code: str) -> checks.Error:
    return checks.Error(f"{spec_cls.__name__}: {message}", obj=spec_cls, id=f"versioning.{code}")
