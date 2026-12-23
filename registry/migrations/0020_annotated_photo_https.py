from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0019_geodata_versioning"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="roadreport",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(("annotated_image_url__isnull", True))
                    | models.Q(("annotated_image_url", ""))
                    | models.Q(("annotated_image_url__regex", r"^https://[^/\s]+"))
                ),
                name="report_annotated_photo_https",
            ),
        ),
    ]
