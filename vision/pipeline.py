"""Durable computer vision queue and worker pipeline backed by registry.RoadReport and S3."""
from __future__ import annotations

import io
import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.module_loading import import_string
from PIL import Image, ImageDraw, ImageFilter

from registry import photos
from registry.models import DamageCatalog, DamageDetection, RoadReport
from vision.models import VisionJob, VisionJobStatus

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
DEFAULT_STALE_SECONDS = 600
VALID_SEVERITIES = frozenset({"low", "medium", "high", "critical"})


def enqueue_vision_job(report: RoadReport) -> VisionJob:
    """Queue a durable vision job without mutating report.status or spawning threads."""
    return VisionJob.objects.create(report=report, status=VisionJobStatus.QUEUED)


def requeue_stale_jobs(stale_after_seconds: int = DEFAULT_STALE_SECONDS) -> int:
    """Requeue or fail jobs left stuck in RUNNING past stale_after_seconds."""
    cutoff = timezone.now() - timedelta(seconds=stale_after_seconds)
    handled = 0
    with transaction.atomic():
        stale_jobs = list(
            VisionJob.objects.select_for_update(skip_locked=True)
            .filter(status=VisionJobStatus.RUNNING, updated_at__lt=cutoff)
            .order_by("updated_at", "pk")
        )
        now = timezone.now()
        for job in stale_jobs:
            prefix = f"{job.log}\n" if job.log else ""
            if job.attempts >= MAX_ATTEMPTS:
                job.status = VisionJobStatus.FAILED
                job.finished_at = now
                job.log = f"{prefix}TIMEOUT: exceeded maximum attempts ({MAX_ATTEMPTS})."
                job.save(update_fields=["status", "finished_at", "log", "updated_at"])
            else:
                job.status = VisionJobStatus.QUEUED
                job.log = f"{prefix}REQUEUED: stale running job recovered (attempt {job.attempts}/{MAX_ATTEMPTS})."
                job.save(update_fields=["status", "log", "updated_at"])
            handled += 1
    return handled


def claim_next_job() -> VisionJob | None:
    """Atomically claim the oldest queued job using SELECT FOR UPDATE SKIP LOCKED."""
    with transaction.atomic():
        job = (
            VisionJob.objects.select_for_update(skip_locked=True)
            .filter(status=VisionJobStatus.QUEUED)
            .order_by("created_at", "pk")
            .first()
        )
        if job is None:
            return None
        now = timezone.now()
        VisionJob.objects.filter(pk=job.pk).update(
            status=VisionJobStatus.RUNNING,
            attempts=F("attempts") + 1,
            started_at=now,
            updated_at=now,
        )
        job.refresh_from_db()
        return job


def _load_report_image(report: RoadReport) -> Image.Image:
    obj = photos.open_original(report.original_image_url)
    body = obj["Body"]
    try:
        raw = body.read()
    finally:
        close = getattr(body, "close", None)
        if callable(close):
            close()
    with Image.open(io.BytesIO(raw)) as image:
        image.load()
        return image.convert("RGB")


def _blur_sensitive_regions(
    image: Image.Image,
    *,
    blur_faces: bool = True,
    blur_plates: bool = True,
) -> tuple[Image.Image, list[str]]:
    if not blur_faces and not blur_plates:
        return image, ["Privacy pass skipped by job flags"]
    notes = ["Privacy pass: scanning for faces and license plates"]
    try:
        import cv2
        import numpy as np

        opencv_image = cv2.cvtColor(np.array(image), cv2.COLOR_RGB2BGR)
        gray = cv2.cvtColor(opencv_image, cv2.COLOR_BGR2GRAY)
        cascade_dir = Path(cv2.data.haarcascades)
        if blur_faces:
            face_cascade = cv2.CascadeClassifier(str(cascade_dir / "haarcascade_frontalface_default.xml"))
            faces = face_cascade.detectMultiScale(gray, 1.1, 5)
            notes.append(f"Faces detected: {len(faces)}")
            for x, y, w, h in faces:
                image = _box_blur(image, x, y, x + w, y + h)
        if blur_plates:
            plate_cascade_path = cascade_dir / "haarcascade_russian_plate_number.xml"
            if plate_cascade_path.exists():
                plates = cv2.CascadeClassifier(str(plate_cascade_path)).detectMultiScale(gray, 1.1, 5)
                notes.append(f"Plates detected: {len(plates)}")
                for x, y, w, h in plates:
                    image = _box_blur(image, x, y, x + w, y + h)
            else:
                notes.append("Plate cascade not bundled; skipping plate blur")
    except Exception as exc:  # OpenCV is optional
        notes.append(f"OpenCV unavailable ({exc}); skipping automatic face/plate blur")
    return image, notes


def _box_blur(image: Image.Image, x1: int, y1: int, x2: int, y2: int, radius: int = 18) -> Image.Image:
    w, h = image.size
    x1, y1 = max(0, int(x1)), max(0, int(y1))
    x2, y2 = min(w, int(x2)), min(h, int(y2))
    if x2 <= x1 or y2 <= y1:
        return image
    region = image.crop((x1, y1, x2, y2)).filter(ImageFilter.GaussianBlur(radius))
    image.paste(region, (x1, y1))
    return image


def _run_detector(image: Image.Image, report: RoadReport) -> tuple[list[dict], list[str]]:
    detector_path = getattr(settings, "PATCH_VISION_DETECTOR", "") or ""
    if not detector_path:
        return [], ["No external CV detector configured; privacy anonymization only"]
    detector = import_string(detector_path)
    detections = list(detector(image, report) or [])
    return detections, [f"Detector {detector_path} returned {len(detections)} candidate(s)"]


def _to_nonnegative_decimal(value) -> Decimal | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite() or dec < 0:
        return None
    return dec


def _parse_confidence(value) -> Decimal | None:
    dec = _to_nonnegative_decimal(value)
    if dec is None or dec > 1:
        return None
    return dec.quantize(Decimal("0.001"))


def execute_claimed_job(job: VisionJob) -> VisionJob:
    """Process an already-claimed VisionJob with S3/image work outside DB transactions."""
    log_lines: list[str] = [job.log] if job.log else []
    uploaded_url: str | None = None
    previous_url: str | None = None
    original_url: str | None = None
    committed = False
    try:
        report = RoadReport.objects.select_related("catalog").get(pk=job.report_id)
        original_url = report.original_image_url
        image = _load_report_image(report)
        log_lines.append(f"Loaded image {image.size[0]}x{image.size[1]}")

        blurred, blur_notes = _blur_sensitive_regions(
            image, blur_faces=job.blur_faces, blur_plates=job.blur_plates
        )
        log_lines.extend(blur_notes)

        detections, detect_notes = _run_detector(blurred, report)
        log_lines.extend(detect_notes)

        annotated = blurred.copy()
        draw = ImageDraw.Draw(annotated)
        catalog_map = {c.damage_code: c for c in DamageCatalog.objects.all()}
        prepared_rows: list[dict] = []
        for det in detections:
            code = det.get("code")
            catalog = catalog_map.get(code)
            if catalog is None:
                continue
            confidence = _parse_confidence(det.get("confidence"))
            if confidence is None:
                continue
            severity = det.get("severity")
            if severity not in VALID_SEVERITIES:
                severity = "medium"
            bbox = det.get("bbox")
            if not isinstance(bbox, (dict, list)):
                bbox = {}
            if isinstance(bbox, dict) and all(k in bbox for k in ("x1", "y1", "x2", "y2")):
                x1, y1, x2, y2 = bbox["x1"], bbox["y1"], bbox["x2"], bbox["y2"]
                draw.rectangle([x1, y1, x2, y2], outline="#E85D04", width=4)
                draw.text((x1 + 6, max(y1 - 16, 0)), str(code), fill="#E85D04")
            prepared_rows.append(
                {
                    "catalog": catalog,
                    "confidence": confidence,
                    "severity": severity,
                    "raw_bbox": bbox,
                    "estimated_area_sqm": _to_nonnegative_decimal(det.get("area_sqm")),
                    "estimated_depth_cm": _to_nonnegative_decimal(det.get("depth_cm")),
                    "estimated_length_m": _to_nonnegative_decimal(det.get("length_m")),
                }
            )

        out = io.BytesIO()
        annotated.save(out, format="JPEG", quality=88, optimize=True)
        out.seek(0)
        uploaded_url = photos.save(out)

        with transaction.atomic():
            locked = RoadReport.objects.select_for_update().get(pk=report.pk)
            previous_url = locked.annotated_image_url
            RoadReport.objects.filter(pk=locked.pk).update(annotated_image_url=uploaded_url)
            written = 0
            for row in prepared_rows:
                DamageDetection.objects.create(
                    report=locked,
                    catalog=row["catalog"],
                    confidence=row["confidence"],
                    severity=row["severity"],
                    raw_bbox=row["raw_bbox"],
                    estimated_area_sqm=row["estimated_area_sqm"],
                    estimated_depth_cm=row["estimated_depth_cm"],
                    estimated_length_m=row["estimated_length_m"],
                    analysis_source=job.model_name,
                    is_selected=False,
                    is_confirmed_by_human=False,
                )
                written += 1
            job.detections_written = written
            job.status = VisionJobStatus.COMPLETED
            job.finished_at = timezone.now()
            job.log = "\n".join(log_lines)
            job.save(update_fields=["detections_written", "status", "finished_at", "log", "updated_at"])
            committed = True

        if previous_url and previous_url not in (uploaded_url, original_url):
            try:
                photos.delete(previous_url)
            except Exception:
                logger.warning("Could not delete superseded annotated photo %s", previous_url, exc_info=True)
        return job
    except Exception as exc:  # noqa: BLE001 — worker must record failures without crashing
        if uploaded_url and not committed:
            try:
                photos.delete(uploaded_url)
            except Exception:
                logger.warning("Could not clean up orphan annotated photo %s", uploaded_url, exc_info=True)
        job.status = VisionJobStatus.FAILED
        job.finished_at = timezone.now()
        job.log = "\n".join(log_lines + [f"ERROR: {exc}"])
        job.save(update_fields=["status", "finished_at", "log", "updated_at"])
        return job


def process_next_job(*, stale_after_seconds: int | None = None) -> VisionJob | None:
    if stale_after_seconds is not None:
        requeue_stale_jobs(stale_after_seconds)
    job = claim_next_job()
    if job is None:
        return None
    return execute_claimed_job(job)


def run_vision_job(job_id) -> VisionJob:
    """Synchronously claim and run a specific queued VisionJob."""
    with transaction.atomic():
        job = VisionJob.objects.select_for_update().get(pk=job_id)
        if job.status != VisionJobStatus.QUEUED:
            return job
        now = timezone.now()
        VisionJob.objects.filter(pk=job.pk).update(
            status=VisionJobStatus.RUNNING,
            attempts=F("attempts") + 1,
            started_at=now,
            updated_at=now,
        )
        job.refresh_from_db()
    return execute_claimed_job(job)
