from django import forms
from django.contrib import admin
from django.contrib.gis import admin as gis_admin

from registry.catalog import CATEGORY_NAMES
from registry.models import (
    Contract,
    ContractCategory,
    Contractor,
    DamageCatalog,
    GeodataVersion,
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
    list_select_related = ("contractor",)
    search_fields = ("contract_number", "contractor__company_name")
    inlines = [ContractCategoryInline]

    def get_readonly_fields(self, request, obj=None):
        return ("contractor",) if obj is not None else ()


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
    list_select_related = ("book",)
    ordering = ("book", "number")
    search_fields = ("name", "note")


@admin.register(GeodataVersion)
class GeodataVersionAdmin(ReadOnlyAdmin):
    list_display = ("name", "source", "is_active", "source_timestamp", "imported_at", "snapshot_sha256")
    list_filter = ("is_active",)
    search_fields = ("name", "source", "snapshot_sha256")


@admin.register(Zone)
class ZoneAdmin(gis_admin.GISModelAdmin):
    list_display = ("code", "name_bg", "is_active", "is_closed", "external_id", "source_version", "created_at")
    list_filter = ("is_active", "is_closed", "source_version")
    list_select_related = ("source_version",)
    search_fields = ("code", "name_bg", "external_id")


@admin.register(Street)
class StreetAdmin(gis_admin.GISModelAdmin):
    list_display = ("street_type", "name_bg", "zone", "road_class", "is_active", "source_version")
    list_filter = ("is_active", "zone", "street_type", "source_version")
    list_select_related = ("zone", "source_version")
    search_fields = ("name_bg", "external_id")


@admin.register(RoadReport)
class RoadReportAdmin(ReadOnlyAdmin):
    list_display = ("id", "catalog", "zone", "street", "status", "is_spam", "official_priority", "created_at")
    list_filter = ("status", "is_spam", "official_priority", "zone")
    list_select_related = ("catalog", "zone", "street")
    search_fields = ("id", "citizen_description")


@admin.register(RepairTask)
class RepairTaskAdmin(ReadOnlyAdmin):
    list_display = ("task_number", "contract", "status", "deadline", "assigned_by_user", "created_at")
    list_filter = ("status",)
    list_select_related = ("contract__contractor", "assigned_by_user")
    search_fields = ("task_number", "contract__contract_number")
