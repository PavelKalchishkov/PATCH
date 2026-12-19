from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0025_guard_inspection_lock_item"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="damagedetection",
            constraint=models.CheckConstraint(
                condition=models.Q(("estimated_length_m__isnull", True)) | models.Q(("estimated_length_m__gte", 0)),
                name="detection_length_nonnegative",
            ),
        ),
    ]
