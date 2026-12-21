import threading
from datetime import timedelta
from io import BytesIO, StringIO
from unittest.mock import patch

from botocore.exceptions import BotoCoreError
from django.contrib.gis.geos import Point
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import DatabaseError, IntegrityError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, tag
from django.urls import reverse
from django.utils import timezone, translation
from PIL import Image

from accounts.models import User, UserRole
from registry import catalog as registry_catalog, workflow
from registry.models import Contract, ContractCategory, Contractor, DamageCatalog, PriceBook, RepairTask, TaskInspection


class RepairsSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.worker = User.objects.get(email="contractor@patch.local")
        cls.super_citizen = User.objects.create_user(
            email="super_repairs@example.test",
            full_name="Super Repairs",
            role=UserRole.CITIZEN,
            is_superuser=True,
            is_staff=True,
        )

        catalog = DamageCatalog.objects.get(damage_code="POTHOLE")
        report = workflow.submit(
            cls.citizen.pk, catalog.pk, Point(25.95, 43.84, srid=4326), "https://private.example/repairs-test"
        )
        workflow.moderate(cls.official.pk, report.pk, "verified", "OK")
        contract = Contract.objects.get(contract_number="PATCH-DEMO-ROAD")
        task = workflow.assign(cls.official.pk, "PATCH-REPAIRS-SEC", contract.pk, [report.pk], timezone.now() + timedelta(days=5))
        workflow.start(cls.worker.pk, task.pk, timezone.localdate(), timezone.localdate() + timedelta(days=2))
        item = task.repairtaskitem_set.get()
        cls.attempt = workflow.submit_proof(cls.worker.pk, item.pk, "https://private.example/repairs-proof")
        cls.task = task
        cls.item = item
        cls.contract = contract

    def test_retired_prototype_repair_urls_return_404(self):
        from uuid import uuid4

        self.client.force_login(self.official)
        for legacy_url in ("/repairs/", "/repairs/new/", f"/repairs/{uuid4()}/"):
            with self.subTest(legacy_url=legacy_url):
                self.assertEqual(self.client.get(legacy_url).status_code, 404)
        self.assertEqual(self.client.get(reverse("repairs:assignments")).status_code, 200)
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(reverse("repairs:available")).status_code, 200)

    def test_superuser_with_non_admin_role_can_view_assignments_and_proof_photo(self):
        self.client.force_login(self.super_citizen)
        self.assertEqual(self.client.get(reverse("repairs:assignments")).status_code, 200)
        with patch("registry.photos.open_original", return_value={"Body": BytesIO(b"proof"), "ContentType": "image/jpeg"}):
            res = self.client.get(reverse("repairs:proof_photo", args=[self.attempt.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(b"".join(res.streaming_content), b"proof")

    def test_deactivated_contractor_firm_is_blocked_everywhere(self):
        catalog = DamageCatalog.objects.get(damage_code="POTHOLE")
        verified = workflow.submit(
            self.citizen.pk, catalog.pk, Point(25.951, 43.84, srid=4326), "https://private.example/repairs-open"
        )
        workflow.moderate(self.official.pk, verified.pk, "verified", "OK")
        assigned = workflow.assign(
            self.official.pk, "PATCH-REPAIRS-ASSIGNED", self.contract.pk, [verified.pk],
            timezone.now() + timedelta(days=5),
        )

        self.worker.contractor.is_active = False
        self.worker.contractor.save(update_fields=["is_active"])
        try:
            self.client.force_login(self.worker)
            for route, args in (
                ("repairs:assignments", []),
                ("repairs:assignment", [self.task.pk]),
                ("repairs:change_dates", [self.task.pk]),
                ("repairs:submit_proof", [self.task.pk, self.item.pk]),
                ("repairs:proof_photo", [self.attempt.pk]),
            ):
                with self.subTest(get_route=route):
                    self.assertEqual(self.client.get(reverse(route, args=args)).status_code, 403)

            for route, args, data in (
                ("repairs:start", [assigned.pk], {}),
                ("repairs:release", [assigned.pk], {}),
                ("repairs:change_dates", [self.task.pk], {}),
                ("repairs:submit_proof", [self.task.pk, self.item.pk], {}),
            ):
                with self.subTest(post_route=route):
                    self.assertEqual(self.client.post(reverse(route, args=args), data).status_code, 403)

            today = timezone.localdate()
            with self.assertRaises(PermissionError):
                workflow.start(self.worker.pk, assigned.pk, today, today + timedelta(days=2))
            with self.assertRaises(PermissionError):
                workflow.respond(self.worker.pk, assigned.pk, "declined", "Cannot do")
            with self.assertRaises(PermissionError):
                workflow.request_dates(self.worker.pk, self.task.pk, today, today + timedelta(days=3), "Rain")
            with self.assertRaises(PermissionError):
                workflow.submit_proof(self.worker.pk, self.item.pk, "https://private.example/blocked-proof")

            self._assert_trigger_blocks_inactive_firm(assigned)
        finally:
            self.worker.contractor.is_active = True
            self.worker.contractor.save(update_fields=["is_active"])

    def _assert_trigger_blocks_inactive_firm(self, assigned):
        # Verify DB trigger blocks TaskInspection insert even when bypassing workflow.
        self.worker.contractor.is_active = True
        self.worker.contractor.save(update_fields=["is_active"])
        today = timezone.localdate()
        workflow.start(self.worker.pk, assigned.pk, today, today + timedelta(days=2))
        self.worker.contractor.is_active = False
        self.worker.contractor.save(update_fields=["is_active"])
        assigned_item = assigned.repairtaskitem_set.get()
        with self.assertRaises(DatabaseError), transaction.atomic():
            TaskInspection.objects.create(
                item=assigned_item,
                contractor_user=self.worker,
                contractor_proof_image_url="https://private.example/trigger-block",
                contractor_notes="Direct DB attempt",
            )

    def test_contract_contractor_is_immutable_in_form_and_db_trigger(self):
        other_firm = Contractor.objects.create(company_name="Друга фирма ЕООД")
        today = timezone.localdate()
        self.client.force_login(self.official)
        res = self.client.post(
            reverse("repairs:contract_edit", args=[self.contract.pk]),
            {
                "contractor": str(other_firm.pk),
                "contract_number": self.contract.contract_number,
                "valid_from": str(today),
                "valid_until": str(today + timedelta(days=30)),
                "categories": ["road_surface"],
                "is_active": "on",
            },
        )
        self.assertRedirects(res, reverse("repairs:contracts"))
        self.contract.refresh_from_db()
        self.assertEqual(self.contract.contractor_id, self.worker.contractor_id)

        with self.assertRaises(DatabaseError), transaction.atomic():
            Contract.objects.filter(pk=self.contract.pk).update(contractor=other_firm)

    def test_open_contract_is_not_reactivated_when_deactivated_or_expired(self):
        new_firm = Contractor.objects.create(company_name="Нов изпълнител ООД")
        new_user = User.objects.create_user(
            email="open-contract@example.test", full_name="New Contractor", role="contractor", contractor=new_firm
        )
        catalog = DamageCatalog.objects.get(damage_code="POTHOLE")
        first = workflow.submit(
            self.citizen.pk, catalog.pk, Point(25.952, 43.84, srid=4326), "https://private.example/open-1"
        )
        second = workflow.submit(
            self.citizen.pk, catalog.pk, Point(25.953, 43.84, srid=4326), "https://private.example/open-2"
        )
        workflow.moderate(self.official.pk, first.pk, "verified", "OK")
        workflow.moderate(self.official.pk, second.pk, "verified", "OK")

        day = timezone.localdate() + timedelta(days=2)
        first_task = workflow.reserve(new_user.pk, first.pk, day, day)
        open_contract = first_task.contract
        open_contract.is_active = False
        open_contract.save(update_fields=["is_active"])

        with self.assertRaises(PermissionError):
            workflow.reserve(new_user.pk, second.pk, day, day)
        open_contract.refresh_from_db()
        self.assertFalse(open_contract.is_active)

        open_contract.is_active = True
        open_contract.valid_until = timezone.localdate() - timedelta(days=1)
        open_contract.valid_from = open_contract.valid_until - timedelta(days=10)
        open_contract.save(update_fields=["is_active", "valid_from", "valid_until"])

        self.client.force_login(new_user)
        res = self.client.post(
            reverse("repairs:reserve_report", args=[second.pk]),
            {"finish_from": str(day), "finish_to": str(day)},
        )
        self.assertRedirects(res, reverse("repairs:available"))
        self.assertFalse(RepairTask.objects.filter(repairtaskitem__report=second).exists())


class WorkflowStageOneTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.other_official = User.objects.create_user(
            email="inspector2@example.test", full_name="Inspector Two", role=UserRole.MUNICIPAL_OFFICIAL
        )
        cls.admin = User.objects.get(email="admin@patch.local")
        cls.worker = User.objects.get(email="contractor@patch.local")
        cls.catalog = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.contract = Contract.objects.get(contract_number="PATCH-DEMO-ROAD")

    def _verified_report(self, lon=25.95):
        report = workflow.submit(
            self.citizen.pk, self.catalog.pk, Point(lon, 43.84, srid=4326), f"https://private.example/r-{lon}"
        )
        workflow.moderate(self.official.pk, report.pk, "verified", "OK")
        return report

    def test_accepting_inspection_visit_keeps_task_in_check_stage_and_preserves_notes_and_inspector(self):
        report = self._verified_report(25.9501)
        task = workflow.assign(
            self.official.pk, "PATCH-VISIT-CHECK", self.contract.pk, [report.pk], timezone.now() + timedelta(days=5)
        )
        today = timezone.localdate()
        workflow.start(self.worker.pk, task.pk, today, today + timedelta(days=2))
        item = task.repairtaskitem_set.get()
        attempt = workflow.submit_proof(self.worker.pk, item.pk, "https://private.example/proof-visit")

        workflow.inspect(self.official.pk, attempt.pk, accept_visit=True, positive=None, notes="Оглед на място")
        task.refresh_from_db()
        attempt.refresh_from_db()
        with translation.override("en"):
            self.assertEqual(task.status, "inspection_accepted")
            self.assertEqual(task.stage, "check")
            self.assertEqual(str(task.stage_label), "Waiting for check")
            self.assertEqual(str(task.status_label), "Visit accepted")
        self.assertIsNone(task.completed_at)
        self.assertEqual(attempt.visit_inspector_user_id, self.official.pk)

        with self.assertRaises(ValueError):
            workflow.inspect(self.other_official.pk, attempt.pk, accept_visit=True, positive=None, notes="Duplicate")

        workflow.inspect(
            self.other_official.pk, attempt.pk, accept_visit=True, positive=True,
            photo="https://private.example/control-visit", notes=""
        )
        task.refresh_from_db()
        attempt.refresh_from_db()
        self.assertEqual(task.status, "approved")
        self.assertEqual(task.stage, "done")
        self.assertIsNotNone(task.completed_at)
        self.assertEqual(attempt.inspection_data_notes, "Оглед на място")
        self.assertEqual(attempt.visit_inspector_user_id, self.official.pk)
        self.assertEqual(attempt.inspector_user_id, self.other_official.pk)

    def test_multi_item_task_preserves_inspection_declined_on_second_proof(self):
        r1 = self._verified_report(25.9502)
        r2 = self._verified_report(25.9503)
        task = workflow.assign(
            self.official.pk, "PATCH-MULTI-DECLINE", self.contract.pk, [r1.pk, r2.pk], timezone.now() + timedelta(days=5)
        )
        today = timezone.localdate()
        workflow.start(self.worker.pk, task.pk, today, today + timedelta(days=2))
        items = list(task.repairtaskitem_set.order_by("pk"))

        a1 = workflow.submit_proof(self.worker.pk, items[0].pk, "https://private.example/m-proof-1")
        workflow.inspect(self.official.pk, a1.pk, accept_visit=False, positive=None, notes="No access")
        task.refresh_from_db()
        self.assertEqual(task.status, "inspection_declined")

        workflow.submit_proof(self.worker.pk, items[1].pk, "https://private.example/m-proof-2")
        task.refresh_from_db()
        self.assertEqual(task.status, "inspection_declined")

    def test_decide_dates_blocked_for_approved_task_and_cleared_on_approval(self):
        report = self._verified_report(25.9504)
        task = workflow.assign(
            self.official.pk, "PATCH-DATES-APPROVED", self.contract.pk, [report.pk], timezone.now() + timedelta(days=5)
        )
        today = timezone.localdate()
        workflow.start(self.worker.pk, task.pk, today, today + timedelta(days=2))
        workflow.request_dates(self.worker.pk, task.pk, today + timedelta(days=1), today + timedelta(days=4), "Rain")
        item = task.repairtaskitem_set.get()
        attempt = workflow.submit_proof(self.worker.pk, item.pk, "https://private.example/dates-proof")
        workflow.inspect(
            self.official.pk, attempt.pk, accept_visit=True, positive=True, photo="https://private.example/dates-control"
        )
        task.refresh_from_db()
        self.assertEqual(task.status, "approved")
        self.assertIsNone(task.requested_to)

        self.client.force_login(self.admin)
        dates_tab = self.client.get(reverse("repairs:assignments") + "?tab=dates")
        self.assertNotContains(dates_tab, task.task_number)

        with self.assertRaises(ValueError):
            workflow.decide_dates(self.admin.pk, task.pk, True)
        res = self.client.post(reverse("repairs:decide_dates", args=[task.pk]), {"decision": "approve"})
        self.assertRedirects(res, reverse("repairs:assignment", args=[task.pk]))

    def test_contractor_start_cannot_extend_assigned_deadline_and_assignment_respects_contract_expiry(self):
        report = self._verified_report(25.9505)
        self.client.force_login(self.official)
        too_late_contract = self.contract.valid_until + timedelta(days=5)
        bad_assign = self.client.post(reverse("repairs:assign"), {
            "contract": str(self.contract.pk),
            "reports": [str(report.pk)],
            "deadline": f"{too_late_contract:%Y-%m-%d}T12:00",
        })
        self.assertEqual(bad_assign.status_code, 400)
        self.assertIn("deadline", bad_assign.context["form"].errors)

        assigned_deadline = timezone.now() + timedelta(days=3)
        task = workflow.assign(self.official.pk, "PATCH-DEADLINE-CAP", self.contract.pk, [report.pk], assigned_deadline)
        today = timezone.localdate()
        too_late = timezone.localdate(assigned_deadline) + timedelta(days=10)
        with self.assertRaises(ValueError):
            workflow.start(self.worker.pk, task.pk, today, too_late)
        self.client.force_login(self.worker)
        res = self.client.post(reverse("repairs:start", args=[task.pk]), {
            "finish_from": str(today),
            "finish_to": str(too_late),
        })
        self.assertRedirects(res, reverse("repairs:assignments"))
        task.refresh_from_db()
        self.assertEqual(task.status, "assigned")
        self.assertEqual(task.deadline, assigned_deadline)

        valid_to = timezone.localdate(assigned_deadline)
        workflow.start(self.worker.pk, task.pk, today, valid_to)
        task.refresh_from_db()
        self.assertLessEqual(task.deadline, assigned_deadline)

    def test_workflow_validation_edge_cases(self):
        report = self._verified_report(25.9506)
        with self.assertRaises(ValueError):
            workflow.prioritize(self.official.pk, report.pk, "invalid", "Reason")

        task = workflow.assign(
            self.official.pk, "PATCH-EDGE-CASES", self.contract.pk, [report.pk], timezone.now() + timedelta(days=5)
        )
        today = timezone.localdate()
        with self.assertRaises(IntegrityError), transaction.atomic():
            RepairTask.objects.filter(pk=task.pk).update(finish_from=today + timedelta(days=3), finish_to=today + timedelta(days=1))
        with self.assertRaises(IntegrityError), transaction.atomic():
            RepairTask.objects.filter(pk=task.pk).update(requested_from=today + timedelta(days=4), requested_to=today + timedelta(days=2))

        RepairTask.objects.filter(pk=task.pk).update(finish_from=today, finish_to=today + timedelta(days=2))
        workflow.revise(self.official.pk, task.pk, timezone.now() + timedelta(days=6), "Updated", "Rescheduled")
        task.refresh_from_db()
        self.assertIsNone(task.finish_from)
        self.assertIsNone(task.finish_to)

        with self.assertRaises(ValueError):
            workflow.cancel(self.official.pk, task.pk, "   ")
        workflow.cancel(self.official.pk, task.pk, "Cancelled by inspector")
        with self.assertRaises(ValueError):
            workflow.cancel(self.official.pk, task.pk, "Double cancel")

        r2 = self._verified_report(25.9507)
        t2 = workflow.assign(
            self.official.pk, "PATCH-DECLINE-REASON", self.contract.pk, [r2.pk], timezone.now() + timedelta(days=5)
        )
        workflow.start(self.worker.pk, t2.pk, today, today + timedelta(days=2))
        attempt = workflow.submit_proof(self.worker.pk, t2.repairtaskitem_set.get().pk, "https://private.example/p-dec")
        with self.assertRaises(ValueError):
            workflow.inspect(self.official.pk, attempt.pk, accept_visit=False, positive=None, notes="   ")


class WorkflowStageTwoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        call_command("seed_geography", stdout=StringIO())
        cls.citizen = User.objects.get(email="citizen@patch.local")
        cls.official = User.objects.get(email="inspector@patch.local")
        cls.admin = User.objects.get(email="admin@patch.local")
        cls.worker = User.objects.get(email="contractor@patch.local")
        cls.catalog = DamageCatalog.objects.get(damage_code="POTHOLE")
        cls.contract = Contract.objects.get(contract_number="PATCH-DEMO-ROAD")

    def _verified_report(self, lon=25.95):
        report = workflow.submit(
            self.citizen.pk, self.catalog.pk, Point(lon, 43.84, srid=4326), f"https://private.example/s2-{lon}"
        )
        workflow.moderate(self.official.pk, report.pk, "verified", "OK")
        return report

    def _jpeg_upload(self, name="photo.jpg"):
        buf = BytesIO()
        Image.effect_noise((320, 320), 60).save(buf, "JPEG")
        return SimpleUploadedFile(name, buf.getvalue(), content_type="image/jpeg")

    def test_assignment_create_handles_psycopg2_pgcode_conflict_without_500(self):
        report = self._verified_report(25.9511)
        self.client.force_login(self.official)

        class FakePgError(Exception):
            pgcode = "P0001"

        db_error = DatabaseError("Expected an assigned task and verified report")
        db_error.__cause__ = FakePgError("Expected an assigned task and verified report")

        deadline = timezone.now() + timedelta(days=3)
        with patch("repairs.assignments.workflow.assign", side_effect=db_error):
            res = self.client.post(reverse("repairs:assign"), {
                "contract": str(self.contract.pk),
                "reports": [str(report.pk)],
                "deadline": f"{deadline:%Y-%m-%dT%H:%M}",
                "instructions": "Race test",
            })
        self.assertEqual(res.status_code, 400)
        self.assertTrue(res.context["form"].non_field_errors())

    def test_proof_submit_runs_s3_outside_locks_refreshes_version_and_distinguishes_409_vs_503(self):
        report = self._verified_report(25.9512)
        task = workflow.assign(
            self.official.pk, "PATCH-S2-PROOF", self.contract.pk, [report.pk], timezone.now() + timedelta(days=5)
        )
        today = timezone.localdate()
        workflow.start(self.worker.pk, task.pk, today, today + timedelta(days=2))
        item = task.repairtaskitem_set.get()
        url = reverse("repairs:submit_proof", args=[task.pk, item.pk])

        self.client.force_login(self.worker)
        current_version = self.client.get(url).context["form"].initial["version"]

        # Stale version returns 409 and refreshes hidden version input for resubmission.
        with patch("repairs.proofs.photos.save") as save:
            stale = self.client.post(url, {
                "version": "2000-01-01T00:00:00+00:00",
                "notes": "Done",
                "photo": self._jpeg_upload(),
            })
        self.assertEqual(stale.status_code, 409)
        save.assert_not_called()
        refreshed_version = stale.context["form"]["version"].value()
        self.assertEqual(refreshed_version, current_version)

        # S3 error returns 503.
        with patch("repairs.proofs.photos.save", side_effect=BotoCoreError()):
            with self.assertLogs("repairs.proofs", level="ERROR"):
                s3_err = self.client.post(url, {
                    "version": refreshed_version,
                    "notes": "Done",
                    "photo": self._jpeg_upload(),
                })
        self.assertEqual(s3_err.status_code, 503)

        # Conflict after S3 upload returns 409 and cleans up uploaded S3 object outside DB lock.
        class FakePgError(Exception):
            pgcode = "P0001"

        conflict_err = DatabaseError("Item is not ready for a new proof")
        conflict_err.__cause__ = FakePgError("Item is not ready for a new proof")

        savepoint_depth = len(connection.savepoint_ids)
        atomic_flags = []

        def fake_save(_upload):
            atomic_flags.append(("save", len(connection.savepoint_ids) == savepoint_depth))
            return "https://private.example/s2-proof-temp"

        def fake_delete(_url):
            atomic_flags.append(("delete", len(connection.savepoint_ids) == savepoint_depth))

        with patch("repairs.proofs.photos.save", side_effect=fake_save), \
                patch("repairs.proofs.photos.delete", side_effect=fake_delete), \
                patch("repairs.proofs.workflow.submit_proof", side_effect=conflict_err):
            conflict = self.client.post(url, {
                "version": refreshed_version,
                "notes": "Done",
                "photo": self._jpeg_upload(),
            })
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(atomic_flags, [("save", True), ("delete", True)])

        # Resubmitting with refreshed version succeeds and uploads outside atomic block.
        atomic_flags.clear()
        with patch("repairs.proofs.photos.save", side_effect=fake_save):
            ok = self.client.post(url, {
                "version": refreshed_version,
                "notes": "Done",
                "photo": self._jpeg_upload(),
            })
        self.assertRedirects(ok, reverse("repairs:assignment", args=[task.pk]))
        self.assertEqual(atomic_flags, [("save", True)])

    def test_inspection_review_runs_s3_outside_locks_and_distinguishes_409_vs_503(self):
        report = self._verified_report(25.9513)
        task = workflow.assign(
            self.official.pk, "PATCH-S2-INSP", self.contract.pk, [report.pk], timezone.now() + timedelta(days=5)
        )
        today = timezone.localdate()
        workflow.start(self.worker.pk, task.pk, today, today + timedelta(days=2))
        item = task.repairtaskitem_set.get()
        attempt = workflow.submit_proof(self.worker.pk, item.pk, "https://private.example/s2-insp-proof")
        workflow.inspect(self.official.pk, attempt.pk, accept_visit=True, positive=None, notes="On site")

        url = reverse("repairs:verdict", args=[task.pk, attempt.pk])
        self.client.force_login(self.official)

        with patch("repairs.inspections.photos.save", side_effect=BotoCoreError()):
            with self.assertLogs("repairs.inspections", level="ERROR"):
                s3_err = self.client.post(url, {
                    "decision": "approve",
                    "notes": "OK",
                    "photo": self._jpeg_upload(),
                })
        self.assertEqual(s3_err.status_code, 503)

        savepoint_depth = len(connection.savepoint_ids)
        atomic_flags = []

        def fake_save(_upload):
            atomic_flags.append(("save", len(connection.savepoint_ids) == savepoint_depth))
            return "https://private.example/s2-ctrl-temp"

        def fake_delete(_url):
            atomic_flags.append(("delete", len(connection.savepoint_ids) == savepoint_depth))

        with patch("repairs.inspections.photos.save", side_effect=fake_save), \
                patch("repairs.inspections.photos.delete", side_effect=fake_delete), \
                patch("repairs.inspections.workflow.inspect", side_effect=ValueError("Already closed")):
            conflict = self.client.post(url, {
                "decision": "approve",
                "notes": "OK",
                "photo": self._jpeg_upload(),
            })
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(atomic_flags, [("save", True), ("delete", True)])

    def test_assignment_detail_refreshes_version_on_409_and_400(self):
        report = self._verified_report(25.9514)
        due = timezone.now() + timedelta(days=5)
        task = workflow.assign(self.official.pk, "PATCH-S2-DETAIL", self.contract.pk, [report.pk], due)
        url = reverse("repairs:assignment", args=[task.pk])
        self.client.force_login(self.official)

        bad_400 = self.client.post(url, {
            "action": "cancel",
            "version": "2000-01-01T00:00:00+00:00",
            "reason": "",
        })
        self.assertEqual(bad_400.status_code, 400)
        self.assertEqual(bad_400.context["form"]["version"].value(), task.updated_at.isoformat())

        stale_409 = self.client.post(url, {
            "action": "cancel",
            "version": "2000-01-01T00:00:00+00:00",
            "reason": "Need cancel",
        })
        self.assertEqual(stale_409.status_code, 409)
        refreshed = stale_409.context["form"]["version"].value()
        self.assertEqual(refreshed, task.updated_at.isoformat())

        ok = self.client.post(url, {"action": "cancel", "version": refreshed, "reason": "Need cancel"})
        self.assertRedirects(ok, url)

    def test_change_dates_blocks_missing_finish_to_and_pending_request(self):
        report = self._verified_report(25.9515)
        task = workflow.assign(
            self.official.pk, "PATCH-S2-DATES", self.contract.pk, [report.pk], timezone.now() + timedelta(days=5)
        )
        today = timezone.localdate()
        self.client.force_login(self.worker)
        change_url = reverse("repairs:change_dates", args=[task.pk])
        self.assertRedirects(self.client.get(change_url), reverse("repairs:assignment", args=[task.pk]))
        with self.assertRaises(ValueError):
            workflow.request_dates(self.worker.pk, task.pk, today, today + timedelta(days=2), "No initial dates")

        workflow.start(self.worker.pk, task.pk, today, today + timedelta(days=2))
        workflow.request_dates(self.worker.pk, task.pk, today, today + timedelta(days=4), "Rain")
        self.assertRedirects(self.client.get(change_url), reverse("repairs:assignment", args=[task.pk]))
        with self.assertRaises(ValueError):
            workflow.request_dates(self.worker.pk, task.pk, today, today + timedelta(days=5), "Overwrite")

    def test_release_decide_dates_reject_and_cross_contractor_idor(self):
        other_firm = Contractor.objects.create(eik_bulstat="OTHER-FIRM-S3", company_name="Other Firm Ltd")
        other_worker = User.objects.create_user(
            email="other_worker_s3@example.test",
            full_name="Other Worker",
            role=UserRole.CONTRACTOR,
            contractor=other_firm,
        )
        today = timezone.localdate()
        report = self._verified_report(25.9571)
        task = workflow.reserve(self.worker.pk, report.pk, today + timedelta(days=1), today + timedelta(days=3))

        # Cross-contractor IDOR on release and change_dates is blocked.
        self.client.force_login(other_worker)
        self.assertEqual(self.client.post(reverse("repairs:release", args=[task.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("repairs:change_dates", args=[task.pk])).status_code, 404)
        self.assertEqual(
            self.client.post(
                reverse("repairs:change_dates", args=[task.pk]),
                {
                    "finish_from": today + timedelta(days=1),
                    "finish_to": today + timedelta(days=4),
                    "reason": "Unauthorized",
                },
            ).status_code,
            404,
        )

        # Owning contractor can release a reserved task, making the report available again.
        self.client.force_login(self.worker)
        rel_res = self.client.post(reverse("repairs:release", args=[task.pk]))
        self.assertRedirects(rel_res, reverse("repairs:assignments"))
        task.refresh_from_db()
        report.refresh_from_db()
        self.assertEqual(task.status, "declined")
        self.assertEqual(report.status, "verified")

        # Re-reserve, request a date change, and verify admin reject clears pending fields without changing dates.
        initial_from, initial_to = today + timedelta(days=1), today + timedelta(days=3)
        task2 = workflow.reserve(self.worker.pk, report.pk, initial_from, initial_to)
        change_res = self.client.post(
            reverse("repairs:change_dates", args=[task2.pk]),
            {
                "finish_from": initial_from,
                "finish_to": initial_to + timedelta(days=2),
                "reason": "Weather delay",
            },
        )
        self.assertRedirects(change_res, reverse("repairs:assignments"))
        task2.refresh_from_db()
        self.assertEqual(task2.requested_to, initial_to + timedelta(days=2))
        self.assertEqual(task2.request_reason, "Weather delay")

        self.client.force_login(self.admin)
        dec_res = self.client.post(reverse("repairs:decide_dates", args=[task2.pk]), {"decision": "reject"})
        self.assertRedirects(dec_res, reverse("repairs:assignment", args=[task2.pk]))
        task2.refresh_from_db()
        self.assertIsNone(task2.requested_from)
        self.assertIsNone(task2.requested_to)
        self.assertIsNone(task2.request_reason)
        self.assertEqual((task2.finish_from, task2.finish_to), (initial_from, initial_to))

    @tag("owner_db")
    def test_catalog_sync_is_atomic(self):
        original_price = self.catalog.base_price_per_unit
        book = PriceBook.objects.create(filename="test.xlsx", sha256="a" * 64, currency="EUR", vat_basis="excl. VAT")
        DamageCatalog.objects.filter(pk=self.catalog.pk).update(default_repair_method="")
        with patch.object(registry_catalog, "sync_base_prices", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                registry_catalog.sync_catalog(book=book)
        self.catalog.refresh_from_db()
        self.assertEqual(self.catalog.base_price_per_unit, original_price)
        self.assertEqual(self.catalog.default_repair_method, "")
        registry_catalog.sync_catalog()
        self.catalog.refresh_from_db()
        self.assertTrue(bool(self.catalog.default_repair_method))


@tag("owner_db")
class WorkflowConcurrencyTests(TransactionTestCase):
    def setUp(self):
        call_command("seed_patch", stdout=StringIO())
        call_command("seed_geography", stdout=StringIO())
        self.citizen = User.objects.get(email="citizen@patch.local")
        self.official = User.objects.get(email="inspector@patch.local")
        self.official2 = User.objects.create_user(
            email="conc_official2@example.test", full_name="Official Two", role=UserRole.MUNICIPAL_OFFICIAL
        )
        self.worker = User.objects.get(email="contractor@patch.local")
        self.catalog = DamageCatalog.objects.get(damage_code="POTHOLE")
        self.contract = Contract.objects.get(contract_number="PATCH-DEMO-ROAD")

    def _verified_report(self, lon=25.95):
        report = workflow.submit(
            self.citizen.pk, self.catalog.pk, Point(lon, 43.84, srid=4326), f"https://private.example/conc-{lon}"
        )
        workflow.moderate(self.official.pk, report.pk, "verified", "OK")
        return report

    def _run_pair(self, fn1, fn2):
        barrier = threading.Barrier(2)
        results = [None, None]
        errors = [None, None]

        def runner(idx, fn):
            try:
                barrier.wait(timeout=10)
                results[idx] = fn()
            except Exception as exc:
                errors[idx] = exc
            finally:
                connections.close_all()

        t1 = threading.Thread(target=runner, args=(0, fn1))
        t2 = threading.Thread(target=runner, args=(1, fn2))
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)
        return results, errors

    def _assert_no_deadlock(self, errors):
        for err in errors:
            if err is not None:
                self.assertNotEqual(workflow.pg_sqlstate(err), "40P01", f"Unexpected deadlock: {err}")

    def test_concurrent_assign_on_same_report_yields_one_winner_and_clean_conflict(self):
        report = self._verified_report(25.9601)
        due = timezone.now() + timedelta(days=5)

        def assign_one(num, actor_id):
            return workflow.assign(actor_id, num, self.contract.pk, [report.pk], due)

        results, errors = self._run_pair(
            lambda: assign_one("PATCH-CONC-A1", self.official.pk),
            lambda: assign_one("PATCH-CONC-A2", self.official2.pk),
        )
        self._assert_no_deadlock(errors)
        successes = [r for r in results if r is not None]
        failures = [e for e in errors if e is not None]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertIn(workflow.pg_sqlstate(failures[0]), {"P0001", "23505"})

    def test_concurrent_submit_proof_and_cancel_has_no_deadlock(self):
        report = self._verified_report(25.9602)
        task = workflow.assign(
            self.official.pk, "PATCH-CONC-PC", self.contract.pk, [report.pk], timezone.now() + timedelta(days=5)
        )
        today = timezone.localdate()
        workflow.start(self.worker.pk, task.pk, today, today + timedelta(days=2))
        item = task.repairtaskitem_set.get()

        _results, errors = self._run_pair(
            lambda: workflow.submit_proof(self.worker.pk, item.pk, "https://private.example/conc-proof", "Done"),
            lambda: workflow.cancel(self.official.pk, task.pk, "Cancelled concurrently"),
        )
        self._assert_no_deadlock(errors)
        self.assertLessEqual(sum(1 for e in errors if e is None), 2)

    def test_concurrent_inspect_and_cancel_and_double_inspect_have_no_deadlock(self):
        r1 = self._verified_report(25.9603)
        t1 = workflow.assign(
            self.official.pk, "PATCH-CONC-IC", self.contract.pk, [r1.pk], timezone.now() + timedelta(days=5)
        )
        today = timezone.localdate()
        workflow.start(self.worker.pk, t1.pk, today, today + timedelta(days=2))
        a1 = workflow.submit_proof(self.worker.pk, t1.repairtaskitem_set.get().pk, "https://private.example/conc-ic")

        _res1, err1 = self._run_pair(
            lambda: workflow.inspect(self.official.pk, a1.pk, accept_visit=True, positive=None, notes="Visit"),
            lambda: workflow.cancel(self.official2.pk, t1.pk, "Cancel race"),
        )
        self._assert_no_deadlock(err1)
        self.assertEqual(sum(1 for e in err1 if e is None), 1)

        r2 = self._verified_report(25.9604)
        t2 = workflow.assign(
            self.official.pk, "PATCH-CONC-II", self.contract.pk, [r2.pk], timezone.now() + timedelta(days=5)
        )
        workflow.start(self.worker.pk, t2.pk, today, today + timedelta(days=2))
        a2 = workflow.submit_proof(self.worker.pk, t2.repairtaskitem_set.get().pk, "https://private.example/conc-ii")

        _res2, err2 = self._run_pair(
            lambda: workflow.inspect(self.official.pk, a2.pk, accept_visit=True, positive=None, notes="Inspector 1"),
            lambda: workflow.inspect(self.official2.pk, a2.pk, accept_visit=True, positive=None, notes="Inspector 2"),
        )
        self._assert_no_deadlock(err2)
        self.assertEqual(sum(1 for e in err2 if e is None), 1)
        self.assertEqual(sum(1 for e in err2 if isinstance(e, ValueError)), 1)

    def test_concurrent_reserve_open_contract_and_contract_category_edit(self):
        firm = Contractor.objects.create(company_name="Паралелна фирма ООД")
        w1 = User.objects.create_user(email="cw1@example.test", full_name="CW1", role="contractor", contractor=firm)
        w2 = User.objects.create_user(email="cw2@example.test", full_name="CW2", role="contractor", contractor=firm)
        r1 = self._verified_report(25.9605)
        r2 = self._verified_report(25.9606)
        day = timezone.localdate() + timedelta(days=2)

        results, errors = self._run_pair(
            lambda: workflow.reserve(w1.pk, r1.pk, day, day),
            lambda: workflow.reserve(w2.pk, r2.pk, day, day),
        )
        self._assert_no_deadlock(errors)
        self.assertEqual(errors, [None, None], f"Concurrent open-contract reserve failed: {errors}")
        self.assertEqual(results[0].contract_id, results[1].contract_id)
        open_contract = results[0].contract

        def bulk_add_category():
            with transaction.atomic():
                Contract.objects.select_for_update().get(pk=open_contract.pk)
                ContractCategory.objects.bulk_create(
                    [ContractCategory(contract=open_contract, category="street_lighting")],
                    ignore_conflicts=True,
                )

        _cr, ce = self._run_pair(bulk_add_category, bulk_add_category)
        self._assert_no_deadlock(ce)
        self.assertEqual(ce, [None, None])

    def test_s3_upload_and_cleanup_execute_outside_db_transaction(self):
        report = self._verified_report(25.9607)
        task = workflow.assign(
            self.official.pk, "PATCH-CONC-S3", self.contract.pk, [report.pk], timezone.now() + timedelta(days=5)
        )
        today = timezone.localdate()
        workflow.start(self.worker.pk, task.pk, today, today + timedelta(days=2))
        item = task.repairtaskitem_set.get()
        buf = BytesIO()
        Image.effect_noise((320, 320), 60).save(buf, "JPEG")

        def upload():
            return SimpleUploadedFile("p.jpg", buf.getvalue(), content_type="image/jpeg")

        proof_url = reverse("repairs:submit_proof", args=[task.pk, item.pk])
        self.client.force_login(self.worker)
        version = self.client.get(proof_url).context["form"].initial["version"]

        flags = []

        def fake_save(_u):
            flags.append(("save", connection.in_atomic_block))
            return "https://private.example/tt-s3"

        def fake_delete(_u):
            flags.append(("delete", connection.in_atomic_block))

        with patch("repairs.proofs.photos.save", side_effect=fake_save), \
                patch("repairs.proofs.photos.delete", side_effect=fake_delete), \
                patch("repairs.proofs.workflow.submit_proof", side_effect=ValueError("conflict")):
            res = self.client.post(proof_url, {"version": version, "notes": "Done", "photo": upload()})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(flags, [("save", False), ("delete", False)])

        attempt = workflow.submit_proof(self.worker.pk, item.pk, "https://private.example/tt-proof")
        workflow.inspect(self.official.pk, attempt.pk, accept_visit=True, positive=None, notes="On site")
        verdict_url = reverse("repairs:verdict", args=[task.pk, attempt.pk])
        self.client.force_login(self.official)
        flags.clear()
        with patch("repairs.inspections.photos.save", side_effect=fake_save), \
                patch("repairs.inspections.photos.delete", side_effect=fake_delete), \
                patch("repairs.inspections.workflow.inspect", side_effect=ValueError("conflict")):
            res2 = self.client.post(verdict_url, {"decision": "approve", "notes": "OK", "photo": upload()})
        self.assertEqual(res2.status_code, 409)
        self.assertEqual(flags, [("save", False), ("delete", False)])

    def test_concurrent_confirm_finding_produces_single_derived_report_without_deadlock(self):
        from registry import estimates
        from registry.models import RoadReport

        report = workflow.submit(
            self.citizen.pk, self.catalog.pk, Point(25.9608, 43.84, srid=4326), "https://private.example/tt-cf"
        )
        estimates.prepare_demo(self.official.pk, report.pk)
        curb_finding = report.damagedetection_set.get(catalog__damage_code="BROKEN_CURB")

        errors = [None, None]
        barrier = threading.Barrier(2)

        def worker(idx, actor_id):
            try:
                barrier.wait(timeout=5)
                estimates.confirm_finding(actor_id, report.pk, curb_finding.pk)
            except Exception as exc:
                errors[idx] = exc
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker, args=(0, self.official.pk))
        t2 = threading.Thread(target=worker, args=(1, self.official2.pk))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        self.assertEqual(errors, [None, None])
        self.assertEqual(RoadReport.objects.filter(source_report=report).count(), 1)
        curb_finding.refresh_from_db()
        self.assertTrue(curb_finding.is_selected)
        self.assertTrue(curb_finding.is_confirmed_by_human)
