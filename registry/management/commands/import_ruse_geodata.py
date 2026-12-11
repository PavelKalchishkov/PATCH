"""Import versioned Ruse zones and streets with dry-run support."""
from __future__ import annotations

from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from registry.geodata_import import GeodataImportError, import_geodata

DEFAULT_ZONES = Path(settings.BASE_DIR) / "docs/reference/ruse-zones.geojson"
DEFAULT_STREETS = Path(settings.BASE_DIR) / "docs/reference/ruse-streets.json.gz"


class Command(BaseCommand):
    help = "Validate and import Ruse city zones (GeoJSON) and street network (.json.gz) into PostGIS."

    def add_arguments(self, parser):
        parser.add_argument("--zones", type=Path, default=DEFAULT_ZONES, help="Path to zones GeoJSON")
        parser.add_argument("--streets", type=Path, default=DEFAULT_STREETS, help="Path to streets extract (.json.gz)")
        parser.add_argument("--zones-only", action="store_true", help="Import only zone polygons, skip streets")
        parser.add_argument("--dry-run", action="store_true", help="Validate and report changes without committing")
        parser.add_argument(
            "--deactivate-demo",
            action="store_true",
            help="Deactivate synthetic DEMO_RUSE zones and streets for production city data",
        )
        parser.add_argument("--name", type=str, default=None, help="Optional human-readable version label")

    def handle(self, *args, **options):
        streets_path = None if options["zones_only"] else options["streets"]
        try:
            report = import_geodata(
                options["zones"],
                streets_path,
                dry_run=options["dry_run"],
                deactivate_demo=options["deactivate_demo"],
                version_name=options["name"],
            )
        except GeodataImportError as exc:
            raise CommandError(str(exc)) from exc

        mode = "DRY RUN" if report.dry_run else "APPLIED"
        status = " (already active, 0 changes)" if report.already_active else ""
        self.stdout.write(f"[{mode}] {report.version_name} [{report.snapshot_sha256[:12]}]{status}")
        self.stdout.write(
            f"  Zones:   +{report.zones_added} added, ~{report.zones_updated} updated, "
            f"={report.zones_unchanged} unchanged, -{report.zones_deactivated} deactivated"
        )
        if streets_path is not None:
            self.stdout.write(
                f"  Streets: +{report.streets_added} added, ~{report.streets_updated} updated, "
                f"={report.streets_unchanged} unchanged, -{report.streets_deactivated} deactivated"
            )
            self.stdout.write(
                f"  Skipped segments: {report.unnamed_segments} unnamed, {report.out_of_zone_segments} outside zones"
            )
        if report.demo_deactivated:
            self.stdout.write(f"  Demo zones deactivated: {report.demo_deactivated}")
