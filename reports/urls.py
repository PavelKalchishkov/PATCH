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
    path("registry/<uuid:report_id>/demo-analysis/", views.review_estimate, name="demo_analysis"),
    path("registry/<uuid:report_id>/estimates/<uuid:finding_id>/confirm/", views.review_estimate, name="confirm_estimate"),
    path("registry/<uuid:report_id>/duplicate/", views.confirm_duplicate, name="registry_duplicate"),
    path("registry/<uuid:report_id>/verify/", views.verify_registry_report, name="registry_verify"),
    path("registry/<uuid:report_id>/decide/", views.decide_report, name="decide"),
    path("registry/<uuid:report_id>/before-after/", views.registry_before_after, name="registry_before_after"),
    path("registry/<uuid:report_id>/before-after/before/", views.registry_before_photo, name="registry_before_photo"),
    path("registry/<uuid:report_id>/before-after/after/", views.registry_after_photo, name="registry_after_photo"),
    path("registry/<uuid:report_id>/admin-delete/", views.registry_admin_delete, name="registry_admin_delete"),
    path("geocode/", views.geocode, name="geocode"),
    path("nearby/", views.nearby_reports, name="nearby"),
    path("<uuid:report_id>/confirm/", views.confirm_report, name="confirm"),
    path("<uuid:report_id>/vote/<str:kind>/", views.vote, name="vote"),
    path("moderation/", views.moderation_queue, name="moderation"),
    path("<uuid:report_id>/", views.report_detail, name="detail"),
    path("<uuid:report_id>/delete/", views.delete_report, name="delete"),
    path("<uuid:report_id>/admin-delete/", views.admin_delete_report, name="admin_delete"),
    path("<uuid:report_id>/moderate/", views.moderate_report, name="moderate"),
    path("<uuid:report_id>/before-after/", views.before_after, name="before_after"),
    path("<uuid:report_id>/reviewed/", views.moderation_result, name="moderation_result"),
]
