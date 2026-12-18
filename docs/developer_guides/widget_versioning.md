# Chat Widget Versioning & Deprecation

The chat widget (`open-chat-studio-widget` on npm, source in `components/chat_widget`)
is embedded on customer sites with a version-pinned script tag. The Django app's
version policy lives in `apps/channels/widget_versions.py`.

See also [Per-channel authentication policy](code_systems/widget_authentication.md).

## How version tracking works

- The widget sends `x-ocs-widget-version` on chat API requests (since v0.5.1).
- `chat_start_session` persists it to `ExperimentChannel.widget_version` /
  `widget_version_updated_at` (unaudited telemetry columns, throttled writes).
- The channel button and widget params dialog show upgrade/deprecation badges
  based on `get_widget_update_status()`.

## Auditing which versions are in use

`list_outdated_widget_versions` reports embedded-widget channels running anything
older than `LATEST_VERSION`, with a session count per channel:

        python manage.py list_outdated_widget_versions

Only channels with real recent usage are listed: a session counts when it has at
least one **human** message inside the activity window (30 days by default), and a
channel appears only if that count is non-zero — so the session count is exactly
the traffic that qualified it. Each row is classified `sunset` (past `sunset_at`),
`deprecated` (covered by a `WidgetDeprecation`) or `outdated` (older than latest,
still supported).

Channels that have never reported a version (`widget_version` is `null`) are
excluded, since their version can't be determined; `--include-unreported` adds
them under a fourth status, `unreported`. They deliberately get no deprecation
verdict or sunset date — a null version only means the recording path never ran,
so the widget could equally be on `LATEST_VERSION`. Note that `unknown` is different — that is what a pre-0.5.1 widget gets
recorded as, and it always appears in the report: it counts as older than every
release, so it shows as `deprecated` (or `sunset`) under the configured
deprecation, and as `outdated` when no deprecation is configured.

Useful options: `--days N` to change the window, `--team <slug>` to scope to one
team, `--deprecated-only` to drop merely-outdated rows, and `--format csv` for a
spreadsheet-ready dump (adds the chatbot URL and channel ID).

## Releasing a new widget version

A release takes two PRs, because `LATEST_VERSION` must not reach production
before the package is on npm.

1. Release PR: bump the version in `components/chat_widget/package.json`
   (`npm version [patch|minor|major]` in `components/chat_widget`) and merge it.
2. Tag the merge commit on `main` with `w_v<version>` and push the tag:

        git tag w_v0.16.0
        git push origin w_v0.16.0

   The tag triggers the
   [Publish Package workflow](https://github.com/dimagi/open-chat-studio/actions/workflows/publish_widget.yml),
   which builds the widget and runs `npm publish`. Do not publish by hand. Do not
   tag an unmerged branch: npm does not allow republishing a version, so the
   package could no longer be corrected to match `main`.
3. Confirm the version is on npm, e.g. `npm view open-chat-studio-widget version`.
4. Follow-up PR: bump `LATEST_VERSION` in `apps/channels/widget_versions.py`.
   The embed snippet (`{% widget_script_url %}`) loads the widget from
   `unpkg.com/open-chat-studio-widget@<LATEST_VERSION>`, so deploying the bump
   before the package exists gives new embeds a broken script URL. The embed
   snippet and the "update available" badges follow automatically.
5. Optionally announce the release in-app, in the same follow-up PR. Add a data migration in
   `apps/channels/migrations/` that triggers the notification on deploy, with the
   version and release notes inline:

        from apps.data_migrations.utils.migrations import DeferDataMigration

        operations = [
            DeferDataMigration(
                "notify_widget_version_release",
                command_options={
                    "force": True,
                    "widget_version": "0.10.0",
                    "notes": "Adds dark mode and faster load times.",
                    "changelog_url": "https://docs.openchatstudio.com/chat_widget/",
                },
            ),
        ]

   `widget_version` defaults to `LATEST_VERSION` and `changelog_url` to the chat
   widget docs, so both can be omitted. The migration must depend on
   `("data_migrations", "0002_deferreddatamigration")`; the notification is sent
   after `migrate` finishes (see
   [deferred data migrations](custom_migrations.md#deferred-data-migrations)). Every team with an embedded-widget
   channel gets an INFO notification linking to their widget chatbots and the
   changelog. The command slug is fixed; Django tracks each migration's single
   run, so `force=True` is required and nothing needs bumping. Preview with:

        python manage.py notify_widget_version_release --force --dry-run --widget-version 0.10.0

   `--force` is needed alongside `--dry-run` because the fixed slug is already
   marked applied from an earlier release, and the applied check runs before the
   dry-run branch. `--dry-run` still writes nothing.

## Deprecating old versions

1. Add a `WidgetDeprecation` entry to `DEPRECATIONS` in
   `apps/channels/widget_versions.py` with a sunset date at least 60 days out.
   Versions below `below_version` are deprecated; widgets that predate the
   version header (< 0.5.1) count as deprecated too.
2. In the docs repo, update the chat widget changelog (published at
   <https://docs.openchatstudio.com/chat_widget/>): tag the affected version(s)
   as **deprecated** and note the same sunset date used in the
   `WidgetDeprecation` entry. This is the public record customers check to see
   whether their pinned version is still supported.
3. Add a data migration in `apps/channels/migrations/` that triggers the
   notification on deploy (see `0027_notify_widget_deprecation_below_0_6_0.py`):

        from apps.data_migrations.utils.migrations import DeferDataMigration

        operations = [
            DeferDataMigration("notify_deprecated_widget_versions", command_options={"force": True}),
        ]

   The migration must depend on `("data_migrations", "0002_deferreddatamigration")`.
   The command slug is fixed; Django tracks each migration's single run, so
   nothing needs bumping. Teams with affected channels (running a deprecated
   version and active in the last 90 days) get an in-app notification on deploy;
   dormant channels are surfaced passively by the UI badge instead.
4. Deploy. Deprecated widgets now receive RFC 8594 `Deprecation`/`Sunset`
   headers on chat API responses, affected channels show a warning badge, and
   the migration sends the notifications.
5. At sunset nothing breaks automatically — the date marks when breaking
   server-side changes may land. Plan any actual removal separately, following
   [feature deprecation](feature_deprecation.md).

Keep the sunset date consistent across all three places — the `WidgetDeprecation`
entry, the changelog tag, and the `Sunset` header (which is derived from the
entry automatically).

To preview who would be notified before deploying, run the command manually
(`--force` for the same reason as above; `--dry-run` still writes nothing):

        python manage.py notify_deprecated_widget_versions --force --dry-run

To size up the impact before choosing a `below_version` and sunset date, see
[which versions are actually in use](#auditing-which-versions-are-in-use).
