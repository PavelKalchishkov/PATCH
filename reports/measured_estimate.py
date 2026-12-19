from decimal import Decimal

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from accounts.mixins import role_required
from registry import patch_cost
from registry.estimates import REVIEWERS
from registry.models import PriceBook, RoadReport


class CommaDecimalField(forms.DecimalField):
    widget = forms.TextInput(attrs={"inputmode": "decimal"})

    def to_python(self, value):
        if isinstance(value, str):
            value = value.strip().replace(",", ".")
        return super().to_python(value)


class PatchForm(forms.Form):
    area = CommaDecimalField(label=_("Repair area (m²)"), min_value=Decimal("0.001"), max_digits=7, decimal_places=3)
    thickness = CommaDecimalField(label=_("Layer thickness (cm)"), min_value=Decimal("0.01"), max_digits=5, decimal_places=2)
    density = CommaDecimalField(label=_("Asphalt density (t/m³)"), initial="2.4", min_value=Decimal("0.001"),
                                max_digits=4, decimal_places=3)
    hours = CommaDecimalField(label=_("Placement labor (hours, excluding rolling)"), min_value=Decimal("0.001"),
                              max_digits=8, decimal_places=3)
    labor_rate = CommaDecimalField(label=_("Placement labor rate (EUR/hour excl. VAT)"), min_value=Decimal("0.01"),
                                   max_digits=8, decimal_places=2)

    def __init__(self, *args, custom=None, **kwargs):
        super().__init__(*args, **kwargs)
        if custom is not None:
            # A custom price covers materials and labour, so only the area matters.
            for name in ("thickness", "density", "hours", "labor_rate"):
                del self.fields[name]


@role_required(*REVIEWERS)
@never_cache
@require_http_methods(["GET", "POST"])
def measured_estimate(request, report_id):
    if not request.user.can_moderate:
        raise PermissionDenied
    report = get_object_or_404(RoadReport.objects.select_related("catalog"), pk=report_id)
    if (report.catalog.damage_code != "POTHOLE" or report.source_report_id or report.damagedetection_set.exists()
            or not (report.awaiting_review or report.status == "verified")):
        messages.info(request, _("This report already has an analysis or is closed."))
        return redirect("reports:registry_detail", report_id=report_id)
    custom = report.catalog.custom_price
    form = PatchForm(request.POST if request.method == "POST" else None, custom=custom)
    book = PriceBook.objects.order_by("-pk").first()
    context = {"report": report, "form": form, "book": book, "custom": custom}
    if request.method == "POST" and form.is_valid():
        inputs = form.cleaned_data
        try:
            lines = patch_cost.calculate(book, inputs, custom)
            payload = [str(report_id), str(request.user.pk), book.sha256 if custom is None else "custom", [str(v) for v in inputs.values()],
                       [[line.name, str(line.quantity), str(line.rate)] for line in lines]]
            token = signing.Signer(salt="measured-asphalt-v1").sign_object(payload)
            if request.POST.get("action") == "confirm":
                if constant_time_compare(token, request.POST.get("preview", "")):
                    patch_cost.confirm(request.user.pk, report_id, book, inputs, lines, custom)
                    return redirect("reports:registry_detail", report_id=report_id)
                messages.info(request, _("The estimate changed. Review the new amounts before confirming."))
            context.update(lines=lines, total=sum(line.amount for line in lines), preview=token)
        except ValueError as error:
            form.add_error(None, str(error))
    return render(request, "reports/measured_estimate.html", context, status=400 if form.errors else 200)
