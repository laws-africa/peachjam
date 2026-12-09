from django.db import migrations, models

DIRECTION_LABELS = {
    "leave-to-appeal-granted": (
        "Granted leave to appeal from",
        "Leave to appeal granted by",
    ),
    "leave-to-appeal-refused": (
        "Refused leave to appeal from",
        "Leave to appeal refused by",
    ),
    "appeal-dismissed": ("Dismissed the appeal from", "Appeal dismissed by"),
    "set-aside-on-appeal": (
        "Set aside the judgment in",
        "Set aside on appeal by",
    ),
    "partly-set-aside-on-appeal": (
        "Partly set aside the judgment in",
        "Partly set aside on appeal by",
    ),
    "varied-on-appeal": ("Varied the order in", "Varied on appeal by"),
    "set-aside-and-remitted": (
        "Set aside and remitted the matter in",
        "Set aside and remitted by",
    ),
    "remitted": ("Remitted the matter in", "Remitted by"),
    "confirmed": ("Confirmed the order in", "Confirmed by"),
    "not-confirmed": ("Declined to confirm the order in", "Not confirmed by"),
    "rescinded": ("Rescinded the order in", "Rescinded by"),
    "rescission-refused": (
        "Refused to rescind the order in",
        "Rescission refused by",
    ),
    "mixed": (
        "Reached a mixed outcome in relation to",
        "Mixed outcome in later proceedings before",
    ),
}


def add_direction_labels(apps, schema_editor):
    Outcome = apps.get_model("peachjam", "CaseHistoryOutcome")
    for code, (later_label, earlier_label) in DIRECTION_LABELS.items():
        Outcome.objects.filter(code=code).update(
            later_judgment_label=later_label,
            earlier_judgment_label=earlier_label,
        )


class Migration(migrations.Migration):
    dependencies = [
        ("peachjam", "0331_casehistoryoutcome_casehistory_case_history_outcome")
    ]

    operations = [
        migrations.AddField(
            model_name="casehistoryoutcome",
            name="later_judgment_label",
            field=models.CharField(
                default="", max_length=1024, verbose_name="later judgment label"
            ),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="casehistoryoutcome",
            name="earlier_judgment_label",
            field=models.CharField(
                default="", max_length=1024, verbose_name="earlier judgment label"
            ),
            preserve_default=False,
        ),
        migrations.RunPython(add_direction_labels, migrations.RunPython.noop),
    ]
