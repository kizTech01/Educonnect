from django.db import migrations, models
from django.db.models import F


def backfill_seat_count(apps, schema_editor):
    Block = apps.get_model("portal", "ExaminationSeatingBlock")
    Block.objects.using(schema_editor.connection.alias).update(
        seat_count=F("row_count") * F("column_count"),
    )


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0089_examination_hall_block_layout"),
    ]

    operations = [
        migrations.AddField(
            model_name="examinationseatingblock",
            name="seat_count",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.RunPython(backfill_seat_count, migrations.RunPython.noop),
    ]
