from apps.data_migrations.management.commands.base import IdempotentCommand, get_affected_teams_data
from apps.ocs_notifications.notifications import AffectedResources, deprecated_model_notification
from apps.service_providers.llm_service.default_models import get_deprecated_models
from apps.service_providers.models import LlmProviderModel
from apps.teams.models import Team


class Command(IdempotentCommand):
    help = "Notify teams about deprecated LLM models and recommended replacements"
    migration_name = "notify_deprecated_models"
    # The sync marks models deprecated and seeds replacement models.
    deferred_run_after = ("sync_llm_models",)
    disable_audit = True

    def perform_migration(self, dry_run=False):
        deprecated_with_replacement = get_deprecated_models()
        if not deprecated_with_replacement:
            self.stdout.write(self.style.SUCCESS("No deprecated models found"))
            return None

        # Find DB records for each deprecated model
        db_models = []  # list of (db_model, model_name, replacement_name)
        for (provider_type, model_name), replacement in deprecated_with_replacement.items():
            try:
                db_model = LlmProviderModel.objects.get(team=None, type=provider_type, name=model_name)
                db_models.append((db_model, model_name, replacement))
            except LlmProviderModel.DoesNotExist:
                if self.verbosity > 1:
                    self.stdout.write(f"  Model not in DB: {provider_type}/{model_name}")

        if not db_models:
            self.stdout.write(self.style.SUCCESS("No deprecated models found in database"))
            return None

        # For each deprecated model, find affected teams
        # Structure: {db_model_id: (teams_data, model_name, replacement)}
        # teams_data: {team_id: {"chatbots": set, "pipelines": set}}
        affected_by_model = {}

        for db_model, _model_name, replacement in db_models:
            affected_by_model[db_model.id] = (
                get_affected_teams_data(db_model),
                f"{db_model.type}/{db_model.name}",
                replacement,
            )

        total_affected = sum(len(td) for td, _, _ in affected_by_model.values())
        self.stdout.write(f"Found {len(db_models)} deprecated models affecting {total_affected} team(s)")

        if self.verbosity > 1:
            all_team_ids = {tid for td, _, _ in affected_by_model.values() for tid in td}
            teams = {t.id: t for t in Team.objects.filter(id__in=all_team_ids)}
            for teams_data, model_name, replacement in affected_by_model.values():
                self.stdout.write(f"\n  Model: {model_name} → {replacement}")
                for team_id, data in teams_data.items():
                    self.stdout.write(f"    Team: {teams[team_id].name}")
                    self.stdout.write(f"      Chatbots: {sorted(data['chatbots'])}")
                    self.stdout.write(f"      Pipelines: {sorted(data['pipelines'])}")
                    self.stdout.write(f"      Evaluators: {sorted(data['evaluators'])}")

        if dry_run:
            return f"Would notify {total_affected} team(s)"

        # Send notifications: once per deprecated model per affected team
        all_team_ids = {tid for td, _, _ in affected_by_model.values() for tid in td}
        teams_objs = {t.id: t for t in Team.objects.filter(id__in=all_team_ids)}

        total_notified = 0
        for teams_data, model_name, replacement in affected_by_model.values():
            for team_id, data in teams_data.items():
                deprecated_model_notification(
                    team=teams_objs[team_id],
                    model_name=model_name,
                    replacement_model_name=replacement,
                    affected=AffectedResources(
                        chatbots=data["chatbots"],
                        pipelines=data["pipelines"],
                        evaluators=data["evaluators"],
                    ),
                )
                total_notified += 1

        self.stdout.write(self.style.SUCCESS(f"Notified {total_notified} team(s)"))
        return f"Notified {total_notified} team(s)"
