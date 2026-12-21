from django.contrib import admin

from vision.models import VisionJob


@admin.register(VisionJob)
class VisionJobAdmin(admin.ModelAdmin):
    list_display = ("id", "report", "status", "attempts", "detections_written", "created_at")
    list_filter = ("status", "model_name")
    list_select_related = ("report", "report__catalog")
    readonly_fields = ("log", "attempts", "started_at", "finished_at", "updated_at")
