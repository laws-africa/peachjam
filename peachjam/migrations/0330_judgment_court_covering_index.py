from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("peachjam", "0329_clear_gazette_source_urls"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="judgment",
            index=models.Index(
                fields=["court"],
                include=["coredocument_ptr"],
                name="peachjam_judgment_court_doc_ix",
            ),
        ),
    ]
