import time
from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from accounts.models import User
from registry import workflow
from registry.models import Contract, ContractCategory, Contractor, DamageCatalog, DamageDetection, RoadReport, Zone
from vision import pipeline
from vision.models import VisionJob, VisionJobStatus


def sample_detector(image, report):
    return [
        {
            "code": "POTHOLE",
            "confidence": 0.87,
            "severity": "high",
            "bbox": {"x1": 20, "y1": 20, "x2": 120, "y2": 120},
            "area_sqm": "1.250",
            "depth_cm": "5.50",
        },
        {
            "code": "NONEXISTENT_CODE",
            "confidence": 0.99,
            "severity": "low",
            "bbox": {},
        },
        {
            "code": "POTHOLE",
            "confidence": 1.5,  # invalid confidence, must be ignored
            "severity": "low",
            "bbox": {},
        },
    ]


class VisionPipelineStageFourTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.create_user(
            email="vis_c@example.test", full_name="Vision Citizen", role="citizen", email_verified=True
        )
        cls.official = User.objects.create_user(
            email="vis_m@example.test", full_name="Vision Official", role="municipal_official"
        )
        cls.admin = User.objects.create_user(
            email="vis_a@example.test", full_name="Vision Admin", role="admin"
        )
        cls.damage = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.zone = Zone.objects.get(code="DEMO_RUSE")
        cls.contractor_org = Contractor.objects.create(company_name="Vision Contractors", eik_bulstat="987654321")
        cls.contractor = User.objects.create_user(
            email="vis_k@example.test",
            full_name="Vision Worker",
            role="contractor",
            contractor=cls.contractor_org,
        )
        today = timezone.localdate()
        cls.contract = Contract.objects.create(
            contractor=cls.contractor_org,
            contract_number="C-VISION-001",
            valid_from=today - timedelta(days=1),
            valid_until=today + timedelta(days=30),
        )
        ContractCategory.objects.create(contract=cls.contract, category=cls.damage.category)
        buf = BytesIO()
        Image.effect_noise((320, 320), 60).convert("RGB").save(buf, format="JPEG")
        cls.photo = buf.getvalue()

    def _make_report(self, idx=1):
        return workflow.submit(
            self.citizen.pk,
            self.damage.pk,
            "POINT(25.95 43.84)",
            f"https://storage.example/patch-originals/originals/{idx:032x}",
            f"Vision report {idx}",
            zone_id=self.zone.pk,
        )

    def test_submit_enqueues_vision_job_only_when_enabled_without_spawning_threads(self):
        self.client.force_login(self.citizen)
        orig_url = f"https://storage.example/patch-originals/originals/{11:032x}"
        payload = {
            "catalog": self.damage.pk,
            "latitude": "43.84",
            "longitude": "25.95",
            "location_accuracy": 3,
            "captured_at": int(time.time() * 1000),
            "original_image": SimpleUploadedFile("damage.jpg", self.photo, content_type="image/jpeg"),
        }
        # Disabled by default: submitting does not enqueue any VisionJob.
        with patch("reports.views.photos.save", return_value=orig_url), \
                patch("threading.Thread") as mock_thread:
            default_res = self.client.post(reverse("reports:submit"), payload)
        self.assertEqual(default_res.status_code, 302)
        mock_thread.assert_not_called()
        self.assertEqual(VisionJob.objects.count(), 0)

        # Opted in via PATCH_VISION_ENABLED=True: enqueues a durable QUEUED job.
        payload["original_image"] = SimpleUploadedFile("damage2.jpg", self.photo, content_type="image/jpeg")
        with override_settings(PATCH_VISION_ENABLED=True), \
                patch("reports.views.photos.save", return_value=orig_url), \
                patch("threading.Thread") as mock_thread:
            res = self.client.post(reverse("reports:submit"), payload)
        self.assertEqual(res.status_code, 302)
        mock_thread.assert_not_called()
        report = RoadReport.objects.order_by("-created_at").first()
        self.assertEqual(report.status, "submitted")
        job = VisionJob.objects.get(report=report)
        self.assertEqual(job.status, VisionJobStatus.QUEUED)
        self.assertEqual(job.attempts, 0)

        # Rolled-back submission must not leave a VisionJob behind.
        payload["original_image"] = SimpleUploadedFile("damage3.jpg", self.photo, content_type="image/jpeg")
        with override_settings(PATCH_VISION_ENABLED=True), \
                patch("reports.views.photos.save", return_value=orig_url), \
                patch("reports.views.photos.delete"), \
                patch("reports.views.enqueue_vision_job", side_effect=RuntimeError("boom")):
            with self.assertLogs("reports.views", level="ERROR"):
                fail = self.client.post(reverse("reports:submit"), payload)
        self.assertEqual(fail.status_code, 503)
        self.assertEqual(VisionJob.objects.count(), 1)

    def test_blur_without_opencv_leaves_photo_untouched(self):
        img = Image.new("RGB", (200, 200), (10, 20, 30))
        img.putpixel((100, 30), (250, 0, 0))
        img.putpixel((100, 170), (0, 250, 0))
        out, notes = pipeline._blur_sensitive_regions(img.copy(), blur_faces=True, blur_plates=True)
        self.assertEqual(out.tobytes(), img.tobytes())
        self.assertTrue(any("skipping" in line.lower() for line in notes))

    def test_worker_blurs_s3_photo_updates_annotated_url_and_unlocks_before_after(self):
        report = self._make_report(idx=20)
        original_url = report.original_image_url
        blurred_url = f"https://storage.example/patch-originals/originals/{200:032x}"
        job = pipeline.enqueue_vision_job(report)

        with patch("vision.pipeline.photos.open_original", return_value={"Body": BytesIO(self.photo), "ContentType": "image/jpeg"}), \
                patch("vision.pipeline.photos.save", return_value=blurred_url) as mock_save:
            out = StringIO()
            call_command("run_vision_worker", once=True, stdout=out)

        mock_save.assert_called_once()
        job.refresh_from_db()
        report.refresh_from_db()
        self.assertEqual(job.status, VisionJobStatus.COMPLETED)
        self.assertEqual(job.attempts, 1)
        self.assertEqual(job.detections_written, 0)
        self.assertEqual(report.original_image_url, original_url)
        self.assertEqual(report.annotated_image_url, blurred_url)
        self.assertEqual(report.status, "submitted")

        # Complete repair and verify before/after now exposes the anonymized photo.
        workflow.moderate(self.official.pk, report.pk, "verified", "Approved")
        today = timezone.localdate()
        task = workflow.reserve(self.contractor.pk, report.pk, today, today + timedelta(days=3))
        workflow.start(self.contractor.pk, task.pk)
        item = task.repairtaskitem_set.get(report=report)
        proof_url = f"https://storage.example/patch-originals/originals/{201:032x}"
        ctrl_url = f"https://storage.example/patch-originals/originals/{202:032x}"
        attempt = workflow.submit_proof(self.contractor.pk, item.pk, proof_url, "Done")
        workflow.inspect(self.official.pk, attempt.pk, accept_visit=True, notes="Visit ok")
        workflow.inspect(self.official.pk, attempt.pk, accept_visit=True, positive=True, photo=ctrl_url, notes="Good")

        page = self.client.get(reverse("reports:registry_before_after", args=[report.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context["has_before_photo"])
        self.assertTrue(page.context["has_after_photo"])

    @override_settings(PATCH_VISION_DETECTOR="vision.tests.sample_detector")
    def test_worker_writes_unconfirmed_registry_detections_from_pluggable_detector(self):
        report = self._make_report(idx=30)
        blurred_url = f"https://storage.example/patch-originals/originals/{300:032x}"
        job = pipeline.enqueue_vision_job(report)

        with patch("vision.pipeline.photos.open_original", return_value={"Body": BytesIO(self.photo), "ContentType": "image/jpeg"}), \
                patch("vision.pipeline.photos.save", return_value=blurred_url):
            processed = pipeline.process_next_job()

        self.assertEqual(processed.pk, job.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, VisionJobStatus.COMPLETED)
        self.assertEqual(job.detections_written, 1)

        det = DamageDetection.objects.get(report=report)
        self.assertEqual(det.catalog_id, self.damage.pk)
        self.assertEqual(det.confidence, Decimal("0.870"))
        self.assertEqual(det.severity, "high")
        self.assertEqual(det.estimated_area_sqm, Decimal("1.250"))
        self.assertEqual(det.estimated_depth_cm, Decimal("5.50"))
        self.assertFalse(det.is_selected)
        self.assertFalse(det.is_confirmed_by_human)
        self.assertEqual(det.analysis_source, job.model_name)

    def test_worker_handles_failure_orphan_cleanup_and_stale_requeue(self):
        # 1. S3 read failure marks job FAILED with error logged.
        r_fail = self._make_report(idx=40)
        j_fail = pipeline.enqueue_vision_job(r_fail)
        with patch("vision.pipeline.photos.open_original", side_effect=RuntimeError("S3 down")):
            pipeline.run_vision_job(j_fail.pk)
        j_fail.refresh_from_db()
        self.assertEqual(j_fail.status, VisionJobStatus.FAILED)
        self.assertIn("ERROR: S3 down", j_fail.log)

        # 2. DB commit failure after S3 upload cleans up the orphan object.
        r_orphan = self._make_report(idx=41)
        j_orphan = pipeline.enqueue_vision_job(r_orphan)
        uploaded_url = f"https://storage.example/patch-originals/originals/{410:032x}"
        with patch("vision.pipeline.photos.open_original", return_value={"Body": BytesIO(self.photo), "ContentType": "image/jpeg"}), \
                patch("vision.pipeline.photos.save", return_value=uploaded_url), \
                patch("vision.pipeline.photos.delete") as mock_del, \
                patch("vision.pipeline.RoadReport.objects.select_for_update", side_effect=RuntimeError("db fail")):
            pipeline.run_vision_job(j_orphan.pk)
        j_orphan.refresh_from_db()
        self.assertEqual(j_orphan.status, VisionJobStatus.FAILED)
        mock_del.assert_called_once_with(uploaded_url)

        # 3. Stale RUNNING job is requeued below MAX_ATTEMPTS and FAILED at MAX_ATTEMPTS.
        r_stale = self._make_report(idx=42)
        j_stale = VisionJob.objects.create(
            report=r_stale,
            status=VisionJobStatus.RUNNING,
            attempts=1,
            started_at=timezone.now() - timedelta(minutes=20),
        )
        old_time = timezone.now() - timedelta(minutes=20)
        VisionJob.objects.filter(pk=j_stale.pk).update(updated_at=old_time)
        self.assertEqual(pipeline.requeue_stale_jobs(stale_after_seconds=60), 1)
        j_stale.refresh_from_db()
        self.assertEqual(j_stale.status, VisionJobStatus.QUEUED)

        VisionJob.objects.filter(pk=j_stale.pk).update(
            status=VisionJobStatus.RUNNING,
            attempts=pipeline.MAX_ATTEMPTS,
            updated_at=old_time,
        )
        self.assertEqual(pipeline.requeue_stale_jobs(stale_after_seconds=60), 1)
        j_stale.refresh_from_db()
        self.assertEqual(j_stale.status, VisionJobStatus.FAILED)
        self.assertIn("TIMEOUT", j_stale.log)

    def test_claim_next_job_is_idempotent_and_jobs_page_links_to_registry(self):
        report = self._make_report(idx=50)
        job = pipeline.enqueue_vision_job(report)

        claimed = pipeline.claim_next_job()
        self.assertEqual(claimed.pk, job.pk)
        self.assertEqual(claimed.status, VisionJobStatus.RUNNING)
        self.assertEqual(claimed.attempts, 1)
        self.assertIsNone(pipeline.claim_next_job())

        jobs_url = reverse("vision:jobs")
        self.client.force_login(self.citizen)
        self.assertEqual(self.client.get(jobs_url).status_code, 403)

        self.client.force_login(self.official)
        page = self.client.get(jobs_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, reverse("reports:registry_detail", args=[report.pk]))

    def test_admin_delete_report_and_delete_zone_remove_attached_vision_jobs(self):
        report = self._make_report(idx=60)
        j1 = pipeline.enqueue_vision_job(report)
        workflow.admin_delete_report(self.admin.pk, report.pk, "Cleanup with vision job")
        self.assertFalse(VisionJob.objects.filter(pk=j1.pk).exists())
        self.assertFalse(RoadReport.objects.filter(pk=report.pk).exists())

        report2 = self._make_report(idx=61)
        j2 = pipeline.enqueue_vision_job(report2)
        with connection.cursor() as cursor:
            cursor.execute("SELECT patch_delete_zone(%s, %s)", [self.zone.pk, self.admin.pk])
        self.assertFalse(VisionJob.objects.filter(pk=j2.pk).exists())
        self.assertFalse(RoadReport.objects.filter(pk=report2.pk).exists())
