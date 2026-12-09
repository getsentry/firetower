from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

DATA_LOSS_TAG_NAME = "data-loss"
IMPACT_TYPE = "IMPACT_TYPE"


def add_data_loss_tag(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Tag = apps.get_model("incidents", "Tag")
    if not Tag.objects.filter(
        name__iexact=DATA_LOSS_TAG_NAME, type=IMPACT_TYPE
    ).exists():
        Tag.objects.create(name=DATA_LOSS_TAG_NAME, type=IMPACT_TYPE, approved=True)


class Migration(migrations.Migration):
    dependencies = [
        ("incidents", "0030_incident_nudges_snoozed_until"),
    ]

    operations = [
        migrations.RunPython(add_data_loss_tag, migrations.RunPython.noop),
    ]
