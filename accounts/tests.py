import re
from io import StringIO

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts import verification
from PATCH.errors import csrf_failure
from registry import workflow as flow
from registry.models import Contractor, DamageCatalog, Notification, RepairTask, RoadReport
from .models import UserRole


User = get_user_model()


@override_settings(MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}})
class AccountIntegrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())

    def test_registration_verification_and_login_share_registry_identity(self):
        registration = {
            "email": "new@example.com", "full_name": "New Citizen", "role": "citizen",
            "password1": "Welcome-PATCH-3256", "password2": "Welcome-PATCH-3256",
        }
        response = self.client.post(reverse("accounts:register"), registration, follow=True)
        self.assertRedirects(response, reverse("home"))
        user = User.objects.get(email=registration["email"])
        self.assertFalse(user.email_verified)
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))
        registry_user_model = RoadReport._meta.get_field("user").remote_field.model
        self.assertIs(registry_user_model, User)
        self.assertEqual(registry_user_model.objects.get(email=user.email).pk, user.pk)
        receipt = Notification.objects.create(recipient_user=user, type="report_status_changed",
                                              title="Registry test", message="Account linked")
        self.assertEqual(Notification.objects.get(pk=receipt.pk).recipient_user_id, user.pk)
        link = re.search(r"https?://[^\s]+", mail.outbox[0].body).group()
        self.assertRedirects(self.client.get(link), reverse("accounts:profile"))
        user.refresh_from_db()
        self.assertTrue(user.email_verified)
        self.client.post(reverse("accounts:logout"))
        response = self.client.post(reverse("accounts:login"), {
            "username": user.email, "password": registration["password1"],
        }, follow=True)
        self.assertRedirects(response, reverse("home"))

    def test_all_roles_use_the_site_and_only_admin_manages_users(self):
        for email, password, role in (
            ("citizen@patch.local", "citizen123", UserRole.CITIZEN),
            ("inspector@patch.local", "inspector123", UserRole.MUNICIPAL_OFFICIAL),
            ("admin@patch.local", "admin12345", UserRole.ADMIN),
            ("contractor@patch.local", "contractor123", UserRole.CONTRACTOR),
        ):
            with self.subTest(role=role):
                response = self.client.post(reverse("accounts:login"), {
                    "username": email, "password": password,
                }, follow=True)
                self.assertRedirects(response, reverse("home"))
                profile = self.client.get(reverse("accounts:profile"))
                self.assertEqual(profile.status_code, 200)
                self.assertEqual(profile.wsgi_request.user.role, role)
                directory = self.client.get(reverse("accounts:users"))
                self.assertEqual(directory.status_code, 200 if role == UserRole.ADMIN else 403)
                self.client.post(reverse("accounts:logout"))

    def test_contractor_profile_and_repeated_seed_keep_the_same_firm(self):
        worker = User.objects.get(role=UserRole.CONTRACTOR)
        self.client.force_login(worker)
        for _ in range(2):
            self.assertContains(self.client.get(reverse("accounts:profile")), worker.contractor.company_name)
        call_command("seed_patch", stdout=StringIO())
        self.assertEqual(User.objects.get(pk=worker.pk).contractor_id, worker.contractor_id)
        self.assertEqual(Contractor.objects.count(), 1)

    def test_public_registration_cannot_claim_an_existing_firm_or_official_rights(self):
        def register(role, name):
            return self.client.post(reverse("accounts:register"), {
                "email": f"{name}@example.com", "full_name": name, "role": role,
                "company_name": "Geo Asphalt Ltd", "password1": "Welcome-PATCH-3256",
                "password2": "Welcome-PATCH-3256",
            })
        response = register(UserRole.CONTRACTOR, "worker")
        self.assertRedirects(response, reverse("home"))
        worker = User.objects.get(email="worker@example.com")
        demo_worker = User.objects.get(email="contractor@patch.local")
        self.assertNotEqual(worker.contractor_id, demo_worker.contractor_id)
        self.client.logout()
        self.assertRedirects(register(UserRole.MUNICIPAL_OFFICIAL, "official"), reverse("home"))
        applicant = User.objects.get(email="official@example.com")
        self.assertEqual(applicant.role, UserRole.CITIZEN)
        self.assertEqual(applicant.requested_role, UserRole.MUNICIPAL_OFFICIAL)
        self.client.force_login(User.objects.get(role=UserRole.ADMIN))
        self.assertRedirects(self.client.post(reverse("accounts:review_request",
            args=[applicant.pk, "approve"])), reverse("accounts:users"))
        applicant.refresh_from_db()
        self.assertTrue(applicant.is_inspector)
        self.assertEqual(applicant.requested_role, "")


class BrandingTests(TestCase):
    def _assert_asset(self, response, filename):
        stem, ext = filename.rsplit(".", 1)
        pattern = rf"/static/img/{re.escape(stem)}(?:\.[0-9a-f]+)?\.{re.escape(ext)}"
        self.assertRegex(response.content.decode("utf-8"), pattern)

    def test_home_renders_favicons_and_language_specific_header_logo(self):
        bg_home = self.client.get(reverse("home"), HTTP_ACCEPT_LANGUAGE="bg")
        self.assertEqual(bg_home.status_code, 200)
        self._assert_asset(bg_home, "logo-mark.png")
        self._assert_asset(bg_home, "logo-wordmark.png")
        self.assertContains(bg_home, "СИСТЕМА ЗА ПЪТНИ СИГНАЛИ")
        self._assert_asset(bg_home, "favicon.ico")
        self._assert_asset(bg_home, "favicon-32x32.png")
        self._assert_asset(bg_home, "apple-touch-icon.png")

        self.client.post(reverse("set_language"), {"language": "en", "next": reverse("home")})
        en_home = self.client.get(reverse("home"))
        self.assertEqual(en_home.status_code, 200)
        self._assert_asset(en_home, "logo-mark.png")
        self._assert_asset(en_home, "logo-wordmark.png")
        self.assertContains(en_home, "ROAD SIGNAL SYSTEM")

    def test_auth_pages_render_stacked_logo_per_language(self):
        for route in ("accounts:login", "accounts:register"):
            with self.subTest(route=route, lang="bg"):
                self.client.post(reverse("set_language"), {"language": "bg", "next": reverse(route)})
                res = self.client.get(reverse(route))
                self.assertEqual(res.status_code, 200)
                self._assert_asset(res, "logo-mark.png")
                self._assert_asset(res, "logo-wordmark.png")
                self.assertContains(res, "СИСТЕМА ЗА ПЪТНИ СИГНАЛИ")
            with self.subTest(route=route, lang="en"):
                self.client.post(reverse("set_language"), {"language": "en", "next": reverse(route)})
                res = self.client.get(reverse(route))
                self.assertEqual(res.status_code, 200)
                self._assert_asset(res, "logo-mark.png")
                self._assert_asset(res, "logo-wordmark.png")
                self.assertContains(res, "ROAD SIGNAL SYSTEM")


class RegistryHomeAndProfileTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=StringIO())
        cls.citizen = User.objects.get(email="citizen@patch.example")
        cls.official = User.objects.get(email="municipal_official@patch.example")
        cls.admin = User.objects.get(email="admin@patch.example")
        cls.worker = User.objects.get(email="contractor@patch.example")

    def test_home_reads_public_registry_reports_and_excludes_unverified(self):
        before = self.client.get(reverse("home"))
        self.assertEqual(before.status_code, 200)
        initial_stats = before.context["stats"]
        self.assertGreater(initial_stats["reports"], 0)
        first_public = before.context["latest"][0]
        self.assertContains(before, reverse("damages:public_report", args=[first_public.pk]))

        pothole = DamageCatalog.objects.get(damage_code="POTHOLE")
        pending = flow.submit(
            self.citizen.pk,
            pothole.pk,
            Point(25.951, 43.841, srid=4326),
            "https://media.example.invalid/pending-home-test.jpg",
            "Pending report",
        )
        still_hidden = self.client.get(reverse("home"))
        self.assertEqual(still_hidden.context["stats"], initial_stats)
        self.assertNotContains(still_hidden, str(pending.pk))

        flow.moderate(self.official.pk, pending.pk, "verified", "Approved for map")
        after = self.client.get(reverse("home"))
        self.assertEqual(after.context["stats"]["reports"], initial_stats["reports"] + 1)
        self.assertEqual(after.context["stats"]["open"], initial_stats["open"] + 1)
        self.assertContains(after, reverse("damages:public_report", args=[pending.pk]))

    def test_profile_counts_registry_tasks_and_reports_and_nav_hides_vision_jobs(self):
        self.client.force_login(self.worker)
        worker_profile = self.client.get(reverse("accounts:profile"))
        self.assertEqual(worker_profile.status_code, 200)
        assignments_url = reverse("repairs:assignments")
        self.assertContains(worker_profile, f"{assignments_url}?tab=reserved")
        contractor_tasks = list(RepairTask.objects.filter(contract__contractor_id=self.worker.contractor_id))
        expected_reserved = sum(1 for t in contractor_tasks if t.stage == "reserved")
        expected_check = sum(1 for t in contractor_tasks if t.stage == "check")
        self.assertEqual(worker_profile.context["stats"][0][0], expected_reserved)
        self.assertEqual(worker_profile.context["stats"][2][0], expected_check)

        # Also check an additional assigned (reserved) task increments the Reserved count.
        pothole = DamageCatalog.objects.get(damage_code="POTHOLE")
        verified = flow.submit(
            self.citizen.pk,
            pothole.pk,
            Point(25.952, 43.841, srid=4326),
            "https://media.example.invalid/profile-task-test.jpg",
            "For contractor count",
        )
        flow.moderate(self.official.pk, verified.pk, "verified", "OK")
        contract = contractor_tasks[0].contract
        flow.assign(self.official.pk, "PATCH-PROFILE-TEST", contract.pk, [verified.pk], timezone.now() + timedelta(days=3))
        updated_profile = self.client.get(reverse("accounts:profile"))
        self.assertEqual(updated_profile.context["stats"][0][0], expected_reserved + 1)

        self.client.force_login(self.citizen)
        citizen_profile = self.client.get(reverse("accounts:profile"))
        self.assertEqual(citizen_profile.context["stats"][0][0], RoadReport.objects.filter(user=self.citizen).count())

        self.client.force_login(self.admin)
        admin_home = self.client.get(reverse("home"))
        self.assertNotContains(admin_home, reverse("vision:jobs"))


class AccountSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_patch", stdout=StringIO())
        cls.admin = User.objects.get(email="admin@patch.local")
        cls.citizen = User.objects.get(email="citizen@patch.local")

    def test_toggle_block_and_review_request_require_post_and_validate_decision(self):
        self.client.force_login(self.admin)
        toggle_url = reverse("accounts:toggle_block", args=[self.citizen.pk])
        self.assertEqual(self.client.get(toggle_url).status_code, 405)
        self.citizen.refresh_from_db()
        self.assertTrue(self.citizen.is_active)

        self.assertRedirects(self.client.post(toggle_url), reverse("accounts:users"))
        self.citizen.refresh_from_db()
        self.assertFalse(self.citizen.is_active)

        self.citizen.requested_role = UserRole.MUNICIPAL_OFFICIAL
        self.citizen.save(update_fields=["requested_role"])
        approve_url = reverse("accounts:review_request", args=[self.citizen.pk, "approve"])
        self.assertEqual(self.client.get(approve_url).status_code, 405)
        bad_url = reverse("accounts:review_request", args=[self.citizen.pk, "invalid"])
        self.assertEqual(self.client.post(bad_url).status_code, 400)

        self.assertRedirects(self.client.post(approve_url), reverse("accounts:users"))
        self.citizen.refresh_from_db()
        self.assertEqual(self.citizen.role, UserRole.MUNICIPAL_OFFICIAL)
        self.assertEqual(self.citizen.requested_role, "")

    def test_csrf_failure_drops_external_referer_and_keeps_same_host(self):
        rf = RequestFactory()
        external = rf.post("/reports/submit/", HTTP_HOST="localhost", HTTP_REFERER="https://evil.example/phish")
        res_ext = csrf_failure(external)
        self.assertEqual(res_ext.status_code, 403)
        self.assertNotContains(res_ext, "https://evil.example/phish", status_code=403)

        internal = rf.post(
            "/reports/submit/",
            HTTP_HOST="localhost",
            HTTP_REFERER="http://localhost/reports/submit/",
        )
        res_int = csrf_failure(internal)
        self.assertEqual(res_int.status_code, 403)
        self.assertContains(res_int, "http://localhost/reports/submit/", status_code=403)

    def test_contractor_profile_form_does_not_rename_shared_firm(self):
        worker = User.objects.get(email="contractor@patch.local")
        original_name = worker.contractor.company_name
        self.client.force_login(worker)
        res = self.client.post(
            reverse("accounts:profile"),
            {
                "form": "contractor",
                "company_name": "Hijacked Firm Name",
                "license_number": "LIC-777",
                "address": "Ruse Center",
                "notes": "Crew A",
            },
        )
        self.assertRedirects(res, reverse("accounts:profile"))
        worker.contractor.refresh_from_db()
        self.assertEqual(worker.contractor.company_name, original_name)
        self.assertEqual(worker.contractor_profile.license_number, "LIC-777")

    @override_settings(MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}})
    def test_password_reset_end_to_end_flow(self):
        login_res = self.client.get(reverse("accounts:login"))
        self.assertContains(login_res, reverse("accounts:password_reset"))

        mail.outbox.clear()
        reset_res = self.client.post(
            reverse("accounts:password_reset"),
            {"email": self.citizen.email},
        )
        self.assertRedirects(reset_res, reverse("accounts:password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)
        match = re.search(r"https?://[^\s]+/accounts/password-reset/[^\s]+", mail.outbox[0].body)
        self.assertIsNotNone(match)
        reset_url = match.group(0)

        confirm_page = self.client.get(reset_url, follow=True)
        self.assertEqual(confirm_page.status_code, 200)
        self.assertTrue(confirm_page.context["validlink"])

        new_password = "New-Strong-PATCH-Password-2026!"
        set_url = confirm_page.request["PATH_INFO"]
        done = self.client.post(set_url, {"new_password1": new_password, "new_password2": new_password})
        self.assertRedirects(done, reverse("accounts:password_reset_complete"))

        self.assertFalse(self.client.login(username=self.citizen.email, password="citizen123"))
        self.assertTrue(self.client.login(username=self.citizen.email, password=new_password))

        reused = self.client.get(reset_url, follow=True)
        self.assertFalse(reused.context["validlink"])

    @override_settings(MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}})
    def test_shared_database_cache_and_verification_cooldown(self):
        self.assertEqual(settings.CACHES["default"]["BACKEND"], "django.core.cache.backends.db.DatabaseCache")
        self.assertEqual(settings.CACHES["default"]["LOCATION"], "patch_cache")
        with connection.cursor() as cursor:
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                cursor.execute("SELECT has_table_privilege('patch_app', 'patch_cache', %s)", [priv])
                self.assertTrue(cursor.fetchone()[0], priv)

        cache.clear()
        rf = RequestFactory()
        req = rf.get("/", HTTP_HOST="localhost")
        first = verification.send_verification_email(req, self.citizen)
        second = verification.send_verification_email(req, self.citizen)
        self.assertIn(first, (verification.SENT, verification.SAVED_LOCALLY))
        self.assertEqual(second, verification.TOO_SOON)
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM patch_cache")
            self.assertGreaterEqual(cursor.fetchone()[0], 1)


@override_settings(MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}})
class AuthRateLimitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="ratelimit@example.com",
            full_name="Rate Limit User",
            password="Correct-Password-2026!",
            role=UserRole.CITIZEN,
        )

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_login_rate_limit_blocks_after_five_failures_and_resets_on_success(self):
        from accounts.views import LOGIN_ACCOUNT_LIMIT

        login_url = reverse("accounts:login")
        ip = "203.0.113.55"

        # 3 failed attempts followed by a successful login clears the account counter.
        for _ in range(3):
            res = self.client.post(
                login_url,
                {"username": self.user.email, "password": "wrong-password"},
                REMOTE_ADDR=ip,
            )
            self.assertEqual(res.status_code, 200)
        ok = self.client.post(
            login_url,
            {"username": self.user.email, "password": "Correct-Password-2026!"},
            REMOTE_ADDR=ip,
        )
        self.assertRedirects(ok, reverse("home"))
        self.client.post(reverse("accounts:logout"))

        # Now 5 consecutive failures trigger 429 on the 6th attempt even with the right password.
        for _ in range(LOGIN_ACCOUNT_LIMIT):
            res = self.client.post(
                login_url,
                {"username": self.user.email, "password": "wrong-password"},
                REMOTE_ADDR=ip,
            )
            self.assertEqual(res.status_code, 200)

        blocked = self.client.post(
            login_url,
            {"username": self.user.email, "password": "Correct-Password-2026!"},
            REMOTE_ADDR=ip,
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_register_rate_limit_per_ip(self):
        from accounts.views import REGISTER_IP_LIMIT

        url = reverse("accounts:register")
        ip = "198.51.100.20"
        other_ip = "198.51.100.21"
        for i in range(REGISTER_IP_LIMIT):
            res = self.client.post(
                url,
                {
                    "email": f"bulk_{i}@example.com",
                    "full_name": f"Bulk {i}",
                    "role": "citizen",
                    "password1": "Welcome-PATCH-3256",
                    "password2": "Welcome-PATCH-3256",
                },
                REMOTE_ADDR=ip,
            )
            self.assertRedirects(res, reverse("home"))
            self.client.post(reverse("accounts:logout"))

        blocked = self.client.post(
            url,
            {
                "email": "bulk_blocked@example.com",
                "full_name": "Bulk Blocked",
                "role": "citizen",
                "password1": "Welcome-PATCH-3256",
                "password2": "Welcome-PATCH-3256",
            },
            REMOTE_ADDR=ip,
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertFalse(User.objects.filter(email="bulk_blocked@example.com").exists())

        allowed = self.client.post(
            url,
            {
                "email": "bulk_other_ip@example.com",
                "full_name": "Bulk Other",
                "role": "citizen",
                "password1": "Welcome-PATCH-3256",
                "password2": "Welcome-PATCH-3256",
            },
            REMOTE_ADDR=other_ip,
        )
        self.assertRedirects(allowed, reverse("home"))
        self.assertTrue(User.objects.filter(email="bulk_other_ip@example.com").exists())

    def test_password_reset_rate_limit_per_email_and_ip(self):
        from accounts.views import PASSWORD_RESET_EMAIL_LIMIT

        url = reverse("accounts:password_reset")
        ip = "192.0.2.44"
        mail.outbox.clear()
        for _ in range(PASSWORD_RESET_EMAIL_LIMIT):
            res = self.client.post(url, {"email": self.user.email}, REMOTE_ADDR=ip)
            self.assertRedirects(res, reverse("accounts:password_reset_done"))
        self.assertEqual(len(mail.outbox), PASSWORD_RESET_EMAIL_LIMIT)

        blocked = self.client.post(url, {"email": self.user.email}, REMOTE_ADDR=ip)
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(len(mail.outbox), PASSWORD_RESET_EMAIL_LIMIT)
