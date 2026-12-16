from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("incidents", "0031_add_data_loss_impact_type_tag"),
    ]

    operations = [
        migrations.AddField(
            model_name="incident",
            name="postmortem_reminder_anchor",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="incident",
            name="postmortem_reminder_days_sent",
            field=models.PositiveSmallIntegerField(db_default=0, default=0),
        ),
    ]
