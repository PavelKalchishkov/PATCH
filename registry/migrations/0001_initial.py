import uuid

import django.contrib.postgres.functions
import django.db.models.functions.datetime
from django.contrib.gis.db import models
from django.db import migrations
from django.db.models.functions import Now


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(
            name='Contractor',
            fields=[
                ('id', models.UUIDField(db_default=django.contrib.postgres.functions.RandomUUID(), default=uuid.uuid4, primary_key=True, serialize=False)),
                ('company_name', models.CharField(max_length=200)),
                ('eik_bulstat', models.CharField(blank=True, max_length=20, null=True, unique=True)),
                ('contact_person', models.CharField(blank=True, max_length=150, null=True)),
                ('contact_phone', models.CharField(blank=True, max_length=30, null=True)),
                ('contact_email', models.EmailField(blank=True, max_length=254, null=True)),
                ('is_active', models.BooleanField(db_default=True)),
                ('created_at', models.DateTimeField(db_default=django.db.models.functions.datetime.Now())),
            ],
            options={
                'db_table': 'contractors',
            },
        ),
        migrations.CreateModel(
            name="CityDistrict",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField(max_length=30, unique=True)),
                ("name_bg", models.CharField(max_length=100, unique=True)),
                ("boundary_geom", models.MultiPolygonField(srid=4326)),
                ("center_geom", models.PointField(srid=4326, null=True, blank=True)),
                ("created_at", models.DateTimeField(db_default=Now())),
            ],
            options={"db_table": "city_districts"},
        ),
        migrations.CreateModel(
            name="Street",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("district", models.ForeignKey(to="registry.citydistrict", on_delete=models.PROTECT)),
                ("street_type", models.CharField(max_length=20, db_default="ул.")),
                ("name_bg", models.CharField(max_length=150)),
                ("road_class", models.CharField(max_length=50, null=True, blank=True)),
                ("line_geom", models.MultiLineStringField(srid=4326, null=True, blank=True)),
                ("created_at", models.DateTimeField(db_default=Now())),
            ],
            options={
                "db_table": "streets",
                "constraints": [
                    models.UniqueConstraint(
                        fields=["district", "street_type", "name_bg"],
                        name="street_unique_per_district",
                    )
                ],
            },
        ),
    ]
