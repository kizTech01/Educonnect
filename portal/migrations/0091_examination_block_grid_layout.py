from django.db import migrations, models


def backfill_block_grid_positions(apps, schema_editor):
    Block = apps.get_model("portal", "ExaminationSeatingBlock")
    database = schema_editor.connection.alias
    next_positions = {}
    blocks = Block.objects.using(database).order_by("hall_id", "display_order", "pk")
    for block in blocks.iterator():
        position = next_positions.get(block.hall_id, 0)
        next_positions[block.hall_id] = position + 1
        Block.objects.using(database).filter(pk=block.pk).update(
            grid_row=position // 1000 + 1,
            grid_column=position % 1000 + 1,
        )


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0090_examination_block_seat_count"),
    ]

    operations = [
        migrations.AddField(
            model_name="examinationseatingblock",
            name="vertical_offset",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="examinationseatingblock",
            name="grid_row",
            field=models.PositiveSmallIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="examinationseatingblock",
            name="grid_column",
            field=models.PositiveSmallIntegerField(default=1),
        ),
        migrations.RunPython(backfill_block_grid_positions, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="examinationseatingblock",
            constraint=models.UniqueConstraint(
                fields=("hall", "grid_row", "grid_column"),
                name="unique_exam_hall_block_grid_position",
            ),
        ),
    ]
