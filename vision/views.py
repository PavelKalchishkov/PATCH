from django.shortcuts import render

from PATCH.pagination import paginate
from accounts.mixins import role_required
from accounts.models import UserRole
from vision.models import VisionJob


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
def job_list(request):
    jobs = VisionJob.objects.select_related("report__catalog", "report__zone", "report__street").order_by(
        "-created_at", "pk"
    )
    return render(request, "vision/jobs.html", {"jobs": paginate(request, jobs)})
