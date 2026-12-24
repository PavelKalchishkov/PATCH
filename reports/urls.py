from django.urls import path

from reports import views
from reports.measured_estimate import measured_estimate
from reports.universal_estimate import universal_estimate

app_name = "reports"

urlpatterns = [
    path("submit/", views.submit_report, name="submit"),
    path("mine/", views.my_reports, name="mine"),
    path("registry/<uuid:report_id>/", views.registry_detail, name="registry_detail"),
    path("registry/<uuid:report_id>/original/", views.original_photo, name="original"),
    path("registry/<uuid:report_id>/asphalt/", measured_estimate, name="measured_estimate"),
    path("registry/<uuid:report_id>/estimate/", universal_estimate, name="universal_estimate"),
    path("registry/<uuid:report_id>/estimate/export/", views.registry_estimate_export, name="registry_estimate_export"),
    path("registry/<uuid:report_id>/demo-analysis/", views.review_estimate, name="demo_analysis"),
    path("registry/<uuid:report_id>/estimates/<uuid:finding_id>/confirm/", views.review_estimate, name="confirm_estimate"),
    path("registry/<uuid:report_id>/duplicate/", views.confirm_duplicate, name="registry_duplicate"),
    path("registry/<uuid:report_id>/decide/", views.decide_report, name="decide"),
    path("registry/<uuid:report_id>/before-after/", views.registry_before_after, name="registry_before_after"),
    path("registry/<uuid:report_id>/before-after/before/", views.registry_before_photo, name="registry_before_photo"),
    path("registry/<uuid:report_id>/before-after/after/", views.registry_after_photo, name="registry_after_photo"),
    path("registry/<uuid:report_id>/admin-delete/", views.registry_admin_delete, name="registry_admin_delete"),
    path("geocode/", views.geocode, name="geocode"),
    path("nearby/", views.nearby_reports, name="nearby"),
    path("moderation/", views.moderation_queue, name="moderation"),
]
