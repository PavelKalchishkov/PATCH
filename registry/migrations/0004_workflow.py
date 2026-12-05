from pathlib import Path

from django.db import migrations

SQL = Path(__file__).with_name("sql")


class Migration(migrations.Migration):
    dependencies = [("registry", "0003_domain")]
    operations = [
        migrations.RunSQL((SQL / "0004_up.sql").read_text(encoding="utf-8"),
                          (SQL / "0004_down.sql").read_text(encoding="utf-8"))
    ]
