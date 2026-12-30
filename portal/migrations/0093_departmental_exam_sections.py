from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0092_association_level_and_exam_rule_override"),
    ]

    operations = [
        migrations.AddField(
            model_name="examinationperiod",
            name="department",
            field=models.ForeignKey(
                blank=True,
                help_text="Department that owns this section. Null is retained for legacy institution-wide timetables.",
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="examination_periods",
                to="portal.department",
            ),
        ),
        migrations.AddField(
            model_name="examinationperiod",
            name="section_name",
            field=models.CharField(default="Section 1", max_length=80),
        ),
        migrations.RemoveConstraint(
            model_name="examinationperiod",
            name="unique_exam_period_per_session",
        ),
        migrations.AddConstraint(
            model_name="examinationperiod",
            constraint=models.UniqueConstraint(
                fields=("institution", "department", "academic_session", "exam_date", "starts_at", "ends_at"),
                name="unique_exam_period_per_department_session",
            ),
        ),
        migrations.AddIndex(
            model_name="examinationperiod",
            index=models.Index(fields=["institution", "department", "exam_date"], name="portal_exam_institu_8281c6_idx"),
        ),
    ]
