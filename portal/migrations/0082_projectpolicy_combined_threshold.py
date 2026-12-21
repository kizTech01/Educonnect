from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0081_project_supervisors_and_combined_screening"),
    ]

    operations = [
        migrations.AddField(
            model_name="projectpolicy",
            name="combined_threshold",
            field=models.DecimalField(
                decimal_places=2,
                default=Decimal("20.00"),
                max_digits=5,
                validators=[MinValueValidator(Decimal("0.00")), MaxValueValidator(Decimal("100.00"))],
            ),
        ),
    ]
