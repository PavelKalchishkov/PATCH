from django.shortcuts import render

from PATCH.pagination import paginate
from accounts.mixins import role_required
from accounts.models import UserRole
from registry import workflow
from registry.models import PRIORITY_LABELS


@role_required(UserRole.CONTRACTOR)
def available_work(request):
    # Reports from the map: most urgent first, then the longest waiting.
    open_reports = (workflow.reservable(request.user).select_related("catalog", "zone", "street")
                    .order_by("-official_priority", "created_at", "pk"))
    return render(request, "repairs/available.html", {
        "open_reports": paginate(request, open_reports), "priorities": PRIORITY_LABELS,
    })
