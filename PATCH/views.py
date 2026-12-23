from django.db.models import Count, Q
from django.db.models.expressions import RawSQL
from django.shortcuts import render

from registry.models import RoadReport


def home(request):
    on_map = RawSQL("SELECT id FROM patch_public_map", [])
    public_reports = RoadReport.objects.filter(pk__in=on_map)
    stats = public_reports.aggregate(
        reports=Count("pk"),
        open=Count("pk", filter=~Q(status="repaired")),
        repaired=Count("pk", filter=Q(status="repaired")),
    )
    latest = (
        public_reports.select_related("catalog", "zone", "street")
        .order_by("-created_at", "pk")[:6]
    )
    return render(request, "home.html", {"stats": stats, "latest": latest})
