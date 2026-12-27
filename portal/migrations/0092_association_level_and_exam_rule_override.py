from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0091_examination_block_grid_layout"),
    ]

    operations = [
        migrations.AddField(
            model_name="departmentalassociation",
            name="student_level",
            field=models.CharField(
                blank=True,
                choices=[("", "All levels"), ("100", "100"), ("200", "200"), ("300", "300"), ("400", "400"), ("500", "500")],
                default="",
                help_text="Leave blank to require this association from every level.",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="examinationseatingrules",
            name="overrides_scoped_rules",
            field=models.BooleanField(
                default=False,
                help_text="An explicitly saved all-halls rule takes precedence over hall-specific rules.",
            ),
        ),
    ]
