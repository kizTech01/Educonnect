import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0066_aidataegressapproval"),
    ]

    operations = [
        migrations.AddField(
            model_name="department",
            name="duration_years",
            field=models.PositiveSmallIntegerField(
                default=4,
                help_text="Used when a student is not assigned to a programme.",
                validators=[django.core.validators.MinValueValidator(1)],
            ),
        ),
        migrations.AlterField(
            model_name="programme",
            name="duration_years",
            field=models.PositiveSmallIntegerField(
                default=4,
                help_text="Programme length used to determine the final-year project level.",
                validators=[django.core.validators.MinValueValidator(1)],
            ),
        ),
    ]
