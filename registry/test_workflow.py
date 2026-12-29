import json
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
                     RepairTask, RepairTaskItem, ReportHistory, RoadReport, Street, TaskInspection)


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

    def test_heatmap_page_uses_only_the_street_layer(self):
        response = self.client.get(reverse("damages:heatmap"))
        self.assertContains(response, reverse("damages:heatmap_streets"))
        self.assertNotContains(response, 'id="heat-cells"')
        self.assertNotContains(response, 'data-mode="density"')

    @patch("damages.statistics._ruse_road_geometries", return_value=(None, "[]"))
    def test_street_heatmap_counts_only_public_unrepaired_reports_by_street(self, _source):
        west = Street.objects.get(zone__code="DEMO_RUSE")
        east = Street.objects.get(zone__code="DEMO_RUSE_EAST")
        url = reverse("damages:heatmap_streets")
        initial = self.client.get(url).json()["features"]
        rows = {feature["id"]: feature["properties"] for feature in initial}
        self.assertEqual((rows[west.pk]["active"], rows[west.pk]["estimated"], rows[west.pk]["cost"]), (1, 1, 50))
        self.assertEqual((rows[east.pk]["active"], rows[east.pk]["priority"], rows[east.pk]["cost"]), (0, None, None))

        self.new_report(25.97)  # Pending review, still excluded from the street totals.
        west_report = self.new_report()
        east_report = self.new_report(25.97)
        unmatched = flow.submit(self.citizen.pk, self.pothole.pk, Point(25.953, 43.845, srid=4326),
                                "https://media.example.invalid/without-street.jpg")
        self.assertIsNone(unmatched.street_id)
        for report in (west_report, east_report, unmatched):
            flow.moderate(self.official.pk, report.pk, "verified", "Проверено")
        flow.prioritize(self.official.pk, west_report.pk, "critical", "Спешно")

        response = self.client.get(url)
        self.assertEqual(response.headers["Content-Type"], "application/geo+json")
        features = {feature["id"]: feature for feature in response.json()["features"]}
        self.assertEqual(features[west.pk]["geometry"]["type"], "MultiLineString")
        west_props, east_props = features[west.pk]["properties"], features[east.pk]["properties"]
        self.assertEqual(west_props["street"], east_props["street"])
        self.assertNotEqual(west_props["zone"], east_props["zone"])
        self.assertEqual(west_props["url"], reverse("damages:stat_street", args=[west.zone_id, west.pk]))
        self.assertEqual((west_props["active"], west_props["priority"], west_props["estimated"], west_props["cost"]),
                         (2, "critical", 1, 50))
        self.assertEqual((east_props["active"], east_props["estimated"], east_props["cost"]), (1, 0, None))
        unmatched_feature = features[str(unmatched.pk)]
        self.assertEqual(unmatched_feature["geometry"]["type"], "Point")
        self.assertEqual(unmatched_feature["properties"]["url"], reverse("damages:public_report", args=[unmatched.pk]))

        DamageDetection.objects.create(report=east_report, catalog=self.pothole, is_selected=True,
                                       confidence=1, raw_bbox=[0.2, 0.3, 0.5, 0.6],
                                       is_confirmed_by_human=True, estimated_repair_cost=0)
        rows = {feature["id"]: feature["properties"] for feature in self.client.get(url).json()["features"]}
        self.assertEqual((rows[east.pk]["estimated"], rows[east.pk]["cost"]), (1, 0))

        Street.objects.filter(pk=east.pk).update(is_active=False)
        features = self.client.get(url).json()["features"]
        self.assertEqual([f["id"] for f in features if f["properties"]["kind"] == "street"], [west.pk])
        self.assertIn(str(east_report.pk), [f["id"] for f in features if f["properties"]["kind"] == "unmatched_report"])

    def test_street_heatmap_matches_outside_reports_once_and_keeps_unmatched_points(self):
        city = {"type": "Polygon", "coordinates": [
            [[25.93, 43.82], [26, 43.82], [26, 43.90], [25.93, 43.90], [25.93, 43.82]],
        ]}
        roads = [
            {"id": way_id, "name": name, "geometry": {"type": "LineString", "coordinates": coords}}
            for way_id, name, coords in (
                (51, "Crosses the zone", [[25.95, 43.81], [25.95, 43.91]]),
                (52, "Parallel A", [[25.965, 43.8601], [25.975, 43.8601]]),
                (53, "Parallel B", [[25.965, 43.8599], [25.975, 43.8599]]),
                (54, "Along the boundary", [[25.945, 43.85], [25.955, 43.85]]),
            )
        ]
        matched, ambiguous, inside_zone, outside_city, far_away, pending = [
            flow.submit(self.citizen.pk, self.pothole.pk, Point(lng, lat, srid=4326),
                        "https://example.invalid/road.jpg")
            for lng, lat in (
                (25.95, 43.855), (25.97, 43.86), (25.95, 43.8499),
                (25.95, 43.9001), (25.985, 43.875), (25.95, 43.856),
            )
        ]
        for report in (matched, ambiguous, inside_zone, outside_city, far_away):
            flow.moderate(self.official.pk, report.pk, "verified", "Проверено")
        flow.prioritize(self.official.pk, matched.pk, "high", "Спешно")
        DamageDetection.objects.create(report=matched, catalog=self.pothole, is_selected=True, confidence=1,
                                       raw_bbox=[0.2, 0.3, 0.5, 0.6], is_confirmed_by_human=True,
                                       estimated_repair_cost=Decimal("23.45"))
        with patch("damages.statistics._ruse_road_geometries", return_value=(json.dumps(city), json.dumps(roads))):
            response = self.client.get(reverse("damages:heatmap_streets"))

        features = response.json()["features"]
        lines = [f for f in features if f["properties"]["kind"] == "outside_street"]
        self.assertEqual(len(lines), 4)
        self.assertFalse(any(f["id"].startswith("osm:54:") for f in lines))
        crossings = sorted((f for f in lines if f["id"].startswith("osm:51:")),
                           key=lambda f: min(lat for _, lat in f["geometry"]["coordinates"]))
        self.assertEqual(len(crossings), 2)
        self.assertEqual([min(lat for _, lat in f["geometry"]["coordinates"]) for f in crossings], [43.82, 43.85])
        self.assertEqual([max(lat for _, lat in f["geometry"]["coordinates"]) for f in crossings], [43.83, 43.9])
        self.assertEqual([f["properties"]["active"] for f in crossings], [0, 1])
        self.assertEqual(sum(f["properties"]["active"] for f in lines), 2)
        self.assertEqual((crossings[1]["properties"]["priority"], crossings[1]["properties"]["estimated"],
                          crossings[1]["properties"]["cost"]), ("high", 1, 23.45))
        self.assertCountEqual([f["id"] for f in features if f["geometry"]["type"] == "Point"],
                              [str(r.pk) for r in (inside_zone, outside_city, far_away)])
        self.assertNotContains(response, str(pending.pk))
        matched.refresh_from_db()
        self.assertIsNone(matched.street_id)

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
        self.assertEqual(DamageCatalog.objects.count(), 14)
        self.assertFalse(DamageCatalog.objects.filter(default_repair_method__isnull=True).exists())
        self.assertFalse(DamageCatalog.objects.filter(default_repair_method="").exists())
        self.client.force_login(self.official)
        for language, name, method in (
            ("en", "Pothole", "Milling/cleaning, tack coat, hand-laid dense asphalt concrete and compaction"),
            ("bg", "Дупка", "Фрезоване/почистване, битумен разлив, ръчно полагане на плътен асфалтобетон и уплътняване"),
            ("en", "Faded road marking", "Surface cleaning and horizontal road marking paint application"),
            ("bg", "Изтрита пътна маркировка", "Почистване на основата и полагане на хоризонтална пътна маркировка с боя"),
        ):
            self.client.cookies["django_language"] = language
            page = self.client.get(reverse("damages:catalog"))
            self.assertContains(page, f"<td>{name}</td>", html=True)
            self.assertContains(page, method)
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
        self.assertEqual({pk: (total, pending, repaired) for pk, _, total, pending, repaired in index.context["zones"]},
                         {west.pk: (5, 1, 4), east.pk: (2, 2, 0)})
        west_url = reverse("damages:stat_zone", args=[west.pk])
        west_page = self.client.get(west_url)
        self.assertEqual(west_page.context["streets"][0][2:7], (5, 4, 1, 0, Decimal("50.00")))
        self.assertEqual(sum(total for _, total, _, _, _ in west_page.context["categories"]), 5)
        self.assertEqual(west_page.context["remaining_cost"], Decimal("50.00"))
        west_street_url = reverse("damages:stat_street", args=[west.pk, west_street.pk])
        for show in ("fixed", "open"):
            filtered_zone = self.client.get(west_url, {"show": show})
            row, = filtered_zone.context["streets"]
            self.assertEqual(row[0], west_street.pk)
            self.assertContains(filtered_zone, f"{west_street_url}?show={show}")
        self.assertFalse(self.client.get(west_url, {"show": "completed"}).context["streets"])

        empty_street = Street.objects.create(zone=east, name_bg="Без сигнали")
        east_url = reverse("damages:stat_zone", args=[east.pk])
        east_page = self.client.get(east_url)
        self.assertEqual([(row[0], row[2:7]) for row in east_page.context["streets"]],
                         [(east_street.pk, (1, 0, 1, 1, None)), (None, (1, 0, 1, 1, None))])
        self.assertEqual([row[0] for row in self.client.get(east_url, {"show": "empty"}).context["streets"]],
                         [empty_street.pk])
        street_url = reverse("damages:stat_street", args=[east.pk, east_street.pk])
        self.assertContains(east_page, street_url)
        street = self.client.get(street_url)
        self.assertEqual([row[0] for row in street.context["reports"]], [other.pk])
        photo = reverse("damages:public_photo", args=[other.pk])
        self.assertNotContains(east_page, photo)
        self.assertContains(street, photo)
        self.assertContains(street, 'class="street-pin unrepaired"')
        self.assertEqual([(pin["number"], pin["photo"]) for pin in street.context["snapshot"]["pins"]], [(1, f"{photo}?size=thumb")])
        self.assertNotContains(street, str(private.pk)[:8])
        self.assertNotContains(street, other.original_image_url)
        self.assertEqual(self.client.get(reverse("damages:stat_street", args=[west.pk, east_street.pk])).status_code, 404)
        missing = self.client.get(reverse("damages:stat_without_street", args=[east.pk]))
        self.assertEqual([row[0] for row in missing.context["reports"]], [unknown.pk])
        item = self.open_item()
        attempt = flow.submit_proof(self.worker.pk, item.pk, "https://private.example/after")
        flow.inspect(self.official.pk, attempt.pk, positive=True, photo="https://private.example/control")
        self.assertEqual(self.client.get(west_url, {"show": "completed"}).context["streets"][0][2:7], (5, 5, 0, 0, None))
        self.assertFalse(self.client.get(west_url, {"show": "open"}).context["streets"])
        repaired_street = self.client.get(reverse("damages:stat_street", args=[west.pk, west_street.pk]), {"show": "fixed"})
        repaired_url = reverse("damages:public_report", args=[item.report_id])
        pin = next(pin for pin in repaired_street.context["snapshot"]["pins"] if pin["url"] == repaired_url)
        self.assertTrue(pin["repaired"])
        self.assertContains(repaired_street, f'<span class="street-pin repaired">{pin["number"]}</span>', html=True)

    @patch("PATCH.pagination.PAGE_SIZE", 1)
    def test_street_statistics_numbers_the_same_reports_on_the_map_and_table(self):
        street = Street.objects.get(zone__code="DEMO_RUSE")
        url = reverse("damages:stat_street", args=[street.zone_id, street.pk])
        first = self.client.get(url)
        second = self.client.get(url, {"page": 2})

        first_report, = list(first.context["reports"])
        second_report, = list(second.context["reports"])
        self.assertNotEqual(first_report[0], second_report[0])
        pin, = second.context["snapshot"]["pins"]
        self.assertEqual(pin["url"], reverse("damages:public_report", args=[second_report[0]]))
        self.assertEqual(pin["number"], 2)
        self.assertContains(second, f'<span class="street-pin {second_report[-1]}">2</span>', html=True)

        history = self.client.get(url, {"show": "fixed", "page": 2})
        self.assertEqual((history.context["total"], history.context["pending"], history.context["repaired"]), (5, 1, 4))
        self.assertEqual(history.context["reports"].paginator.count, 4)
        self.assertIn("show=fixed", history.context["reports"].next_url)
        pin, = history.context["snapshot"]["pins"]
        self.assertTrue(pin["repaired"])
        self.assertEqual(pin["number"], 2)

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
        opened = self.client.post(read, {"open": "1"})
        self.assertIn(reverse("repairs:assignment", args=[task.pk]), opened.url)
        self.assertContains(self.client.get(opened.url.split("#")[0]), f'href="{reverse("repairs:notifications")}">‹')
        self.assertEqual(self.client.post(reverse("repairs:read_all_notifications")).status_code, 302)
        self.assertFalse(Notification.objects.filter(recipient_user=self.worker, is_read=False).exists())
        self.assertContains(self.client.get(reverse("repairs:notifications") + "?show=unread"), "inbox-empty")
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

    def test_public_map_viewport_and_list_have_independent_limits(self):
        zone = Zone.objects.get(code="DEMO_RUSE")
        for _ in range(26):
            self.new_report()
        far = self.new_report(25.955)
        outside = flow.submit(self.citizen.pk, self.pothole.pk, Point(25.5, 43.5, srid=4326),
                              "https://private.example/outside")
        flow.moderate(self.official.pk, far.pk, "verified", "Проверено")
        list_url = reverse("damages:map_reports")
        map_url = reverse("damages:map_geojson")
        params = {"zone": zone.pk, "show": "review"}

        first = self.client.get(list_url, params).json()
        second = self.client.get(list_url, {**params, "page": 2}).json()
        self.assertEqual((first["page"], first["pages"], second["page"]), (1, 2, 2))
        self.assertEqual((len(first["features"]), len(second["features"])), (25, first["counts"]["review"] - 25))
        self.assertEqual(first["counts"], second["counts"])
        first_ids = {row["properties"]["id"] for row in first["features"]}
        second_ids = {row["properties"]["id"] for row in second["features"]}
        self.assertTrue(first_ids.isdisjoint(second_ids))

        bbox = "25.952,43.839,25.954,43.841"
        markers = self.client.get(map_url, {**params, "bbox": bbox, "page": 2}).json()["features"]
        ids = {row["properties"]["id"] for row in markers}
        self.assertGreater(len(ids), 25)
        self.assertTrue(ids.issubset(first_ids | second_ids))
        self.assertNotIn(str(far.pk), ids)
        self.assertTrue(all(not row["properties"]["photo"] for row in markers))
        self.assertEqual(self.client.get(map_url, {"bbox": "nan,43.8,25.9,43.9"}).status_code, 400)

        linked = self.client.get(map_url, {"show": "open", "report": far.pk}).json()["features"]
        self.assertEqual([row["properties"]["id"] for row in linked], [str(far.pk)])
        offscreen = self.client.get(map_url, {"show": "open", "report": far.pk, "bbox": bbox})
        self.assertEqual(offscreen.json()["features"], [])
        both = self.client.get(map_url, {"show": "review", "zone": [zone.pk, "outside"],
                                         "bbox": "25.4,43.4,26.0,43.9"}).json()["features"]
        self.assertIn(str(outside.pk), {row["properties"]["id"] for row in both})

    def test_inspector_approves_or_rejects_from_the_map(self):
        first, second = self.new_report(), self.new_report(x=25.955)
        decide = reverse("reports:decide", args=[first.pk])
        self.client.force_login(self.citizen)
        self.assertEqual(self.client.post(decide, {"action": "approve"}).status_code, 403)
        self.client.force_login(self.official)
        self.assertContains(self.client.get(reverse("damages:map_geojson")), decide)
        self.assertContains(self.client.get(reverse("damages:public_report", args=[first.pk])), decide)
        self.client.post(decide, {"action": "approve"})
        reject = reverse("reports:decide", args=[second.pk])
        self.client.post(reject, {"action": "reject", "reason": "  "})
        second.refresh_from_db()
        self.assertEqual(second.status, "submitted")
        self.client.post(reject, {"action": "reject", "reason": "Не е повреда"})
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ("verified", "rejected"))
        self.client.logout()
        self.assertEqual(self.client.get(reverse("damages:public_report", args=[second.pk])).status_code, 404)

    def test_a_report_outside_every_zone_is_accepted_and_shown(self):
        catalog = DamageCatalog.objects.get(damage_code="POTHOLE")
        report = flow.submit(self.citizen.pk, catalog.pk, Point(25.5, 43.5, srid=4326), "https://example.invalid/a.jpg")
        report.refresh_from_db()
        self.assertEqual((report.zone_id, report.street_id), (None, None))
        self.client.force_login(self.official)
        page = reverse("damages:public_report", args=[report.pk])
        for url in (reverse("reports:moderation"), reverse("reports:registry_detail", args=[report.pk]), page):
            self.assertContains(self.client.get(url), "Извън регистрираните зони")
        self.client.post(reverse("reports:decide", args=[report.pk]), {"action": "approve"})
        for url in (page, reverse("damages:register"), reverse("damages:map_geojson")):
            self.assertEqual(self.client.get(url).status_code, 200)
        features = self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.assertIn(str(report.pk), [f["properties"]["id"] for f in features])

    def test_old_repairs_leave_the_map_but_stay_in_the_history(self):
        fixed = {str(pk) for pk in RoadReport.objects.filter(status="repaired").values_list("pk", flat=True)}
        map_url, list_url = reverse("damages:map_geojson"), reverse("damages:map_reports")

        def ids(params):
            return {row["properties"]["id"] for row in self.client.get(map_url, params).json()["features"]}

        self.assertTrue(fixed and fixed <= ids({}))
        recent = self.client.get(list_url).json()["counts"]
        with patch("damages.map_data.RECENT_REPAIR_DAYS", 0):
            self.assertFalse(fixed & ids({}))
            older = self.client.get(list_url).json()["counts"]
            self.assertEqual((older["fixed"], older["all"]), (len(fixed), recent["all"] - len(fixed)))
            self.assertEqual(ids({"show": "fixed"}), fixed)
            one = next(iter(fixed))
            feature = self.client.get(map_url, {"show": "all", "report": one}).json()["features"][0]
            self.assertEqual((feature["properties"]["recent"], bool(feature["properties"]["repaired_on"])),
                             (False, True))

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
        opened = reverse("repairs:assignment", args=[task.pk])
        self.assertContains(self.client.get(listing), opened)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        other = User.objects.create(email="another@example.test", role="contractor",
                                    contractor=Contractor.objects.create(company_name="Друга фирма"))
        self.client.force_login(other)
        self.assertNotContains(self.client.get(listing), opened)
        self.client.force_login(self.citizen)
        self.assertEqual(self.client.get(listing).status_code, 403)

    @patch("PATCH.pagination.PAGE_SIZE", 1)
    def test_assignment_keeps_selected_reports_when_changing_pages(self):
        first, second = self.new_report(), self.new_report(25.955)
        for report in (first, second):
            flow.moderate(self.official.pk, report.pk, "verified", "Проверено")
        eligible = list(RoadReport.objects.filter(status="verified").order_by("created_at", "pk")
                        .values_list("pk", flat=True))
        first_page = eligible.index(first.pk) + 1
        second_page = eligible.index(second.pk) + 1
        url = reverse("repairs:assign")
        self.client.force_login(self.official)
        initial = self.client.get(url, {"page": first_page})
        self.assertEqual([report.pk for report in initial.context["report_page"]], [first.pk])

        data = {"contract": str(self.task.contract_id), "reports": [str(first.pk)],
                "deadline": (timezone.localtime() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
                "instructions": "Възлагане от две страници"}
        after = self.client.post(url, {**data, "reports_page": second_page})
        self.assertEqual(after.status_code, 200)
        self.assertEqual(after.context["selected_on_other_pages"], [str(first.pk)])
        self.assertEqual([report.pk for report in after.context["report_page"]], [second.pk])
        self.assertFalse(RepairTask.objects.filter(instructions=data["instructions"]).exists())
        self.assertRedirects(self.client.post(url, {**data, "page": second_page,
                                                   "reports": [str(first.pk), str(second.pk)]}),
                             reverse("repairs:assignments"))
        task = RepairTask.objects.get(instructions=data["instructions"])
        self.assertEqual(set(task.repairtaskitem_set.values_list("report_id", flat=True)), {first.pk, second.pk})
        detail = reverse("repairs:assignment", args=[task.pk])
        report_id = task.repairtaskitem_set.order_by("-added_at", "-pk").first().report_id
        response = self.client.get(detail, {"from": "notifications", "report": report_id})
        self.assertEqual(response.context["items"].number, 2)
        self.assertEqual([item.report_id for item in response.context["items"]], [report_id])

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

    def test_inspector_revises_and_cancels_through_site(self):
        report = self.new_report()
        flow.moderate(self.official.pk, report.pk, "verified", "Преглед")
        due = timezone.now() + timedelta(days=3)
        task = flow.assign(self.official.pk, "WEB", self.task.contract_id, [report.pk], due)
        url = reverse("repairs:assignment", args=[task.pk])

        def submit(action, **fields):
            page = self.client.get(url, {"action": action})
            version = page.context["form"].initial["version"]
            return self.client.post(url, {"action": action, "version": version, **fields})

        # No accept, postpone or decline any more: the contractor only starts the work.
        self.client.force_login(self.worker)
        for action in ("accepted", "declined", "cancel"):
            self.assertEqual(self.client.post(url, {"action": action}).status_code, 403)
        self.client.force_login(self.official)
        self.assertRedirects(submit("revise", deadline=due.isoformat(), instructions="Нов участък",
                                    reason="Съгласуван срок"), url)
        self.assertContains(self.client.get(url), "Съгласуван срок")
        self.assertRedirects(submit("cancel", reason="Отменен ремонт"), url)
        self.assertContains(self.client.get(url), "Отменен ремонт")
        other = User.objects.create(email="outside@example.test", role="contractor",
                                    contractor=Contractor.objects.create(company_name="Друг изпълнител"))
        self.client.force_login(other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(reverse("repairs:start", args=[task.pk])).status_code, 404)

    def test_contractor_reserves_starts_and_asks_for_new_dates(self):
        report = self.new_report(25.95)
        url = reverse("repairs:reserve_report", args=[report.pk])
        work = reverse("repairs:assignments")
        today = timezone.localdate()
        dates = {"finish_from": today + timedelta(days=2), "finish_to": today + timedelta(days=5)}
        def features():
            return self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.client.force_login(self.worker)
        self.assertNotIn(url, str(features()))  # not verified yet
        flow.moderate(self.official.pk, report.pk, "verified", "Проверено")
        self.assertIn(url, str(features()))
        self.assertContains(self.client.get(reverse("repairs:available")), url)
        backwards = {"finish_from": dates["finish_to"], "finish_to": dates["finish_from"]}
        self.assertEqual(self.client.post(url, backwards).status_code, 400)
        self.assertRedirects(self.client.post(url, dates), work)
        task = RepairTask.objects.get(repairtaskitem__report=report)
        self.assertEqual((task.assigned_by_user_id, task.stage, task.finish_to),
                         (self.official.pk, "reserved", dates["finish_to"]))
        self.assertGreater(task.serial, 0)
        self.assertTrue(task.name.endswith(f"#{task.serial}"))
        self.assertContains(self.client.get(work), reverse("repairs:start", args=[task.pk]))
        self.client.post(url, dates)  # a second attempt changes nothing
        self.assertEqual(RepairTask.objects.filter(repairtaskitem__report=report).count(), 1)

        self.assertRedirects(self.client.post(reverse("repairs:start", args=[task.pk])), work)
        task.refresh_from_db()
        self.assertEqual((task.stage, task.status), ("progress", "accepted"))
        item = task.repairtaskitem_set.get()
        self.assertContains(self.client.get(work), reverse("repairs:submit_proof", args=[task.pk, item.pk]))

        change = reverse("repairs:change_dates", args=[task.pk])
        later = {"finish_from": dates["finish_from"], "finish_to": today + timedelta(days=9)}
        self.assertEqual(self.client.post(change, {**later, "reason": " "}).status_code, 400)
        self.assertRedirects(self.client.post(change, {**later, "reason": "Дъжд"}), work)
        decide = reverse("repairs:decide_dates", args=[task.pk])
        self.assertEqual(self.client.post(decide, {"decision": "approve"}).status_code, 403)
        task.refresh_from_db()
        self.assertEqual(task.finish_to, dates["finish_to"])  # unchanged until approved
        admin = User.objects.create(email="boss@example.test", role="admin")
        self.client.force_login(admin)
        self.assertContains(self.client.get(work + "?tab=dates"), "Дъжд")
        self.client.post(decide, {"decision": "approve"})
        task.refresh_from_db()
        self.assertEqual((task.finish_to, task.requested_to), (later["finish_to"], None))
        self.assertTrue(Notification.objects.filter(recipient_user=self.worker, message="dates_approved").exists())

    def test_any_contractor_can_reserve_any_kind_of_damage(self):
        report = self.new_report()
        flow.moderate(self.official.pk, report.pk, "verified", "Проверено")
        newcomer = User.objects.create(email="new-firm@example.test", role="contractor",
                                       contractor=Contractor.objects.create(company_name="Нова фирма"))
        day = timezone.localdate() + timedelta(days=2)
        self.assertEqual(list(flow.reservable(newcomer).filter(pk=report.pk)), [report])
        task = flow.reserve(newcomer.pk, report.pk, day, day)
        self.assertEqual(task.contract.contractor_id, newcomer.contractor_id)
        self.client.force_login(self.worker)
        features = self.client.get(reverse("damages:map_geojson")).json()["features"]
        feature = next(f["properties"] for f in features if f["properties"]["id"] == str(report.pk))
        self.assertEqual(feature["reserve"], "")
        self.assertTrue(feature["note"])

