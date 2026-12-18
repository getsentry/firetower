from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

US2_TAG_NAME = "us2"
AFFECTED_REGION = "AFFECTED_REGION"


def archive_us2(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Tag = apps.get_model("incidents", "Tag")
    Tag.objects.filter(name__iexact=US2_TAG_NAME, type=AFFECTED_REGION).update(
        archived=True
    )


def unarchive_us2(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    Tag = apps.get_model("incidents", "Tag")
    Tag.objects.filter(name__iexact=US2_TAG_NAME, type=AFFECTED_REGION).update(
        archived=False
    )


class Migration(migrations.Migration):
    dependencies = [
        ("incidents", "0032_tag_archived"),
    ]

    operations = [
        migrations.RunPython(archive_us2, unarchive_us2),
    ]
