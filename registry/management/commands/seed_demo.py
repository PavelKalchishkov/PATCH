from datetime import timedelta

from django.contrib.auth.hashers import make_password
from django.contrib.gis.geos import LineString, MultiLineString, MultiPolygon, Point, Polygon
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from registry import workflow as flow
from accounts.models import User
from registry.models import (BOQItem, CityDistrict, Contract, ContractCategory, Contractor, DamageCatalog,
                             DamageDetection, RepairTask, Street, RepairTaskItem)


CATALOG = [
    ("POTHOLE", "road_surface", "Дупка", "м²", True),
    ("CRACK", "road_surface", "Пукнатина", "м", True),
    ("BROKEN_CURB", "sidewalk_curb", "Счупен бордюр", "м", False),
    ("STREETLIGHT_OUT", "street_lighting", "Неработеща лампа", "бр.", False),
    ("TRAFFIC_LIGHT_FAULT", "traffic_signaling", "Повреден светофар", "бр.", False),
    ("FALLEN_TREE", "trees_greenery", "Паднало дърво", "бр.", False),
    ("BUS_STOP", "public_facilities", "Повредена спирка", "бр.", False),
]


class Command(BaseCommand):
    help = "Create the synthetic Ruse workshop data once, in one transaction."

    @transaction.atomic
    def handle(self, *args, **options):
        with connection.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(764302581)")
        number = "DEMO-RUSE-001"
        if RepairTask.objects.filter(task_number=number).exists():
            self.stdout.write("Demo already present.")
            return
        if CityDistrict.objects.exists() or DamageCatalog.objects.exists():
            raise CommandError("Demo requires a clean workspace with no existing registry data.")
        district = CityDistrict.objects.create(code="DEMO_RUSE", name_bg="Русе – демонстрационен район",
            boundary_geom=MultiPolygon(Polygon.from_bbox((25.94,43.83,25.96,43.85)), srid=4326),
            center_geom=Point(25.95,43.84,srid=4326))
        Street.objects.create(district=district,name_bg="Демонстрационна",
            line_geom=MultiLineString(LineString((25.94,43.84),(25.96,43.84)),srid=4326))
        catalog = {}
        for code, category, name, unit, area in CATALOG:
            catalog[code] = DamageCatalog.objects.create(damage_code=code, category=category,
                name_bg=name, unit_of_measure=unit, requires_area_calc=area, base_price_per_unit=25)
        firm = Contractor.objects.create(company_name="Демо ремонти", eik_bulstat="DEMO-FIRM")
        today = timezone.localdate()
        contract = Contract.objects.create(contractor=firm,contract_number="DEMO-CONTRACT",
            valid_from=today-timedelta(days=30),valid_until=today+timedelta(days=365))
        ContractCategory.objects.create(contract=contract,category="road_surface")
        users = {}
        for role in ("citizen","municipal_official","admin","contractor"):
            users[role] = User.objects.create(email=f"{role}@patch.example",full_name=f"Демо {role}",
                role=role,contractor=firm if role=="contractor" else None,password=make_password(None))
        citizen, official, admin, worker = [users[r].pk for r in ("citizen","municipal_official","admin","contractor")]
        ids = []
        photo = "https://media.example.invalid/demo"
        for n in range(5):
            report = flow.submit(citizen,catalog["POTHOLE"].pk,Point(25.945+n*0.001,43.84,srid=4326),
                f"{photo}/before-{n}.jpg", f"Демо дупка {n+1}")
            detection = DamageDetection.objects.create(report=report,catalog=catalog["POTHOLE"],
                confidence="0.950",raw_bbox=[0.2,0.3,0.5,0.6],is_selected=True,is_confirmed_by_human=True,
                estimated_repair_cost=50)
            BOQItem.objects.create(detection=detection,material_or_service="Демо настилка",quantity=2,unit="м²",unit_rate=25)
            flow.moderate(admin,report.pk,"verified","Проверено за демонстрацията")
            ids.append(report.pk)
        duplicate = flow.submit(citizen,catalog["POTHOLE"].pk,Point(25.94502,43.84,srid=4326),
                                 f"{photo}/repeat.jpg","Повторно съобщение")
        flow.merge(admin,duplicate.pk,ids[0],"Същата дупка е потвърдена при преглед")
        flow.prioritize(official,ids[0],"high","Дупка на натоварен участък")
        task = flow.assign(official,number,contract.pk,ids,timezone.now()+timedelta(days=14))
        flow.respond(worker,task.pk,"accepted",team="Демо екип")
        for n, report_id in enumerate(ids):
            item = RepairTaskItem.objects.get(task=task,report_id=report_id)
            attempt = flow.submit_proof(worker,item.pk,f"{photo}/proof-{n}.jpg")
            flow.inspect(official,attempt.pk,positive=n<4,photo=f"{photo}/inspection-{n}.jpg",
                         notes="Прието" if n<4 else "Нужно е допълнително уплътняване")
        self.stdout.write("DEMO-RUSE-001: 4 repaired, 1 returned for rework; 1 linked duplicate.")
