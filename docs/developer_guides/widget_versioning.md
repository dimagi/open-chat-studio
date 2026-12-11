# Chat Widget Versioning & Deprecation

The chat widget (`open-chat-studio-widget` on npm, source in `components/chat_widget`)
is embedded on customer sites with a version-pinned script tag. The Django app's
version policy lives in `apps/channels/widget_versions.py`.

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

## Per-channel authentication policy

Each embedded-widget channel stores a durable `ExperimentChannel.required_auth_level`
(`WidgetAuthLevel`) that fixes the minimum authentication the server demands, rather
than inferring it from per-request heuristics:

| Level | Value | What the server enforces |
|---|---|---|
| `NONE` | 0 | Legacy path: embed key optional, keyless fallback permitted (pre-0.5.1 widgets). |
| `EMBED_KEY` | 1 | A valid `X-Embed-Key` + allowed-domain check; no session token. The keyless fallback is blocked. |
| `SESSION_TOKEN` | 2 | A valid `X-Embed-Key` **and** `X-Session-Token`. No legacy path reachable. |

- New channels default to `SESSION_TOKEN` (the strictest level).
- `chat_start_session` consults the resolved channel's level (see
  `_issue_or_opt_out_session_token`): `SESSION_TOKEN` always issues and enforces a
  token; `EMBED_KEY`/`NONE` opt the session out of token enforcement.
- `SessionAccessPermission` enforces the level on every subsequent request.
- Migration `0029_experimentchannel_required_auth_level` grandfathers existing
  channels from their last-reported `widget_version`: `unknown`/`< 0.5.1` → `NONE`,
  `0.5.1–0.8.x` → `EMBED_KEY`, `>= 0.9.0` and never-connected (`null`) → `SESSION_TOKEN`.
- The level is system-managed, not user-editable: it is set by the model default for new
  channels and by the grandfathering migration for existing ones. It is visible (read-only)
  in the Django admin for inspection/support.

### Ratcheting the level up when a widget upgrades

A grandfathered channel keeps recording the version its widget reports
(`widget_version`), but that never moves `required_auth_level` on its own. The
`ratchet_widget_auth_levels` Celery task (daily; `apps/channels/tasks.py`) closes that
gap. For each embedded-widget channel it maps the recorded version to the level it can
satisfy (`widget_versions.level_for_version`) and, if that is **higher** than the current
`required_auth_level`, runs a two-phase, notify-then-apply upgrade:

1. **First detection** — record `pending_auth_level` + `auth_level_notified_at` and notify
   the team (`widget_auth_level_upgrade_notification`) with the minimum widget version
   every embed must run before the change lands.
2. **After the grace period** (`ExperimentChannel.AUTH_LEVEL_RATCHET_GRACE`, 14 days) —
   apply the level via an audited `save()`, then clear the pending state.

The ratchet is **monotonic**: it only ever raises a level, so a stale or spoofed version
header can only tighten auth, never relax it. If the reported version drops back below the
pending level before the grace period elapses, the pending bump is dropped. The channel
details dialog shows the current minimum required version and any pending upgrade.

### Credential mode

`ExperimentChannel.credential_mode` is the separate, admin-chosen question of *which credential*
a caller must present to start a session on the channel: `embed_key` (the public widget, and the
default every existing channel migrated to) or `oauth` (a client-credentials bearer token). It is
editable on the channel form; `required_auth_level` above is not.

The two interact in one direction only. `oauth` mode **pins** `required_auth_level` to
`SESSION_TOKEN`, in `clean()`/`save()` and again in a `CheckConstraint`, because an `oauth` channel
at a lower level issues no session token and every follow-up request then fails the legacy-access
check — a session dead on arrival. The ratchet skips `oauth` channels for the same reason: they are
already at the top rung. Nothing goes the other way, so a widget upgrade can never switch on an
authorization policy an admin did not choose.

A browser embed in `oauth` mode also needs `MIN_OAUTH_WIDGET_VERSION` (`0.12.0`), the release that
ships the `authTokenProvider` property — the only way a widget can present a bearer token. That
floor is **advisory**: nothing rejects a request on it, an older embed simply cannot send a token
and fails admission. `min_widget_version` reports it for `oauth` channels (in place of the
`SESSION_TOKEN` level's own `0.9.0`, which would understate what the embed needs), and saving a
channel into `oauth` mode warns when the last-reported version is below it.

See `docs/design/oauth-chat-widget.md` for the admission model as a whole.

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
