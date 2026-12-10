import re
from io import StringIO

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from registry.models import Contractor, Notification, RoadReport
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
