from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("peachjam", "0330_judgment_court_covering_index"),
    ]

    operations = [
        migrations.AddField(
            model_name="judgeperson",
            name="designation",
            field=models.CharField(
                blank=True,
                choices=[
                    ("judge", "Judge"),
                    ("regional_magistrate", "Regional Magistrate"),
                    ("presiding_member", "Presiding Member"),
                ],
                max_length=32,
                verbose_name="official designation",
            ),
        ),
    ]
