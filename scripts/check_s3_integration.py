"""Live S3 (VersityGW) integration check executed as the restricted patch_app role."""
import os
import sys
import time
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _make_jpeg(size=(640, 480), exif_description=None):
    from PIL import Image

    image = Image.effect_noise(size, 60).convert("RGB")
    buf = BytesIO()
    if exif_description:
        exif = image.getexif()
        exif[0x010E] = exif_description
        image.save(buf, format="JPEG", exif=exif.tobytes(), quality=88)
    else:
        image.save(buf, format="JPEG", quality=88)
    buf.seek(0)
    return buf.getvalue()


def _assert_not_found(fn, label):
    from botocore.exceptions import ClientError
    from registry import photos

    try:
        fn()
    except ClientError as exc:
        if not photos._is_not_found(exc):
            raise AssertionError(f"{label}: expected 404/NoSuchKey, got {exc}") from exc
    else:
        raise AssertionError(f"{label}: expected object to be absent")


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "PATCH.settings")
    import django

    django.setup()

    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.db import connection
    from django.test import Client
    from django.test.utils import setup_test_environment
    from django.urls import reverse
    from PIL import Image

    from accounts.models import User
    from registry import photos
    from registry.models import DamageCatalog, RoadReport

    db_user = connection.settings_dict["USER"]
    if db_user != "patch_app":
        raise RuntimeError(f"Expected DB_USER=patch_app, got {db_user!r}")
    if not photos.endpoint():
        raise RuntimeError("PATCH_S3_ENDPOINT must be configured")

    # Part 1: Direct registry.photos roundtrip against live HTTPS VersityGW.
    raw = _make_jpeg(exif_description="ci-secret-exif-marker")
    upload = SimpleUploadedFile("roundtrip.jpg", raw, content_type="image/jpeg")
    url = photos.save(upload)
    if not url.startswith(photos.prefix()):
        raise AssertionError(f"Unexpected photo URL: {url}")

    try:
        orig_obj = photos.open_original(url)
        with orig_obj["Body"] as body:
            orig_bytes = body.read()
        with Image.open(BytesIO(orig_bytes)) as img:
            assert img.format == "JPEG", img.format
            assert not img.getexif(), f"EXIF metadata was not stripped: {dict(img.getexif())}"

        thumb_obj = photos.open_thumbnail(url)
        with thumb_obj["Body"] as body:
            thumb_bytes = body.read()
        with Image.open(BytesIO(thumb_bytes)) as thumb:
            assert thumb.format == "JPEG", thumb.format
            assert max(thumb.size) <= photos.THUMBNAIL_MAX_WIDTH, thumb.size
    finally:
        photos.delete(url)

    _assert_not_found(lambda: photos.open_original(url), "original after delete")
    _assert_not_found(lambda: photos.open_thumbnail(url), "thumbnail after delete")

    # Part 2: End-to-end Django HTTP flow under patch_app + live VersityGW.
    setup_test_environment()
    citizen = Client(HTTP_HOST="localhost")
    assert citizen.login(username="citizen@patch.local", password="citizen123"), "citizen login failed"

    other_email = "s3-ci-other@example.test"
    other_user, created = User.objects.get_or_create(
        email=other_email,
        defaults={
            "role": "citizen",
            "full_name": "Other CI Citizen",
            "email_verified": True,
        },
    )
    if created or not other_user.check_password("other-ci-password"):
        other_user.set_password("other-ci-password")
        other_user.save(update_fields=["password"])
    report = None
    original_url = None
    try:
        catalog = DamageCatalog.objects.get(damage_code="POTHOLE")
        photo_file = SimpleUploadedFile("submit.jpg", _make_jpeg(), content_type="image/jpeg")
        response = citizen.post(
            reverse("reports:submit"),
            {
                "catalog": catalog.pk,
                "latitude": "43.840000",
                "longitude": "25.950000",
                "location_accuracy": 3,
                "captured_at": int(time.time() * 1000),
                "original_image": photo_file,
            },
        )
        assert response.status_code == 302, f"Expected 302 from reports:submit, got {response.status_code}"
        report_id = response.url.rstrip("/").split("/")[-1]
        report = RoadReport.objects.get(pk=report_id)
        original_url = report.original_image_url

        photo_url = reverse("reports:original", args=[report.pk])
        for query in ({}, {"size": "thumb"}):
            resp = citizen.get(photo_url, query)
            assert resp.status_code == 200, (query, resp.status_code)
            assert resp["Content-Type"] == "image/jpeg", resp["Content-Type"]
            assert resp["Content-Security-Policy"] == "default-src 'none'; sandbox", resp["Content-Security-Policy"]
            payload = b"".join(resp.streaming_content) if resp.streaming else resp.content
            with Image.open(BytesIO(payload)) as img:
                assert img.format == "JPEG", img.format

        anon = Client(HTTP_HOST="localhost")
        anon_resp = anon.get(photo_url)
        assert anon_resp.status_code == 302, f"Expected 302 for anon, got {anon_resp.status_code}"

        other = Client(HTTP_HOST="localhost")
        assert other.login(username=other_email, password="other-ci-password")
        other_resp = other.get(photo_url)
        assert other_resp.status_code == 404, f"Expected 404 for other citizen, got {other_resp.status_code}"

        admin = Client(HTTP_HOST="localhost")
        assert admin.login(username="admin@patch.local", password="admin12345"), "admin login failed"
        del_resp = admin.post(reverse("reports:registry_admin_delete", args=[report.pk]), {"reason": "CI S3 check"})
        assert del_resp.status_code == 302, f"Expected 302 from reports:registry_admin_delete, got {del_resp.status_code}"
        assert del_resp.url == reverse("reports:moderation"), f"Unexpected redirect after delete: {del_resp.url}"
        assert not RoadReport.objects.filter(pk=report.pk).exists(), "Report still exists after registry_admin_delete"
        _assert_not_found(lambda: photos.open_original(original_url), "report original after registry_admin_delete")
        report = None
        original_url = None
    finally:
        if report is not None and RoadReport.objects.filter(pk=report.pk).exists():
            admin = Client(HTTP_HOST="localhost")
            if admin.login(username="admin@patch.local", password="admin12345"):
                admin.post(reverse("reports:registry_admin_delete", args=[report.pk]), {"reason": "CI S3 cleanup"})
        elif original_url:
            photos.delete(original_url)

    print("S3 integration check passed: direct photos roundtrip + HTTP submit/serve/delete under patch_app.")


if __name__ == "__main__":
    main()
