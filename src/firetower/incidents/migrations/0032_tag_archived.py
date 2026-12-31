from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("incidents", "0031_add_data_loss_impact_type_tag"),
    ]

    operations = [
        migrations.AddField(
            model_name="tag",
            name="archived",
            field=models.BooleanField(
                default=False,
                help_text="Archived tags stay on existing incidents but can't be added to new ones.",
            ),
        ),
    ]
