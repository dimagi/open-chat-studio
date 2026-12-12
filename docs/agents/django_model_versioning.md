# Versioning System

This project includes a custom data versioning system to allow users to version their chatbots.

A versioned model declares how it travels between its working row and its versions in a
`VersionSpec` (`apps/experiments/versioning.py`); publish, copy and revert are generated from that
declaration, and `manage.py check` reports a declaration that does not match the model. The main
entry point is `apps.experiments.Experiment.create_new_version`, whose spec is
`ExperimentVersionSpec` in `apps/experiments/versioning.py` with the source material and consent form
specs; each other app keeps its specs in its own `versioning.py`. A spec is registered when its
module is imported: `apps/pipelines/models.py` imports the pipeline specs, and `apps/events` and
`apps/custom_actions` import theirs from the app's `ready()`. The document models are not on
specs yet: `Collection` overrides `create_new_version` (a field added to it has to be handled in that
override until the model is moved), and `DocumentSource`, `File` and `FileChunkEmbedding` fall back to
the base row clone in `VersionsMixin`, which copies every column. A node param that
names a database record is a `ParamReference` member of `NodeVersionSpec`; `Node.archive` and
`Node.unarchive` read the same members. Rows a record owns through a reverse foreign key (a chatbot's
triggers, a node's custom action operations) are an `OwnedSet` member and travel by their own specs.

When adding a field to a versioned model, decide whether it is versioned content (the default: it
travels) or identity (add it to the spec's `Meta.identity_fields`). When adding a foreign key to another
versioned model, declare a `Reference` member for it; the `versioning.E002` check refuses an
undeclared one.

See the [developer docs](../developer_guides/code_systems/versioning.md)
