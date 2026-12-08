from django import forms
from django.contrib import admin
from django.contrib.gis import admin as gis_admin

from registry.catalog import CATEGORY_NAMES
from registry.models import (
    Contract,
    ContractCategory,
    Contractor,
    DamageCatalog,
    PriceBook,
    PriceEntry,
    RepairTask,
    RoadReport,
    Street,
    Zone,
)


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ContractCategoryForm(forms.ModelForm):
    category = forms.ChoiceField(choices=list(CATEGORY_NAMES.items()))

    class Meta:
        model = ContractCategory
        fields = ("category",)


class ContractCategoryInline(admin.TabularInline):
    model = ContractCategory
    form = ContractCategoryForm
    extra = 1


@admin.register(Contractor)
class ContractorAdmin(admin.ModelAdmin):
    list_display = ("company_name", "eik_bulstat", "contact_person", "contact_phone", "is_active")
    list_filter = ("is_active",)
    search_fields = ("company_name", "eik_bulstat", "contact_person", "contact_email")


@admin.register(Contract)
class ContractAdmin(admin.ModelAdmin):
    list_display = ("contract_number", "contractor", "valid_from", "valid_until", "is_active")
    list_filter = ("is_active", "valid_until")
    search_fields = ("contract_number", "contractor__company_name")
    inlines = [ContractCategoryInline]


class DamageCatalogAdminForm(forms.ModelForm):
    category = forms.ChoiceField(choices=list(CATEGORY_NAMES.items()))

    class Meta:
        model = DamageCatalog
        fields = "__all__"


@admin.register(DamageCatalog)
class DamageCatalogAdmin(admin.ModelAdmin):
    form = DamageCatalogAdminForm
    list_display = ("damage_code", "name_bg", "category", "unit_of_measure", "base_price_per_unit", "custom_price")
    list_filter = ("category",)
    search_fields = ("damage_code", "name_bg")


@admin.register(PriceBook)
class PriceBookAdmin(ReadOnlyAdmin):
    list_display = ("filename", "currency", "imported_at", "sha256")


@admin.register(PriceEntry)
class PriceEntryAdmin(ReadOnlyAdmin):
    list_display = ("number", "book", "category", "name", "unit", "low", "rate", "high", "source")
    list_filter = ("book", "category", "source")
    ordering = ("book", "number")
    search_fields = ("name", "note")


@admin.register(Zone)
class ZoneAdmin(gis_admin.GISModelAdmin):
    list_display = ("code", "name_bg", "is_closed", "created_at")
    list_filter = ("is_closed",)
    search_fields = ("code", "name_bg")


@admin.register(Street)
class StreetAdmin(gis_admin.GISModelAdmin):
    list_display = ("street_type", "name_bg", "zone", "road_class")
    list_filter = ("zone", "street_type")
    search_fields = ("name_bg",)


@admin.register(RoadReport)
class RoadReportAdmin(ReadOnlyAdmin):
    list_display = ("id", "catalog", "zone", "street", "status", "official_priority", "created_at")
    list_filter = ("status", "official_priority", "zone")
    search_fields = ("id", "citizen_description")


@admin.register(RepairTask)
class RepairTaskAdmin(ReadOnlyAdmin):
    list_display = ("task_number", "contract", "status", "deadline", "assigned_by_user", "created_at")
    list_filter = ("status",)
    search_fields = ("task_number", "contract__contract_number")
