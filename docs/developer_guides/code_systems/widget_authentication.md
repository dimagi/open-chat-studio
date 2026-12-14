# Per-channel authentication policy

See also [Chat Widget Versioning & Deprecation](../widget_versioning.md).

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

## Ratcheting the level up when a widget upgrades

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

## Credential mode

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

See [the OAuth chat widget design](../../design/oauth-chat-widget.md) for the admission model as a whole.

Decision records: [ADR-0044](../../adr/0044-durable-per-channel-widget-auth-policy.md) (per-channel policy),
[ADR-0045](../../adr/0045-ratchet-widget-auth-level-on-upgrade.md) (ratcheting on upgrade) and
[ADR-0059](../../adr/0059-chat-api-channel-credential-mode.md) (credential mode).
