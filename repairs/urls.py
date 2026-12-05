from django.urls import path

from repairs import views
from repairs import assignments
from repairs import proofs
from repairs import inspections, notifications

app_name = "repairs"

urlpatterns = [
    path("notifications/", notifications.inbox, name="notifications"),
    path("notifications/<uuid:pk>/read/", notifications.mark_read, name="read_notification"),
    path("assignments/<uuid:task_id>/inspection/<uuid:attempt_id>/visit/", inspections.review, name="visit"),
    path("assignments/<uuid:task_id>/inspection/<uuid:attempt_id>/result/", inspections.review,
         {"verdict": True}, name="verdict"),
    path("assignments/proofs/<uuid:attempt_id>/control/", proofs.photo, {"control": True}, name="control_photo"),
    path("assignments/<uuid:task_id>/items/<uuid:item_id>/proof/", proofs.submit, name="submit_proof"),
    path("assignments/proofs/<uuid:attempt_id>/photo/", proofs.photo, name="proof_photo"),
    path("assignments/", assignments.listing, name="assignments"),
    path("assignments/new/", assignments.create, name="assign"),
    path("assignments/<uuid:task_id>/", assignments.detail, name="assignment"),
    path("", views.task_list, name="list"),
    path("new/", views.create_task, name="create"),
    path("available/", views.available_work, name="available"),
    path("reserve/<uuid:report_id>/", views.reserve, name="reserve"),
    path("<uuid:task_id>/", views.task_detail, name="detail"),
    path("<uuid:task_id>/act/<str:action>/", views.transition_own_task, name="act"),
    path("<uuid:task_id>/approve/", views.approve_task, name="approve"),
    path("<uuid:task_id>/reviewed/", views.approval_result, name="approval_result"),
    path("<uuid:task_id>/photos/", views.upload_photo, name="upload_photo"),
]
