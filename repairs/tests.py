from datetime import timedelta
from io import BytesIO, StringIO
from unittest.mock import patch

from django.contrib.gis.geos import Point
from django.core.management import call_command
from django.db import DatabaseError, IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone, translation

from accounts.models import User, UserRole
from registry import workflow
from registry.models import Contract, Contractor, DamageCatalog, RepairTask, TaskInspection
from repairs.models import RepairTask as ProtoRepairTask
from reports.models import RoadReport as ProtoReport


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
        proto_report = ProtoReport.objects.create(user=cls.citizen, latitude=43.84, longitude=25.95)
        cls.proto_task = ProtoRepairTask.objects.create(
            title="Legacy task",
            report=proto_report,
            assigned_to=cls.worker,
            created_by=cls.official,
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

    def test_prototype_task_detail_blocks_citizens_and_allows_staff_and_assigned_contractor(self):
        url = reverse("repairs:detail", args=[self.proto_task.pk])
        self.client.force_login(self.citizen)
        self.assertEqual(self.client.get(url).status_code, 403)

        for allowed in (self.official, self.worker):
            with self.subTest(role=allowed.role):
                self.client.force_login(allowed)
                self.assertEqual(self.client.get(url).status_code, 200)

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
