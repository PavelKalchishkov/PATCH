from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.gis.geos import Point
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from accounts.models import User
from registry import workflow
from registry.demo_geography import seed_geography
from registry.models import Contract, ContractCategory, Contractor, DamageCatalog, RepairTask, RoadReport


def _jpeg_upload(name="photo.jpg"):
    buf = BytesIO()
    Image.effect_noise((320, 320), 50).save(buf, "JPEG")
    return SimpleUploadedFile(name, buf.getvalue(), "image/jpeg")


class ContractManagementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed_geography()
        cls.admin = User.objects.create_user(
            email="contracts-admin@example.test", full_name="Admin", role="admin",
            is_staff=True, is_superuser=True,
        )
        cls.official = User.objects.create_user(
            email="contracts-official@example.test", full_name="Official", role="municipal_official",
        )
        cls.citizen = User.objects.create_user(
            email="contracts-citizen@example.test", full_name="Citizen", role="citizen",
        )
        cls.firm = Contractor.objects.create(company_name="Електро Русе ООД", eik_bulstat="117000111")
        cls.contractor = User.objects.create_user(
            email="contracts-worker@example.test", full_name="Worker", role="contractor", contractor=cls.firm,
        )

    def test_permissions_and_database_delete_grant(self):
        for url in (
            reverse("repairs:contracts"),
            reverse("repairs:contract_create"),
            reverse("repairs:contractor_create"),
        ):
            self.client.force_login(self.citizen)
            self.assertEqual(self.client.get(url).status_code, 403)
            self.client.force_login(self.contractor)
            self.assertEqual(self.client.get(url).status_code, 403)
            self.client.force_login(self.official)
            self.assertEqual(self.client.get(url).status_code, 200)
        with connection.cursor() as cursor:
            cursor.execute("SELECT has_table_privilege('patch_app', 'contract_categories', 'DELETE')")
            self.assertTrue(cursor.fetchone()[0])

    def test_contractor_and_contract_crud_and_scope_updates(self):
        self.client.force_login(self.official)
        create_firm = reverse("repairs:contractor_create")
        for idx, name in enumerate(("Фирма без ЕИК 1", "Фирма без ЕИК 2"), start=1):
            resp = self.client.post(create_firm, {"company_name": name, "eik_bulstat": "  ", "is_active": "on"})
            self.assertRedirects(resp, reverse("repairs:contracts"))
            self.assertEqual(Contractor.objects.filter(eik_bulstat__isnull=True).count(), idx)

        firm = Contractor.objects.get(company_name="Фирма без ЕИК 1")
        self.assertRedirects(
            self.client.post(reverse("repairs:contractor_edit", args=[firm.pk]), {
                "company_name": "Фирма без ЕИК 1 - обновена", "eik_bulstat": "999888777",
                "contact_person": "Иван Петров", "is_active": "on",
            }),
            reverse("repairs:contracts"),
        )
        firm.refresh_from_db()
        self.assertEqual((firm.company_name, firm.eik_bulstat), ("Фирма без ЕИК 1 - обновена", "999888777"))

        today = timezone.localdate()
        create_contract = reverse("repairs:contract_create")
        self.assertEqual(self.client.post(create_contract, {
            "contractor": str(firm.pk), "contract_number": "C-BAD-DATES",
            "valid_from": str(today), "valid_until": str(today - timedelta(days=1)),
            "categories": ["street_lighting"], "is_active": "on",
        }).status_code, 400)
        self.assertEqual(self.client.post(create_contract, {
            "contractor": str(firm.pk), "contract_number": "C-NO-CATS",
            "valid_from": str(today), "valid_until": str(today + timedelta(days=30)),
            "is_active": "on",
        }).status_code, 400)

        self.assertRedirects(self.client.post(create_contract, {
            "contractor": str(firm.pk), "contract_number": "C-MULTI-2026",
            "valid_from": str(today), "valid_until": str(today + timedelta(days=60)),
            "categories": ["street_lighting", "traffic_signaling"], "is_active": "on",
        }), reverse("repairs:contracts"))
        contract = Contract.objects.get(contract_number="C-MULTI-2026")
        self.assertEqual(
            set(contract.contractcategory_set.values_list("category", flat=True)),
            {"street_lighting", "traffic_signaling"},
        )

        self.assertRedirects(self.client.post(reverse("repairs:contract_edit", args=[contract.pk]), {
            "contractor": str(firm.pk), "contract_number": "C-MULTI-2026",
            "valid_from": str(today), "valid_until": str(today + timedelta(days=90)),
            "categories": ["street_lighting", "public_facilities"], "is_active": "on",
        }), reverse("repairs:contracts"))
        self.assertEqual(
            set(contract.contractcategory_set.values_list("category", flat=True)),
            {"street_lighting", "public_facilities"},
        )

    def test_end_to_end_non_road_repair_via_site_contract(self):
        lamp = DamageCatalog.objects.get(damage_code="STREETLIGHT_OUT")
        report = workflow.submit(
            self.citizen.pk, lamp.pk, Point(25.95, 43.84, srid=4326), "https://private.example/lamp"
        )
        self.client.force_login(self.official)
        est_url = reverse("reports:universal_estimate", args=[report.pk])
        preview = self.client.post(est_url, {"mode": "quick", "quantity": "2", "unit_rate": "110.00", "action": "preview"})
        self.client.post(est_url, {
            "mode": "quick", "quantity": "2", "unit_rate": "110.00",
            "preview": preview.context["preview"], "action": "confirm",
        })
        report.refresh_from_db()
        self.assertEqual(report.status, "verified")

        today = timezone.localdate()
        self.client.post(reverse("repairs:contract_create"), {
            "contractor": str(self.firm.pk), "contract_number": "LIGHT-2026-01",
            "valid_from": str(today), "valid_until": str(today + timedelta(days=90)),
            "categories": ["street_lighting"], "is_active": "on",
        })
        contract = Contract.objects.get(contract_number="LIGHT-2026-01")
        assign_page = self.client.get(reverse("repairs:assign"))
        self.assertContains(assign_page, "LIGHT-2026-01")
        self.assertContains(assign_page, "Улично осветление")

        deadline = (timezone.now() + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M")
        self.assertRedirects(self.client.post(reverse("repairs:assign"), {
            "contract": str(contract.pk), "reports": [str(report.pk)],
            "deadline": deadline, "instructions": "Подмяна на два осветителя",
        }), reverse("repairs:assignments"))
        task = RepairTask.objects.get(contract=contract)
        item = task.repairtaskitem_set.get()

        self.client.force_login(self.contractor)
        self.assertRedirects(self.client.post(reverse("repairs:start", args=[task.pk]), {
            "finish_from": str(today + timedelta(days=1)),
            "finish_to": str(today + timedelta(days=3)),
        }), reverse("repairs:assignments"))
        proof_url = reverse("repairs:submit_proof", args=[task.pk, item.pk])
        version = self.client.get(proof_url).context["form"].initial["version"]
        with patch("repairs.proofs.photos.save", return_value="https://private.example/proof-lamp"):
            self.assertRedirects(
                self.client.post(proof_url, {"version": version, "notes": "Монтирани LED тела", "photo": _jpeg_upload()}),
                reverse("repairs:assignment", args=[task.pk]),
            )

        self.client.force_login(self.official)
        attempt = item.taskinspection_set.get()
        self.assertRedirects(
            self.client.post(reverse("repairs:visit", args=[task.pk, attempt.pk]), {"decision": "accept"}),
            reverse("repairs:assignment", args=[task.pk]),
        )
        with patch("repairs.inspections.photos.save", return_value="https://private.example/control-lamp"):
            self.assertRedirects(
                self.client.post(reverse("repairs:verdict", args=[task.pk, attempt.pk]), {
                    "decision": "approve", "photo": _jpeg_upload("control.jpg"), "notes": "Свети нормално",
                }),
                reverse("repairs:assignment", args=[task.pk]),
            )

        report.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual((report.status, task.status), ("repaired", "approved"))
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM patch_street_budget")
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_registry_admin_pages_load(self):
        self.client.force_login(self.admin)
        for url in (
            "/admin/registry/contractor/",
            "/admin/registry/contract/",
            "/admin/registry/damagecatalog/",
            "/admin/registry/pricebook/",
            "/admin/registry/zone/",
        ):
            self.assertEqual(self.client.get(url).status_code, 200)
