from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("peachjam", "0331_judgeperson_designation"),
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
        migrations.RemoveField(model_name="judgeperson", name="designation"),
        migrations.AddField(
            model_name="bench",
            name="officer_role",
            field=models.CharField(
                blank=True,
                choices=[
                    ("judge", "Judge"),
                    ("regional_magistrate", "Regional Magistrate"),
                    ("presiding_member", "Presiding Member"),
                ],
                max_length=32,
                verbose_name="officer role",
            ),
        ),
    ]
