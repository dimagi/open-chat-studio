from io import StringIO
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest
from django.apps import apps as global_apps
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.sql import emit_post_migrate_signal
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.utils import timezone

from apps.data_migrations.models import DeferredDataMigration
from apps.data_migrations.services import run_deferred_data_migrations
from apps.data_migrations.signals import last_post_migrate_app_label, run_deferred_data_migrations_after_migrate
from apps.data_migrations.utils.migrations import DeferDataMigration

CALL_COMMAND = "apps.data_migrations.services.call_command"
CYCLE = {"notify_deprecated_models": {"sync_llm_models"}, "sync_llm_models": {"notify_deprecated_models"}}


def _apply(operation, app_label="service_providers", state=None):
    # The live registry stands in for the migrated state, so these tests also run under --no-migrations.
    if state is None:
        state = SimpleNamespace(apps=global_apps)
    operation.database_forwards(app_label, SimpleNamespace(connection=connection), state, state)


def _state_before_deferred_table():
    return MigrationLoader(None).project_state(("data_migrations", "0001_initial"), at_end=True)


def _signal(app_label=None, **kwargs):
    kwargs.setdefault("apps", global_apps)
    app_label = app_label or last_post_migrate_app_label()
    app_config = global_apps.get_app_config(app_label)
    run_deferred_data_migrations_after_migrate(sender=app_config, app_config=app_config, using="default", **kwargs)


@pytest.mark.django_db()
class TestDeferDataMigration:
    def test_records_pending_request_without_running(self):
        with patch(CALL_COMMAND) as mock_call:
            _apply(DeferDataMigration("notify_deprecated_models", command_options={"force": True}))

        mock_call.assert_not_called()
        pending = DeferredDataMigration.objects.filter(applied_at__isnull=True).get()
        assert pending.command_name == "notify_deprecated_models"
        assert pending.command_options == {"force": True}
        assert pending.applied_at is None
        assert pending.requested_by == "service_providers"

    def test_identical_pending_request_is_recorded_once(self):
        _apply(DeferDataMigration("notify_deprecated_models", command_options={"force": True}))
        _apply(DeferDataMigration("notify_deprecated_models", command_options={"force": True}), "bot_channels")

        pending = DeferredDataMigration.objects.filter(applied_at__isnull=True).get()
        assert pending.requested_by == "service_providers"

    def test_requests_with_different_options_are_kept_apart(self):
        _apply(DeferDataMigration("notify_widget_version_release", command_options={"widget_version": "1.0.0"}))
        _apply(DeferDataMigration("notify_widget_version_release", command_options={"widget_version": "1.1.0"}))

        assert DeferredDataMigration.objects.filter(applied_at__isnull=True).count() == 2

    def test_request_after_previous_run_is_recorded_again(self):
        _apply(DeferDataMigration("notify_deprecated_models", command_options={"force": True}))
        with patch(CALL_COMMAND):
            run_deferred_data_migrations()

        _apply(DeferDataMigration("notify_deprecated_models", command_options={"force": True}))

        assert DeferredDataMigration.objects.filter(applied_at__isnull=True).count() == 1

    def test_state_without_deferred_table_raises(self, requires_migrations):
        state = _state_before_deferred_table()
        with pytest.raises(ImproperlyConfigured, match="0002_deferreddatamigration"):
            _apply(DeferDataMigration("notify_deprecated_models"), state=state)


@pytest.mark.django_db()
class TestRunDeferredDataMigrations:
    def test_runs_pending_in_request_order_and_marks_applied(self):
        _apply(DeferDataMigration("sync_llm_models"))
        _apply(DeferDataMigration("notify_deprecated_models", command_options={"force": True}))

        with patch(CALL_COMMAND) as mock_call:
            assert run_deferred_data_migrations() == 2

        assert mock_call.call_args_list == [call("sync_llm_models"), call("notify_deprecated_models", force=True)]
        assert not DeferredDataMigration.objects.filter(applied_at__isnull=True).exists()

    @pytest.mark.parametrize(
        ("requests", "expected"),
        [
            pytest.param(
                # An older migration asks for notify; a newer one asks for sync, then notify.
                ["notify_deprecated_models", "sync_llm_models", "notify_deprecated_models"],
                ["sync_llm_models", "notify_deprecated_models"],
                id="notify-waits-for-later-sync",
            ),
            pytest.param(
                # An older migration asks for sync, then remove; a newer one asks for sync again.
                ["sync_llm_models", "remove_deprecated_models", "sync_llm_models"],
                ["sync_llm_models", "remove_deprecated_models"],
                id="repeated-sync-stays-before-remove",
            ),
            pytest.param(
                ["remove_deprecated_models", "notify_deprecated_models", "sync_llm_models"],
                ["sync_llm_models", "remove_deprecated_models", "notify_deprecated_models"],
                id="both-wait-for-sync-in-request-order",
            ),
        ],
    )
    def test_commands_run_once_after_their_prerequisites(self, requests, expected):
        for command_name in requests:
            _apply(DeferDataMigration(command_name))

        with patch(CALL_COMMAND) as mock_call:
            assert run_deferred_data_migrations() == len(expected)

        assert mock_call.call_args_list == [call(command_name) for command_name in expected]

    def test_run_after_cycle_raises(self):
        _apply(DeferDataMigration("notify_deprecated_models"))
        _apply(DeferDataMigration("sync_llm_models"))

        with (
            patch("apps.data_migrations.services._run_after", side_effect=CYCLE.__getitem__),
            patch(CALL_COMMAND) as mock_call,
            pytest.raises(ImproperlyConfigured, match="cycle"),
        ):
            run_deferred_data_migrations()

        mock_call.assert_not_called()

    def test_failure_leaves_failed_and_later_requests_pending(self):
        _apply(DeferDataMigration("notify_deprecated_models"))
        _apply(DeferDataMigration("remove_deprecated_models"))

        with patch(CALL_COMMAND, side_effect=RuntimeError("boom")), pytest.raises(RuntimeError):
            run_deferred_data_migrations()

        pending = DeferredDataMigration.objects.filter(applied_at__isnull=True)
        assert set(pending.values_list("command_name", flat=True)) == {
            "notify_deprecated_models",
            "remove_deprecated_models",
        }

    def test_skips_request_applied_by_another_caller(self):
        _apply(DeferDataMigration("notify_deprecated_models"))
        _apply(DeferDataMigration("remove_deprecated_models"))

        def mark_other_applied(command_name, **options):
            DeferredDataMigration.objects.filter(command_name="remove_deprecated_models").update(
                applied_at=timezone.now()
            )

        with patch(CALL_COMMAND, side_effect=mark_other_applied) as mock_call:
            assert run_deferred_data_migrations() == 1

        mock_call.assert_called_once_with("notify_deprecated_models")

    def test_run_pending_command(self):
        _apply(DeferDataMigration("notify_deprecated_models", command_options={"force": True}))

        with patch(CALL_COMMAND) as mock_call:
            call_command("custom_migrations", "run_pending")

        mock_call.assert_called_once_with("notify_deprecated_models", force=True)

    def test_pending_command_lists_only_pending_requests(self):
        _apply(DeferDataMigration("sync_llm_models"))
        with patch(CALL_COMMAND):
            run_deferred_data_migrations()
        _apply(DeferDataMigration("notify_deprecated_models", command_options={"force": True}))

        out = StringIO()
        call_command("custom_migrations", "pending", stdout=out)

        output = out.getvalue()
        assert "notify_deprecated_models" in output
        assert "service_providers" in output
        assert "{'force': True}" in output
        assert "sync_llm_models" not in output

    def test_pending_command_without_pending_requests(self):
        out = StringIO()
        call_command("custom_migrations", "pending", stdout=out)

        assert "No deferred data migrations are pending" in out.getvalue()


@pytest.mark.django_db()
class TestPostMigrateReceiver:
    def test_runs_pending_on_last_apps_signal(self):
        _apply(DeferDataMigration("notify_deprecated_models", command_options={"force": True}))

        with patch(CALL_COMMAND) as mock_call:
            _signal()

        mock_call.assert_called_once_with("notify_deprecated_models", force=True)

    def test_runs_pending_when_django_emits_post_migrate(self):
        _apply(DeferDataMigration("notify_deprecated_models", command_options={"force": True}))

        with patch(CALL_COMMAND) as mock_call:
            emit_post_migrate_signal(verbosity=0, interactive=False, db="default", apps=global_apps, plan=[])

        mock_call.assert_called_once_with("notify_deprecated_models", force=True)

    @pytest.mark.parametrize(
        "kwargs",
        [
            pytest.param({"app_label": "data_migrations"}, id="not-the-last-app"),
            pytest.param({"apps": None}, id="no-migration-state"),
        ],
    )
    def test_ignores_signal(self, kwargs):
        _apply(DeferDataMigration("notify_deprecated_models"))

        with patch(CALL_COMMAND) as mock_call:
            _signal(**kwargs)

        mock_call.assert_not_called()

    def test_ignores_state_before_deferred_table(self, requires_migrations):
        _apply(DeferDataMigration("notify_deprecated_models"))
        state = _state_before_deferred_table()

        with patch(CALL_COMMAND) as mock_call:
            _signal(apps=state.apps)

        mock_call.assert_not_called()
