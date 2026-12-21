from django import forms
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods, require_safe

from PATCH.pagination import paginate
from accounts.mixins import role_required
from accounts.models import UserRole
from registry.catalog import CATEGORY_NAMES
from registry.models import Contract, ContractCategory, Contractor


class ContractorForm(forms.ModelForm):
    class Meta:
        model = Contractor
        fields = ("company_name", "eik_bulstat", "contact_person", "contact_phone", "contact_email", "is_active")
        labels = {
            "company_name": _("Company name"),
            "eik_bulstat": _("EIK / BULSTAT"),
            "contact_person": _("Contact person"),
            "contact_phone": _("Contact phone"),
            "contact_email": _("Contact email"),
            "is_active": _("Active"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance._state.adding:
            self.initial.setdefault("is_active", True)

    def clean_eik_bulstat(self):
        value = (self.cleaned_data.get("eik_bulstat") or "").strip()
        return value or None


class ContractForm(forms.ModelForm):
    categories = forms.MultipleChoiceField(
        choices=list(CATEGORY_NAMES.items()),
        widget=forms.CheckboxSelectMultiple,
        label=_("Covered categories"),
        error_messages={"required": _("Select at least one category.")},
    )

    class Meta:
        model = Contract
        fields = ("contractor", "contract_number", "valid_from", "valid_until", "is_active")
        labels = {
            "contractor": _("Contractor"),
            "contract_number": _("Contract number"),
            "valid_from": _("Valid from"),
            "valid_until": _("Valid until"),
            "is_active": _("Active"),
        }
        widgets = {
            "valid_from": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "valid_until": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["contractor"].queryset = Contractor.objects.order_by("-is_active", "company_name")
        if self.instance._state.adding:
            self.initial.setdefault("is_active", True)
        else:
            self.fields["contractor"].disabled = True
            self.initial.setdefault(
                "categories", list(self.instance.contractcategory_set.values_list("category", flat=True))
            )

    def clean(self):
        data = super().clean()
        valid_from = data.get("valid_from")
        valid_until = data.get("valid_until")
        if valid_from and valid_until and valid_until < valid_from:
            self.add_error("valid_until", _("Valid until must be on or after valid from."))
        return data


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
@require_safe
def index(request):
    contracts = Contract.objects.select_related("contractor").prefetch_related("contractcategory_set")
    contractors = Contractor.objects.order_by("-is_active", "company_name", "pk")
    if request.GET.get("tab") == "contractors":
        page = paginate(request, contractors)
        page.object_list = contractors.filter(pk__in=page.object_list.values("pk")).annotate(user_count=Count("user"))
        context = {"tab": "contractors", "contractors": page, "contract_count": contracts.count(),
                   "contractor_count": page.paginator.count}
    else:
        page = paginate(request, contracts.order_by("-is_active", "-valid_until", "contract_number"))
        today = timezone.localdate()
        for contract in page:
            scopes = [cc.category for cc in contract.contractcategory_set.all()]
            contract.category_labels = [CATEGORY_NAMES.get(code, code) for code in sorted(scopes)]
            contract.is_expired = contract.valid_until < today
            contract.is_future = contract.valid_from > today
        context = {"tab": "contracts", "contracts": page, "contract_count": page.paginator.count,
                   "contractor_count": contractors.count()}
    return render(request, "repairs/contracts.html", context)


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
@require_http_methods(["GET", "POST"])
def edit_contract(request, contract_id=None):
    if request.method == "POST":
        contract = None
        try:
            with transaction.atomic():
                if contract_id:
                    contract = get_object_or_404(Contract.objects.select_for_update(), pk=contract_id)
                form = ContractForm(request.POST, instance=contract)
                if form.is_valid():
                    saved = form.save()
                    selected = set(form.cleaned_data["categories"])
                    existing = set(saved.contractcategory_set.values_list("category", flat=True))
                    removed = existing - selected
                    added = selected - existing
                    if removed:
                        ContractCategory.objects.filter(contract=saved, category__in=removed).delete()
                    if added:
                        ContractCategory.objects.bulk_create(
                            [ContractCategory(contract=saved, category=cat) for cat in sorted(added)],
                            ignore_conflicts=True,
                        )
                    messages.success(request, _("Contract saved."))
                    return redirect("repairs:contracts")
        except IntegrityError:
            contract = get_object_or_404(Contract, pk=contract_id) if contract_id else None
            form = ContractForm(request.POST, instance=contract)
            form.add_error("contract_number", _("A contract with this number already exists."))
    else:
        contract = get_object_or_404(Contract, pk=contract_id) if contract_id else None
        form = ContractForm(None, instance=contract)
    return render(
        request,
        "repairs/contract_form.html",
        {"form": form, "contract": contract},
        status=400 if form.errors else 200,
    )


@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN)
@require_http_methods(["GET", "POST"])
def edit_contractor(request, contractor_id=None):
    contractor = get_object_or_404(Contractor, pk=contractor_id) if contractor_id else None
    form = ContractorForm(request.POST if request.method == "POST" else None, instance=contractor)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, _("Contractor saved."))
        return redirect("repairs:contracts")
    return render(
        request,
        "repairs/contractor_form.html",
        {"form": form, "contractor": contractor},
        status=400 if form.errors else 200,
    )
