from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db.migrations.executor import MigrationExecutor

from registry.management.scratch import temporary_database


class Command(BaseCommand):
    help = "Exercise up, down and up in a new disposable PostGIS database."

    def handle(self, *args, **options):
        with temporary_database() as scratch:
            alias = scratch.alias
            baseline = [
                ("accounts", "0004_email_verified"), ("reports", "0003_report_votes"),
                ("damages", "0004_backfill_cost_estimates"), ("repairs", "0004_one_task_per_report"),
                ("vision", "0001_initial"),
            ]
            executor = MigrationExecutor(scratch)
            executor.migrate(baseline)
            old = executor.loader.project_state(baseline).apps
            users = old.get_model("accounts", "User").objects.using(alias)
            profiles = old.get_model("accounts", "ContractorProfile").objects.using(alias)
            worker = users.create(email="worker@example.invalid", password="!", full_name="Worker", role="contractor")
            official = users.create(email="official@example.invalid", password="!", full_name="Official", role="inspector")
            profile = profiles.create(user_id=worker.pk, company_name="Original company")
            call_command("migrate", database=alias, interactive=False, verbosity=0)
            self.check_state(scratch, True)
            call_command("migrate", "registry", "zero", database=alias, interactive=False, verbosity=0)
            self.check_state(scratch, False)
            if (users.get(pk=official.pk).role != "inspector" or users.get(pk=worker.pk).role != "contractor"
                    or profiles.get(pk=profile.pk, user_id=worker.pk).company_name != "Original company"):
                raise CommandError("Rollback changed the legacy accounts or company")
            tables = set(scratch.introspection.table_names())
            expected = {"road_reports", "report_history", "repair_tasks", "repair_tasks_damages",
                        "damage_catalog", "damage_detections", "boq_items"}
            if not expected <= tables or any(name.startswith("prototype_") for name in tables):
                raise CommandError("Legacy table names were not restored")
            for app, model in (("repairs", "RepairTask"), ("reports", "RoadReport")):
                list(old.get_model(app, model).objects.using(alias).all()[:1])
            call_command("migrate", database=alias, interactive=False, verbosity=0)
            self.check_state(scratch, True)
            from accounts.models import User
            current = User.objects.using(alias)
            if (current.get(pk=official.pk).role != "municipal_official" or
                    current.select_related("contractor").get(pk=worker.pk).contractor.company_name != "Original company"):
                raise CommandError("Reapplication changed the account role or company")
            self.stdout.write("OK: populated prototype -> stage one -> prototype -> stage one.")

    @staticmethod
    def check_state(database, installed):
        with database.cursor() as cursor:
            cursor.execute("""SELECT to_regclass('public.prototype_road_reports') IS NOT NULL,
                to_regclass('public.city_districts') IS NOT NULL,
                to_regclass('public.patch_public_map') IS NOT NULL,
                to_regtype('public.report_status') IS NOT NULL,
                EXISTS (SELECT FROM django_migrations WHERE app='registry')""")
            if cursor.fetchone() != (installed,) * 5:
                raise CommandError("Unexpected schema after migration")
