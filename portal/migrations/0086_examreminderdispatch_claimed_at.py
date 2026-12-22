from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0085_remove_examinationseatingrules_unique_exam_rules_scope_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="examreminderdispatch",
            name="claimed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
