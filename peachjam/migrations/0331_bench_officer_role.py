import django.db.models.deletion
from django.db import migrations, models


def seed_officer_roles(apps, schema_editor):
    role = apps.get_model("peachjam", "PresidingOfficerRole")
    for name in ("Judge", "Regional Magistrate", "Presiding Member"):
        role.objects.using(schema_editor.connection.alias).get_or_create(name=name)


class Migration(migrations.Migration):
    dependencies = [
        ("peachjam", "0330_judgment_court_covering_index"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="judgeperson",
            options={
                "ordering": ("last_name", "first_name", "pk"),
                "verbose_name": "presiding officer",
                "verbose_name_plural": "presiding officers",
            },
        ),
        migrations.CreateModel(
            name="PresidingOfficerRole",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "name",
                    models.CharField(max_length=255, unique=True, verbose_name="name"),
                ),
                ("active", models.BooleanField(default=True, verbose_name="active")),
            ],
            options={
                "ordering": ("name",),
                "verbose_name": "presiding officer role",
                "verbose_name_plural": "presiding officer roles",
            },
        ),
        migrations.AddField(
            model_name="bench",
            name="officer_role",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="peachjam.presidingofficerrole",
                verbose_name="officer role",
            ),
        ),
        migrations.RunPython(seed_officer_roles, migrations.RunPython.noop),
    ]
