# Versioning System

This project includes a custom data versioning system to allow users to version their chatbots.

A versioned model declares how it travels between its working row and its versions in a
`VersionSpec` (`apps/experiments/versioning.py`); publish, copy and revert are generated from that
declaration, and `manage.py check` reports a declaration that does not match the model. The main
entry point is `apps.experiments.Experiment.create_new_version`, whose spec is
`ExperimentVersionSpec` beside the model. `Experiment` is the only model on a spec so far. Of the
others, some override `create_new_version` (a field added to one of those has to be handled in that
override until the model is moved) and the rest (`File`, `FileChunkEmbedding`, `DocumentSource`,
`SourceMaterial`, `EventAction`) fall back to the base row clone in `VersionsMixin`, which copies
every column.

When adding a field to a versioned model, decide whether it is versioned content (the default: it
travels) or identity (add it to the spec's `Meta.identity_fields`). When adding a foreign key to another
versioned model, declare a `Reference` member for it; the `versioning.E002` check refuses an
undeclared one.

See the [developer docs](../developer_guides/code_systems/versioning.md)
