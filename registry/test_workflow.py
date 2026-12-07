from datetime import timedelta
from io import BytesIO, StringIO
from unittest.mock import patch
from decimal import Decimal

from django.contrib.gis.geos import Point
from django.core.management import call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image
from django.db import DatabaseError, connection, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import workflow as flow
from reports.forms import ReportSubmitForm
from accounts.models import User
from .models import (BOQItem, Zone, Contract, ContractCategory, Contractor, DamageCatalog, DamageDetection, Notification,
                     RepairTask, RepairTaskItem, ReportHistory, RoadReport, TaskInspection)


class RepairWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.task = RepairTask.objects.get(task_number="DEMO-RUSE-001")
        cls.official = User.objects.get(role="municipal_official")
        cls.worker = User.objects.get(role="contractor")
        cls.citizen = User.objects.get(role="citizen")
        cls.pothole = DamageCatalog.objects.get(damage_code="POTHOLE")

    def open_item(self):
        return RepairTaskItem.objects.get(task=self.task, active=True)

    def test_public_heatmap_counts_selected_estimates_once(self):
        private = self.new_report(25.97)
        known = self.new_report(25.97)
        flow.moderate(self.official.pk, known.pk, "verified", "Проверено")
        flow.prioritize(self.official.pk, known.pk, "critical", "Спешно")
        cells = self.client.get(reverse("damages:heatmap")).context["cells"]
        rows = [c["properties"] for c in cells]
        self.assertEqual(sum(r["density"] for r in rows), 6)
        self.assertEqual(sum(r["estimated"] for r in rows), 5)
        self.assertEqual(sum(r["cost"] or 0 for r in rows), 250)
        self.assertIn({"density": 1, "priority": "critical", "estimated": 0, "cost": None}, rows)
        self.assertTrue(all(c["geometry"]["type"] == "Polygon" for c in cells))
        self.assertNotContains(self.client.get(reverse("damages:heatmap")), str(private.pk))

    def test_average_uses_first_contractor_response_per_task(self):
        def assign(number):
            report = self.new_report()
            flow.moderate(self.official.pk, report.pk, "verified", "Проверено")
            return flow.assign(self.official.pk, number, self.task.contract_id, [report.pk],
                               timezone.now() + timedelta(days=7))

        url = reverse("damages:statistics")
        baseline = self.client.get(url).context["mean_hours"]
        assign("STILL-OPEN")
        changed = assign("DELAYED")
        flow.respond(self.worker.pk, changed.pk, "postpone_requested", "Дъжд")
        flow.revise(self.official.pk, changed.pk, timezone.now() + timedelta(days=5), "Нов срок")
        flow.respond(self.worker.pk, changed.pk, "accepted", team="A")
        Notification.objects.filter(related_task=changed, type="contractor_explanation").update(
            created_at=changed.created_at + timedelta(hours=2))
        RepairTask.objects.filter(pk=changed.pk).update(accepted_at=changed.created_at + timedelta(hours=8))
        refused = assign("REFUSED")
        flow.respond(self.worker.pk, refused.pk, "declined", "Няма екип")
        Notification.objects.filter(related_task=refused, type="contractor_explanation").update(
            created_at=refused.created_at + timedelta(hours=4))
        context = self.client.get(url).context
        self.assertEqual((context["tasks"], context["responded"]), (4, 3))
        self.assertAlmostEqual(context["mean_hours"], (baseline + 6) / 3)

    def test_closed_zone_takes_no_new_reports(self):
        zone = Zone.objects.get(code="DEMO_RUSE_EAST")
        Zone.objects.filter(pk=zone.pk).update(is_closed=True)
        self.client.force_login(self.citizen)
        found = self.client.get(reverse("reports:geocode"), {"lat": "43.84", "lng": "25.97"}).json()
        self.assertEqual((found["zones"], found["closed"]), ([], True))
        form = ReportSubmitForm(data={"catalog": self.pothole.pk, "latitude": "43.84", "longitude": "25.97"})
        self.assertIn("zone", form.errors)

    def test_deleting_a_zone_in_use_needs_its_name_and_removes_everything(self):
        west, east = (Zone.objects.get(code=code) for code in ("DEMO_RUSE", "DEMO_RUSE_EAST"))
        url = reverse("damages:delete_zone", args=[west.pk])
        kept = RoadReport.objects.filter(zone=east).count()
        self.client.force_login(self.official)
        self.assertEqual(self.client.post(url).status_code, 403)
        self.client.force_login(User.objects.create_user("zones@example.invalid", "Admin", role="admin"))
        contents = self.client.get(reverse("damages:zone_contents", args=[west.pk])).json()
        self.assertTrue(contents["reports"] and contents["streets"] and contents["tasks_deleted"])
        self.assertEqual(self.client.post(url, {}, content_type="application/json").status_code, 409)
        self.assertEqual(self.client.post(url, {"confirm_name": "wrong"}, content_type="application/json").status_code, 400)
        response = self.client.post(url, {"confirm_name": west.name_bg}, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Zone.objects.filter(pk=west.pk).exists())
        self.assertFalse(RepairTask.objects.filter(pk=self.task.pk).exists())
        self.assertEqual(RoadReport.objects.count(), kept)
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")  # no row is left pointing at a deleted one

    def test_only_an_admin_changes_catalog_prices(self):
        url, name = reverse("damages:catalog"), f"custom-{self.pothole.pk}"
        self.client.force_login(self.official)
        self.assertNotContains(self.client.get(url), name)
        self.assertEqual(self.client.post(url, {name: "40"}).status_code, 403)
        self.client.force_login(User.objects.create_user("prices@example.invalid", "Admin", role="admin"))
        self.assertContains(self.client.get(url), name)
        base = self.pothole.base_price_per_unit
        for value, expected in (("31.50", "31.50"), ("-1", "31.50"), ("abc", "31.50"), ("12,25", "12.25"), ("", "None")):
            self.client.post(url, {name: value})
            self.pothole.refresh_from_db()
            self.assertEqual(str(self.pothole.custom_price), expected)
        self.assertEqual(self.pothole.base_price_per_unit, base)

    def test_custom_price_replaces_the_price_list_in_new_estimates(self):
        DamageCatalog.objects.filter(pk=self.pothole.pk).update(custom_price=Decimal("40.00"))
        report = self.new_report()
        url = reverse("reports:measured_estimate", args=[report.pk])
        self.client.force_login(self.official)
        preview = self.client.post(url, {"area": "2", "action": "preview"})
        self.assertEqual(preview.context["total"], Decimal("80.00"))
        self.client.post(url, {"area": "2", "action": "confirm", "preview": preview.context["preview"]})
        detection = DamageDetection.objects.get(report=report)
        self.assertEqual((detection.analysis_source, detection.estimated_repair_cost),
                         ("custom_price_v1", Decimal("80.00")))
        self.assertContains(self.client.get(reverse("reports:registry_detail", args=[report.pk])), "40,00")

    def test_damage_names_follow_the_site_language(self):
        self.client.force_login(self.official)
        for language, name in (("en", "Pothole"), ("bg", "Дупка")):
            self.client.cookies["django_language"] = language
            self.assertContains(self.client.get(reverse("damages:catalog")), f"<td>{name}</td>", html=True)
        self.client.cookies["django_language"] = "en"
        response = self.client.get(reverse("damages:price_source"))
        self.assertIn("attachment", response["Content-Disposition"])
        # Reading to the end releases the file without closing the test's database connection.
        b"".join(response.streaming_content)

    def test_public_zone_and_street_statistics(self):
        west = Zone.objects.get(code="DEMO_RUSE")
        east = Zone.objects.get(code="DEMO_RUSE_EAST")
        west_street, east_street = west.street_set.get(), east.street_set.get()
        self.assertEqual(west_street.name_bg, east_street.name_bg)
        other = self.new_report(25.97)
        unknown = flow.submit(self.citizen.pk, self.pothole.pk, Point(25.97, 43.845, srid=4326),
                              "https://private.example/unknown")
        for report in (other, unknown):
            flow.moderate(self.official.pk, report.pk, "verified", "Проверено")
        private = self.new_report(25.97)
        index = self.client.get(reverse("damages:statistics"))
        self.assertEqual({pk: count for pk, _, count in index.context["zones"]}, {west.pk: 5, east.pk: 2})
        west_url = reverse("damages:stat_zone", args=[west.pk])
        west_page = self.client.get(west_url)
        self.assertEqual(west_page.context["streets"][0][2:], (5, 1, 0, Decimal("50.00")))
        self.assertEqual(sum(count for _, count in west_page.context["categories"]), 5)
        east_page = self.client.get(reverse("damages:stat_zone", args=[east.pk]))
        self.assertEqual([(row[0], row[2:]) for row in east_page.context["streets"]],
                         [(east_street.pk, (1, 1, 1, None)), (None, (1, 1, 1, None))])
        street_url = reverse("damages:stat_street", args=[east.pk, east_street.pk])
        self.assertContains(east_page, street_url)
        street = self.client.get(street_url)
        self.assertEqual([row[0] for row in street.context["reports"]], [other.pk])
        self.assertNotContains(street, str(private.pk)[:8])
        self.assertNotContains(street, other.original_image_url)
        self.assertEqual(self.client.get(reverse("damages:stat_street", args=[west.pk, east_street.pk])).status_code, 404)
        missing = self.client.get(reverse("damages:stat_without_street", args=[east.pk]))
        self.assertEqual([row[0] for row in missing.context["reports"]], [unknown.pk])
        item = self.open_item()
        attempt = flow.submit_proof(self.worker.pk, item.pk, "https://private.example/after")
        flow.inspect(self.official.pk, attempt.pk, positive=True, photo="https://private.example/control")
        self.assertEqual(self.client.get(west_url).context["streets"][0][2:], (5, 0, 0, 0))

    def test_group_inspection_and_notifications_through_site(self):
        reports = [self.new_report(25.95 + i * .001) for i in range(5)]
        for report in reports:
            flow.moderate(self.official.pk, report.pk, "verified", "Проверено")
        task = flow.assign(self.official.pk, "FIVE", self.task.contract_id, [r.pk for r in reports],
                           timezone.now() + timedelta(days=2))
        flow.respond(self.worker.pk, task.pk, "accepted", team="A")
        attempts = [flow.submit_proof(self.worker.pk, item.pk, "https://media.example.invalid/after")
                    for item in task.repairtaskitem_set.order_by("pk")]
        image = BytesIO()
        Image.effect_noise((320, 320), 60).save(image, "JPEG")

        def result(attempt, decision, notes=""):
            upload = SimpleUploadedFile("control.jpg", image.getvalue(), "image/jpeg")
            return self.client.post(reverse("repairs:verdict", args=[task.pk, attempt.pk]),
                                    {"decision": decision, "photo": upload, "notes": notes})

        def visit(attempt, decision="accept", notes=""):
            return self.client.post(reverse("repairs:visit", args=[task.pk, attempt.pk]),
                                    {"decision": decision, "notes": notes})

        fifth = attempts[-1]
        self.client.force_login(self.worker)
        self.assertEqual(visit(fifth).status_code, 403)
        self.client.force_login(self.official)
        self.assertEqual(visit(fifth, "decline", "Нужен е нов отчет").status_code, 302)
        self.assertEqual(visit(fifth).status_code, 409)
        fifth = attempts[-1] = flow.submit_proof(self.worker.pk, fifth.item_id, "https://media.example.invalid/retry")
        with patch("repairs.inspections.photos.save", return_value="https://media.example.invalid/control") as save:
            self.assertEqual(result(fifth, "approve").status_code, 409)
            for attempt in attempts:
                self.assertEqual(visit(attempt).status_code, 302)
                if attempt != fifth:
                    self.assertEqual(result(attempt, "approve").status_code, 302)
            self.assertEqual(result(fifth, "rework").status_code, 400)
            self.assertEqual(result(fifth, "rework", "Липсва уплътняване").status_code, 302)
            task.refresh_from_db()
            self.assertEqual(task.status, "rework_required")
            self.assertEqual(task.repairtaskitem_set.filter(report__status="repaired", active=False).count(), 4)
            last = flow.submit_proof(self.worker.pk, fifth.item_id, "https://media.example.invalid/final")
            self.assertEqual(visit(last).status_code, 302)
            self.assertEqual(result(last, "approve").status_code, 302)
            self.assertEqual(result(last, "approve").status_code, 409)
            self.assertEqual(save.call_count, 6)
        task.refresh_from_db()
        self.assertEqual(task.status, "approved")
        self.assertEqual(fifth.item.taskinspection_set.count(), 3)
        notice = Notification.objects.get(recipient_user=self.worker, related_task=task,
                                          related_report_id=fifth.item.report_id, message="rework_required")
        read = reverse("repairs:read_notification", args=[notice.pk])
        self.assertEqual(self.client.post(read).status_code, 404)
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(reverse("repairs:notifications")), read)
        self.assertEqual(self.client.post(read).status_code, 302)
        notice.refresh_from_db()
        self.assertTrue(notice.is_read)
        self.assertIsNotNone(notice.read_at)
        detail = self.client.get(reverse("repairs:assignment", args=[task.pk]))
        self.assertContains(detail, "Липсва уплътняване")
        photo = reverse("repairs:control_photo", args=[last.pk])
        self.assertContains(detail, photo)
        self.client.force_login(self.citizen)
        self.assertEqual(self.client.get(photo).status_code, 403)

    def test_contractor_reports_one_item_with_private_photo(self):
        first, second = self.new_report(), self.new_report(25.955)
        for report in (first, second):
            flow.moderate(self.official.pk, report.pk, "verified", "Проверено")
        task = flow.assign(self.official.pk, "PROOF", self.task.contract_id, [first.pk, second.pk],
                           timezone.now() + timedelta(days=2))
        item = task.repairtaskitem_set.get(report=first)
        url = reverse("repairs:submit_proof", args=[task.pk, item.pk])
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(url).status_code, 409)
        flow.respond(self.worker.pk, task.pk, "accepted", team="A")
        version = self.client.get(url).context["form"].initial["version"]
        buf = BytesIO()
        Image.effect_noise((320, 320), 60).save(buf, "JPEG")

        def send():
            return self.client.post(url, {"version": version, "notes": "Преасфалтирано",
                                          "photo": SimpleUploadedFile("after.jpg", buf.getvalue(), "image/jpeg")})

        with patch("repairs.proofs.photos.save", return_value="https://private.example/proof") as save:
            self.assertEqual(self.client.post(url, {"version": version}).status_code, 400)
            with patch("repairs.proofs.workflow.submit_proof", side_effect=DatabaseError), patch("repairs.proofs.photos.delete") as delete:
                self.assertEqual(send().status_code, 503)
                delete.assert_called_once_with(save.return_value)
            self.assertRedirects(send(), reverse("repairs:assignment", args=[task.pk]))
            self.assertEqual(send().status_code, 409)
            self.assertEqual(save.call_count, 2)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ("repaired_by_contractor", "assigned_to_task"))
        proof = item.taskinspection_set.get()
        photo = reverse("repairs:proof_photo", args=[proof.pk])
        self.client.force_login(self.official)
        page = self.client.get(reverse("repairs:assignment", args=[task.pk]))
        self.assertContains(page, proof.contractor_notes)
        self.assertContains(page, photo)
        self.assertNotContains(page, proof.contractor_proof_image_url)
        with patch("registry.photos.open_original", return_value={"Body": BytesIO(buf.getvalue()), "ContentType": "image/jpeg"}):
            response = self.client.get(photo)
            self.assertEqual(b"".join(response.streaming_content), buf.getvalue())
        self.client.force_login(self.citizen)
        self.assertEqual(self.client.get(photo).status_code, 403)
        other = User.objects.create(email="outside@proof.test", role="contractor",
                                    contractor=Contractor.objects.create(company_name="Друга фирма"))
        self.client.force_login(other)
        self.assertEqual(self.client.get(photo).status_code, 404)
        self.assertEqual(send().status_code, 404)

    def test_only_verified_reports_are_public(self):
        report = self.new_report()
        page, photo = (reverse(f"damages:public_{name}", args=[report.pk]) for name in ("report", "photo"))
        self.assertEqual(self.client.get(page).status_code, 404)
        self.assertEqual(self.client.get(photo).status_code, 404)
        flow.moderate(self.official.pk, report.pk, "verified", "Преглед")
        response = self.client.get(page)
        self.assertContains(response, photo)
        self.assertNotContains(response, reverse("reports:registry_detail", args=[report.pk]))
        self.assertContains(self.client.get(reverse("damages:map_geojson")), page)
        with patch("registry.photos.open_original",
                   return_value={"Body": BytesIO(b"photo"), "ContentType": "image/jpeg"}):
            self.assertEqual(b"".join(self.client.get(photo).streaming_content), b"photo")
        self.client.force_login(self.official)
        self.assertContains(self.client.get(page), reverse("reports:registry_detail", args=[report.pk]))

    def test_damage_register_lists_the_verified_reports(self):
        report = self.new_report()
        url, link = reverse("damages:register"), reverse("damages:public_report", args=[report.pk])
        self.assertNotContains(self.client.get(url), link)
        flow.moderate(self.official.pk, report.pk, "verified", "Преглед")
        self.assertContains(self.client.get(url), link)

    def new_report(self, x=25.953):
        return flow.submit(self.citizen.pk,self.pothole.pk,Point(x,43.84,srid=4326),
                           "https://media.example.invalid/before.jpg")

    def test_partial_acceptance_and_second_inspection(self):
        self.assertEqual(RoadReport.objects.filter(status="repaired").count(), 4)
        self.assertEqual(self.task.status, "rework_required")
        item = self.open_item()
        attempt = flow.submit_proof(self.worker.pk,item.pk,"https://media.example.invalid/second.jpg")
        flow.inspect(self.official.pk,attempt.pk)
        flow.inspect(self.official.pk,attempt.pk,positive=True,photo="https://media.example.invalid/checked.jpg")
        self.task.refresh_from_db()
        self.assertEqual(self.task.status,"approved")
        self.assertSetEqual(set(TaskInspection.objects.filter(item=item).values_list("is_positive_evaluation", flat=True)),
                            {True,False})
        self.assertEqual(RoadReport.objects.filter(status="repaired").count(),5)
        self.assertFalse(RepairTaskItem.objects.filter(active=True).exists())

    def test_nearby_is_suggestion_and_duplicate_tracks_root(self):
        report = self.new_report(25.94902)
        self.assertIn(self.open_item().report_id, [row[0] for row in flow.nearby(report.pk)])
        self.assertIsNone(report.parent_report_id)
        with connection.cursor() as cursor:
            cursor.execute("SELECT effective_status,submission_count FROM patch_report_progress WHERE parent_report_id IS NOT NULL")
            self.assertEqual(cursor.fetchone(),("repaired",2))

    def test_failed_inspection_keeps_item_open(self):
        item = self.open_item()
        attempt = flow.submit_proof(self.worker.pk,item.pk,"https://media.example.invalid/again.jpg")
        with self.assertRaises(ValueError):
            flow.inspect(self.official.pk,attempt.pk,positive=True)
        with self.assertRaises(ValueError):
            flow.inspect(self.official.pk,attempt.pk,positive=False,photo="https://media.example.invalid/x.jpg")
        with self.assertRaises(DatabaseError), transaction.atomic():
            RoadReport.objects.filter(pk=item.report_id).update(status="repaired")
        attempt.refresh_from_db()
        self.assertIsNone(attempt.is_positive_evaluation)

    def test_audit_and_generated_cost(self):
        report = self.new_report()
        flow.prioritize(self.official.pk,report.pk,"high","Опасно място")
        change = ReportHistory.objects.get(report=report,old_priority="medium")
        self.assertEqual((change.changed_by_user_id,change.new_priority,change.change_reason),
                         (self.official.pk,"high","Опасно място"))
        self.assertEqual(BOQItem.objects.first().total_line_cost,Decimal("50.00"))

    def test_wrong_actor_or_firm_cannot_report_work(self):
        item = self.open_item()
        with self.assertRaises(PermissionError):
            flow.submit_proof(self.citizen.pk,item.pk,"https://media.example.invalid/bad.jpg")
        firm = Contractor.objects.create(company_name="Друга",eik_bulstat="OTHER")
        other = User.objects.create(email="other@patch.example",full_name="Other",password="!",
                                    role="contractor",contractor=firm)
        with self.assertRaises(DatabaseError), transaction.atomic():
            flow.submit_proof(other.pk,item.pk,"https://media.example.invalid/bad.jpg")

    def test_contract_scope_and_expiry_rollback_whole_assignment(self):
        report = self.new_report()
        flow.moderate(self.official.pk,report.pk,"verified","Проверено")
        today = timezone.localdate()
        for expired in [True,False]:
            contract = Contract.objects.create(contractor=self.worker.contractor,contract_number=str(expired),
                    valid_from=today-timedelta(days=4),valid_until=today+timedelta(days=-1 if expired else 1))
            ContractCategory.objects.create(contract=contract,category="road_surface" if expired else "street_lighting")
            with self.assertRaises(DatabaseError), transaction.atomic():
                flow.assign(self.official.pk,"INVALID",contract.pk,[report.pk],timezone.now()+timedelta(days=1))
        self.assertFalse(RepairTask.objects.filter(task_number="INVALID").exists())
        report.refresh_from_db()
        self.assertEqual(report.status,"verified")

    def test_selection_and_double_assignment(self):
        item = self.open_item()
        with self.assertRaises(DatabaseError), transaction.atomic():
            DamageDetection.objects.create(report=item.report,catalog=self.pothole,confidence=1,raw_bbox=[],is_selected=True)
        with self.assertRaises(DatabaseError), transaction.atomic():
            flow.assign(self.official.pk,"DUP",self.task.contract_id,[item.report_id],timezone.now()+timedelta(days=1))
        self.assertFalse(RepairTask.objects.filter(task_number="DUP").exists())

    def test_assign_two_reports_through_site(self):
        reports = [self.new_report(), self.new_report(25.955)]
        for report in reports:
            flow.moderate(self.official.pk, report.pk, "verified", "Проверено")
        url = reverse("repairs:assign")
        listing = reverse("repairs:assignments")
        self.client.force_login(self.official)
        self.assertContains(self.client.get(url), self.task.contract.contract_number)
        data = {"contract": self.task.contract_id, "reports": [r.pk for r in reports],
                "deadline": (timezone.localtime() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
                "instructions": "Тестово възлагане"}
        self.assertRedirects(self.client.post(url, data), listing)
        task = RepairTask.objects.get(instructions=data["instructions"])
        self.assertEqual(task.repairtaskitem_set.count(), 2)
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertEqual(RepairTask.objects.filter(instructions=data["instructions"]).count(), 1)
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(listing), task.task_number)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        other = User.objects.create(email="another@example.test", role="contractor",
                                    contractor=Contractor.objects.create(company_name="Друга фирма"))
        self.client.force_login(other)
        self.assertNotContains(self.client.get(listing), task.task_number)
        self.client.force_login(self.citizen)
        self.assertEqual(self.client.get(listing).status_code, 403)

    def test_rerun_demo_preserves_work(self):
        call_command("seed_demo",stdout=StringIO())
        self.assertEqual(RoadReport.objects.count(),6)
        self.assertEqual(TaskInspection.objects.count(),5)

    def test_database_permissions(self):
        with connection.cursor() as cursor:
            for role,table,privilege,expected in [
                ("patch_app","report_history","INSERT",False),("patch_app","report_history","UPDATE",False),
                ("patch_reader","users","SELECT",False),("patch_reader","road_reports","SELECT",False),
                ("patch_reader","patch_public_map","SELECT",True),("patch_app","road_reports","INSERT",True),
            ]:
                cursor.execute("SELECT has_table_privilege(%s,%s,%s)",[role,table,privilege])
                self.assertEqual(cursor.fetchone()[0],expected)

    def test_release_on_decline_and_reassignment(self):
        report=self.new_report()
        flow.moderate(self.official.pk,report.pk,"verified","Преглед")
        due=timezone.now()+timedelta(days=3)
        task=flow.assign(self.official.pk,"FIRST",self.task.contract_id,[report.pk],due)
        flow.respond(self.worker.pk,task.pk,"postpone_requested","Дъжд")
        flow.revise(self.official.pk,task.pk,due+timedelta(days=1),"Нов срок")
        flow.respond(self.worker.pk,task.pk,"declined","Няма свободен екип")
        second=flow.assign(self.official.pk,"SECOND",self.task.contract_id,[report.pk],due)
        flow.cancel(self.official.pk,second.pk,"Отложено от общината")
        report.refresh_from_db()
        self.assertEqual(report.status,"verified")
        self.assertEqual(RepairTaskItem.objects.filter(report=report,active=True).count(),0)

    def test_assignment_responses_through_site(self):
        report = self.new_report()
        flow.moderate(self.official.pk, report.pk, "verified", "Преглед")
        due = timezone.now() + timedelta(days=3)
        task = flow.assign(self.official.pk, "WEB", self.task.contract_id, [report.pk], due)
        url = reverse("repairs:assignment", args=[task.pk])

        def submit(action, **fields):
            page = self.client.get(url, {"action": action})
            version = page.context["form"].initial["version"]
            return self.client.post(url, {"action": action, "version": version, **fields})

        self.client.force_login(self.worker)
        self.assertEqual(submit("accepted", team=" ").status_code, 400)
        self.assertEqual(submit("declined", reason=" ").status_code, 400)
        self.assertEqual(self.client.post(url, {"action": "cancel"}).status_code, 403)
        self.assertRedirects(submit("postpone_requested", reason="Дъжд"), url)
        stale = self.client.get(url, {"action": "accepted"}).context["form"].initial["version"]
        self.client.force_login(self.official)
        self.assertContains(self.client.get(url), "Дъжд")
        self.assertRedirects(submit("revise", deadline=due.isoformat(), instructions="Нов участък",
                                    reason="Съгласуван срок"), url)
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(url), "Съгласуван срок")
        self.assertEqual(self.client.post(url, {"action": "accepted", "team": "A", "version": stale}).status_code, 409)
        self.assertRedirects(submit("accepted", team="Екип А"), url)
        self.assertContains(self.client.get(url), "Екип А")
        self.client.force_login(self.official)
        self.assertRedirects(submit("cancel", reason="Отменен ремонт"), url)
        self.assertContains(self.client.get(url), "Отменен ремонт")
        task = flow.assign(self.official.pk, "WEB-2", self.task.contract_id, [report.pk], due)
        url = reverse("repairs:assignment", args=[task.pk])
        other = User.objects.create(email="outside@example.test", role="contractor",
                                    contractor=Contractor.objects.create(company_name="Друг изпълнител"))
        self.client.force_login(other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {"action": "declined"}).status_code, 404)
        self.client.force_login(self.worker)
        self.assertRedirects(submit("declined", reason="Няма екип"), url)
        report.refresh_from_db()
        self.assertEqual(report.status, "verified")
        self.assertFalse(RepairTaskItem.objects.filter(report=report, active=True).exists())
