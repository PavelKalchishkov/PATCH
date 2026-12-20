"""Django-side scenario for check_acceptance.py, in its disposable database only."""
import hashlib
import json
import time
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.test.utils import setup_test_environment
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from accounts.models import User
from registry import photos
from registry.models import Contract, DamageCatalog, Notification, RepairTask, ReportHistory, RoadReport, TaskInspection


def image():
    data = BytesIO()
    Image.effect_noise((320, 320), 60).save(data, "JPEG")
    return SimpleUploadedFile("demo.jpg", data.getvalue(), "image/jpeg")


def client_for(email, password):
    client = Client(HTTP_HOST="localhost")
    assert client.login(username=email, password=password), email
    return client


def post(client, route, args=(), data=None, expected=302):
    response = client.post(reverse(route, args=args), data or {})
    assert response.status_code == expected, (route, response.status_code)
    return response


def budget():
    with connection.cursor() as cursor:
        cursor.execute("SELECT coalesce(sum(estimated_eur),0) FROM patch_street_budget")
        return cursor.fetchone()[0]


def demonstrate():
    assert not RoadReport.objects.exists() and not RepairTask.objects.exists(), "Expected an empty demo"
    setup_test_environment()
    inspector = client_for("inspector@patch.local", "inspector123")
    worker = client_for("contractor@patch.local", "contractor123")
    citizen = client_for("citizen@patch.local", "citizen123")
    User.objects.create_user(email="second@example.test", password="acceptance-demo", role="citizen",
                             full_name="Demo", email_verified=True)
    second = client_for("second@example.test", "acceptance-demo")
    catalog = DamageCatalog.objects.get(damage_code="POTHOLE")
    reports = []
    for i, lng in enumerate([25.945, 25.946, 25.947, 25.948, 25.949, 25.94502]):
        response = post(citizen if i < 3 else second, "reports:submit", data={
            "catalog": catalog.pk, "latitude": "43.840000", "longitude": str(lng), "location_accuracy": 3,
            "captured_at": int(time.time() * 1000), "original_image": image(),
        })
        reports.append(RoadReport.objects.get(pk=response.url.rstrip("/").split("/")[-1]))
    duplicate = reports.pop()
    post(inspector, "reports:registry_duplicate", [duplicate.pk], {"parent": reports[0].pk, "reason": "Same pothole"})
    for report in reports:
        fields = {"area": "2", "thickness": "5", "density": "2.4", "hours": "1.5", "labor_rate": "18"}
        preview = post(inspector, "reports:measured_estimate", [report.pk], fields, expected=200)
        post(inspector, "reports:measured_estimate", [report.pk],
             {**fields, "preview": preview.context["preview"], "action": "confirm"})
    assert budget() == Decimal("335.60")
    post(inspector, "repairs:assign", data={"contract": Contract.objects.get(contract_number="PATCH-DEMO-ROAD").pk,
         "reports": [r.pk for r in reports], "deadline": (timezone.localtime()+timedelta(days=7)).strftime("%Y-%m-%dT%H:%M")})
    task = RepairTask.objects.get()
    post(worker, "repairs:start", [task.pk], {"finish_from": timezone.localdate() + timedelta(days=1),
                                             "finish_to": timezone.localdate() + timedelta(days=2)})

    def repair(item, approve):
        args = [task.pk, item.pk]
        page = worker.get(reverse("repairs:submit_proof", args=args))
        post(worker, "repairs:submit_proof", args, {"photo": image(), "notes": "Patched",
                                                   "version": page.context["form"].initial["version"]})
        attempt = item.taskinspection_set.latest("submitted_at")
        post(inspector, "repairs:visit", [task.pk, attempt.pk], {"decision": "accept"})
        post(inspector, "repairs:verdict", [task.pk, attempt.pk], {"decision": "approve" if approve else "rework",
             "photo": image(), "notes": "" if approve else "Compact the surface"})

    items = list(task.repairtaskitem_set.order_by("pk"))
    assert len(items) == 5
    for i, item in enumerate(items):
        repair(item, i < 4)
    task.refresh_from_db()
    assert task.status == "rework_required" and budget() == Decimal("67.12")
    assert items[-1].taskinspection_set.get().inspection_data_notes == "Compact the surface"
    repair(items[-1], True)
    task.refresh_from_db()
    assert task.status == "approved" and budget() == 0
    worker_user = User.objects.get(email="contractor@patch.local")
    notice = Notification.objects.get(recipient_user=worker_user, related_task=task, related_report=items[-1].report,
                                      message="inspection_passed")
    post(worker, "repairs:read_notification", [notice.pk])
    assert worker.get(reverse("repairs:notifications")).status_code == 200
    assert citizen.get(reverse("repairs:proof_photo", args=[items[-1].taskinspection_set.last().pk])).status_code == 403
    print("Five repairs: EUR 335.60 -> 67.12 after four approvals -> 0 after reinspection.")


def snapshot():
    # Compare registry rows, identifiers, history and photo references in primary-key order.
    from django.apps import apps
    rows = {}
    with connection.cursor() as cursor:
        for model in [User, *apps.get_app_config("registry").get_models()]:
            table = connection.ops.quote_name(model._meta.db_table)
            pk = connection.ops.quote_name(model._meta.pk.column)
            cursor.execute(f"SELECT to_jsonb(t)::text FROM {table} t ORDER BY {pk}")
            digest = hashlib.sha256()
            for record, in cursor:
                digest.update(record.encode() + b"\n")
            rows[model._meta.db_table] = digest.hexdigest()
    urls = set(RoadReport.objects.values_list("original_image_url", flat=True))
    for proof, control in TaskInspection.objects.values_list("contractor_proof_image_url", "inspection_image_url"):
        urls.update((proof, control))
    assert len(urls) == 18 and ReportHistory.objects.exists()
    objects = {}
    for url in sorted(urls):
        obj = photos.open_original(url)
        with obj["Body"] as body:
            objects[url] = [obj["ContentType"], hashlib.sha256(body.read()).hexdigest()]
    print(json.dumps({"tables": rows, "photos": objects}, sort_keys=True))


def check_access():
    from django.db import DatabaseError, transaction

    def denied(sql, state):
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(sql)
        except DatabaseError as error:
            assert error.__cause__.diag.sqlstate == state, (sql, error)
        else:
            raise AssertionError(f"Unexpectedly permitted: {sql}")

    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE patch_reader")
        cursor.execute("SELECT count(*) FROM patch_public_map")
        assert cursor.fetchone() == (5,)
        denied("SELECT original_image_url FROM road_reports", "42501")
        denied("SELECT * FROM users", "42501")
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE patch_app")
        cursor.execute("SELECT count(*) FROM report_history")
        assert cursor.fetchone()[0] > 0
        denied("UPDATE report_history SET change_reason='changed'", "42501")
        denied("DELETE FROM report_history", "42501")
        denied("DELETE FROM damage_catalog WHERE damage_code='POTHOLE'", "42501")
    # Exercise the actual FK independently of the runtime role's DELETE privilege.
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        denied("DELETE FROM damage_catalog WHERE damage_code='POTHOLE'", "23503")
    print("Restored database: reader access, immutable application history and catalog FK verified.")


def check_restored_site():
    from http.cookiejar import CookieJar
    from urllib.error import URLError
    from urllib.parse import urlencode
    from urllib.request import build_opener, HTTPCookieProcessor

    cookies = CookieJar()
    browser = build_opener(HTTPCookieProcessor(cookies))
    origin = "http://localhost:8000"
    login = origin + reverse("accounts:login")
    for attempt in range(30):
        try:
            with browser.open(login, timeout=5) as response:
                assert response.status == 200
            break
        except URLError:
            if attempt == 29:
                raise
            time.sleep(0.5)
    token = next(c.value for c in cookies if c.name == "csrftoken")
    with browser.open(login, urlencode({"username": "inspector@patch.local", "password": "inspector123",
                                        "csrfmiddlewaretoken": token}).encode(), timeout=10):
        pass
    last = TaskInspection.objects.latest("inspected_at")
    photo = origin + reverse("repairs:control_photo", args=[last.pk])
    with browser.open(photo, timeout=10) as response:
        assert response.url == photo and response.headers.get_content_type() == "image/jpeg"
        with photos.open_original(last.inspection_image_url)["Body"] as stored:
            assert response.read() == stored.read()
    print("Restored site: HTTP login and private control photo verified.")
