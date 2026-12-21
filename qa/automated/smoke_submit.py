"""Exercise report submission, moderation, public map, and repairs reserve/release over HTTP.

Configure via environment variables:
  PATCH_BASE_URL                  Target origin (default: http://127.0.0.1:8000)
  PATCH_SMOKE_CITIZEN_EMAIL       Citizen account email (default: citizen@patch.local)
  PATCH_SMOKE_CITIZEN_PASSWORD    Citizen password (default: citizen123)
  PATCH_SMOKE_INSPECTOR_EMAIL     Inspector account email (default: inspector@patch.local)
  PATCH_SMOKE_INSPECTOR_PASSWORD  Inspector password (default: inspector123)
  PATCH_SMOKE_CONTRACTOR_EMAIL    Contractor account email (default: contractor@patch.local)
  PATCH_SMOKE_CONTRACTOR_PASSWORD Contractor password (default: contractor123)
  PATCH_SMOKE_ADMIN_EMAIL         Admin account email (default: admin@patch.local)
  PATCH_SMOKE_ADMIN_PASSWORD      Admin password (default: admin12345)
  PATCH_SMOKE_LAT                 Latitude (default: 43.840000)
  PATCH_SMOKE_LNG                 Longitude (default: 25.950000)
  PATCH_SMOKE_STREET              Optional expected street_name on map.geojson
  PATCH_SMOKE_CLEANUP             Delete test report via admin endpoint (default: 1)
"""
import io
import json
import os
import re
import time
from http.cookiejar import CookieJar
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

from PIL import Image


def _env_flag(name, default=True):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _csrf_from(html):
    match = re.search(r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', html)
    if not match:
        raise RuntimeError("Missing CSRF token in HTML response")
    return match.group(1)


def _input_value(html, name):
    match = re.search(rf'name="{re.escape(name)}"[^>]*value="([^"]*)"', html)
    return match.group(1) if match else ""


def _make_jpeg(size=(480, 480)):
    img = Image.effect_noise(size, 60).convert("RGB")
    buf = io.BytesIO()
    exif = img.getexif()
    exif[0x010E] = "smoke-exif-marker"
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _multipart(fields, file_field, filename, content_type, payload):
    boundary = "----PatchSmokeBoundary"
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
            f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
        ).encode()
        + payload
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return boundary, b"".join(parts)


class _Session:
    def __init__(self, base_url):
        self.base_url = base_url.rstrip("/")
        self.opener = build_opener(HTTPCookieProcessor(CookieJar()))

    def get(self, path):
        with self.opener.open(self.base_url + path, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "ignore"), resp.geturl()

    def get_bytes(self, path):
        with self.opener.open(self.base_url + path, timeout=15) as resp:
            return resp.status, resp.read()

    def post_form(self, path, data, referer=None):
        req = Request(
            self.base_url + path,
            data=urlencode(data).encode("utf-8"),
            headers={
                "Referer": self.base_url + (referer or path),
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        with self.opener.open(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "ignore"), resp.geturl()

    def post_multipart(self, path, fields, file_field, filename, content_type, payload):
        boundary, body = _multipart(fields, file_field, filename, content_type, payload)
        req = Request(
            self.base_url + path,
            data=body,
            headers={
                "Referer": self.base_url + path,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )
        with self.opener.open(req, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", "ignore"), resp.geturl()

    def login(self, email, password):
        _, html, _ = self.get("/accounts/login/")
        token = _csrf_from(html)
        status, _, final_url = self.post_form(
            "/accounts/login/",
            {"csrfmiddlewaretoken": token, "username": email, "password": password},
        )
        if "/accounts/login/" in urlsplit(final_url).path:
            raise RuntimeError(f"Login failed for {email} (status {status})")
        return final_url


def _public_features(base_url):
    with build_opener().open(base_url.rstrip("/") + "/damages/map.geojson", timeout=15) as resp:
        return {f["properties"]["id"]: f for f in json.load(resp)["features"]}


def main():
    base_url = os.environ.get("PATCH_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    citizen_email = os.environ.get("PATCH_SMOKE_CITIZEN_EMAIL", "citizen@patch.local")
    citizen_password = os.environ.get("PATCH_SMOKE_CITIZEN_PASSWORD", "citizen123")
    inspector_email = os.environ.get("PATCH_SMOKE_INSPECTOR_EMAIL", "inspector@patch.local")
    inspector_password = os.environ.get("PATCH_SMOKE_INSPECTOR_PASSWORD", "inspector123")
    contractor_email = os.environ.get("PATCH_SMOKE_CONTRACTOR_EMAIL", "contractor@patch.local")
    contractor_password = os.environ.get("PATCH_SMOKE_CONTRACTOR_PASSWORD", "contractor123")
    admin_email = os.environ.get("PATCH_SMOKE_ADMIN_EMAIL", "admin@patch.local")
    admin_password = os.environ.get("PATCH_SMOKE_ADMIN_PASSWORD", "admin12345")
    lat = os.environ.get("PATCH_SMOKE_LAT", "43.840000")
    lng = os.environ.get("PATCH_SMOKE_LNG", "25.950000")
    expected_street = os.environ.get("PATCH_SMOKE_STREET", "").strip()
    do_cleanup = _env_flag("PATCH_SMOKE_CLEANUP", default=True)

    report_id = None
    try:
        # 1. Citizen submits a report with a noisy JPEG carrying EXIF metadata.
        citizen = _Session(base_url)
        print("login", citizen.login(citizen_email, citizen_password))
        status, html, _ = citizen.get("/reports/submit/")
        assert status == 200, status
        catalog_match = re.search(r'<select[^>]+name="catalog"[^>]*>.*?<option value="(\d+)"', html, re.S)
        assert catalog_match, "Catalog select options not found"
        jpeg = _make_jpeg((480, 480))
        status, _, detail_url = citizen.post_multipart(
            "/reports/submit/",
            {
                "csrfmiddlewaretoken": _csrf_from(html),
                "catalog": catalog_match.group(1),
                "latitude": lat,
                "longitude": lng,
                "location_accuracy": "4",
                "captured_at": str(int(time.time() * 1000)),
            },
            "original_image",
            "hole.jpg",
            "image/jpeg",
            jpeg,
        )
        detail_path = urlsplit(detail_url).path
        assert status == 200 and detail_path.startswith("/reports/registry/"), detail_path
        report_id = detail_path.strip("/").split("/")[-1]
        assert detail_path in citizen.get("/reports/mine/")[1]

        # 2. Served original is sanitized JPEG without EXIF metadata.
        photo_status, downloaded = citizen.get_bytes(detail_path + "original/")
        assert photo_status == 200, photo_status
        with Image.open(io.BytesIO(downloaded)) as served:
            assert served.format == "JPEG", served.format
            assert served.size == (480, 480), served.size
            assert not served.getexif(), f"EXIF metadata was not stripped: {dict(served.getexif())}"

        # 3. Unreviewed report appears only as a redacted pin on the public map until approved.
        waiting_feature = _public_features(base_url)[report_id]
        assert waiting_feature["properties"].get("review") is True, waiting_feature["properties"]
        assert waiting_feature["properties"]["url"] == "" and waiting_feature["properties"]["photo"] == ""
        inspector = _Session(base_url)
        inspector.login(inspector_email, inspector_password)
        assert detail_path in inspector.get("/reports/moderation/")[1]
        _, detail_html, _ = inspector.get(detail_path)
        inspector.post_form(
            f"/reports/registry/{report_id}/decide/",
            {
                "csrfmiddlewaretoken": _csrf_from(detail_html),
                "action": "approve",
                "reason": "Smoke photo reviewed",
            },
            referer=detail_path,
        )
        feature = _public_features(base_url)[report_id]
        assert feature["properties"]["status"] == "unrepaired", feature["properties"]
        assert feature["properties"]["repaired"] is False and feature["properties"]["url"], feature["properties"]
        assert feature["geometry"]["coordinates"] == [float(lng), float(lat)], feature["geometry"]
        if expected_street:
            assert feature["properties"]["street_name"] == expected_street, feature["properties"]

        # 4. Contractor sees report in /repairs/available/, reserves it, and releases it.
        contractor = _Session(base_url)
        contractor.login(contractor_email, contractor_password)
        reserve_path = f"/repairs/assignments/reserve/{report_id}/"
        _, available_html, _ = contractor.get("/repairs/available/")
        assert reserve_path in available_html, f"{reserve_path} missing from /repairs/available/"
        _, reserve_html, _ = contractor.get(reserve_path)
        _, assignments_html, assignments_url = contractor.post_form(
            reserve_path,
            {
                "csrfmiddlewaretoken": _csrf_from(reserve_html),
                "finish_from": _input_value(reserve_html, "finish_from"),
                "finish_to": _input_value(reserve_html, "finish_to"),
            },
        )
        assert urlsplit(assignments_url).path == "/repairs/assignments/", assignments_url
        card_match = re.search(
            rf'<li class="task-card">.*?{re.escape(report_id)}.*?action="(/repairs/assignments/[^"]+/release/)"'
            r'.*?name="csrfmiddlewaretoken"\s+value="([^"]+)"',
            assignments_html,
            re.S,
        )
        assert card_match, f"Could not find release form for reserved report {report_id}"
        release_path, release_csrf = card_match.group(1), card_match.group(2)
        contractor.post_form(release_path, {"csrfmiddlewaretoken": release_csrf}, referer="/repairs/assignments/")
        assert reserve_path in contractor.get("/repairs/available/")[1], "Report did not return to available after release"

        print("Verified submit, sanitized photo, moderation, public map, and repairs reserve/release:", report_id)
    finally:
        if do_cleanup and report_id:
            admin = _Session(base_url)
            admin.login(admin_email, admin_password)
            _, detail_html, _ = admin.get(f"/reports/registry/{report_id}/")
            admin.post_form(
                f"/reports/registry/{report_id}/admin-delete/",
                {
                    "csrfmiddlewaretoken": _csrf_from(detail_html),
                    "reason": "Automated smoke test cleanup",
                },
                referer=f"/reports/registry/{report_id}/",
            )
            print("Cleaned up smoke test report:", report_id)


if __name__ == "__main__":
    main()
