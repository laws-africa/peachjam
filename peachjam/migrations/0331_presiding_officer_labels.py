from django.db import migrations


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
    ]
