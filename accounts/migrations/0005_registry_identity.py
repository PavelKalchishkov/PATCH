from django.db import migrations, models
from django.db.models.functions import Lower
from registry.fields import EnumField


ROLES = [
    ("citizen", "Citizen"), ("municipal_official", "Inspector"),
    ("admin", "Administrator"), ("contractor", "Contractor"),
]


def link_accounts(apps, schema_editor):
    alias = schema_editor.connection.alias
    users = apps.get_model("accounts", "User").objects.using(alias)
    firms = apps.get_model("registry", "Contractor").objects.using(alias)
    users.filter(role="inspector").update(role="municipal_official")
    users.filter(requested_role="inspector").update(requested_role="municipal_official")
    for user in users.filter(role="contractor").select_related("contractor_profile"):
        profile = getattr(user, "contractor_profile", None)
        firm = firms.create(company_name=profile.company_name if profile else user.full_name)
        users.filter(pk=user.pk).update(contractor_id=firm.pk)


def restore_accounts(apps, schema_editor):
    alias = schema_editor.connection.alias
    users = apps.get_model("accounts", "User").objects.using(alias)
    profiles = apps.get_model("accounts", "ContractorProfile").objects.using(alias)
    for user in users.filter(contractor__isnull=False).select_related("contractor"):
        profiles.update_or_create(user_id=user.pk, defaults={"company_name": user.contractor.company_name})
    for profile in profiles.filter(company_name__isnull=True).select_related("user"):
        profiles.filter(pk=profile.pk).update(company_name=profile.user.full_name)
    users.filter(role="municipal_official").update(role="inspector")
    users.filter(requested_role="municipal_official").update(requested_role="inspector")
    schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


class Migration(migrations.Migration):
    dependencies = [("accounts", "0004_email_verified"), ("registry", "0002_types")]
    operations = [
        migrations.AddField("user", "contractor", models.ForeignKey(
            to="registry.contractor", on_delete=models.PROTECT, null=True, blank=True)),
        # On reversal, re-add the column as nullable, restore names, then require a value.
        migrations.AlterField("contractorprofile", "company_name", models.CharField(max_length=200, null=True)),
        migrations.RunPython(link_accounts, restore_accounts),
        migrations.RunSQL(
            "SET CONSTRAINTS ALL IMMEDIATE; ALTER TABLE users ALTER COLUMN role TYPE user_role USING role::user_role",
            "ALTER TABLE users ALTER COLUMN role TYPE varchar(20) USING role::text",
            state_operations=[migrations.AlterField("user", "role", EnumField(
                "user_role", max_length=20, choices=ROLES, default="citizen"))],
        ),
        migrations.AlterField("user", "requested_role", models.CharField(max_length=20, choices=ROLES, blank=True)),
        migrations.RemoveField("contractorprofile", "company_name"),
        migrations.AddConstraint("user", models.UniqueConstraint(Lower("email"), name="users_email_casefold")),
        migrations.AddConstraint("user", models.CheckConstraint(
            condition=(models.Q(role="contractor", contractor__isnull=False)
                       | (~models.Q(role="contractor") & models.Q(contractor__isnull=True))),
            name="contractor_profile_link")),
    ]
