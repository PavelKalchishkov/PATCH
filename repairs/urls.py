from django.urls import path

from repairs import assignments, contracts, inspections, notifications, proofs, views

app_name = "repairs"

urlpatterns = [
    path("notifications/", notifications.inbox, name="notifications"),
    path("notifications/<uuid:pk>/read/", notifications.mark_read, name="read_notification"),
    path("notifications/read-all/", notifications.mark_all_read, name="read_all_notifications"),
    path("assignments/<uuid:task_id>/inspection/<uuid:attempt_id>/visit/", inspections.review, name="visit"),
    path("assignments/<uuid:task_id>/inspection/<uuid:attempt_id>/result/", inspections.review,
         {"verdict": True}, name="verdict"),
    path("assignments/proofs/<uuid:attempt_id>/control/", proofs.photo, {"control": True}, name="control_photo"),
    path("assignments/<uuid:task_id>/items/<uuid:item_id>/proof/", proofs.submit, name="submit_proof"),
    path("assignments/proofs/<uuid:attempt_id>/photo/", proofs.photo, name="proof_photo"),
    path("assignments/", assignments.listing, name="assignments"),
    path("assignments/export/", assignments.listing_export, name="assignments_export"),
    path("assignments/new/", assignments.create, name="assign"),
    path("assignments/reserve/<uuid:report_id>/", assignments.reserve, name="reserve_report"),
    path("assignments/<uuid:task_id>/", assignments.detail, name="assignment"),
    path("assignments/<uuid:task_id>/export/", assignments.detail_export, name="assignment_export"),
    path("assignments/<uuid:task_id>/start/", assignments.start, name="start"),
    path("assignments/<uuid:task_id>/release/", assignments.release, name="release"),
    path("assignments/<uuid:task_id>/dates/", assignments.change_dates, name="change_dates"),
    path("assignments/<uuid:task_id>/dates/decide/", assignments.decide_dates, name="decide_dates"),
    path("contracts/", contracts.index, name="contracts"),
    path("contracts/new/", contracts.edit_contract, name="contract_create"),
    path("contracts/<uuid:contract_id>/edit/", contracts.edit_contract, name="contract_edit"),
    path("contractors/new/", contracts.edit_contractor, name="contractor_create"),
    path("contractors/<uuid:contractor_id>/edit/", contracts.edit_contractor, name="contractor_edit"),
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
