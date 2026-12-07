from datetime import timedelta
from decimal import Decimal

from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from registry.management.scratch import temporary_database


BASELINE = ("registry", "0004_workflow")
# Keep this fixture tied to the old schema, independently of the current backend.
TRACKED = ("RoadReport", "RepairTask", "RepairTaskItem", "TaskInspection", "ReportHistory",
           "DamageDetection", "BOQItem", "Notification")


def seed_baseline(db, apps):
    def rows(name):
        return apps.get_model("accounts" if name == "User" else "registry", name).objects.using(db.alias)

    firm = rows("Contractor").create(company_name="Test firm", eik_bulstat="TEST")
    today = timezone.localdate()
    contract = rows("Contract").create(contractor=firm, contract_number="TEST-1",
        valid_from=today - timedelta(days=1), valid_until=today + timedelta(days=7))
    rows("ContractCategory").create(contract=contract, category="road_surface")
    official = rows("User").create(email="official@example.invalid", full_name="Inspector",
                                   password="!", role="municipal_official")
    worker = rows("User").create(email="worker@example.invalid", full_name="Worker",
                                 password="!", role="contractor", contractor=firm)
    # Names from the old schema: this fixture is written before the zone rename.
    district = rows("CityDistrict").create(code="TEST", name_bg="Тестов район",
        boundary_geom=MultiPolygon(Polygon.from_bbox((25.94,43.83,25.96,43.85)), srid=4326))
    catalog = rows("DamageCatalog").create(damage_code="HOLE", category="road_surface",
        name_bg="Дупка", unit_of_measure="м²", base_price_per_unit=25)
    report = rows("RoadReport").create(district=district, geom=Point(25.95,43.84,srid=4326),
        catalog=catalog, original_image_url="https://example.invalid/before.jpg")
    detection = rows("DamageDetection").create(report=report, catalog=catalog, confidence=1,
        raw_bbox=[0,0,1,1], is_selected=True, estimated_repair_cost=50)
    rows("BOQItem").create(detection=detection, material_or_service="Repair", quantity=2,
                          unit="м²", unit_rate=25)
    rows("RoadReport").filter(pk=report.pk).update(status="verified")
    task = rows("RepairTask").create(task_number="UPGRADE-1", contract=contract,
        assigned_by_user=official, deadline=timezone.now()+timedelta(days=1))
    item = rows("RepairTaskItem").create(report=report, task=task)
    rows("RepairTask").filter(pk=task.pk).update(status="accepted", accepted_at=timezone.now())
    inspection = rows("TaskInspection").create(item=item, contractor_user=worker,
        contractor_proof_image_url="https://example.invalid/proof.jpg")
    rows("TaskInspection").filter(pk=inspection.pk).update(inspector_user=official,
        inspection_accepted=True, is_positive_evaluation=False, inspected_at=timezone.now(),
        inspection_image_url="https://example.invalid/control.jpg", inspection_data_notes="За доработка")
    return district.pk


def snapshot(db, historical_apps, renamed=None):
    result = {}
    for name in TRACKED:
        meta = historical_apps.get_model("registry", name)._meta
        # Compare the baseline columns; later migrations may add some or rename district_id.
        columns = [(renamed or {}).get(field.column, field.column) for field in meta.concrete_fields]
        with db.cursor() as cursor:
            cursor.execute(f"SELECT {', '.join(columns)} FROM {meta.db_table} ORDER BY {meta.pk.column}")
            rows = cursor.fetchall()
        if not rows:
            raise CommandError(f"Empty upgrade fixture for {name}")
        result[name] = rows
    return result


class Command(BaseCommand):
    help = "Upgrade a populated 0004 database to the latest version and verify its records."

    def handle(self, *args, **options):
        with temporary_database() as db:
            call_command("migrate", *BASELINE, database=db.alias, interactive=False, verbosity=0)
            apps = MigrationExecutor(db).loader.project_state([BASELINE]).apps
            zone_id = seed_baseline(db, apps)
            before = snapshot(db, apps)
            call_command("migrate", database=db.alias, interactive=False, verbosity=0)
            after = snapshot(db, apps, {"district_id": "zone_id"})
            for name in TRACKED:
                if after[name] != before[name]:
                    raise CommandError(f"Historical records changed during upgrade: {name}")
            with db.cursor() as cursor:
                cursor.execute("""SELECT report_count, estimated_reports, estimated_eur
                                  FROM patch_street_budget WHERE zone_id=%s""", [zone_id])
                if cursor.fetchall() != [(1, 1, Decimal("50.00"))]:
                    raise CommandError("Unexpected street budget after upgrade")
        self.stdout.write("OK: populated 0004 -> latest; repair, inspection, history and budget verified.")
