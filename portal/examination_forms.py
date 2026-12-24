"""Forms for institution examination setup and timetable review."""

import json
import os

from django import forms
from django.core.exceptions import ValidationError

from .models import (
    AcademicSession,
    ExaminationConfiguration,
    ExaminationHall,
    ExaminationSeatingRules,
    ExaminationTimetableUpload,
)


class ExaminationHallForm(forms.ModelForm):
    layout = forms.CharField(
        required=False,
        widget=forms.HiddenInput(),
    )

    class Meta:
        model = ExaminationHall
        fields = ("name", "notes", "is_active")
        widgets = {"notes": forms.Textarea(attrs={"rows": 2})}

    def clean_layout(self):
        raw = (self.cleaned_data.get("layout") or "").strip()
        if not raw:
            return []
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValidationError("The seating arrangement could not be read. Review the block details and try again.") from exc
        if not isinstance(value, list) or len(value) > 1000:
            raise ValidationError("Add no more than 1,000 seating blocks to one hall.")
        blocks = []
        names = set()
        grid_positions = set()
        total_capacity = 0
        for index, block in enumerate(value, 1):
            if not isinstance(block, dict):
                raise ValidationError(f"Block {index} has invalid details.")
            name = str(block.get("name", "")).strip()
            if not name or len(name) > 60:
                raise ValidationError(f"Block {index} needs a name of 1 to 60 characters.")
            if name.casefold() in names:
                raise ValidationError(f"Block name {name} is repeated. Each hall block needs a unique name.")
            names.add(name.casefold())
            raw_rows = block.get("rows")
            raw_columns = block.get("columns")
            raw_seats = block.get("seats", None)
            raw_grid_row = block.get("grid_row", 1)
            raw_grid_column = block.get("grid_column", index)
            if any(isinstance(raw, bool) for raw in (raw_rows, raw_columns, raw_seats, raw_grid_row, raw_grid_column)):
                raise ValidationError(f"Block {name} needs whole-number row and column counts.")
            if any(isinstance(raw, float) and not raw.is_integer() for raw in (raw_rows, raw_columns, raw_seats, raw_grid_row, raw_grid_column)):
                raise ValidationError(f"Block {name} needs whole-number row and column counts.")
            try:
                rows = int(raw_rows)
                columns = int(raw_columns)
                seats = rows * columns if raw_seats is None else int(raw_seats)
                grid_row = int(raw_grid_row)
                grid_column = int(raw_grid_column)
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"Block {name} needs whole-number row and column counts.") from exc
            if not 1 <= rows <= 32767 or not 1 <= columns <= 32767:
                raise ValidationError(f"Block {name} must have between 1 and 32,767 rows and columns.")
            if not 1 <= seats <= rows * columns:
                raise ValidationError(f"Block {name} must have between 1 and {rows * columns:,} seats for its row and column layout.")
            if not 1 <= grid_row <= 1000 or not 1 <= grid_column <= 1000:
                raise ValidationError(f"Block {name} must use block grid rows and columns from 1 to 1,000.")
            if (grid_row, grid_column) in grid_positions:
                raise ValidationError(f"More than one block is assigned to grid row {grid_row}, column {grid_column}.")
            grid_positions.add((grid_row, grid_column))
            total_capacity += seats
            if total_capacity > 99999:
                raise ValidationError("A hall cannot contain more than 99,999 generated seats.")
            blocks.append({
                "name": name, "rows": rows, "columns": columns, "seats": seats,
                "grid_row": grid_row, "grid_column": grid_column,
            })
        return blocks


class ExaminationSeatingRulesForm(forms.ModelForm):
    class Meta:
        model = ExaminationSeatingRules
        fields = ("hall", "academic_session", "minimum_seat_number_interval", "minimum_row_interval", "prevent_adjacent_seats", "separation_scope")

    def __init__(self, *args, institution=None, **kwargs):
        super().__init__(*args, **kwargs)
        if institution:
            self.fields["hall"].queryset = ExaminationHall.objects.filter(institution_id=institution.pk).order_by("name")
            self.fields["academic_session"].queryset = AcademicSession.objects.filter(institution_id=institution.pk).order_by("-is_current", "-name")
        self.fields["hall"].required = False
        self.fields["academic_session"].required = False
        self.fields["hall"].empty_label = "All halls (institution-wide)"
        self.fields["academic_session"].empty_label = "All sessions"


class ExaminationConfigurationForm(forms.ModelForm):
    class Meta:
        model = ExaminationConfiguration
        fields = ("courses_per_group",)
        labels = {"courses_per_group": "Maximum courses per group"}
        help_texts = {
            "courses_per_group": "A hard cap. Each exam period is balanced into the fewest groups needed for its scheduled courses.",
        }

    def clean_courses_per_group(self):
        value = self.cleaned_data["courses_per_group"]
        if value < 1:
            raise ValidationError("Courses per group must be greater than zero.")
        return value


class ExaminationTimetableUploadForm(forms.ModelForm):
    class Meta:
        model = ExaminationTimetableUpload
        fields = ("academic_session", "file")

    def __init__(self, *args, institution=None, **kwargs):
        super().__init__(*args, **kwargs)
        if institution:
            self.fields["academic_session"].queryset = AcademicSession.objects.filter(institution_id=institution.pk).order_by("-is_current", "-name")

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        suffix = os.path.splitext(uploaded.name)[1].lower()
        if suffix not in {".pdf", ".jpg", ".jpeg", ".png", ".xlsx", ".docx", ".csv", ".txt"}:
            raise ValidationError("Upload a PDF, JPG, JPEG, PNG, XLSX, DOCX, CSV, or TXT timetable.")
        if uploaded.size > 20 * 1024 * 1024:
            raise ValidationError("The timetable file must be 20 MB or smaller.")
        return uploaded


class TimetableReviewForm(forms.Form):
    records = forms.CharField(widget=forms.Textarea(attrs={"rows": 22, "spellcheck": "false"}))

    def clean_records(self):
        try:
            records = json.loads(self.cleaned_data["records"])
        except json.JSONDecodeError as exc:
            raise ValidationError(f"Review data is invalid JSON at line {exc.lineno}, column {exc.colno}.") from exc
        if not isinstance(records, list) or len(records) > 2000:
            raise ValidationError("The review data must be a list of no more than 2,000 examination entries.")
        return records
