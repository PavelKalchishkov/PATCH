import time
from io import BytesIO, StringIO
from unittest.mock import MagicMock, patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings, tag
from django.urls import reverse
from PIL import Image

from accounts.models import User
from registry import photos, workflow
from registry.models import Zone, DamageCatalog, DamageDetection, RoadReport, Street
from reports.models import ReportStatus, RoadReport as PrototypeReport, SubmissionLog
from reports.photo_quality import validate_photo


class RegistrySubmissionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.create_user(
            email="a@example.test", full_name="Citizen A", role="citizen", email_verified=True
        )
        cls.other = User.objects.create_user(
            email="b@example.test", full_name="Citizen B", role="citizen", email_verified=True
        )
        cls.official = User.objects.create_user(email="m@example.test", full_name="Official", role="municipal_official")
        cls.damage = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.west = Zone.objects.get(code="DEMO_RUSE")
        cls.east = Zone.objects.get(code="DEMO_RUSE_EAST")
        buffer = BytesIO()
        Image.effect_noise((320, 320), 60).save(buffer, "JPEG")
        cls.photo = buffer.getvalue()

    def setUp(self):
        self.client.force_login(self.citizen)
        storage = patch("reports.views.photos.save", return_value="https://storage.example/original")
        self.save = storage.start()
        self.addCleanup(storage.stop)

    def submit(self, lon="25.95", lat="43.84", **extra):
        data = {"catalog": self.damage.pk, "latitude": lat, "longitude": lon, "location_accuracy": 3,
                "captured_at": int(time.time() * 1000),
                "original_image": SimpleUploadedFile("damage.jpg", self.photo, content_type="image/jpeg")}
        return self.client.post(reverse("reports:submit"), {**data, **extra})

    def test_seed_is_repeatable_and_keeps_catalog_edits(self):
        DamageCatalog.objects.filter(pk=self.damage.pk).update(base_price_per_unit=17)
        call_command("seed_geography", stdout=StringIO())
        self.damage.refresh_from_db()
        self.assertEqual(self.damage.base_price_per_unit, 17)
        self.assertEqual(DamageCatalog.objects.values("category").distinct().count(), 6)
        self.assertEqual((Zone.objects.count(), Street.objects.count()), (2, 2))

    def test_location_choices_checked_before_upload(self):
        result = self.client.get(reverse("reports:geocode"), {"lat": 43.84, "lng": 25.96})
        self.assertEqual({d["id"] for d in result.json()["zones"]}, {self.west.pk, self.east.pk})
        for coords in [{"lon": "25.96"}, {"lon": "25.95", "zone": self.east.pk},
                       {"lon": "181"}, {"catalog": ""}]:
            self.assertEqual(self.submit(**coords).status_code, 400)
        self.save.assert_not_called()
        self.assertFalse(SubmissionLog.objects.exists())
        self.assertEqual(self.submit("25.96", zone=self.east.pk).status_code, 302)
        report = RoadReport.objects.get()
        self.assertEqual((report.zone_id, report.street.zone_id), (self.east.pk, self.east.pk))
        # Outside every zone the report is taken, without a zone or street.
        self.assertEqual(self.submit("23.32").status_code, 302)
        self.assertEqual(RoadReport.objects.filter(zone=None, street=None).count(), 1)

    def test_no_street_within_thirty_metres(self):
        self.assertEqual(self.submit(lat="43.845").status_code, 302)
        report = RoadReport.objects.get()
        self.assertEqual(report.zone, self.west)
        self.assertIsNone(report.street_id)

    @tag("owner_db")
    def test_ruse_crossroads_choice_is_validated_and_saved(self):
        call_command("loaddata", "ruse_crossroads_test", verbosity=0)
        lon, lat = "25.9754207", "43.8454665"
        zone = Zone.objects.get(code="PILOT_RODINA_1")
        neighbour = Zone.objects.get(code="PILOT_ZDRAVETS")
        candidates = self.client.get(reverse("reports:geocode"), {"lng": lon, "lat": lat}).json()
        for area in (zone, neighbour):
            self.assertIn(area.pk, [d["id"] for d in candidates["zones"]])
            self.assertEqual({s["name_bg"] for s in candidates["streets"] if s["zone_id"] == area.pk},
                             {"Тича", "Чипровци"})
        selected = Street.objects.get(zone=zone, name_bg="Чипровци")
        wrong_area = Street.objects.get(zone=neighbour, name_bg=selected.name_bg)
        for choice in ({}, {"street": wrong_area.pk}, {"street": selected.pk + 100_000}):
            response = self.submit(lon, lat, zone=zone.pk, **choice)
            self.assertEqual(response.status_code, 400)
            self.assertIn("street", response.context["form"].errors)
        # Both submitted IDs are genuine and belong together, but the fix is too far from the street.
        far = self.submit("25.95", "43.845", zone=self.west.pk, street=Street.objects.get(zone=self.west).pk)
        self.assertIn("street", far.context["form"].errors)
        self.save.assert_not_called()
        response = self.submit(lon, lat, zone=zone.pk, street=selected.pk)
        self.assertEqual(response.status_code, 302)
        report = RoadReport.objects.get()
        self.assertEqual((report.street_id, report.zone_id), (selected.pk, zone.pk))
        self.assertEqual(report.geom.coords, (float(lon), float(lat)))
        self.assertContains(self.client.get(response.url), selected.name_bg)

    def test_verify_two_same_named_streets_and_keep_originals_private(self):
        for lon in ["25.95", "25.97"]:
            self.assertEqual(self.submit(lon).status_code, 302)
        west = RoadReport.objects.get(zone=self.west)
        east = RoadReport.objects.get(zone=self.east)
        self.assertNotEqual(west.street_id, east.street_id)
        detail = reverse("reports:registry_detail", args=[west.pk])
        photo = reverse("reports:original", args=[west.pk])
        self.assertContains(self.client.get(reverse("reports:mine")), detail)
        self.assertEqual(self.client.post(f"/reports/registry/{west.pk}/verify/").status_code, 404)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(reverse("reports:mine")), detail)
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.get(photo).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(photo).status_code, 302)
        # Waiting reports are on the map, without a way to their photo or page.
        waiting = self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.assertEqual({(f["properties"]["review"], f["properties"]["url"], f["properties"]["photo"])
                          for f in waiting}, {(True, "", "")})
        self.client.force_login(self.official)
        self.assertContains(self.client.get(reverse("reports:moderation")), f"?report={west.pk}")
        self.assertEqual(self.client.post(detail, {"status": "verified"}).status_code, 400)
        for report in [west, east]:
            url = reverse("reports:registry_detail", args=[report.pk])
            self.assertEqual(self.client.post(url, {"status": "verified", "reason": "Checked original"}).status_code, 302)
        self.client.logout()
        features = self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.assertEqual({(f["properties"]["zone"], f["properties"]["street_name"]) for f in features},
                         {(d.name_bg, "Демонстрационна") for d in [self.west, self.east]})
        self.assertNotIn(self.save.return_value, str(features))

    def test_review_and_audit_through_site(self):
        self.submit()
        report = RoadReport.objects.get()
        detail = reverse("reports:registry_detail", args=[report.pk])
        manual = {"status": "pending_manual_review", "reason": "Check the location"}
        self.assertEqual(self.client.post(detail, manual).status_code, 403)
        self.client.force_login(self.official)
        self.assertEqual(self.client.post(detail, {**manual, "reason": "  "}).status_code, 400)
        self.assertEqual(self.client.post(detail, manual).status_code, 302)
        self.assertContains(self.client.get(reverse("reports:moderation")), f"?report={report.pk}")
        self.assertEqual(self.client.post(detail, manual).status_code, 400)
        self.assertEqual(self.client.post(detail, {"priority": "high", "reason": "Traffic risk"}).status_code, 302)
        admin = User.objects.create_user(email="admin@example.test", full_name="Admin", role="admin")
        self.client.force_login(admin)
        self.assertEqual(self.client.post(detail, {"priority": "critical", "reason": "Urgent"}).status_code, 400)
        rejection = {"status": "rejected", "reason": "Outside municipal scope"}
        self.assertEqual(self.client.post(detail, rejection).status_code, 302)
        self.assertEqual(self.client.post(detail, {"status": "verified", "reason": "Retry"}).status_code, 400)
        self.assertNotContains(self.client.get(reverse("reports:moderation")), f"?report={report.pk}")
        entry = report.reporthistory_set.get(new_status="rejected")
        self.assertEqual((entry.old_status, entry.changed_by_user, entry.change_reason),
                         ("pending_manual_review", admin, rejection["reason"]))
        priority = report.reporthistory_set.get(old_priority="medium", new_priority="high")
        self.assertEqual((priority.changed_by_user, priority.change_reason), (self.official, "Traffic risk"))
        self.client.force_login(self.citizen)
        response = self.client.get(detail)
        for value in ["Traffic risk", manual["reason"], rejection["reason"], admin.full_name]:
            self.assertContains(response, value)
        self.assertEqual(self.client.get(reverse("damages:map_geojson")).json()["features"], [])

    def test_confirm_duplicate_and_follow_main_report(self):
        self.submit()
        main = RoadReport.objects.get()
        self.client.force_login(self.other)
        self.submit(lon="25.95006", catalog=DamageCatalog.objects.get(damage_code="CRACK").pk)
        child = RoadReport.objects.get(user=self.other)
        detail = reverse("reports:registry_detail", args=[child.pk])
        main_detail = reverse("reports:registry_detail", args=[main.pk])
        merge = reverse("reports:registry_duplicate", args=[child.pk])
        decision = {"parent": main.pk, "reason": "Same damaged surface"}
        self.assertNotContains(self.client.get(detail), main_detail)
        self.assertEqual(self.client.post(merge, decision).status_code, 403)
        self.client.force_login(self.official)
        self.assertContains(self.client.get(detail), main_detail)
        for report, amount in [(main, 75), (child, 60)]:
            DamageDetection.objects.create(report=report, catalog_id=report.catalog_id, confidence=1,
                                           raw_bbox=[], estimated_repair_cost=amount, is_selected=True)
        self.assertContains(self.client.post(merge, decision, follow=True), decision["reason"])
        child.refresh_from_db()
        self.assertEqual((child.parent_report_id, child.status), (main.pk, "merged_duplicate"))
        self.client.post(merge, decision)
        self.assertEqual(child.reporthistory_set.filter(new_status="merged_duplicate").count(), 1)
        self.assertEqual(self.client.post(main_detail, {"status": "verified", "reason": "Checked"}).status_code, 302)
        main.refresh_from_db()
        for owner, url in [(self.citizen, main_detail), (self.other, detail)]:
            self.client.force_login(owner)
            self.assertContains(self.client.get(url), main.status_label)
            self.assertContains(self.client.get(reverse("reports:mine")), url)
        self.assertEqual(self.client.get(main_detail).status_code, 404)
        self.assertEqual(self.client.get(reverse("reports:original", args=[main.pk])).status_code, 404)
        self.client.logout()
        features = self.client.get(reverse("damages:map_geojson")).json()["features"]
        self.assertEqual([f["properties"]["id"] for f in features], [str(main.pk)])
        with connection.cursor() as cursor:
            cursor.execute("SELECT report_count, estimated_eur FROM patch_street_budget WHERE street_id=%s",
                           [main.street_id])
            self.assertEqual(cursor.fetchall(), [(1, 75)])

    def test_candidates_exclude_other_categories_distant_and_closed_reports(self):
        self.submit()
        child = RoadReport.objects.get()
        self.client.force_login(self.other)
        self.submit(catalog=DamageCatalog.objects.get(damage_code="FALLEN_TREE").pk)
        self.submit(lon="25.951")
        self.submit(lon="25.95003")
        near = RoadReport.objects.latest("created_at")
        detail = reverse("reports:registry_detail", args=[child.pk])
        merge = reverse("reports:registry_duplicate", args=[child.pk])
        self.client.force_login(self.official)
        candidates = self.client.get(detail).context["candidates"]
        self.assertEqual([report.pk for report, _ in candidates], [near.pk])
        self.client.post(reverse("reports:registry_detail", args=[near.pk]), {"status": "rejected", "reason": "Closed"})
        for parent in RoadReport.objects.all():
            self.client.post(merge, {"parent": parent.pk, "reason": "Stale selection"})
        child.refresh_from_db()
        self.assertIsNone(child.parent_report_id)
        self.assertFalse(self.client.get(detail).context["candidates"])

    @patch("reports.views.photos.delete")
    @patch("reports.views.antispam.log_submission", side_effect=RuntimeError("test rollback"))
    def test_failed_submission_removes_original_and_rolls_back(self, log, delete):
        with self.assertLogs("reports.views", level="ERROR"):
            self.assertEqual(self.submit().status_code, 503)
        self.assertFalse(RoadReport.objects.exists())
        delete.assert_called_once_with(self.save.return_value)


class PhotoSecurityTests(SimpleTestCase):
    def _make_jpeg_with_exif(self):
        img = Image.effect_noise((320, 320), 60).convert("RGB")
        exif = img.getexif()
        exif[0x010F] = "SecretCam"
        buf = BytesIO()
        img.save(buf, format="JPEG", exif=exif)
        return buf.getvalue()

    def test_sanitize_image_strips_exif_and_ignores_spoofed_content_type(self):
        raw_with_exif = self._make_jpeg_with_exif()
        upload = SimpleUploadedFile("evil.jpg", raw_with_exif, content_type="text/html")

        fake_client = MagicMock()
        with override_settings(PATCH_S3_ENDPOINT="https://storage.example", PATCH_S3_BUCKET="patch-originals"):
            with patch("registry.photos.client", return_value=fake_client):
                photos.save(upload)

        self.assertEqual(fake_client.put_object.call_count, 2)
        orig_kwargs = fake_client.put_object.call_args_list[0].kwargs
        thumb_kwargs = fake_client.put_object.call_args_list[1].kwargs
        self.assertTrue(orig_kwargs["Key"].startswith("originals/"))
        self.assertTrue(thumb_kwargs["Key"].startswith("thumbnails/"))
        self.assertEqual(orig_kwargs["ContentType"], "image/jpeg")
        self.assertEqual(thumb_kwargs["ContentType"], "image/jpeg")
        with Image.open(BytesIO(orig_kwargs["Body"])) as stored:
            self.assertEqual(stored.format, "JPEG")
            self.assertEqual(len(stored.getexif()), 0)
        with Image.open(BytesIO(thumb_kwargs["Body"])) as thumb:
            self.assertEqual(thumb.format, "JPEG")
            self.assertEqual(len(thumb.getexif()), 0)
            self.assertLessEqual(max(thumb.size), photos.THUMBNAIL_MAX_WIDTH)

    def test_sanitize_image_rejects_unsupported_format_oversize_and_dimensions(self):
        bmp_buf = BytesIO()
        Image.new("RGB", (320, 320), (120, 120, 120)).save(bmp_buf, format="BMP")
        with self.assertRaises(ValueError):
            photos.sanitize_image(SimpleUploadedFile("bad.bmp", bmp_buf.getvalue(), content_type="image/bmp"))

        huge_file = BytesIO(b"\x00" * (photos.MAX_PHOTO_BYTES + 1))
        huge_file.size = photos.MAX_PHOTO_BYTES + 1
        with self.assertRaises(ValueError):
            photos.sanitize_image(huge_file)

        wide_buf = BytesIO()
        Image.new("RGB", (photos.MAX_IMAGE_SIDE_PX + 1, 10)).save(wide_buf, format="PNG")
        with self.assertRaises(ValueError):
            photos.sanitize_image(SimpleUploadedFile("wide.png", wide_buf.getvalue(), content_type="image/png"))

    def test_validate_photo_rejects_bad_size_format_resolution_bomb_and_restores_cursor(self):
        oversize = BytesIO(b"x")
        oversize.size = photos.MAX_PHOTO_BYTES + 1
        with self.assertRaises(ValidationError) as ctx:
            validate_photo(oversize)
        self.assertEqual(ctx.exception.code, "file_too_large")

        bmp_buf = BytesIO()
        Image.new("RGB", (320, 320)).save(bmp_buf, format="BMP")
        with self.assertRaises(ValidationError) as ctx:
            validate_photo(SimpleUploadedFile("a.bmp", bmp_buf.getvalue(), content_type="image/bmp"))
        self.assertEqual(ctx.exception.code, "unsupported_format")

        wide_buf = BytesIO()
        Image.new("RGB", (photos.MAX_IMAGE_SIDE_PX + 1, 10)).save(wide_buf, format="PNG")
        with self.assertRaises(ValidationError) as ctx:
            validate_photo(SimpleUploadedFile("w.png", wide_buf.getvalue(), content_type="image/png"))
        self.assertEqual(ctx.exception.code, "image_too_large")

        valid_buf = BytesIO()
        Image.effect_noise((320, 320), 60).save(valid_buf, format="JPEG")
        valid_buf.seek(12)
        with patch("reports.photo_quality.Image.open", side_effect=Image.DecompressionBombError("bomb")):
            with self.assertRaises(ValidationError) as ctx:
                validate_photo(valid_buf)
            self.assertEqual(ctx.exception.code, "invalid_image")
        self.assertEqual(valid_buf.tell(), 12)

    def test_s3_client_is_cached_singleton_and_rebuilds_on_config_change(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        photos.clear_client_cache()
        try:
            with TemporaryDirectory() as tmp:
                secret_path = Path(tmp) / "s3_secret"
                secret_path.write_text("top-secret-1", encoding="utf-8")
                with override_settings(
                    PATCH_S3_ENDPOINT="https://storage.example",
                    PATCH_S3_BUCKET="patch-originals",
                    PATCH_S3_SECRET_FILE=str(secret_path),
                    PATCH_S3_SECRET="",
                ), patch("registry.photos.boto3.client", side_effect=[MagicMock(name="c1"), MagicMock(name="c2")]) as mk, \
                        patch("registry.photos.Path.read_text", return_value="top-secret-1\n") as read_secret:
                    first = photos.client()
                    second = photos.client()
                    self.assertIs(first, second)
                    self.assertEqual(mk.call_count, 1)
                    self.assertEqual(read_secret.call_count, 1)
                    self.assertEqual(mk.call_args.kwargs["config"].max_pool_connections, 25)

                    with override_settings(PATCH_S3_ENDPOINT="https://other-storage.example"):
                        third = photos.client()
                    self.assertIsNot(first, third)
                    self.assertEqual(mk.call_count, 2)
        finally:
            photos.clear_client_cache()

    def test_thumbnail_generation_fallback_and_delete(self):
        from botocore.exceptions import ClientError

        large_buf = BytesIO()
        Image.new("RGB", (1200, 800), (10, 20, 30)).save(large_buf, format="JPEG")
        large_thumb = photos.make_thumbnail(large_buf.getvalue())
        with Image.open(BytesIO(large_thumb)) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertLessEqual(im.width, 400)
            self.assertLessEqual(im.height, 400)
            self.assertEqual(im.size, (400, 267))

        small_buf = BytesIO()
        Image.new("RGB", (200, 150), (40, 50, 60)).save(small_buf, format="JPEG")
        small_thumb = photos.make_thumbnail(small_buf.getvalue())
        with Image.open(BytesIO(small_thumb)) as im:
            self.assertEqual(im.size, (200, 150))

        hex_key = "a" * 32
        url = f"https://storage.example/patch-originals/originals/{hex_key}"
        missing_err = ClientError(
            {"Error": {"Code": "NoSuchKey", "Message": "Missing"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
            "GetObject",
        )
        fake_client = MagicMock()
        fake_client.get_object.side_effect = [missing_err, {"Body": BytesIO(b"orig"), "ContentType": "image/jpeg"}]
        with override_settings(PATCH_S3_ENDPOINT="https://storage.example", PATCH_S3_BUCKET="patch-originals"), \
                patch("registry.photos.client", return_value=fake_client):
            result = photos.open_thumbnail(url)
            self.assertEqual(result["Body"].read(), b"orig")
            self.assertEqual(fake_client.get_object.call_count, 2)
            self.assertEqual(fake_client.get_object.call_args_list[0].kwargs["Key"], f"thumbnails/{hex_key}")
            self.assertEqual(fake_client.get_object.call_args_list[1].kwargs["Key"], f"originals/{hex_key}")

            photos.delete(url)
            deleted_keys = [call.kwargs["Key"] for call in fake_client.delete_object.call_args_list]
            self.assertEqual(deleted_keys, [f"originals/{hex_key}", f"thumbnails/{hex_key}"])


class PhotoResponseAndBeforeAfterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.create_user(email="photo_c@example.test", full_name="Citizen", role="citizen")
        cls.official = User.objects.create_user(email="photo_m@example.test", full_name="Official", role="municipal_official")
        cls.damage = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.zone = Zone.objects.get(code="DEMO_RUSE")
        cls.report = workflow.submit(
            cls.citizen.pk,
            cls.damage.pk,
            "POINT(25.95 43.84)",
            "https://storage.example/patch-originals/originals/" + ("a" * 32),
            "Test photo security",
            zone_id=cls.zone.pk,
        )
        workflow.moderate(cls.official.pk, cls.report.pk, "verified", "Approved")

    def test_public_and_private_photo_headers_and_mime_neutralization(self):
        url = reverse("damages:public_photo", args=[self.report.pk])
        with patch("registry.photos.open_original", return_value={"Body": BytesIO(b"img"), "ContentType": "image/jpeg"}):
            ok = self.client.get(url)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok["Content-Type"], "image/jpeg")
        self.assertEqual(ok["X-Content-Type-Options"], "nosniff")
        self.assertEqual(ok["Content-Disposition"], "inline")
        self.assertEqual(ok["Content-Security-Policy"], "default-src 'none'; sandbox")

        with patch("registry.photos.open_original", return_value={"Body": BytesIO(b"<script>"), "ContentType": "text/html"}):
            with self.assertLogs("reports.views", level="WARNING"):
                bad = self.client.get(url)
        self.assertEqual(bad.status_code, 200)
        self.assertEqual(bad["Content-Type"], "application/octet-stream")
        self.assertEqual(bad["Content-Disposition"], 'attachment; filename="photo.bin"')
        self.assertEqual(bad["X-Content-Type-Options"], "nosniff")
        self.assertEqual(bad["Content-Security-Policy"], "default-src 'none'; sandbox")

    def test_retired_prototype_report_urls_admin_media_and_grants(self):
        from django.contrib import admin as django_admin
        from damages.models import DamageCatalog as ProtoCatalog
        from registry.models import RepairTask as RegistryRepairTask
        from repairs.models import RepairTask as ProtoRepairTask

        proto = PrototypeReport.objects.create(
            user=self.citizen,
            status=ReportStatus.REPAIRED,
            latitude=43.84,
            longitude=25.95,
            original_image="reports/original/secret.jpg",
        )
        for legacy_url in (
            f"/reports/{proto.pk}/",
            f"/reports/{proto.pk}/before-after/",
            f"/reports/{proto.pk}/moderate/",
            f"/reports/{proto.pk}/admin-delete/",
            f"/reports/{proto.pk}/delete/",
            f"/reports/{proto.pk}/confirm/",
            f"/reports/{proto.pk}/vote/spam/",
            f"/reports/registry/{self.report.pk}/verify/",
        ):
            with self.subTest(legacy_url=legacy_url):
                self.assertEqual(self.client.get(legacy_url).status_code, 404)

        with override_settings(DEBUG=False):
            self.assertEqual(self.client.get("/media/anything.jpg").status_code, 404)

        registered = set(django_admin.site._registry)
        for model in (DamageCatalog, RoadReport, RegistryRepairTask):
            self.assertIn(model, registered)
        for proto_model in (ProtoCatalog, PrototypeReport, ProtoRepairTask):
            self.assertNotIn(proto_model, registered)

        with connection.cursor() as cursor:
            for table in (
                "django_admin_log",
                "users_groups",
                "users_user_permissions",
                "prototype_road_reports",
                "prototype_damage_catalog",
                "prototype_repair_tasks",
            ):
                cursor.execute("SELECT has_table_privilege('patch_app', %s, 'DELETE')", [table])
                self.assertFalse(cursor.fetchone()[0], table)

    def test_location_accuracy_rejects_non_finite_and_out_of_range_values(self):
        from reports.forms import ReportSubmitForm

        buf = BytesIO()
        Image.effect_noise((320, 320), 60).save(buf, "JPEG")
        base_data = {
            "catalog": self.damage.pk,
            "latitude": "43.84",
            "longitude": "25.95",
            "captured_at": int(time.time() * 1000),
        }
        for bad_value in ("Infinity", "-Infinity", "NaN", "-1", "10001"):
            with self.subTest(bad_value=bad_value):
                submit_form = ReportSubmitForm(
                    {**base_data, "location_accuracy": bad_value},
                    {"original_image": SimpleUploadedFile("p.jpg", buf.getvalue(), "image/jpeg")},
                )
                self.assertFalse(submit_form.is_valid())
                self.assertIn("location_accuracy", submit_form.errors)

        ok_form = ReportSubmitForm(
            {**base_data, "location_accuracy": "10000"},
            {"original_image": SimpleUploadedFile("p.jpg", buf.getvalue(), "image/jpeg")},
        )
        self.assertNotIn("location_accuracy", ok_form.errors)

    def test_photo_http_caching_etag_304_and_thumb_query_in_lists(self):
        pub_url = reverse("damages:public_photo", args=[self.report.pk])
        with patch("registry.photos.open_original", return_value={"Body": BytesIO(b"orig"), "ContentType": "image/jpeg"}) as open_orig:
            pub = self.client.get(pub_url)
            self.assertEqual(pub.status_code, 200)
            self.assertEqual(pub["Cache-Control"], "public, max-age=86400")
            self.assertIn("ETag", pub.headers)
            pub_etag = pub["ETag"]
            open_orig.assert_called_once()

            pub_304 = self.client.get(pub_url, headers={"If-None-Match": pub_etag})
            self.assertEqual(pub_304.status_code, 304)
            self.assertEqual(pub_304["ETag"], pub_etag)
            open_orig.assert_called_once()

        with patch("registry.photos.open_thumbnail", return_value={"Body": BytesIO(b"thumb"), "ContentType": "image/jpeg"}) as open_thumb:
            pub_thumb = self.client.get(f"{pub_url}?size=thumb")
            self.assertEqual(pub_thumb.status_code, 200)
            self.assertEqual(pub_thumb["Cache-Control"], "public, max-age=86400")
            self.assertNotEqual(pub_thumb["ETag"], pub_etag)
            open_thumb.assert_called_once()

        priv_url = reverse("reports:original", args=[self.report.pk])
        self.client.force_login(self.citizen)
        with patch("registry.photos.open_original", return_value={"Body": BytesIO(b"priv"), "ContentType": "image/jpeg"}) as open_orig:
            priv = self.client.get(priv_url)
            self.assertEqual(priv.status_code, 200)
            self.assertEqual(priv["Cache-Control"], "private, max-age=300")
            self.assertIn("Cookie", priv["Vary"])
            priv_etag = priv["ETag"]

            priv_304 = self.client.get(priv_url, headers={"If-None-Match": priv_etag})
            self.assertEqual(priv_304.status_code, 304)
            open_orig.assert_called_once()

        mine_page = self.client.get(reverse("reports:mine"))
        self.assertContains(mine_page, f'src="{priv_url}?size=thumb"')

        self.client.force_login(self.official)
        pending = workflow.submit(
            self.citizen.pk,
            self.damage.pk,
            "POINT(25.951 43.84)",
            "https://storage.example/patch-originals/originals/" + ("b" * 32),
            "Pending thumb",
            zone_id=self.zone.pk,
        )
        mod_page = self.client.get(reverse("reports:moderation"))
        self.assertContains(mod_page, f'src="{reverse("reports:original", args=[pending.pk])}?size=thumb"')

        zone_page = self.client.get(reverse("damages:stat_zone", args=[self.zone.pk]))
        self.assertContains(zone_page, f'href="{pub_url}"')
        self.assertContains(zone_page, f'src="{pub_url}?size=thumb"')

        street_page = (
            self.client.get(reverse("damages:stat_street", args=[self.zone.pk, self.report.street_id]))
            if self.report.street_id
            else self.client.get(reverse("damages:stat_without_street", args=[self.zone.pk]))
        )
        self.assertContains(street_page, f'href="{pub_url}"')
        self.assertContains(street_page, f'src="{pub_url}?size=thumb"')


class RegistryStageOneFeatureTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.create_user(
            email="s1_c@example.test", full_name="Citizen One", role="citizen", email_verified=True
        )
        cls.other = User.objects.create_user(
            email="s1_o@example.test", full_name="Citizen Two", role="citizen", email_verified=True
        )
        cls.official = User.objects.create_user(
            email="s1_m@example.test", full_name="Inspector One", role="municipal_official"
        )
        cls.admin = User.objects.create_user(email="s1_a@example.test", full_name="Admin One", role="admin")
        cls.damage = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.zone = Zone.objects.get(code="DEMO_RUSE")
        from datetime import timedelta
        from django.utils import timezone
        from registry.models import Contract, ContractCategory, Contractor

        cls.contractor_org = Contractor.objects.create(company_name="FixRoad Ltd", eik_bulstat="123456789")
        cls.contractor = User.objects.create_user(
            email="s1_k@example.test",
            full_name="Contractor One",
            role="contractor",
            contractor=cls.contractor_org,
        )
        today = timezone.localdate()
        cls.contract = Contract.objects.create(
            contractor=cls.contractor_org,
            contract_number="C-STAGE1-001",
            valid_from=today - timedelta(days=1),
            valid_until=today + timedelta(days=30),
        )
        ContractCategory.objects.create(contract=cls.contract, category=cls.damage.category)
        buf = BytesIO()
        Image.effect_noise((320, 320), 60).save(buf, "JPEG")
        cls.photo = buf.getvalue()

    def _make_report(self, user=None, lon=25.95, lat=43.84, idx=1, annotated_url=None):
        report = workflow.submit(
            (user or self.citizen).pk,
            self.damage.pk,
            f"POINT({lon} {lat})",
            f"https://storage.example/patch-originals/originals/{idx:032x}",
            f"Report {idx}",
            zone_id=self.zone.pk,
        )
        if annotated_url:
            RoadReport.objects.filter(pk=report.pk).update(annotated_image_url=annotated_url)
            report.refresh_from_db()
        return report

    def _repair_report(self, report, control_url=None):
        from datetime import timedelta
        from django.utils import timezone

        workflow.moderate(self.official.pk, report.pk, "verified", "Approved")
        today = timezone.localdate()
        task = workflow.reserve(self.contractor.pk, report.pk, today, today + timedelta(days=3))
        workflow.start(self.contractor.pk, task.pk)
        item = task.repairtaskitem_set.get(report=report)
        proof_url = f"https://storage.example/patch-originals/originals/{(9000 + task.serial):032x}"
        attempt = workflow.submit_proof(self.contractor.pk, item.pk, proof_url, "Done")
        workflow.inspect(self.official.pk, attempt.pk, accept_visit=True, notes="Visit ok")
        ctrl = control_url or f"https://storage.example/patch-originals/originals/{(9500 + task.serial):032x}"
        workflow.inspect(self.official.pk, attempt.pk, accept_visit=True, positive=True, photo=ctrl, notes="Looks good")
        report.refresh_from_db()
        return task, item, attempt, proof_url, ctrl

    def test_spam_strikes_and_reporting_ban_in_registry(self):
        r1 = self._make_report(idx=1)
        r2 = self._make_report(idx=2)
        r3 = self._make_report(idx=3)
        r4 = self._make_report(idx=4)

        self.client.force_login(self.official)
        # Approving with is_spam=1 on decide must be refused.
        res = self.client.post(reverse("reports:decide", args=[r1.pk]), {"action": "approve", "is_spam": "1"})
        self.assertEqual(res.status_code, 302)
        r1.refresh_from_db()
        self.citizen.refresh_from_db()
        self.assertEqual(r1.status, "submitted")
        self.assertFalse(r1.is_spam)
        self.assertEqual(self.citizen.spam_strikes, 0)

        # Rejecting as spam via decide increments strike and records [Spam] in history.
        self.client.post(
            reverse("reports:decide", args=[r1.pk]),
            {"action": "reject", "reason": "Fake photo", "is_spam": "1"},
        )
        r1.refresh_from_db()
        self.citizen.refresh_from_db()
        self.assertEqual((r1.status, r1.is_spam, self.citizen.spam_strikes), ("rejected", True, 1))
        self.assertTrue(r1.reporthistory_set.filter(new_status="rejected", change_reason__startswith="[Spam]").exists())

        # Non-spam rejection leaves is_spam=False and spam_strikes unchanged.
        self.client.post(
            reverse("reports:decide", args=[r4.pk]),
            {"action": "reject", "reason": "Outside scope"},
        )
        r4.refresh_from_db()
        self.citizen.refresh_from_db()
        self.assertEqual((r4.status, r4.is_spam, self.citizen.spam_strikes), ("rejected", False, 1))

        # Verifying with is_spam on registry_detail fails form validation (400).
        bad_detail = self.client.post(
            reverse("reports:registry_detail", args=[r2.pk]),
            {"status": "verified", "is_spam": "on", "reason": "Contradiction"},
        )
        self.assertEqual(bad_detail.status_code, 400)
        self.assertIn("is_spam", bad_detail.context["form"].errors)
        r2.refresh_from_db()
        self.citizen.refresh_from_db()
        self.assertEqual((r2.status, self.citizen.spam_strikes), ("submitted", 1))

        # Rejecting r2 and r3 as spam via registry_detail reaches SPAM_STRIKE_LIMIT (3).
        for report in (r2, r3):
            res = self.client.post(
                reverse("reports:registry_detail", args=[report.pk]),
                {"status": "rejected", "is_spam": "on", "reason": "Repeated spam"},
            )
            self.assertEqual(res.status_code, 302)
        self.citizen.refresh_from_db()
        self.assertEqual(self.citizen.spam_strikes, 3)
        self.assertTrue(self.citizen.reporting_banned)

        # Citizen is now blocked (403) on reports:submit.
        self.client.force_login(self.citizen)
        with patch("reports.views.photos.save") as mock_save:
            blocked = self.client.post(
                reverse("reports:submit"),
                {
                    "catalog": self.damage.pk,
                    "latitude": "43.84",
                    "longitude": "25.95",
                    "location_accuracy": 3,
                    "captured_at": int(time.time() * 1000),
                    "original_image": SimpleUploadedFile("damage.jpg", self.photo, content_type="image/jpeg"),
                },
            )
        self.assertEqual(blocked.status_code, 403)
        mock_save.assert_not_called()

    def test_nearby_open_reports_postgis_and_privacy(self):
        from reports import antispam

        r_pending = self._make_report(user=self.other, lon=25.95002, lat=43.84000, idx=10)
        r_verified = self._make_report(user=self.other, lon=25.95008, lat=43.84000, idx=11)
        workflow.moderate(self.official.pk, r_verified.pk, "verified", "Approved")

        r_rejected = self._make_report(user=self.other, lon=25.95001, lat=43.84000, idx=12)
        workflow.moderate(self.official.pk, r_rejected.pk, "rejected", "Spam", is_spam=True)

        r_far = self._make_report(user=self.other, lon=25.952, lat=43.84000, idx=13)
        r_just_outside = self._make_report(user=self.other, lon=25.9502, lat=43.84000, idx=15)
        r_repaired = self._make_report(user=self.other, lon=25.95001, lat=43.84000, idx=14)
        self._repair_report(r_repaired)

        found = antispam.nearby_open_reports(43.84, 25.95)
        self.assertEqual([r.pk for r, _ in found], [r_pending.pk, r_verified.pk])
        self.assertNotIn(r_rejected.pk, [r.pk for r, _ in found])
        self.assertNotIn(r_far.pk, [r.pk for r, _ in found])
        self.assertNotIn(r_just_outside.pk, [r.pk for r, _ in found])
        self.assertNotIn(r_repaired.pk, [r.pk for r, _ in found])

        # Another citizen sees no URL or image for unverified report, public URL/image for verified report.
        self.client.force_login(self.citizen)
        bad = self.client.get(reverse("reports:nearby"))
        self.assertEqual(bad.status_code, 400)
        out_of_range = self.client.get(reverse("reports:nearby"), {"lat": "99", "lng": "25.95"})
        self.assertEqual(out_of_range.status_code, 400)

        payload = self.client.get(reverse("reports:nearby"), {"lat": "43.84", "lng": "25.95"}).json()["reports"]
        by_id = {item["id"]: item for item in payload}
        self.assertEqual(by_id[str(r_pending.pk)]["url"], "")
        self.assertEqual(by_id[str(r_pending.pk)]["image"], "")
        self.assertIn(reverse("damages:public_report", args=[r_verified.pk]), by_id[str(r_verified.pk)]["url"])
        self.assertIn("?size=thumb", by_id[str(r_verified.pk)]["image"])

        # Owner sees private URL/image for their own unverified report.
        self.client.force_login(self.other)
        own_payload = self.client.get(reverse("reports:nearby"), {"lat": "43.84", "lng": "25.95"}).json()["reports"]
        own_by_id = {item["id"]: item for item in own_payload}
        self.assertEqual(own_by_id[str(r_pending.pk)]["url"], reverse("reports:registry_detail", args=[r_pending.pk]))
        self.assertIn("?size=thumb", own_by_id[str(r_pending.pk)]["image"])

        # Submit page renders nearby notice and URL hook.
        submit_page = self.client.get(reverse("reports:submit"))
        self.assertContains(submit_page, 'id="nearby-notice"')
        self.assertContains(submit_page, reverse("reports:nearby"))

    def test_registry_before_after_privacy_and_headers(self):
        unannotated = self._make_report(idx=20)
        self._repair_report(unannotated)

        page = self.client.get(reverse("reports:registry_before_after", args=[unannotated.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertFalse(page.context["has_before_photo"])
        self.assertTrue(page.context["has_after_photo"])
        self.assertNotContains(page, unannotated.original_image_url)
        self.assertEqual(self.client.get(reverse("reports:registry_before_photo", args=[unannotated.pk])).status_code, 404)

        ann_url = f"https://storage.example/patch-originals/originals/{9991:032x}"
        ctrl_url = f"https://storage.example/patch-originals/originals/{9992:032x}"
        annotated = self._make_report(idx=21, annotated_url=ann_url)
        self._repair_report(annotated, control_url=ctrl_url)

        ok_page = self.client.get(reverse("reports:registry_before_after", args=[annotated.pk]))
        self.assertEqual(ok_page.status_code, 200)
        self.assertTrue(ok_page.context["has_before_photo"])
        self.assertTrue(ok_page.context["has_after_photo"])
        self.assertContains(ok_page, "FixRoad Ltd")

        with patch("registry.photos.open_original", return_value={"Body": BytesIO(b"before"), "ContentType": "image/jpeg"}):
            before_resp = self.client.get(reverse("reports:registry_before_photo", args=[annotated.pk]))
        self.assertEqual(before_resp.status_code, 200)
        self.assertEqual(before_resp["Cache-Control"], "public, max-age=86400")
        self.assertEqual(before_resp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(before_resp["Content-Security-Policy"], "default-src 'none'; sandbox")

        with patch("registry.photos.open_original", return_value={"Body": BytesIO(b"after"), "ContentType": "image/jpeg"}):
            after_resp = self.client.get(reverse("reports:registry_after_photo", args=[annotated.pk]))
        self.assertEqual(after_resp.status_code, 200)
        self.assertEqual(after_resp["Cache-Control"], "public, max-age=86400")
        self.assertEqual(after_resp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(after_resp["Content-Security-Policy"], "default-src 'none'; sandbox")

        # Verified non-repaired report redirects to public_report; pending/spam return 404.
        verified = self._make_report(idx=22)
        workflow.moderate(self.official.pk, verified.pk, "verified", "Approved")
        redir = self.client.get(reverse("reports:registry_before_after", args=[verified.pk]))
        self.assertRedirects(redir, reverse("damages:public_report", args=[verified.pk]))

        pending = self._make_report(idx=23)
        self.assertEqual(self.client.get(reverse("reports:registry_before_after", args=[pending.pk])).status_code, 404)
        workflow.moderate(self.official.pk, pending.pk, "rejected", "Spam", is_spam=True)
        self.assertEqual(self.client.get(reverse("reports:registry_before_after", args=[pending.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("reports:registry_after_photo", args=[pending.pk])).status_code, 404)

    def test_registry_admin_delete_cascades_recalculates_task_and_cleans_unreferenced_s3(self):
        from datetime import timedelta
        from django.utils import timezone
        from registry.models import BOQItem, Notification, RepairTask

        # Non-admin users get 403.
        main = self._make_report(idx=30, lon=25.95000, lat=43.84000)
        for user in (self.citizen, self.official):
            self.client.force_login(user)
            self.assertEqual(
                self.client.post(reverse("reports:registry_admin_delete", args=[main.pk]), {"reason": "Nope"}).status_code,
                403,
            )

        # Attach detection, BOQ item, duplicate child report, and spam strike check.
        child = self._make_report(user=self.other, idx=31, lon=25.95002, lat=43.84000)
        workflow.merge(self.official.pk, child.pk, main.pk, "Same pothole")
        det = DamageDetection.objects.create(
            report=main, catalog=self.damage, confidence=1, raw_bbox=[], estimated_repair_cost=40, is_selected=True
        )
        BOQItem.objects.create(detection=det, material_or_service="Asphalt", quantity=2, unit="м²", unit_rate=20)
        User.objects.filter(pk=self.citizen.pk).update(spam_strikes=1)

        # Missing reason does not delete.
        self.client.force_login(self.admin)
        self.client.post(reverse("reports:registry_admin_delete", args=[main.pk]), {"reason": "   "})
        self.assertTrue(RoadReport.objects.filter(pk=main.pk).exists())

        # Shared URL still referenced by an unrelated report must NOT be deleted from S3.
        shared_url = child.original_image_url
        keeper = self._make_report(idx=32, lon=25.95050, lat=43.84000)
        RoadReport.objects.filter(pk=keeper.pk).update(annotated_image_url=shared_url)

        with patch("reports.views.photos.delete") as mock_del:
            res = self.client.post(
                reverse("reports:registry_admin_delete", args=[main.pk]),
                {"reason": "Test cleanup"},
            )
        self.assertEqual(res.status_code, 302)
        self.assertFalse(RoadReport.objects.filter(pk__in=[main.pk, child.pk]).exists())
        self.assertFalse(DamageDetection.objects.filter(pk=det.pk).exists())
        self.assertFalse(BOQItem.objects.filter(detection_id=det.pk).exists())
        self.assertFalse(Notification.objects.filter(related_report_id__in=[main.pk, child.pk]).exists())
        self.citizen.refresh_from_db()
        self.assertEqual(self.citizen.spam_strikes, 1)
        deleted_urls = {call.args[0] for call in mock_del.call_args_list}
        self.assertEqual(deleted_urls, {main.original_image_url})
        self.assertNotIn(shared_url, deleted_urls)

        # Multi-item RepairTask: deleting the pending item transitions the task to 'approved' for the repaired item.
        r_a = self._make_report(idx=40, lon=25.95010, lat=43.84000)
        r_b = self._make_report(idx=41, lon=25.95020, lat=43.84000)
        workflow.moderate(self.official.pk, r_a.pk, "verified", "OK")
        workflow.moderate(self.official.pk, r_b.pk, "verified", "OK")
        deadline = timezone.now() + timedelta(days=5)
        multi_task = workflow.assign(self.official.pk, "MULTI-1", self.contract.pk, [r_a.pk, r_b.pk], deadline)
        workflow.start(self.contractor.pk, multi_task.pk, timezone.localdate(), timezone.localdate() + timedelta(days=2))
        item_a = multi_task.repairtaskitem_set.get(report=r_a)
        proof_a = f"https://storage.example/patch-originals/originals/{4401:032x}"
        ctrl_a = f"https://storage.example/patch-originals/originals/{4402:032x}"
        attempt_a = workflow.submit_proof(self.contractor.pk, item_a.pk, proof_a, "Done A")
        workflow.inspect(self.official.pk, attempt_a.pk, accept_visit=True, notes="Visit ok")
        workflow.inspect(self.official.pk, attempt_a.pk, accept_visit=True, positive=True, photo=ctrl_a, notes="Good A")
        multi_task.refresh_from_db()
        self.assertEqual(multi_task.status, "accepted")

        with patch("reports.views.photos.delete"):
            self.client.post(
                reverse("reports:registry_admin_delete", args=[r_b.pk]),
                {"reason": "Duplicate item"},
            )
        multi_task.refresh_from_db()
        self.assertEqual(multi_task.status, "approved")

        # Deleting the last remaining item removes the empty task too.
        with patch("reports.views.photos.delete"):
            self.client.post(
                reverse("reports:registry_admin_delete", args=[r_a.pk]),
                {"reason": "Remove final item"},
            )
        self.assertFalse(RepairTask.objects.filter(pk=multi_task.pk).exists())


class StageTwoAntiSpamTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_geography", stdout=StringIO())
        cls.damage = DamageCatalog.objects.get(damage_code="POTHOLE")
        buf = BytesIO()
        Image.effect_noise((320, 320), 60).save(buf, "JPEG")
        cls.photo = buf.getvalue()

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        storage = patch("reports.views.photos.save", return_value="https://storage.example/original")
        self.save = storage.start()
        self.addCleanup(storage.stop)

    def _post_report(self, *, remote_addr="203.0.113.10", forwarded_for=None, lon="25.95", lat="43.84"):
        extra = {"REMOTE_ADDR": remote_addr}
        if forwarded_for is not None:
            extra["HTTP_X_FORWARDED_FOR"] = forwarded_for
        return self.client.post(
            reverse("reports:submit"),
            {
                "catalog": self.damage.pk,
                "latitude": lat,
                "longitude": lon,
                "location_accuracy": 3,
                "captured_at": int(time.time() * 1000),
                "original_image": SimpleUploadedFile("damage.jpg", self.photo, content_type="image/jpeg"),
            },
            **extra,
        )

    def test_client_ip_trusts_only_rightmost_configured_proxy_hops(self):
        from django.test import RequestFactory
        from PATCH import ratelimit

        rf = RequestFactory()
        req = rf.get("/", REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR="1.2.3.4, 203.0.113.9")
        with override_settings(TRUSTED_PROXY_COUNT=0):
            self.assertEqual(ratelimit.client_ip(req), "10.0.0.1")
        with override_settings(TRUSTED_PROXY_COUNT=1):
            self.assertEqual(ratelimit.client_ip(req), "203.0.113.9")
        with override_settings(TRUSTED_PROXY_COUNT=2):
            self.assertEqual(ratelimit.client_ip(req), "1.2.3.4")
        bad = rf.get("/", REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR="not-an-ip")
        with override_settings(TRUSTED_PROXY_COUNT=1):
            self.assertEqual(ratelimit.client_ip(bad), "10.0.0.1")

    def test_unverified_account_limited_to_one_report_until_verified(self):
        user = User.objects.create_user(email="unv@example.test", full_name="Unverified Citizen", role="citizen")
        self.client.force_login(user)

        get_page = self.client.get(reverse("reports:submit"))
        self.assertTrue(get_page.context["unverified_notice"])
        self.assertContains(get_page, reverse("accounts:profile"))

        first = self._post_report()
        self.assertEqual(first.status_code, 302)
        self.assertEqual(self.save.call_count, 1)

        second = self._post_report()
        self.assertEqual(second.status_code, 403)
        self.assertEqual(self.save.call_count, 1)
        self.assertContains(second, reverse("accounts:profile"), status_code=403)

        user.email_verified = True
        user.save(update_fields=["email_verified"])
        third = self._post_report()
        self.assertEqual(third.status_code, 302)
        self.assertEqual(self.save.call_count, 2)

    def test_ip_quota_blocks_multiple_verified_accounts_from_same_ip(self):
        from reports import antispam

        self.assertEqual(
            (antispam.HOURLY_LIMIT, antispam.DAILY_LIMIT, antispam.IP_HOURLY_LIMIT, antispam.IP_DAILY_LIMIT),
            (15, 50, 30, 100),
        )
        with patch.object(antispam, "IP_HOURLY_LIMIT", 4):
            users = [
                User.objects.create_user(
                    email=f"ip_{i}@example.test", full_name=f"IP Citizen {i}", role="citizen", email_verified=True
                )
                for i in range(antispam.IP_HOURLY_LIMIT + 1)
            ]
            shared_ip = "198.51.100.42"
            other_ip = "198.51.100.99"
            for i in range(antispam.IP_HOURLY_LIMIT):
                self.client.force_login(users[i])
                res = self._post_report(remote_addr=shared_ip)
                self.assertEqual(res.status_code, 302)

            self.client.force_login(users[-1])
            blocked = self._post_report(remote_addr=shared_ip)
            self.assertEqual(blocked.status_code, 429)
            self.assertEqual(self.save.call_count, antispam.IP_HOURLY_LIMIT)

            # Same user from a different IP can still submit.
            allowed = self._post_report(remote_addr=other_ip)
            self.assertEqual(allowed.status_code, 302)
            self.assertEqual(self.save.call_count, antispam.IP_HOURLY_LIMIT + 1)

    def test_failed_submission_does_not_consume_ip_quota(self):
        from PATCH import ratelimit
        from reports import antispam

        user = User.objects.create_user(
            email="rollback_ip@example.test", full_name="Rollback User", role="citizen", email_verified=True
        )
        self.client.force_login(user)
        ip = "203.0.113.77"
        with patch("reports.views.photos.delete"), \
                patch("reports.views.antispam.log_submission", side_effect=RuntimeError("boom")):
            with self.assertLogs("reports.views", level="ERROR"):
                res = self._post_report(remote_addr=ip)
        self.assertEqual(res.status_code, 503)
        self.assertEqual(ratelimit.check_limit("report_ip_hour", ip, antispam.IP_HOURLY_LIMIT, 3600).count, 0)
