from django.db.models.expressions import RawSQL
from django.shortcuts import render

from registry.models import RoadReport


def home(request):
    on_map = RawSQL("SELECT id FROM patch_public_map", [])
    public_reports = RoadReport.objects.filter(pk__in=on_map)
    stats = {
        "reports": public_reports.count(),
        "open": public_reports.exclude(status="repaired").count(),
        "repaired": public_reports.filter(status="repaired").count(),
    }
    latest = (
        public_reports.select_related("catalog", "zone", "street")
        .order_by("-created_at", "pk")[:6]
    )
    return render(request, "home.html", {"stats": stats, "latest": latest})
