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
        widget=forms.Textarea(attrs={"rows": 12, "spellcheck": "false", "class": "exam-layout-json"}),
        help_text='Rows use JSON: [{"label":"Row 1","blocks":[{"name":"A","offset":0,"seats":["001","002"]}]}].',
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
            raise ValidationError(f"Seating layout JSON is invalid at line {exc.lineno}, column {exc.colno}.") from exc
        if not isinstance(value, list) or len(value) > 50:
            raise ValidationError("Provide a list with no more than 50 hall rows.")
        all_numbers = set()
        for row_index, row in enumerate(value, 1):
            if not isinstance(row, dict) or not isinstance(row.get("blocks", []), list):
                raise ValidationError(f"Row {row_index} must contain a blocks list.")
            if len(row.get("blocks", [])) > 20:
                raise ValidationError(f"Row {row_index} can contain no more than 20 seating blocks.")
            for block_index, block in enumerate(row.get("blocks", []), 1):
                if not isinstance(block, dict) or not isinstance(block.get("seats", []), list):
                    raise ValidationError(f"Row {row_index}, block {block_index} must contain a seats list.")
                try:
                    offset = int(block.get("offset", (block_index - 1) * 5))
                except (TypeError, ValueError) as exc:
                    raise ValidationError(f"Row {row_index}, block {block_index} needs a numeric horizontal offset.") from exc
                if not -1000 <= offset <= 1000:
                    raise ValidationError(f"Row {row_index}, block {block_index} horizontal offset must be between -1,000 and 1,000.")
                seen_columns = set()
                for seat_index, seat in enumerate(block.get("seats", []), 1):
                    if isinstance(seat, dict):
                        number = str(seat.get("number", "")).strip()
                        try:
                            column = int(seat.get("column", seat_index))
                        except (TypeError, ValueError) as exc:
                            raise ValidationError(f"Row {row_index}, block {block_index}, seat {seat_index} needs a numeric column.") from exc
                        if column < 1 or column > 2000:
                            raise ValidationError(f"Row {row_index}, block {block_index}, seat {seat_index} column must be between 1 and 2,000.")
                        if "active" in seat and not isinstance(seat["active"], bool):
                            raise ValidationError(f"Row {row_index}, block {block_index}, seat {seat_index} availability must be true or false.")
                    else:
                        number = str(seat).strip()
                        column = seat_index
                    if not number or len(number) > 20:
                        raise ValidationError(f"Row {row_index}, block {block_index}, seat {seat_index} needs a seat number of 1 to 20 characters.")
                    folded = number.casefold()
                    if folded in all_numbers:
                        raise ValidationError(f"Seat number {number} is repeated. Every seat number must be unique within its hall.")
                    all_numbers.add(folded)
                    if column in seen_columns:
                        raise ValidationError(f"Column {column} is repeated in row {row_index}, block {block_index}.")
                    seen_columns.add(column)
        if len(all_numbers) > 2000:
            raise ValidationError("A hall can contain no more than 2,000 seats.")
        return value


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


class ExaminationConfigurationForm(forms.ModelForm):
    class Meta:
        model = ExaminationConfiguration
        fields = ("courses_per_group",)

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
