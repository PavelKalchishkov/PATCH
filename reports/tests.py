import time
from io import BytesIO, StringIO
from unittest.mock import MagicMock, patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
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
        cls.citizen = User.objects.create_user(email="a@example.test", full_name="Citizen A", role="citizen")
        cls.other = User.objects.create_user(email="b@example.test", full_name="Citizen B", role="citizen")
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
        verify = reverse("reports:registry_verify", args=[west.pk])
        self.assertContains(self.client.get(reverse("reports:mine")), detail)
        self.assertEqual(self.client.post(verify).status_code, 403)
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
        self.assertEqual(self.client.get(verify).status_code, 405)
        self.assertEqual(self.client.post(verify).status_code, 400)
        for report in [west, east]:
            url = reverse("reports:registry_verify", args=[report.pk])
            self.assertEqual(self.client.post(url, {"reason": "Checked original"}).status_code, 302)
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

    def test_before_after_never_falls_back_to_original_and_blocks_spam(self):
        proto = PrototypeReport.objects.create(
            user=self.citizen,
            status=ReportStatus.REPAIRED,
            latitude=43.84,
            longitude=25.95,
            original_image="reports/original/secret.jpg",
        )
        res = self.client.get(reverse("reports:before_after", args=[proto.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.context["before_image"])
        self.assertNotContains(res, "secret.jpg")

        proto.is_spam = True
        proto.save(update_fields=["is_spam"])
        spam_res = self.client.get(reverse("reports:before_after", args=[proto.pk]))
        self.assertEqual(spam_res.status_code, 302)

    def test_location_accuracy_rejects_non_finite_and_out_of_range_values(self):
        from reports.forms import ConfirmationForm, ReportSubmitForm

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

                confirm_form = ConfirmationForm(
                    {**base_data, "location_accuracy": bad_value},
                    {"photo": SimpleUploadedFile("p.jpg", buf.getvalue(), "image/jpeg")},
                )
                self.assertFalse(confirm_form.is_valid())
                self.assertIn("location_accuracy", confirm_form.errors)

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
