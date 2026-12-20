"""Registered zones (city zones): the public map data and the admin editor."""
import hashlib
import json
import logging
import uuid
from pathlib import Path

from django.conf import settings
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.db.models import ProtectedError
from django.http import HttpResponse, HttpResponseNotModified, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from accounts.mixins import role_required
from accounts.models import UserRole
from damages.statistics import HEATMAP_SIMPLIFY_TOLERANCE, etag_matches, refresh_outside_streets
from registry import photos
from registry.models import Zone, RoadReport, Street

MAX_POINTS = 2000
ZONE_MUTATION_LOCK = 784120937
OVERLAP_TOLERANCE_SQM = 1.0
logger = logging.getLogger(__name__)
SUGGESTIONS = "docs/reference/ruse-zones.geojson"


def _feature(zone, **extra):
    return {
        "type": "Feature",
        "geometry": json.loads(zone.boundary_geom.geojson),
        "properties": {"id": zone.pk, "name": zone.name_bg, "reports_closed": zone.is_closed, **extra},
    }


def _collection(features):
    return {"type": "FeatureCollection", "features": features}


@require_GET
def zones_geojson(request):
    """Zone names and outlines; public, so every map can show where reports are accepted."""
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT md5(COALESCE(string_agg(
                id::text || ':' || name_bg || ':' || is_closed::text || ':' || md5(ST_AsBinary(boundary_geom)),
                '|' ORDER BY id
            ), ''))
            FROM zones WHERE is_active
        """)
        fingerprint = cursor.fetchone()[0]
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:24]
    etag = f'"{digest}"'
    cache_key = f"zones_geojson:v1:{digest}"

    if etag_matches(request.headers.get("If-None-Match", ""), etag):
        response = HttpResponseNotModified()
        response["ETag"] = etag
        response["Cache-Control"] = "public, max-age=60, must-revalidate"
        return response

    payload = cache.get(cache_key)
    if payload is None:
        features = []
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT id, name_bg, is_closed,
                       ST_AsGeoJSON(ST_Multi(ST_SimplifyPreserveTopology(boundary_geom, %s)), 6)
                FROM zones WHERE is_active
                ORDER BY name_bg, id
            """, [HEATMAP_SIMPLIFY_TOLERANCE])
            for pk, name_bg, is_closed, geometry in cursor:
                features.append({
                    "type": "Feature",
                    "geometry": json.loads(geometry),
                    "properties": {"id": pk, "name": name_bg, "reports_closed": is_closed},
                })
        payload = json.dumps(_collection(features), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        cache.set(cache_key, payload, 600)

    response = HttpResponse(payload, content_type="application/json")
    response["ETag"] = etag
    response["Cache-Control"] = "public, max-age=60, must-revalidate"
    return response


@role_required(UserRole.ADMIN)
def zone_editor(request):
    zones = Zone.objects.filter(is_active=True).order_by("name_bg")
    source = Path(settings.BASE_DIR) / SUGGESTIONS
    suggestions = json.loads(source.read_text(encoding="utf-8")) if source.exists() else _collection([])
    taken = {name.casefold() for name in Zone.objects.values_list("name_bg", flat=True)}
    suggestions["features"] = [f for f in suggestions["features"] if f["properties"]["name"].casefold() not in taken]
    editor_config = {
        "saveUrl": reverse("damages:save_zone"),
        "deleteUrl": reverse("damages:delete_zone", args=[0]),
        "contentsUrl": reverse("damages:zone_contents", args=[0]),
        "maxPoints": MAX_POINTS,
        "text": {
            "dangerTitle": _("Delete “{name}” and everything in it?"),
            "dangerType": _("To confirm, type the zone name: {name}"),
            "danger": {
                "reports": _("Reports, with their history, estimates and repair proofs: {n}"),
                "elsewhere": _("Of those, reports in other zones that are duplicates of reports here: {n}"),
                "streets": _("Streets: {n}"),
                "tasks_deleted": _("Repair tasks: {n}"),
                "tasks_changed": _("Repair tasks that stay but lose reports: {n}"),
            },
            "newTitle": _("New zone"),
            "editTitle": _("Edit zone"),
            "defaultName": _("Zone {n}"),
            "drawingFree": _("Click on the map to place the corners ({n} placed)."),
            "closeHint": _("Click the large point to close the shape."),
            "closeHere": _("Click to close"),
            "rightClick": _("Right-click removes the last point."),
            "drawingBox": _("Click one corner of the rectangle."),
            "drawingBox2": _("Now click the opposite corner."),
            "editing": _("Drag the points to adjust the outline."),
            "suggestion": _("This is a suggested outline."),
            "freeSteps": [
                _("Click the map at each corner of the zone."),
                _("Made a mistake? Right-click to remove the last point."),
                _("Click the first point again to close the shape."),
                _("Rename it if you like, then select “Save”."),
            ],
            "boxSteps": [
                _("Click one corner on the map."),
                _("Click the opposite corner."),
                _("Rename it if you like, then select “Save”."),
            ],
            "editSteps": [
                _("Drag a white point to move a corner."),
                _("Drag a small point between two corners to add one."),
                _("Click a corner to remove it."),
            ],
            "fixedShape": _("This zone has several parts, so only its name can be changed here."),
            "unsaved": _("Unsaved changes"),
            "discard": _("Discard the unsaved changes?"),
            "saving": _("Saving…"),
            "saved": _("Zone saved."),
            "notAdded": _("Select “Add this zone”, then “Save”."),
            "notClosed": _("Not saved: close the shape first."),
            "needName": _("Not saved: the zone needs a name."),
            "tooManyPoints": _("Not saved: the outline has more than {max} points."),
            "selfIntersects": _("Not saved: the outline lines must not cross."),
            "failed": _("Not saved. Check your connection and try again."),
            "done": _("Done"),
            "cancel": _("Cancel"),
            "deleted": _("Zone deleted."),
            "confirmDelete": _("Delete this zone?"),
        },
    }
    return render(request, "damages/zone_editor.html", {
        "zones": _collection([_feature(z) for z in zones]),
        "suggestions": suggestions,
        "max_points": MAX_POINTS,
        "editor_config": editor_config,
    })


def _error(message, status=400):
    return JsonResponse({"error": message}, status=status)


def _polygon(points):
    """A valid single polygon from [[lng, lat], ...], or None if the points can't make one."""
    try:
        ring = [(float(lng), float(lat)) for lng, lat in points]
    except (TypeError, ValueError):
        return None
    if len(ring) > 1 and ring[0] == ring[-1]:
        ring.pop()
    if not 3 <= len(ring) <= MAX_POINTS:
        return None
    if any(not (-180 <= lng <= 180 and -90 <= lat <= 90) for lng, lat in ring):
        return None
    polygon = Polygon(ring + ring[:1], srid=4326)
    return polygon if polygon.valid and polygon.area > 0 else None


@role_required(UserRole.ADMIN)
@require_POST
def save_zone(request):
    """Create a zone, or rename and reshape an existing one."""
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object")
        raw_id = data.get("id")
        if isinstance(raw_id, bool):
            raise ValueError("Invalid zone id")
        zone_id = None if raw_id is None else int(raw_id)
        raw_name = data.get("name")
    except (ValueError, TypeError, AttributeError):
        return _error(_("The zone couldn't be read."))
    if not isinstance(raw_name, str):
        return _error(_("Give the zone a name of up to 100 characters."))
    name = raw_name.strip()
    if not name or len(name) > 100:
        return _error(_("Give the zone a name of up to 100 characters."))

    boundary = None
    if data.get("points") is not None:
        polygon = _polygon(data["points"])
        if polygon is None:
            return _error(_("The outline needs at least 3 points and its lines must not cross."))
        boundary = MultiPolygon(polygon, srid=4326)
    elif zone_id is None:
        return _error(_("Draw the outline of the zone first."))

    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [ZONE_MUTATION_LOCK])
            zone = get_object_or_404(Zone.objects.select_for_update(), pk=zone_id) if zone_id is not None else None
            if zone is not None and not zone.is_active:
                return _error(_("Inactive zones cannot be edited."))
            if Zone.objects.filter(name_bg__iexact=name).exclude(pk=zone_id).exists():
                return _error(_("Another zone already has this name."))
            if boundary is not None:
                wkb = bytes(boundary.wkb)
                with connection.cursor() as cursor:
                    cursor.execute("""
                        SELECT name_bg FROM zones
                        WHERE is_active
                          AND (%s IS NULL OR id <> %s)
                          AND ST_Intersects(boundary_geom, ST_SetSRID(ST_GeomFromWKB(%s), 4326))
                          AND ST_Area(ST_Intersection(boundary_geom, ST_SetSRID(ST_GeomFromWKB(%s), 4326))::geography) > %s
                        ORDER BY name_bg
                        LIMIT 1
                    """, [zone_id, zone_id, wkb, wkb, OVERLAP_TOLERANCE_SQM])
                    overlap = cursor.fetchone()
                if overlap:
                    return _error(_("This outline overlaps an existing zone (%(zone)s).") % {"zone": overlap[0]})
            if zone is not None and boundary is not None:
                outside = RoadReport.objects.filter(zone=zone).exclude(geom__coveredby=boundary).count()
                if outside:
                    return _error(_("This outline would leave %(count)s existing reports outside the zone.") % {"count": outside})
                wkb = bytes(boundary.wkb)
                with connection.cursor() as cursor:
                    cursor.execute("""
                        SELECT count(*) FROM streets
                        WHERE zone_id = %s
                          AND is_active
                          AND line_geom IS NOT NULL
                          AND NOT ST_IsEmpty(line_geom)
                          AND (
                              NOT ST_Intersects(line_geom, ST_SetSRID(ST_GeomFromWKB(%s), 4326))
                              OR ST_Length(ST_Difference(line_geom, ST_SetSRID(ST_GeomFromWKB(%s), 4326))::geography) > 1.0
                          )
                    """, [zone.pk, wkb, wkb])
                    outside_streets = cursor.fetchone()[0]
                if outside_streets:
                    return _error(_("This outline would leave %(count)s existing streets outside the zone.") % {"count": outside_streets})

            is_new = zone is None
            if is_new:
                zone = Zone(code=f"ZONE_{uuid.uuid4().hex[:12]}")
            zone.name_bg = name
            if "reports_closed" in data:
                zone.is_closed = data["reports_closed"] is True
            if boundary is not None:
                zone.boundary_geom = boundary
                zone.center_geom = boundary.point_on_surface
            zone.save()
            if is_new or boundary is not None:
                refresh_outside_streets()
    except IntegrityError:
        return _error(_("Another zone already has this name."))
    return JsonResponse({"zone": _feature(zone)})


def _contents(zone):
    """What deleting the zone would take with it."""
    with connection.cursor() as cursor:
        cursor.execute("""SELECT count(*), count(*) FILTER (WHERE zone_id <> %s) FROM road_reports
                          WHERE id IN (SELECT patch_zone_reports(%s))""", [zone.pk, zone.pk])
        reports, elsewhere = cursor.fetchone()
        cursor.execute("""
            SELECT count(*) FILTER (WHERE gone = total), count(*) FILTER (WHERE gone < total) FROM (
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE report_id IN (SELECT patch_zone_reports(%s))) AS gone
                FROM repair_task_items GROUP BY task_id
            ) AS tasks WHERE gone > 0""", [zone.pk])
        tasks_deleted, tasks_changed = cursor.fetchone()
    return {"reports": reports, "elsewhere": elsewhere, "streets": Street.objects.filter(zone=zone).count(),
            "tasks_deleted": tasks_deleted, "tasks_changed": tasks_changed}


@role_required(UserRole.ADMIN)
@require_GET
def zone_contents(request, zone_id):
    return JsonResponse(_contents(get_object_or_404(Zone, pk=zone_id)))


@role_required(UserRole.ADMIN)
@require_POST
def delete_zone(request, zone_id):
    """Delete an unused zone. A zone in use goes only when the admin types its name."""
    try:
        body = json.loads(request.body or "{}")
        if not isinstance(body, dict):
            raise ValueError("Expected JSON object")
        confirm_name = body.get("confirm_name")
    except (ValueError, AttributeError):
        return _error(_("The zone couldn't be read."))
    removable_urls = []
    if confirm_name is None:
        in_use = _("This zone has streets or reports, so deleting it needs an extra confirmation.")
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", [ZONE_MUTATION_LOCK])
                zone = get_object_or_404(Zone.objects.select_for_update(), pk=zone_id)
                if Street.objects.filter(zone=zone).exists() or RoadReport.objects.filter(zone=zone).exists():
                    return _error(in_use, status=409)
                zone.delete()
                refresh_outside_streets()
        except (ProtectedError, IntegrityError):
            return _error(in_use, status=409)
    else:
        if not isinstance(confirm_name, str):
            return _error(_("The name doesn't match, so nothing was deleted."))
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [ZONE_MUTATION_LOCK])
            zone = get_object_or_404(Zone.objects.select_for_update(), pk=zone_id)
            if confirm_name.strip() != zone.name_bg:
                return _error(_("The name doesn't match, so nothing was deleted."))
            contents = _contents(zone)
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('patch.actor', %s, true)", [str(request.user.pk)])
                cursor.execute("SELECT patch_delete_zone(%s, %s)", [zone.pk, request.user.pk])
                row = cursor.fetchone()
                removable_urls = list(row[0] or []) if row else []
            refresh_outside_streets()
        for url in removable_urls:
            try:
                photos.delete(url)
            except ValueError:
                logger.debug("Skipping non-storage photo URL while deleting zone %s: %s", zone_id, url)
            except Exception:
                logger.exception("Removing deleted zone photo failed: %s", url)
        logger.warning("Zone %s (%s) deleted with its contents by user %s: %s",
                       zone_id, zone.name_bg, request.user.pk, contents)
    return JsonResponse({"deleted": zone_id})
