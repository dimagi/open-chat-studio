# Versioning Dev Documentation

See the [**User Documentation**][user-docs] on versioning.

The versioning feature is a working version pattern that allows OCS users to edit chatbot configurations while maintaining immutable snapshots for production use. This ensures that active chatbot sessions for participants continue running on stable chatbot versions while chatbot configuration changes are made in the background.

Versioned objects include Experiment, Pipeline, Node, Collection and more. To confirm the current implementation, review the codebase and technical documentation.
[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/dimagi/open-chat-studio)


---

## Versioning Terminology

| Term              | [User-Facing Term][user-docs]        | Description                                                                 |
|-------------------|-------------------------|-----------------------------------------------------------------------------|
| **Working version** | *Unreleased version*     | The editable version of an object.                                 |
| **Default version** | *Published version*      | The version currently live and user-facing.                         |
| **Version family**  | —                       | A group of instances that are versions of the same working instance. This includes the working version itself. |

---

## How to Think About Versioning

Users are always working on the **latest version** of their chatbot. When they create a new version, this freezes their current progress and assigns a version number to it. Any new edits are made on the next version.

### Technically

- All versioned objects have a `working_version` field, which is a foreign key to an instance of the same model.
- Creating a new version means **duplicating** the `working version`. All objects that contribute to the behavior of the chatbot are also versioned and linked to the new version. The exception to this is global objects such as LLM providers which are never versioned.
- The duplicated object’s `working_version` points to the original object.
- For objects like Experiments and Pipelines which have version numbers, the following applies:
    - The newly created version gets the current version number.
    - The working version's version number is incremented.

---

## How to Version a Model

A versioned model declares, once, how it travels between its working row and its versions. The
declaration is a `VersionSpec` (`apps/experiments/versioning.py`), and the publish, copy and revert
operations are generated from it. To version a model:

1. Inherit from the mixins:
    - `VersionsMixin` - the version operations and the family helpers (`get_working_version`,
      `latest_version`, `is_a_version`).
    - `VersionsObjectManagerMixin` on the model's manager - excludes archived rows by default and
      annotates querysets with `is_version`.

2. Add the family columns:
    - `working_version`: a nullable foreign key to itself, `related_name="versions"`.
    - `is_archived`: a `BooleanField`.
    - `version_number`: (optional) a `PositiveIntegerField`, for top-level models whose versions
      users see numbered. The spec assigns the working number to each snapshot and advances the
      working row.

3. Declare a `VersionSpec` next to the model:

    ```python
    class WidgetVersionSpec(VersionSpec):
        class Meta:
            model = "widgets.Widget"
            identity_fields = frozenset(
                {"id", "team", "created_at", "updated_at", "working_version", "version_number", "is_archived", "public_id"}
            )
            regenerated_fields = {"public_id": uuid4}

        template = Reference(Strategy.NEW_VERSION, owned=True, provides="template")
        collection = Reference(Strategy.LIVE_REFERENCE)
    ```

    - `Meta.identity_fields` names the fields that never travel: the row's own identity, the family
      columns and lifecycle state. Every other concrete field is a row field and travels by being
      cloned, so a new field is versioned content unless you add it to `identity_fields`. Cloning
      still copies an identity column onto the snapshot (`team` above stays the working row's);
      `identity_fields` keeps the generic revert from writing it, and only `regenerated_fields`, the
      framework (the family columns, the version number) or a hook replaces the cloned value.
    - `Meta.regenerated_fields` gives an identity field a fresh value on the clone before its first
      save, which is how a `unique=True` column such as `public_id` survives cloning. Every name in
      it has to be in `identity_fields` too.
    - `Meta.owner_field` names the foreign key to the record a row belongs to (a trigger's
      `experiment`, a custom action operation's `node`). A new row of that model is then made only
      under an owner: `publish`, `copy` and `restore` raise unless `attach` sets the field, which an
      `OwnedSet` does for each child it carries.
    - A `Reference` member declares how a foreign key to another versioned model travels on publish
      (its `Strategy`), whether the target is `owned` (so a copy copies it and a revert resets it in
      place from the target the version owns, which need not be a version of the working target),
      and what it `provides` to members declared after it. A `PRIVATE_CLONE` target (a
      trigger's `EventAction`) is cloned without a family link and travelled by its own spec, so its
      references are pinned on publish and mapped back on revert; a reference on a one-to-one field
      runs before the clone's first save, since the insert has to hold the new target. An `OwnedSet`
      member carries the rows a reverse foreign key reaches: each travels by its own spec under the
      row being made, and a revert archives every working row and restores the version's as new
      working rows (`restore`). A `ParamReference` member is an id under a key of a JSON field
      (`source_material_id` in a node's params), with the FK column that holds the same reference (or
      `mirrored=False` when there is none) and an `Archiving` policy for when a version holding it is
      archived. The column is the field the member is named after, and the member writes it whenever
      it rewrites the id; a list of ids (`many`) is mirrored by a many-to-many, which the spec carries
      itself. On `Node` the column is the record of the reference and `params` keeps a mirror of it,
      so `NodeVersionSpec` overlays the columns onto the clone's params before the members run and
      writes the result back to the columns after. Members
      run in class-body order, one-to-one references first; a member that `reads` a key no member run
      before it `provides` raises `VersionSpecError`, and the surrounding transaction rolls back the
      clone and the advanced version number.
    - Four hooks are the only place model-specific imperative code remains. `on_clone(working, clone,
      **options)` runs on the clone before its first save (a parent to set, a key to rename);
      `on_publish(working, version, **options)` and `on_copy(working, copy, **options)` run after the
      members and before the snapshot's final save, which is skipped when no member or hook
      changed a column since the insert; `on_revert(working, version)` runs after the working row
      and its members are written, on a revert and on a `restore`. `**options` are what the spec's `publish` or `copy`
      was called with: the mixin's `create_new_version()` passes none, so a model that takes options
      keeps a wrapper that forwards them (`Experiment.create_new_version(version_description=...,
      make_default=..., name=...)`). A spec may also narrow `members_for(row)`, as `Node`'s does to
      the params the row's type declares, and override `changed_since(working, latest)`, which
      decides whether a `REUSE_UNCHANGED` reference to the record reuses its latest version: the
      default compares the two rows, and `Pipeline`'s compares its nodes and the records they name.

4. Run `manage.py check`. The `versioning.*` system checks (`apps/experiments/checks.py`) reject a
   member that names nothing on the model or implements no operation, a foreign key or one-to-one
   field to a versioned model that no member declares, a `reads` that nothing provides, identity
   names that are not fields, a regenerated field outside the identity fields, and a versioned
   model that lacks the family columns unless a spec clones it privately (`E005`).

5. Implement `version_details`: see the [VersionDetails section](#the-versiondetails-class).

6. Filter returned objects to the UI: be sure to only return working versions to users.

Calling `create_new_version()` on a spec-bound model publishes it; `create_new_version(is_copy=True)`
copies it; `revert_to_version(version)` resets the working row. The document models have no spec
yet and fall back to cloning their rows; a model should get a spec before it grows references of
its own.

The shared test helpers in `apps/utils/tests/versioning_helpers.py` (`assert_snapshot`,
`assert_family`) assert, in both directions, which fields a version carries.

## The `VersionDetails` class

The `VersionDetails` class is a core component of the versioning system that encapsulates the version-specific information of a model instance. It consists of:

- `instance`: The model instance being versioned
- `fields`: A list of `VersionField` objects representing the versioned fields
- `fields_changed`: A boolean indicating if any fields have changed
- `fields_grouped`: Property that groups fields by their `group_name` for organized display

Key methods:

- `compare(previous_version_details)`: Compares the current instance with a previous version, tracking changes
- `get_field(field_name)`: Retrieves a specific field by name

Each `VersionField` represents a field or property of the model and can handle:

- Primitive values (strings, numbers, etc.)
- Querysets (collections of related objects)
- Versioned models (models that implement `version_details`)
- Unversioned models (regular Django models)

When implementing versioning for a model, you must provide a `version_details` property that returns a `VersionDetails` instance with the fields you want to track.

Example:
```python
def _get_version_details(self) -> VersionDetails:
    return VersionDetails(
        instance=self,
        fields=[
            VersionField(group_name="General", name="name", raw_value=self.name),
            VersionField(group_name="Settings", name="enabled", raw_value=self.enabled),
        ],
    )
```

## Archiving
An object can only be archived if neither its working version nor any of its other versions are used by any published version of a related object.

If the object is in use, the user should be informed of the specific usages and prompted to archive those related objects first. For reference, see `Collection.archive` (`apps/documents/models.py`), which refuses and returns `False` while a live node or experiment still references it.


[user-docs]: https://docs.openchatstudio.com/concepts/versioning/
