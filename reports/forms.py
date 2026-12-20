import math
import time

from django import forms
from django.utils.translation import gettext_lazy as _

from django.contrib.gis.geos import Point
from registry.geography import nearby_streets
from registry.models import Zone, DamageCatalog, PRIORITY_LABELS, REPORT_STATUS_LABELS
from reports.photo_quality import validate_photo


# A report must be sent soon after its photo is taken on the report page; the clock
# allowance covers phones whose time is slightly off.
MAX_PHOTO_AGE_SECONDS = 15 * 60
CLOCK_SKEW_SECONDS = 5 * 60
MAX_LOCATION_ACCURACY_M = 10_000


class DuplicateConfirmationForm(forms.Form):
    parent = forms.UUIDField()
    reason = forms.CharField(max_length=2000)


class RegistryReviewForm(forms.Form):
    status = forms.ChoiceField(label=_("New status"), required=False)
    priority = forms.ChoiceField(label=_("Priority"), required=False)
    is_spam = forms.BooleanField(label=_("Mark as spam (counts toward reporting ban)"), required=False)
    reason = forms.CharField(label=_("Reason"), max_length=2000, widget=forms.Textarea(attrs={"rows": 2}))

    def __init__(self, *args, report, user, **kwargs):
        super().__init__(*args, **kwargs)
        statuses = ("verified", "pending_manual_review", "rejected") if report.awaiting_review else ()
        self.fields["status"].choices = [("", "—")] + [
            (key, REPORT_STATUS_LABELS[key]) for key in statuses if key != report.status
        ]
        priorities = PRIORITY_LABELS if user.is_inspector and report.status not in {
            "rejected", "merged_duplicate", "repaired"
        } else {}
        self.fields["priority"].choices = [("", "—")] + [
            (key, label) for key, label in priorities.items() if key != report.official_priority
        ]
        for field in ("status", "priority"):
            if len(self.fields[field].choices) == 1:
                self.fields[field].widget = forms.HiddenInput()
        if len(self.fields["status"].choices) == 1:
            self.fields["is_spam"].widget = forms.HiddenInput()

    def clean(self):
        data = super().clean()
        if data.get("is_spam") and data.get("status") != "rejected":
            self.add_error("is_spam", _("Select Rejected status to mark a report as spam."))
        if not self.errors and not (data.get("status") or data.get("priority")):
            raise forms.ValidationError(_("Select a status or priority."))
        return data


class CameraCaptureMixin:
    """Validation shared by everything sent from the camera page: a fresh photo with a location."""

    LOCATION_FIELDS = ("latitude", "longitude", "location_accuracy")

    def _setup_capture_messages(self, photo_field):
        self.fields[photo_field].required = True
        self.fields[photo_field].error_messages["required"] = _("Take a photo of the damage with the camera.")
        self.fields[photo_field].error_messages["invalid_image"] = _("The photo couldn't be read. Please take it again.")
        location_missing = _("Your location wasn't captured. Allow location access and take the photo again.")
        for name in self.LOCATION_FIELDS:
            self.fields[name].error_messages["required"] = location_missing
            self.fields[name].error_messages["invalid"] = location_missing
        self.fields["location_accuracy"].error_messages["min_value"] = location_missing
        self.fields["location_accuracy"].error_messages["max_value"] = location_missing
        photo_time = _("Take the photo with the camera on this page, then send the report.")
        self.fields["captured_at"].error_messages["required"] = photo_time
        self.fields["captured_at"].error_messages["invalid"] = photo_time

    def clean_location_accuracy(self):
        accuracy = self.cleaned_data["location_accuracy"]
        if not math.isfinite(accuracy):
            raise forms.ValidationError(
                _("Your location wasn't captured. Allow location access and take the photo again.")
            )
        return accuracy

    def clean_captured_at(self):
        captured_ms = self.cleaned_data["captured_at"]
        age = time.time() - captured_ms / 1000
        if age > MAX_PHOTO_AGE_SECONDS or age < -CLOCK_SKEW_SECONDS:
            raise forms.ValidationError(
                _("The photo is too old. Take a new photo and send the report right away.")
            )
        return captured_ms


def _location_fields():
    return {
        "latitude": forms.DecimalField(max_digits=10, decimal_places=7, min_value=-90, max_value=90, widget=forms.HiddenInput(), localize=False),
        "longitude": forms.DecimalField(max_digits=10, decimal_places=7, min_value=-180, max_value=180, widget=forms.HiddenInput(), localize=False),
        # Filled in by the camera page at the moment the photo is taken.
        "location_accuracy": forms.FloatField(
            widget=forms.HiddenInput(), min_value=0, max_value=MAX_LOCATION_ACCURACY_M, localize=False
        ),
        "captured_at": forms.IntegerField(widget=forms.HiddenInput(), localize=False),
    }


class ReportSubmitForm(CameraCaptureMixin, forms.Form):
    catalog = forms.ModelChoiceField(queryset=DamageCatalog.objects.order_by("name_bg"), empty_label="—")
    zone = forms.IntegerField(required=False, min_value=1)
    street = forms.IntegerField(required=False, min_value=1)
    description = forms.CharField(required=False, max_length=2000, widget=forms.Textarea(attrs={"rows": 2}))
    original_image = forms.ImageField(validators=[validate_photo])
    latitude = _location_fields()["latitude"]
    longitude = _location_fields()["longitude"]
    location_accuracy = _location_fields()["location_accuracy"]
    captured_at = _location_fields()["captured_at"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._setup_capture_messages("original_image")

    def clean(self):
        data = super().clean()
        if "latitude" in data and "longitude" in data:
            point = Point(float(data["longitude"]), float(data["latitude"]), srid=4326)
            covering = dict(Zone.objects.filter(is_active=True, boundary_geom__covers=point).values_list("pk", "is_closed"))
            zones = [pk for pk, closed in covering.items() if not closed]
            if not covering:
                # Outside every zone: accepted, without a zone or street. The page warns first.
                data["zone"] = data["street"] = None
            elif not zones:
                self.add_error("zone", _("This zone is closed for new reports."))
            elif data.get("zone") is not None and data["zone"] not in zones:
                self.add_error("zone", _("Choose a zone covering this location."))
            elif len(zones) > 1 and not data.get("zone"):
                self.add_error("zone", _("Choose a zone covering this location."))
            elif "street" not in self.errors and "zone" not in self.errors:
                zone = data.get("zone") or zones[0]
                candidates = list(nearby_streets(point, [zone]).values_list("pk", flat=True))
                if data.get("street") is not None and data["street"] not in candidates:
                    self.add_error("street", _("Choose a nearby street in the selected zone."))
                elif len(candidates) > 1 and not data.get("street"):
                    self.add_error("street", _("Choose the street where the damage is located."))
                else:
                    data["zone"] = zone
                    if len(candidates) == 1:
                        data["street"] = candidates[0]
            data["point"] = point
        return data


class ConfirmationForm(CameraCaptureMixin, forms.Form):
    """A citizen's photo added to an existing report instead of a duplicate one."""

    photo = forms.ImageField()
    latitude = _location_fields()["latitude"]
    longitude = _location_fields()["longitude"]
    location_accuracy = _location_fields()["location_accuracy"]
    captured_at = _location_fields()["captured_at"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._setup_capture_messages("photo")
        self.fields["photo"].validators.append(validate_photo)
