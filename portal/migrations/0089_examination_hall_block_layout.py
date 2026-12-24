from django.db import migrations, models
import django.db.models.deletion


def prepare_legacy_layout(apps, schema_editor):
    Block = apps.get_model("portal", "ExaminationSeatingBlock")
    Seat = apps.get_model("portal", "ExaminationSeat")
    Allocation = apps.get_model("portal", "StudentExamAllocation")
    database = schema_editor.connection.alias

    for block in Block.objects.using(database).select_related("row").iterator():
        block.hall_id = block.row.hall_id
        block.save(update_fields=["hall"])
        Seat.objects.using(database).filter(block_id=block.pk).update(row_number=block.row.row_number)

    allocations = Allocation.objects.using(database).filter(seat__isnull=False).select_related(
        "seat__block__row",
    )
    for allocation in allocations.iterator():
        seat = allocation.seat
        snapshot = dict(allocation.position_snapshot or {})
        snapshot.setdefault("block", seat.block.name)
        snapshot.setdefault("row", seat.block.row.row_number)
        snapshot.setdefault("column", seat.column_number)
        snapshot.setdefault("x", seat.block.horizontal_offset + seat.column_number)
        snapshot.setdefault("seat_number", seat.seat_number)
        if snapshot != allocation.position_snapshot:
            Allocation.objects.using(database).filter(pk=allocation.pk).update(position_snapshot=snapshot)


def consolidate_legacy_blocks(apps, schema_editor):
    Block = apps.get_model("portal", "ExaminationSeatingBlock")
    Seat = apps.get_model("portal", "ExaminationSeat")
    database = schema_editor.connection.alias
    blocks = list(Block.objects.using(database).select_related("row").order_by(
        "row__hall_id", "row__display_order", "row__row_number", "display_order", "pk",
    ))
    grouped = {}
    minimum_offsets = {}
    used_names = {}
    for block in blocks:
        grouped.setdefault((block.row.hall_id, block.name), []).append(block)
        minimum_offsets[block.row.hall_id] = min(
            minimum_offsets.get(block.row.hall_id, block.horizontal_offset), block.horizontal_offset,
        )
        used_names.setdefault(block.row.hall_id, set()).add(block.name.casefold())

    for (hall_id, _name), row_blocks in grouped.items():
        primary = row_blocks[0]
        base_offset = min(block.horizontal_offset for block in row_blocks)
        row_count = max(block.row.row_number for block in row_blocks)
        column_count = 1
        primary.hall_id = hall_id
        primary.horizontal_offset = base_offset - minimum_offsets[hall_id]
        primary.row_count = row_count
        primary.is_active = True
        for block in row_blocks:
            for seat in Seat.objects.using(database).filter(block_id=block.pk).iterator():
                seat.column_number += block.horizontal_offset - base_offset
                seat.block_id = primary.pk
                seat.save(update_fields=["block", "column_number"])
                column_count = max(column_count, seat.column_number)
            if block.pk != primary.pk:
                suffix = f" [legacy {block.pk}]"
                archived_name = f"{block.name[:60 - len(suffix)]}{suffix}"
                counter = 1
                while archived_name.casefold() in used_names[hall_id]:
                    suffix = f" [legacy {block.pk}-{counter}]"
                    archived_name = f"{block.name[:60 - len(suffix)]}{suffix}"
                    counter += 1
                used_names[hall_id].add(archived_name.casefold())
                block.name = archived_name
                block.hall_id = hall_id
                block.horizontal_offset -= minimum_offsets[hall_id]
                block.is_active = False
                block.save(update_fields=["name", "hall", "horizontal_offset", "is_active"])
        primary.column_count = column_count
        primary.save(update_fields=["hall", "horizontal_offset", "row_count", "column_count", "is_active"])

    halls = Block.objects.using(database).values_list("hall_id", flat=True).distinct()
    for hall_id in halls:
        seats = list(Seat.objects.using(database).filter(hall_id=hall_id).order_by(
            "block__display_order", "row_number", "column_number", "pk",
        ))
        existing_numbers = {seat.seat_number.casefold() for seat in seats}
        temporary_numbers = set()
        for seat in seats:
            temporary_number = f"~{seat.pk:x}"
            counter = 1
            while temporary_number.casefold() in existing_numbers or temporary_number.casefold() in temporary_numbers:
                suffix = f"-{counter:x}"
                temporary_number = f"~{seat.pk:x}"[:20 - len(suffix)] + suffix
                counter += 1
            temporary_numbers.add(temporary_number.casefold())
            seat.seat_number = temporary_number
            seat.save(update_fields=["seat_number"])

        sequence = 0
        for seat in seats:
            if seat.is_active and seat.block.is_active:
                sequence += 1
                seat.seat_number = f"{sequence:05d}"
            else:
                seat.seat_number = f"X{seat.pk}"
            seat.save(update_fields=["seat_number"])


class Migration(migrations.Migration):
    dependencies = [
        ("portal", "0088_examination_course_grouping"),
    ]

    operations = [
        migrations.AddField(
            model_name="examinationseatingblock",
            name="hall",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name="blocks", to="portal.examinationhall"),
        ),
        migrations.AddField(
            model_name="examinationseatingblock",
            name="row_count",
            field=models.PositiveSmallIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="examinationseatingblock",
            name="column_count",
            field=models.PositiveSmallIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="examinationseatingblock",
            name="is_active",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="examinationseat",
            name="row_number",
            field=models.PositiveSmallIntegerField(default=1),
        ),
        migrations.RunPython(prepare_legacy_layout, migrations.RunPython.noop),
        migrations.RemoveConstraint(
            model_name="examinationseat",
            name="unique_exam_seat_position_in_block",
        ),
        migrations.RunPython(consolidate_legacy_blocks, migrations.RunPython.noop),
        migrations.RemoveConstraint(
            model_name="examinationseatingblock",
            name="unique_exam_row_block_name",
        ),
        migrations.RemoveField(
            model_name="examinationseatingblock",
            name="row",
        ),
        migrations.AlterField(
            model_name="examinationseatingblock",
            name="hall",
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="blocks", to="portal.examinationhall"),
        ),
        migrations.AlterField(
            model_name="examinationseatingblock",
            name="horizontal_offset",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AlterModelOptions(
            name="examinationseatingblock",
            options={"ordering": ["display_order", "pk"]},
        ),
        migrations.AlterModelOptions(
            name="examinationseat",
            options={"ordering": ["block__display_order", "row_number", "column_number"]},
        ),
        migrations.AddConstraint(
            model_name="examinationseatingblock",
            constraint=models.UniqueConstraint(fields=("hall", "name"), name="unique_exam_hall_block_name"),
        ),
        migrations.AddConstraint(
            model_name="examinationseat",
            constraint=models.UniqueConstraint(fields=("block", "row_number", "column_number"), name="unique_exam_seat_position_in_block"),
        ),
    ]
