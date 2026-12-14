---
hide:
  - navigation
  - toc
---

# Architecture Decisions

This section captures architectural decisions made on Open Chat Studio as Architecture Decision Records (ADRs). See [ADR-0000](0000-record-architecture-decisions.md) for why this exists.

See the [ADR process developer guide](../developer_guides/adr_process.md) for the step-by-step instructions to create an ADR by hand or manually extract ADRs with AI agent.

## Index

<!--
Row format for the /extract-adrs skill to append:
| [NNNN](NNNN-kebab-title.md) | <span class="adr-status adr-status-{lowercase-status}">{UPPERCASE-STATUS}</span> | Short title |

Where {lowercase-status} is one of: draft, proposed, accepted, rejected, superseded.
-->

| ADR | Status | Title |
|-----|--------|-------|
| [0000](0000-record-architecture-decisions.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Record architecture decisions |
| [0001](0001-use-anymail-webhook-for-email-ingress.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Use AWS SES + django-anymail signal handler for email ingress |
| [0002](0002-email-channel-slack-style-routing.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Slack-style routing priority chain for email channel |
| [0003](0003-email-thread-continuity-via-external-id.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Email thread continuity via ExperimentSession.external_id |
| [0004](0004-persist-inbound-email-attachments-in-handler.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Persist inbound email attachments in the webhook handler |
| [0005](0005-validate-inbound-email-attachments-by-content.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Validate inbound email attachments by content sniffing |
| [0006](0006-combine-email-reply-text-and-attachments.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Combine email reply text and attachments into a single message |
| [0007](0007-adopt-ty-as-python-type-checker.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Adopt ty as the Python type checker |
| [0008](0008-progressive-ty-rule-enablement.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Enable ty rules progressively from a baseline of all-ignored |
| [0009](0009-context-based-stateless-message-processing-pipeline.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Context-based stateless message processing pipeline |
| [0010](0010-exception-based-early-exit-with-guaranteed-terminal-stages.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Exception-based early exit with guaranteed terminal stages |
| [0011](0011-silent-pipeline-halt-via-earlyabort.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Silent pipeline halt via EarlyAbort |
| [0012](0012-score-value-layer-in-apps-assessments.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Lean Score value layer in apps/assessments |
| [0013](0013-dual-write-scores-from-evaluations-and-annotations.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Dual-write Scores from evaluations and annotations |
| [0014](0014-minimal-read-side-concordance-view.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Minimal read-side concordance view backed by Score |
| [0015](0015-human-annotations-app-with-queue-item-annotation-aggregate-model.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Dedicated human_annotations app with queue/item/annotation/aggregate model |
| [0016](0016-authoritative-annotation-for-multi-reviewer-consensus.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Authoritative annotation for multi-reviewer consensus |
| [0017](0017-eager-aggregation-of-submitted-annotations.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Eager per-submission aggregation into a per-queue record |
| [0018](0018-scope-team-querysets-by-fk-not-slug-join.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Scope team querysets by FK identity, not slug join |
| [0019](0019-poll-source-experiments-to-auto-populate-eval-datasets.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Poll source experiments to auto-populate evaluation datasets |
| [0020](0020-delta-evaluation-runs-scoped-to-appended-messages.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Delta evaluation runs scoped to newly appended messages |
| [0021](0021-invest-in-api-surface-not-readonly-role.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Invest in API surface, not a read-only role |
| [0022](0022-url-path-api-versioning.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | URL-path API versioning, v1 frozen / v2 new |
| [0023](0023-rename-experiment-to-chatbot-in-v2.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Rename experiment to chatbot in the v2 API |
| [0024](0024-inspect-denormalized-readonly-projection.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | inspect as a denormalized read-only projection |
| [0025](0025-inline-nested-resource-tree.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Inline nested resource tree for the inspect payload |
| [0026](0026-identify-resources-by-primary-key.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Identify v2-exposed resources by database primary key |
| [0027](0027-secrets-exclusion-via-allowlist-serializers.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Secrets exclusion via per-resource allowlist serializers |
| [0028](0028-inspect-authorization-team-scoped.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Inspect authorizes on chatbot view + team scope, not per-resource permissions |
| [0029](0029-download-whatsapp-inbound-attachments-in-hydration-stage.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Download WhatsApp inbound attachments in an overridden hydration stage |
| [0030](0030-email-channel-allowed-domains-global-setting.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Gate the email channel with a global allowed-domains setting |
| [0031](0031-collection-content-is-live-shared-resource.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Collection content is a live shared resource |
| [0032](0032-server-side-jinja-template-validation.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Validate Jinja templates server-side by parsing the AST |
| [0033](0033-structured-runtime-jinja-error-messages.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Structured runtime Jinja error messages |
| [0034](0034-tiered-feature-deprecation-by-usage-audit.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Tiered feature deprecation gated by a usage audit |
| [0035](0035-read-only-mode-during-deprecation-window.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Read-only mode gates features during the deprecation window |
| [0036](0036-sunset-headers-and-410-for-retired-http-surfaces.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Sunset headers and 410 Gone for retired HTTP surfaces |
| [0037](0037-row-multiplying-filters-use-exists-not-distinct.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Row-multiplying list filters use EXISTS, not a blanket DISTINCT |
| [0038](0038-redirect-version-snapshot-urls-to-working-version.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Redirect version snapshot URLs to the working version |
| [0039](0039-require-proof-of-possession-for-chat-session-access.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Require proof of possession for chat session access |
| [0040](0040-stateless-signed-session-tokens-with-inactivity-expiry.md) | <span class="adr-status adr-status-superseded">SUPERSEDED</span> | Stateless signed session tokens with server-side inactivity expiry |
| [0041](0041-fail-closed-session-token-enforcement-rollout.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Fail-closed session-token enforcement rollout |
| [0042](0042-settings-driven-internal-team-metadata.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Settings-driven internal team metadata in a JSON field |
| [0043](0043-whatsapp-bsuid-participant-identity.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | BSUID participant identity for WhatsApp |
| [0044](0044-durable-per-channel-widget-auth-policy.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Durable per-channel widget auth policy |
| [0045](0045-ratchet-widget-auth-level-on-upgrade.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Ratchet widget auth level up on upgrade |
| [0046](0046-layout-only-pipeline-data.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Node rows are the sole source of pipeline node content |
| [0047](0047-deploy-safe-evaluation-runs.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Deploy-safe evaluation runs via a beat coordinator over a frozen plan |
| [0048](0048-evaluation-spend-is-team-spend-not-entity-spend.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Evaluation spend is team spend, never entity spend |
| [0049](0049-node-rows-own-pipeline-layout.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Node rows own pipeline layout; `Pipeline.data` keeps only edges |
| [0050](0050-eval-driven-generation-is-evaluation-spend.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Eval-driven generation is evaluation spend, billed without a trace |
| [0051](0051-usage-activity-metric-definitions.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | One set of activity-metric definitions across usage surfaces |
| [0052](0052-app-layer-rate-limiting-mechanism.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | App-layer rate limiting via an in-house fixed-window core |
| [0053](0053-chat-session-start-requires-membership-or-embed-key.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Starting a chat session requires team membership or the embed key |
| [0054](0054-chat-session-tokens-expire-on-absolute-age.md) | <span class="adr-status adr-status-superseded">SUPERSEDED</span> | Chat session tokens expire on absolute age, not inactivity |
| [0055](0055-binary-field-type-extends-the-field-definition-union.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Binary field type extends the field definition union |
| [0056](0056-client-credentials-applications-name-their-chatbots.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Client-credentials applications name the chatbots they may reach |
| [0057](0057-remove-the-participant-allowlist.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Remove the participant allowlist |
| [0058](0058-tri-state-everyone-and-teams-are-a-flags-only-inputs.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Tri-state everyone and team grants are a flag's only inputs |
| [0059](0059-chat-api-channel-credential-mode.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | The Chat API Channel's credential mode determines which credential admits a caller |
| [0060](0060-each-credential-validates-its-own-origin.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Each credential validates its own origin |
| [0061](0061-bearer-token-authenticator-first-on-session-start-only.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | The bearer token is resolved by an authenticator, first in the list, on session start only |
| [0062](0062-uniform-401-for-anonymous-admission-failures.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Anonymous admission failures at session start return one uniform 401 |
| [0063](0063-session-start-requires-a-chat-start-machine-token.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Session start requires a client-credentials token with the `chat:start` scope |
| [0064](0064-per-channel-session-token-lifetime-override.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Channels may override the session token lifetime |
| [0065](0065-participant-actionable-errors-answered-not-raised.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Participant-actionable errors are answered, not raised |
| [0066](0066-session-tokens-carry-their-expiry-and-renew-in-place.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Session tokens carry their expiry and are renewed in place |
| [0067](0067-team-actionable-provider-errors-are-configuration-errors.md) | <span class="adr-status adr-status-proposed">PROPOSED</span> | Team-actionable provider errors are configuration errors |
| [0068](0068-field-order-is-presentation-outside-the-locked-schema.md) | <span class="adr-status adr-status-accepted">ACCEPTED</span> | Field order is presentation, stored outside the locked schema |
| [0069](0069-status-messages-are-generated-in-the-background.md) | <span class="adr-status adr-status-proposed">PROPOSED</span> | Status messages are generated in the background |
| [0070](0070-client-credentials-applications-may-reach-all-chatbots.md) | <span class="adr-status adr-status-proposed">PROPOSED</span> | Client-credentials applications may reach all chatbots |
| [0071](0071-build-shared-template-components-with-django-cotton.md) | <span class="adr-status adr-status-proposed">PROPOSED</span> | Build shared template components with django-cotton |
| [0072](0072-flat-routes-for-session-and-message-sync.md) | <span class="adr-status adr-status-proposed">PROPOSED</span> | Flat routes for session and message sync |
| [0073](0073-defer-non-schema-data-migrations-until-after-migrate.md) | <span class="adr-status adr-status-proposed">PROPOSED</span> | Defer non-schema data migrations until after migrate |
