"""Timetable interpretation, examination grouping and seat allocation services."""

import json
import logging
import random
import re
import base64
import uuid
import urllib.request
import csv
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from io import StringIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

from .automation import extract_text
from .models import (
    AIDataEgressApproval,
    AcademicSession,
    DailyExamCard,
    ExamAllocationAudit,
    ExamReminderDispatch,
    ExaminationConfiguration,
    ExaminationGroup,
    ExaminationHall,
    ExaminationHallAssignment,
    ExaminationPeriod,
    ExaminationSeat,
    ExaminationSeatingBlock,
    ExaminationSeatingRules,
    ExaminationTimetableUpload,
    Institution,
    ScheduledExamination,
    StudentCourseRegistration,
    StudentExamAllocation,
    User,
    UserAlert,
)
from .services import create_alert


logger = logging.getLogger(__name__)
COURSE_CODE_RE = re.compile(r"(?<![A-Z0-9])([A-Z]{2,6}\s?-?\s?\d{3,4})(?!\d)", re.I)
DATE_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,12})\s+(\d{4})\b", re.I)
ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b")
TIME_RANGE_RE = re.compile(
    r"\b(\d{1,2}[:.]\d{2}\s*(?:a\.?m\.?|p\.?m\.?)?)\s*(?:-|–|—|\bto\b)\s*"
    r"(\d{1,2}[:.]\d{2}\s*(?:a\.?m\.?|p\.?m\.?)?)\b",
    re.I,
)
SUSPICIOUS_TIMETABLE_CONTENT_RE = re.compile(
    r"\b(?:matric(?:ulation)?\s*(?:no|number)|student\s+name|email|phone|payment|salary|"
    r"national\s+id|passport\s+number|date\s+of\s+birth)\b",
    re.I,
)


def _normalise_code(value):
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _matching_halls_in_text(text, halls):
    normalized_text = re.sub(r"[^A-Z0-9]+", " ", str(text or "").upper()).strip()
    occupied_spans = []
    matches = {}
    sorted_halls = sorted(
        halls,
        key=lambda hall: len(re.sub(r"[^A-Z0-9]+", " ", hall.name.upper()).strip()),
        reverse=True,
    )
    for hall in sorted_halls:
        normalized_name = re.sub(r"[^A-Z0-9]+", " ", hall.name.upper()).strip()
        if not normalized_name:
            continue
        pattern = re.compile(r"(?<![A-Z0-9])" + re.escape(normalized_name) + r"(?![A-Z0-9])")
        for match in pattern.finditer(normalized_text):
            if any(start < match.end() and end > match.start() for start, end in occupied_spans):
                continue
            occupied_spans.append((match.start(), match.end()))
            matches.setdefault(hall.pk, (match.start(), hall))
    return [hall for _position, hall in sorted(matches.values(), key=lambda item: item[0])]


def _parse_date(text):
    iso = ISO_DATE_RE.search(text)
    if iso:
        return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
    match = DATE_RE.search(text)
    if not match:
        return None
    for month_format in ("%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(" ".join(match.groups()), month_format).date()
        except ValueError:
            pass
    return None


def _parse_clock(value):
    value = re.sub(r"\s+", "", value).replace(".", ":").upper()
    value = value.replace("A.M.", "AM").replace("P.M.", "PM").replace("A.M", "AM").replace("P.M", "PM")
    for fmt in ("%I:%M%p", "%H:%M"):
        try:
            return datetime.strptime(value, fmt).time()
        except ValueError:
            pass
    return None


def _structured_csv_timetable(text, institution, session):
    """Parse the explicit four-column Exam Date, Time, Course Code, Venue CSV.

    Return ``None`` for older free-form CSV exports so they continue through
    the general local text interpreter.  A recognized table is intentionally
    parsed row by row: venue text belongs only to the course on that row, and
    duplicate course rows remain visible to timetable validation.
    """
    try:
        rows = list(csv.reader(StringIO(text)))
    except csv.Error:
        return None
    first_data_row = next((row for row in rows if any(cell.strip() for cell in row)), None)
    if not first_data_row:
        return None

    def normalize_header(value):
        return re.sub(r"[^a-z0-9]", "", value.replace("\ufeff", "").casefold())

    header = tuple(normalize_header(cell) for cell in first_data_row)
    if header not in {
        ("examdate", "time", "coursecode", "venue"),
        ("date", "time", "coursecode", "venue"),
        ("daydate", "time", "coursecode", "venue"),
    }:
        return None

    courses = {
        _normalise_code(course.code): course
        for course in session.courses.filter(
            institution_id=institution.pk, semester=session.semester,
        )
    }
    halls = {
        hall.name.casefold(): hall
        for hall in ExaminationHall.objects.filter(institution_id=institution.pk, is_active=True)
    }
    records = []
    conflicts = []
    header_seen = False
    for line_number, row in enumerate(rows, 1):
        if not any(cell.strip() for cell in row):
            continue
        if not header_seen:
            header_seen = True
            continue
        if len(row) != 4:
            conflicts.append(f"Row {line_number}: expected four columns (Exam Date, Time, Course Code, Venue).")
            continue

        date_text, time_text, course_text, venue_text = (cell.strip() for cell in row)
        exam_date = _parse_date(date_text)
        if not exam_date:
            try:
                exam_date = date.fromisoformat(date_text)
            except ValueError:
                exam_date = None
        time_match = TIME_RANGE_RE.search(time_text)
        start = _parse_clock(time_match.group(1)) if time_match else None
        end = _parse_clock(time_match.group(2)) if time_match else None
        course_matches = COURSE_CODE_RE.findall(course_text)
        course_code = _normalise_code(course_matches[0]) if len(course_matches) == 1 else ""
        if not course_code or _normalise_code(course_text) != course_code:
            conflicts.append(f"Row {line_number}: enter exactly one registered course code in the Course Code column.")
            course_code = course_text
        course = courses.get(course_code)
        venue = halls.get(venue_text.casefold())
        if not exam_date:
            conflicts.append(f"Row {line_number}: examination date is missing or invalid.")
        if not start or not end or end <= start:
            conflicts.append(f"Row {line_number}: examination time range is missing or invalid.")
        if not course:
            conflicts.append(f"Row {line_number}: course code {course_text or '(missing)'} is not registered in {session.name}.")
        if not venue:
            conflicts.append(f"Row {line_number}: venue {venue_text or '(missing)'} is not an active registered examination hall.")

        records.append({
            "date": exam_date.isoformat() if exam_date else "",
            "start_time": start.strftime("%H:%M") if start else "",
            "end_time": end.strftime("%H:%M") if end else "",
            "course_code": course.code if course else course_code,
            "course_title": course.title if course else "",
            "venues": [venue.name] if venue else ([venue_text] if venue_text else []),
            "confidence": 1,
            "source_line": line_number,
        })

    if not records:
        conflicts.append("The CSV contains a header but no examination rows.")
    _parsed, validation_conflicts = validate_timetable_records(records, institution, session)
    conflicts.extend(validation_conflicts)
    return records, list(dict.fromkeys(conflicts))


def _local_interpretation(text, institution, session):
    courses = {
        _normalise_code(course.code): course
        for course in session.courses.filter(
            institution_id=institution.pk, semester=session.semester,
        )
    }
    halls = list(ExaminationHall.objects.filter(institution_id=institution.pk, is_active=True).order_by("-name"))
    current_date = None
    current_start = current_end = None
    records = []
    conflicts = []

    for line_number, raw_line in enumerate(text.splitlines(), 1):
        line = " ".join(raw_line.replace("\t", " | ").split()).strip(" |,;")
        if not line:
            continue
        found_date = _parse_date(line)
        if found_date:
            current_date = found_date
        time_match = TIME_RANGE_RE.search(line)
        if time_match:
            current_start = _parse_clock(time_match.group(1))
            current_end = _parse_clock(time_match.group(2))

        code_search_line = ISO_DATE_RE.sub(" ", DATE_RE.sub(" ", line))
        codes = [_normalise_code(match) for match in COURSE_CODE_RE.findall(code_search_line)]
        # University tables often abbreviate a combined course as CSC201/202.
        abbreviated = re.search(r"\b([A-Z]{2,6})\s?(\d{3,4})\s*/\s*(\d{3,4})\b", code_search_line, re.I)
        if abbreviated:
            codes.extend((_normalise_code(abbreviated.group(1) + abbreviated.group(3)),))
        codes = list(dict.fromkeys(code for code in codes if code))
        if not codes:
            continue

        venue_matches = [hall.name for hall in _matching_halls_in_text(line, halls)]
        for code in codes:
            course = courses.get(code)
            if not current_date:
                conflicts.append(f"Line {line_number}: {code} has no readable examination date.")
            if not current_start or not current_end or current_end <= current_start:
                conflicts.append(f"Line {line_number}: {code} has no valid examination time range.")
            if not course:
                conflicts.append(f"Line {line_number}: course {code} does not match a course in the selected session.")
            if not venue_matches:
                conflicts.append(f"Line {line_number}: {code} has no venue matching an active registered hall.")
            if current_date and current_start and current_end and course:
                records.append({
                    "date": current_date.isoformat(),
                    "start_time": current_start.strftime("%H:%M"),
                    "end_time": current_end.strftime("%H:%M"),
                    "course_code": course.code,
                    "course_title": course.title,
                    "venues": venue_matches,
                    "confidence": 0.8,
                    "source_line": line_number,
                })
    return _merge_interpretation_records(records), list(dict.fromkeys(conflicts))


def _merge_interpretation_records(records):
    merged = {}
    for record in records:
        key = (record["date"], record["start_time"], record["end_time"], _normalise_code(record["course_code"]))
        if key not in merged:
            merged[key] = dict(record, venues=list(dict.fromkeys(record.get("venues", []))))
        else:
            merged[key]["venues"] = list(dict.fromkeys(merged[key]["venues"] + record.get("venues", [])))
            merged[key]["confidence"] = max(merged[key].get("confidence", 0), record.get("confidence", 0))
    return list(merged.values())


def ai_timetable_egress_approved(institution):
    if (
        not institution
        or institution.status != "active"
        or not settings.OPENAI_API_KEY
        or not settings.OPENAI_DOCUMENT_EXTRACTION_ENABLED
    ):
        return False
    approvals = list(AIDataEgressApproval.all_objects.filter(
        institution_id=institution.pk,
        purpose=AIDataEgressApproval.Purpose.EXAM_TIMETABLE,
    ).select_related("approved_by")[:2])
    return len(approvals) == 1 and approvals[0].authorizes(institution.pk, AIDataEgressApproval.Purpose.EXAM_TIMETABLE)


def _openai_timetable_extract(text, *, institution):
    """Request a constrained JSON timetable proposal after the tenant grant check."""
    if not ai_timetable_egress_approved(institution):
        return None
    text = str(text or "")[:180_000]
    if not text.strip() or SUSPICIOUS_TIMETABLE_CONTENT_RE.search(text):
        return None
    prompt = (
        "Extract only examination timetable rows from this official timetable. Return a JSON object with an items array. "
        "Each item must contain date (YYYY-MM-DD), start_time and end_time (24 hour HH:MM), course_code, "
        "course_title, venues (array of venue names), and confidence (0 to 1). Preserve multiple courses in the same "
        "period and multiple venues for a course. Do not invent missing values; use empty strings or an empty array.\n\n"
        + text
    )
    body = json.dumps({
        "model": getattr(settings, "OPENAI_AUTOMATION_MODEL", "gpt-4.1-mini"),
        "input": prompt,
        "text": {"format": {"type": "json_object"}},
        "store": False,
    }).encode("utf-8")
    request = urllib.request.Request(
        "https://api.openai.com/v1/responses",
        data=body,
        headers={"Authorization": f"Bearer {settings.OPENAI_API_KEY}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            payload = json.load(response)
        output = payload.get("output_text", "") or "".join(
            content.get("text", "")
            for message in payload.get("output", [])
            for content in message.get("content", [])
            if content.get("type") == "output_text"
        )
        parsed = json.loads(output)
        items = parsed.get("items", []) if isinstance(parsed, dict) else []
        clean = []
        for item in items[:1000]:
            if not isinstance(item, dict):
                continue
            clean.append({
                "date": str(item.get("date", ""))[:10],
                "start_time": str(item.get("start_time", ""))[:5],
                "end_time": str(item.get("end_time", ""))[:5],
                "course_code": str(item.get("course_code", "")).strip()[:30],
                "course_title": str(item.get("course_title", "")).strip()[:200],
                "venues": [str(name).strip()[:120] for name in item.get("venues", []) if str(name).strip()][:20]
                if isinstance(item.get("venues", []), list) else [],
                "confidence": max(0.0, min(1.0, float(item.get("confidence", 0) or 0))),
            })
        return _merge_interpretation_records(clean) if clean else None
    except Exception:
        logger.exception("Examination timetable AI extraction failed institution_id=%s", institution.pk)
        return None


def _openai_timetable_image_extract(uploaded_file, *, institution):
    """Use vision for timetable images only after the institution's explicit grant."""
    if not ai_timetable_egress_approved(institution):
        return None
    try:
        uploaded_file.open("rb")
        content = uploaded_file.read()
        uploaded_file.seek(0)
    except Exception:
        return None
    if not content or len(content) > 10 * 1024 * 1024:
        return None
    suffix = uploaded_file.name.rsplit(".", 1)[-1].lower()
    mime_type = "image/png" if suffix == "png" else "image/jpeg"
    data_url = f"data:{mime_type};base64," + base64.b64encode(content).decode("ascii")
    prompt = (
        "Read this official examination timetable image. It may be a grid with dates in the first column and time slots "
        "across the other columns. Return a JSON object with an items array. Each course listed in a time-slot cell must "
        "be a separate item with date (YYYY-MM-DD), start_time and end_time (24 hour HH:MM), course_code, course_title, "
        "venues (array), and confidence from 0 to 1. Apply the date and time-slot headers to every course in their cells. "
        "Keep concurrent courses separate, read all visible entries, and never invent or silently combine missing values."
    )
    body = json.dumps({
        "model": getattr(settings, "OPENAI_AUTOMATION_MODEL", "gpt-4.1-mini"),
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": prompt},
            {"type": "input_image", "image_url": data_url},
        ]}],
        "text": {"format": {"type": "json_object"}},
        "store": False,
    }).encode("utf-8")
    request = urllib.request.Request(
        "https://api.openai.com/v1/responses",
        data=body,
        headers={"Authorization": f"Bearer {settings.OPENAI_API_KEY}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.load(response)
        output = payload.get("output_text", "") or "".join(
            content.get("text", "")
            for message in payload.get("output", [])
            for content in message.get("content", [])
            if content.get("type") == "output_text"
        )
        parsed = json.loads(output)
        items = parsed.get("items", []) if isinstance(parsed, dict) else []
        records = []
        for item in items[:1000]:
            if isinstance(item, dict):
                records.append({
                    "date": str(item.get("date", ""))[:10],
                    "start_time": str(item.get("start_time", ""))[:5],
                    "end_time": str(item.get("end_time", ""))[:5],
                    "course_code": str(item.get("course_code", "")).strip()[:30],
                    "course_title": str(item.get("course_title", "")).strip()[:200],
                    "venues": [str(name).strip()[:120] for name in item.get("venues", []) if str(name).strip()][:20]
                    if isinstance(item.get("venues", []), list) else [],
                    "confidence": max(0.0, min(1.0, float(item.get("confidence", 0) or 0))),
                })
        return _merge_interpretation_records(records) if records else None
    except Exception:
        logger.exception("Examination timetable image extraction failed institution_id=%s", institution.pk)
        return None


def interpret_timetable_upload(upload):
    suffix = upload.file.name.rsplit(".", 1)[-1].lower() if "." in upload.file.name else ""
    try:
        text = extract_text(upload.file)
    except ValueError as exc:
        if suffix in {"jpg", "jpeg", "png"}:
            image_records = _openai_timetable_image_extract(upload.file, institution=upload.institution)
            if image_records:
                return image_records, [], True
            reason = "Image timetable needs the institution's approved AI extraction setting or administrator entry."
            return [], [str(exc), reason], False
        return [], [str(exc)], False
    except Exception:
        logger.exception("Unable to read examination timetable upload id=%s", upload.pk)
        return [], ["The document could not be read. Check the file and upload it again."], False

    if suffix == "csv":
        structured = _structured_csv_timetable(text, upload.institution, upload.academic_session)
        if structured is not None:
            records, conflicts = structured
            return records, conflicts, False

    records, conflicts = _local_interpretation(text, upload.institution, upload.academic_session)
    ai_used = False
    if not records or (conflicts and ai_timetable_egress_approved(upload.institution)):
        ai_records = _openai_timetable_extract(text, institution=upload.institution)
        if ai_records:
            records = ai_records
            ai_used = True
            _parsed, conflicts = validate_timetable_records(records, upload.institution, upload.academic_session)
    return records, conflicts, ai_used


@transaction.atomic
def save_hall_layout(hall, layout):
    """Reconcile a hall's ordered blocks and generated physical seat positions."""
    hall = ExaminationHall.objects.select_for_update().get(pk=hall.pk, institution_id=hall.institution_id)
    layout = layout or []
    if not isinstance(layout, list) or len(layout) > 1000:
        raise ValidationError("Add no more than 1,000 seating blocks to one hall.")
    normalized_blocks = []
    seen_names = set()
    total_capacity = 0
    for index, block_data in enumerate(layout, 1):
        if not isinstance(block_data, dict):
            raise ValidationError(f"Block {index} has invalid details.")
        name = str(block_data.get("name", "")).strip()
        raw_rows = block_data.get("rows")
        raw_columns = block_data.get("columns")
        raw_seats = block_data.get("seats", None)
        raw_grid_row = block_data.get("grid_row", 1)
        raw_grid_column = block_data.get("grid_column", index)
        if any(isinstance(raw, bool) for raw in (raw_rows, raw_columns, raw_seats, raw_grid_row, raw_grid_column)):
            raise ValidationError(f"Block {name or index} needs whole-number row and column counts.")
        if any(isinstance(raw, float) and not raw.is_integer() for raw in (raw_rows, raw_columns, raw_seats, raw_grid_row, raw_grid_column)):
            raise ValidationError(f"Block {name or index} needs whole-number row and column counts.")
        try:
            rows = int(raw_rows)
            columns = int(raw_columns)
            seats = rows * columns if raw_seats is None else int(raw_seats)
            grid_row = int(raw_grid_row)
            grid_column = int(raw_grid_column)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"Block {name or index} needs whole-number row and column counts.") from exc
        if not name or len(name) > 60 or name.casefold() in seen_names:
            raise ValidationError(f"Block {index} needs a unique name of 1 to 60 characters.")
        if not 1 <= rows <= 32767 or not 1 <= columns <= 32767:
            raise ValidationError(f"Block {name} must have between 1 and 32,767 rows and columns.")
        if not 1 <= seats <= rows * columns:
            raise ValidationError(f"Block {name} must have between 1 and {rows * columns:,} seats for its row and column layout.")
        if not 1 <= grid_row <= 1000 or not 1 <= grid_column <= 1000:
            raise ValidationError(f"Block {name} must use block grid rows and columns from 1 to 1,000.")
        if any(item["grid_row"] == grid_row and item["grid_column"] == grid_column for item in normalized_blocks):
            raise ValidationError(f"More than one block is assigned to grid row {grid_row}, column {grid_column}.")
        seen_names.add(name.casefold())
        total_capacity += seats
        if total_capacity > 99999:
            raise ValidationError("A hall cannot contain more than 99,999 generated seats.")
        normalized_blocks.append({
            "name": name, "rows": rows, "columns": columns, "seats": seats,
            "grid_row": grid_row, "grid_column": grid_column, "display_order": index,
        })

    column_widths = {}
    row_heights = {}
    for block_data in normalized_blocks:
        column_widths[block_data["grid_column"]] = max(
            column_widths.get(block_data["grid_column"], 0), block_data["columns"],
        )
        row_heights[block_data["grid_row"]] = max(
            row_heights.get(block_data["grid_row"], 0), block_data["rows"],
        )
    default_column_width = max(column_widths.values(), default=0)
    default_row_height = max(row_heights.values(), default=0)
    for block_data in normalized_blocks:
        block_data["horizontal_offset"] = sum(
            column_widths.get(column, default_column_width)
            for column in range(1, block_data["grid_column"])
        )
        block_data["vertical_offset"] = sum(
            row_heights.get(row, default_row_height)
            for row in range(1, block_data["grid_row"])
        )

    existing_blocks = list(ExaminationSeatingBlock.objects.filter(hall=hall).order_by("pk"))
    blocks_by_name = {block.name.casefold(): block for block in existing_blocks}
    existing_seats = list(
        ExaminationSeat.objects.select_for_update().filter(hall=hall).select_related("block").order_by("pk")
    )
    seats_by_position = {}
    for seat in existing_seats:
        key = (seat.block.name.casefold(), seat.row_number, seat.column_number)
        if key in seats_by_position:
            raise ValidationError("This hall contains duplicate physical seat positions and needs administrator review.")
        seats_by_position[key] = seat

    desired_positions = {}
    seat_index = 0
    seat_number_width = max(4, len(str(total_capacity)))
    for block_data in normalized_blocks:
        for seat_offset in range(block_data["seats"]):
            row_number = seat_offset // block_data["columns"] + 1
            column_number = seat_offset % block_data["columns"] + 1
            seat_index += 1
            desired_positions[(block_data["name"].casefold(), row_number, column_number)] = {
                "name": block_data["name"],
                "row": row_number,
                "column": column_number,
                "number": f"{seat_index:0{seat_number_width}d}",
                "x": block_data["horizontal_offset"] + column_number,
                "y": block_data["vertical_offset"] + row_number,
            }

    protected_seat_ids = set(StudentExamAllocation.objects.filter(
        institution_id=hall.institution_id,
        seat__hall=hall,
        is_published=True,
        period__status=ExaminationPeriod.Status.PUBLISHED,
        period__exam_date__gte=timezone.localdate(),
    ).values_list("seat_id", flat=True))
    if protected_seat_ids:
        for seat in existing_seats:
            if seat.pk not in protected_seat_ids:
                continue
            key = (seat.block.name.casefold(), seat.row_number, seat.column_number)
            target = desired_positions.get(key)
            current_x = seat.block.horizontal_offset + seat.column_number
            current_y = seat.block.vertical_offset + seat.row_number
            if (
                not target or target["number"] != seat.seat_number
                or target["x"] != current_x or target["y"] != current_y
            ):
                raise ValidationError(
                    f"Seat {seat.seat_number} is assigned to a published upcoming examination. "
                    "Revise that allocation before changing its block order, position, or seat number."
                )

    for temporary_column, block in enumerate(existing_blocks, 1):
        if temporary_column > 32767:
            raise ValidationError("This hall has too many historical blocks to safely update its grid layout.")
        block.grid_row = 32767
        block.grid_column = temporary_column
        block.save(update_fields=["grid_row", "grid_column", "updated_at"])

    desired_blocks = {}
    for block_data in normalized_blocks:
        block = blocks_by_name.get(block_data["name"].casefold())
        if block is None:
            block = ExaminationSeatingBlock(
                institution_id=hall.institution_id,
                hall=hall,
                name=block_data["name"],
            )
        block.name = block_data["name"]
        block.display_order = block_data["display_order"]
        block.grid_row = block_data["grid_row"]
        block.grid_column = block_data["grid_column"]
        block.horizontal_offset = block_data["horizontal_offset"]
        block.vertical_offset = block_data["vertical_offset"]
        block.row_count = block_data["rows"]
        block.column_count = block_data["columns"]
        block.seat_count = block_data["seats"]
        block.is_active = True
        block.save()
        desired_blocks[block.name.casefold()] = block

    block_ids = {block.pk for block in desired_blocks.values()}
    removed_blocks = list(ExaminationSeatingBlock.objects.filter(hall=hall).exclude(pk__in=block_ids).order_by("pk"))
    for archived_column, block in enumerate(removed_blocks, 1):
        if archived_column > 32767:
            raise ValidationError("This hall has too many historical blocks to safely update its grid layout.")
        block.grid_row = 32766
        block.grid_column = archived_column
        block.is_active = False
        block.save(update_fields=["grid_row", "grid_column", "is_active", "updated_at"])

    old_numbers = {seat.seat_number.casefold() for seat in existing_seats}
    for seat in existing_seats:
        temporary_number = f"~{uuid.uuid4().hex[:19]}"
        while temporary_number.casefold() in old_numbers:
            temporary_number = f"~{uuid.uuid4().hex[:19]}"
        old_numbers.add(temporary_number.casefold())
        seat.seat_number = temporary_number
        seat.save(update_fields=["seat_number", "updated_at"])

    seat_offsets = defaultdict(int)
    for seat in existing_seats:
        position_index = seat_offsets[seat.block_id]
        seat.row_number = 30000 + position_index // 30000
        seat.column_number = 2000 + position_index % 30000
        seat_offsets[seat.block_id] += 1
        seat.save(update_fields=["row_number", "column_number", "updated_at"])

    used_seat_ids = set()
    for key, position in desired_positions.items():
        block = desired_blocks[position["name"].casefold()]
        seat = seats_by_position.get(key)
        if seat is None:
            seat = ExaminationSeat(
                institution_id=hall.institution_id,
                hall=hall,
                block=block,
            )
        seat.block = block
        seat.row_number = position["row"]
        seat.column_number = position["column"]
        seat.seat_number = position["number"]
        seat.display_order = position["column"]
        seat.is_active = True
        seat.save()
        used_seat_ids.add(seat.pk)

    for seat in existing_seats:
        if seat.pk in used_seat_ids:
            continue
        seat.seat_number = f"X{seat.pk}"
        seat.is_active = False
        seat.save(update_fields=["seat_number", "is_active", "updated_at"])
    return hall


def validate_timetable_records(records, institution, session):
    conflicts = []
    course_map = {
        _normalise_code(course.code): course
        for course in session.courses.filter(
            institution_id=institution.pk, semester=session.semester,
        )
    }
    halls_by_name = {hall.name.casefold(): hall for hall in ExaminationHall.objects.filter(institution_id=institution.pk, is_active=True)}
    parsed = []
    course_slots = defaultdict(list)
    for index, record in enumerate(records, 1):
        if not isinstance(record, dict):
            conflicts.append(f"Entry {index}: timetable entry must be an object.")
            continue
        code = _normalise_code(record.get("course_code"))
        course = course_map.get(code)
        try:
            exam_date = date.fromisoformat(str(record.get("date", "")))
        except ValueError:
            exam_date = None
        try:
            start = time.fromisoformat(str(record.get("start_time", "")))
            end = time.fromisoformat(str(record.get("end_time", "")))
        except ValueError:
            start = end = None
        venues_raw = record.get("venues", [])
        venues_raw = venues_raw if isinstance(venues_raw, list) else []
        venues = [halls_by_name.get(str(name).strip().casefold()) for name in venues_raw]
        venues = [venue for venue in venues if venue]
        try:
            confidence = float(record.get("confidence", 1))
        except (TypeError, ValueError):
            confidence = 0
        if confidence < 0.65:
            conflicts.append(f"Entry {index}: extraction confidence is low. Confirm the date, time, course, and venue.")
        if not course:
            conflicts.append(f"Entry {index}: course code {record.get('course_code') or '(missing)'} is not registered in {session.name}.")
        if not exam_date:
            conflicts.append(f"Entry {index}: examination date is missing or invalid.")
        if not start or not end or end <= start:
            conflicts.append(f"Entry {index}: examination time range is missing or invalid.")
        if not venues:
            conflicts.append(f"Entry {index}: choose at least one active registered examination hall.")
        if course and exam_date and start and end:
            for previous_start, previous_end in course_slots[(course.pk, exam_date)]:
                if start < previous_end and end > previous_start:
                    if start == previous_start and end == previous_end:
                        conflicts.append(
                            f"{course.code} is listed more than once for the {start:%H:%M}–{end:%H:%M} examination on {exam_date:%d %B %Y}."
                        )
                    else:
                        conflicts.append(f"{course.code} has overlapping examination times on {exam_date:%d %B %Y}.")
            course_slots[(course.pk, exam_date)].append((start, end))
        if course and exam_date and start and end and venues:
            parsed.append((exam_date, start, end, course, list(dict.fromkeys(venues)), str(record.get("course_title", ""))[:200]))
    return parsed, list(dict.fromkeys(conflicts))


@transaction.atomic
def approve_timetable_upload(upload, records, actor):
    if upload.status == ExaminationTimetableUpload.Status.APPROVED:
        raise ValidationError("This timetable has already been approved.")
    parsed, conflicts = validate_timetable_records(records, upload.institution, upload.academic_session)
    if conflicts:
        upload.extracted_records = records
        upload.conflicts = conflicts
        upload.save(update_fields=["extracted_records", "conflicts", "updated_at"])
        raise ValidationError(conflicts)
    if not parsed:
        raise ValidationError("Add at least one valid examination entry before approval.")

    period_map = {}
    for exam_date, start, end, _course, _venues, _title in parsed:
        key = (exam_date, start, end)
        if key not in period_map:
            period, _ = ExaminationPeriod.objects.get_or_create(
                institution_id=upload.institution_id,
                academic_session=upload.academic_session,
                exam_date=exam_date,
                starts_at=start,
                ends_at=end,
                defaults={"timetable_upload": upload, "status": ExaminationPeriod.Status.APPROVED},
            )
            if period.status == ExaminationPeriod.Status.PUBLISHED:
                raise ValidationError(f"The period on {exam_date:%d %B %Y} at {start:%H:%M} has already been published.")
            period.status = ExaminationPeriod.Status.APPROVED
            period.timetable_upload = upload
            period.save(update_fields=["status", "timetable_upload", "updated_at"])
            period_map[key] = period
        else:
            period = period_map[key]
        _, _, _, course, venues, course_title = (exam_date, start, end, _course, _venues, _title)
        if StudentExamAllocation.objects.filter(examination__course=course, period=period, is_published=True).exists():
            raise ValidationError(f"Published allocations already exist for {course.code} in this period.")
        examination, _ = ScheduledExamination.objects.get_or_create(
            institution_id=upload.institution_id,
            period=period,
            course=course,
            defaults={"course_title": course_title or course.title},
        )
        examination.venue_names = list(dict.fromkeys([hall.name for hall in venues]))
        examination.course_title = course_title or course.title
        examination.save(update_fields=["venue_names", "course_title", "updated_at"])

    upload.status = ExaminationTimetableUpload.Status.APPROVED
    upload.approved_by = actor
    upload.approved_at = timezone.now()
    upload.extracted_records = records
    upload.conflicts = []
    upload.save(update_fields=["status", "approved_by", "approved_at", "extracted_records", "conflicts", "updated_at"])
    ExamAllocationAudit.objects.create(
        institution_id=upload.institution_id,
        actor=actor,
        action="timetable_approved",
        reason=f"Approved timetable upload {upload.pk}.",
        new_value={"upload_id": upload.pk, "entries": len(parsed)},
    )
    return list(period_map.values())


def _configuration_for(institution):
    config, _ = ExaminationConfiguration.objects.get_or_create(institution_id=institution.pk)
    return config


def _effective_courses_per_group(course_count, courses_per_group):
    """Use pairs for small schedules, bounded by the institution's configured maximum."""
    course_count = max(0, int(course_count))
    courses_per_group = int(courses_per_group)
    if courses_per_group < 1:
        raise ValidationError("Courses per group must be greater than zero.")
    return min(courses_per_group, 2) if course_count <= 10 else courses_per_group


def calculate_group_count(course_count, courses_per_group=6):
    """Return the number of groups, pairing courses when a schedule has ten or fewer."""
    course_count = max(0, int(course_count))
    courses_per_group = _effective_courses_per_group(course_count, courses_per_group)
    return (course_count + courses_per_group - 1) // courses_per_group


def distribute_course_counts(course_count, courses_per_group=6):
    """Return balanced group sizes, pairing small schedules within the admin limit."""
    course_count = max(0, int(course_count))
    effective_limit = _effective_courses_per_group(course_count, courses_per_group)
    group_count = calculate_group_count(course_count, effective_limit)
    if not group_count:
        return []
    base_size, remainder = divmod(course_count, group_count)
    return [base_size + (group_number < remainder) for group_number in range(group_count)]


def _eligible_students(examination):
    return eligible_exam_candidates(examination.course, examination.period.academic_session)


def eligible_exam_candidates(course, session):
    return list(User.all_objects.filter(
        institution_id=course.institution_id,
        role=User.Role.STUDENT,
        is_active=True,
        student_registrations__institution_id=course.institution_id,
        student_registrations__course=course,
        student_registrations__session=session,
        student_registrations__is_active=True,
        student_registrations__superseded_at__isnull=True,
    ).distinct().order_by("pk"))


def eligible_exam_candidate_count(course, session):
    return User.all_objects.filter(
        institution_id=course.institution_id,
        role=User.Role.STUDENT,
        is_active=True,
        student_registrations__institution_id=course.institution_id,
        student_registrations__course=course,
        student_registrations__session=session,
        student_registrations__is_active=True,
        student_registrations__superseded_at__isnull=True,
    ).distinct().count()


def validate_no_overlapping_candidate_exams(*, institution_id, session, exam_date, starts_at, ends_at, courses, exclude_period_id=None):
    course_ids = [course.pk for course in courses]
    if not course_ids:
        return
    candidates = StudentCourseRegistration.objects.filter(
        institution_id=institution_id,
        session=session,
        course_id__in=course_ids,
        is_active=True,
        superseded_at__isnull=True,
        student__institution_id=institution_id,
        student__role=User.Role.STUDENT,
        student__is_active=True,
    ).values("student_id")
    overlapping_registrations = StudentCourseRegistration.objects.filter(
        institution_id=institution_id,
        student_id__in=candidates,
        is_active=True,
        superseded_at__isnull=True,
        student__institution_id=institution_id,
        student__role=User.Role.STUDENT,
        student__is_active=True,
        course__scheduled_examinations__institution_id=institution_id,
        course__scheduled_examinations__period__institution_id=institution_id,
        course__scheduled_examinations__period__exam_date=exam_date,
        course__scheduled_examinations__period__starts_at__lt=ends_at,
        course__scheduled_examinations__period__ends_at__gt=starts_at,
        course__scheduled_examinations__period__academic_session=F("session"),
    )
    if exclude_period_id:
        overlapping_registrations = overlapping_registrations.exclude(
            course__scheduled_examinations__period_id=exclude_period_id,
        )
    conflict = overlapping_registrations.values("course__code").distinct().first()
    if conflict:
        raise ValidationError(
            f"Some candidates are already registered for {conflict['course__code']} in an overlapping examination section. "
            "Move the affected courses to non-overlapping sections before saving."
        )


def _rules_for(institution_id, session_id, hall_id):
    rules = list(ExaminationSeatingRules.objects.filter(institution_id=institution_id).filter(
        Q(academic_session__isnull=True) | Q(academic_session_id=session_id)
    ).filter(Q(hall__isnull=True) | Q(hall_id=hall_id)))
    overriding_defaults = [rule for rule in rules if rule.hall_id is None and rule.overrides_scoped_rules]
    if overriding_defaults:
        overriding_defaults.sort(key=lambda item: item.academic_session_id == session_id, reverse=True)
        return overriding_defaults[0]
    if not rules:
        default, _ = ExaminationSeatingRules.objects.get_or_create(
            institution_id=institution_id, hall=None, academic_session=None,
        )
        return default
    rules.sort(key=lambda item: (item.hall_id == hall_id, item.academic_session_id == session_id), reverse=True)
    return rules[0]


def _numeric_seat_number(value):
    match = re.search(r"\d+", str(value or ""))
    return int(match.group()) if match else None


def _seat_coordinates(seat):
    return (
        seat.block.vertical_offset + seat.row_number,
        seat.block.horizontal_offset + seat.column_number,
    )


def _same_separation_domain(course, other_course, scope):
    if scope == ExaminationSeatingRules.SeparationScope.SESSION:
        return True
    if scope == ExaminationSeatingRules.SeparationScope.DEPARTMENT:
        return course.department_id == other_course.department_id
    return course.pk == other_course.pk


def _seat_is_allowed(examination, student, seat, accepted, rules):
    if not rules:
        return True
    row_number, x = _seat_coordinates(seat)
    numeric = _numeric_seat_number(seat.seat_number)
    for previous in accepted:
        if previous["hall_id"] != seat.hall_id or previous["seat"] is None:
            continue
        other = previous["examination"].course
        if not _same_separation_domain(examination.course, other, rules.separation_scope):
            continue
        other_row, other_x = _seat_coordinates(previous["seat"])
        other_number = _numeric_seat_number(previous["seat"].seat_number)
        if numeric is not None and other_number is not None and rules.minimum_seat_number_interval:
            if abs(numeric - other_number) < rules.minimum_seat_number_interval:
                return False
        if rules.minimum_row_interval and abs(row_number - other_row) < rules.minimum_row_interval:
            return False
        if rules.prevent_adjacent_seats:
            row_distance = abs(row_number - other_row)
            column_distance = abs(x - other_x)
            if max(row_distance, column_distance) <= 1:
                return False
    return True


def _candidate_assignments(examination, students, group_number, groups, seats_by_hall, loads, accepted, assignment_map, *, extra_halls=0):
    halls = list(ExaminationHall.objects.filter(
        institution_id=examination.institution_id,
        is_active=True,
        name__in=examination.venue_names,
    ).prefetch_related("seats__block").order_by("pk"))
    if not halls:
        raise ValidationError(f"{examination.course.code} has no approved active venue.")
    loads.last_placed_count = 0
    random.shuffle(halls)
    halls.sort(key=lambda hall: max(0, loads.capacity_by_hall.get(hall.pk, 0) - loads[hall.pk]), reverse=True)
    required_halls = 0
    available_capacity = 0
    for hall in halls:
        remaining = max(0, loads.capacity_by_hall.get(hall.pk, 0) - loads[hall.pk])
        if remaining:
            available_capacity += remaining
            required_halls += 1
            if available_capacity >= len(students):
                break
    if available_capacity < len(students):
        loads.last_placed_count = available_capacity
        return False
    halls = halls[:min(len(halls), required_halls + extra_halls)]
    planned = []
    for student in students:
        choices = halls[:]
        random.shuffle(choices)
        choices.sort(key=lambda hall: loads.course_counts[(examination.pk, hall.pk)])
        placed = None
        for hall in choices:
            if loads[hall.pk] >= loads.capacity_by_hall.get(hall.pk, 0):
                continue
            available = seats_by_hall[hall.pk]
            if hall.pk not in loads.rules_by_hall:
                loads.rules_by_hall[hall.pk] = _rules_for(
                    examination.institution_id, examination.period.academic_session_id, hall.pk,
                )
            rules = loads.rules_by_hall[hall.pk]
            random.shuffle(available)
            scope_key = (
                examination.course.pk
                if rules and rules.separation_scope == ExaminationSeatingRules.SeparationScope.COURSE
                else examination.course.department_id
                if rules and rules.separation_scope == ExaminationSeatingRules.SeparationScope.DEPARTMENT
                else None
            )
            relevant = loads.separation_index[(hall.pk, rules.separation_scope, scope_key)] if rules else []
            seat = None
            for candidate in available:
                if candidate.pk in loads.seat_ids:
                    continue
                if _seat_is_allowed(examination, student, candidate, relevant, rules):
                    seat = candidate
                    break
            if seat is None:
                continue
            key = (examination.pk, group_number, hall.pk)
            assignment = assignment_map.get(key)
            if assignment is None:
                assignment = ExaminationHallAssignment(
                    institution_id=examination.institution_id,
                    examination=examination,
                    group=groups[group_number - 1],
                    hall=hall,
                    planned_candidates=0,
                )
                assignment_map[key] = assignment
            placed = (hall, seat, assignment)
            break
        if placed is None:
            return False
        hall, seat, assignment = placed
        loads[hall.pk] += 1
        loads.course_counts[(examination.pk, hall.pk)] += 1
        if seat:
            loads.seat_ids.add(seat.pk)
        accepted.append({"student": student, "examination": examination, "hall_id": hall.pk, "seat": seat, "assignment": assignment})
        if seat:
            current = accepted[-1]
            loads.separation_index[(hall.pk, ExaminationSeatingRules.SeparationScope.COURSE, examination.course.pk)].append(current)
            loads.separation_index[(hall.pk, ExaminationSeatingRules.SeparationScope.DEPARTMENT, examination.course.department_id)].append(current)
            loads.separation_index[(hall.pk, ExaminationSeatingRules.SeparationScope.SESSION, None)].append(current)
        planned.append(accepted[-1])
        loads.last_placed_count = len(planned)
    return planned


class _HallLoads(defaultdict):
    def __init__(self):
        super().__init__(int)
        self.seat_ids = set()
        self.capacity_by_hall = {}
        self.rules_by_hall = {}
        self.separation_index = defaultdict(list)
        self.course_counts = defaultdict(int)
        self.last_placed_count = 0


@transaction.atomic
def discard_unpublished_section_allocations(period, *, institution_id, department_id):
    """Remove only draft allocations and groups owned by one section.

    Callers must hold the section lock and keep the related section update in
    the same transaction. Allocation rows protect their hall assignments, so
    drafts are deleted first, followed by the section's groups and assignments.
    Physical halls, seats, students, registrations, and layouts are untouched.
    """
    if period.institution_id != institution_id or period.department_id != department_id:
        raise ValidationError("This examination section is outside your institution or department.")

    if period.status == ExaminationPeriod.Status.PUBLISHED:
        raise ValidationError("Published examination allocations cannot be removed through this operation.")

    linked_allocations = StudentExamAllocation.objects.filter(
        Q(period_id=period.pk)
        | Q(examination__period_id=period.pk)
        | Q(hall_assignment__group__period_id=period.pk)
        | Q(hall_assignment__examination__period_id=period.pk),
    ).distinct()
    if linked_allocations.filter(is_published=True).exists():
        raise ValidationError("Published examination allocations cannot be removed through this operation.")

    # Section groups cascade to their hall assignments. Check both sides of
    # that relationship first: legacy or damaged rows can point an assignment
    # at a different section's group or examination, and deleting either side
    # would otherwise reach records the officer does not own.
    if period.examinations.exclude(
        institution_id=institution_id,
        course__institution_id=institution_id,
    ).exists():
        raise ValidationError("This section contains examination records outside your institution.")
    if period.examinations.exclude(course__department_id=department_id).exists():
        raise ValidationError("This section contains courses outside your assigned department.")

    groups = ExaminationGroup.objects.filter(period_id=period.pk)
    if groups.exclude(institution_id=institution_id).exists():
        raise ValidationError("This section contains examination groups outside your institution.")

    linked_assignments = ExaminationHallAssignment.objects.filter(
        Q(group__period_id=period.pk) | Q(examination__period_id=period.pk),
    ).distinct()
    if linked_assignments.exclude(
        institution_id=institution_id,
        group__period_id=period.pk,
        examination__period_id=period.pk,
        examination__institution_id=institution_id,
        examination__course__institution_id=institution_id,
        examination__course__department_id=department_id,
        hall__institution_id=institution_id,
    ).exists():
        raise ValidationError("This section contains hall-group records linked outside its department or institution.")

    if linked_allocations.exclude(
        institution_id=institution_id,
        examination__institution_id=institution_id,
        examination__course__institution_id=institution_id,
        student__institution_id=institution_id,
    ).exists():
        raise ValidationError("This section contains allocations outside your institution.")
    if linked_allocations.exclude(examination__course__department_id=department_id).exists():
        raise ValidationError("This section contains allocations outside your assigned department.")
    if linked_allocations.exclude(
        period_id=period.pk,
        examination__period_id=period.pk,
        hall_assignment__group__period_id=period.pk,
        hall_assignment__examination_id=F("examination_id"),
    ).exists():
        raise ValidationError("This section contains allocations linked to another examination section.")

    draft_allocations = StudentExamAllocation.objects.filter(
        institution_id=institution_id,
        period_id=period.pk,
        is_published=False,
        examination__period_id=period.pk,
        examination__course__department_id=department_id,
        hall_assignment__group__period_id=period.pk,
        hall_assignment__examination_id=F("examination_id"),
    )
    allocation_count = draft_allocations.count()
    draft_allocations.delete()

    # Hall assignments cascade from their groups. Any remaining allocation
    # means that group data is still in use and must be preserved.
    if StudentExamAllocation.objects.filter(period_id=period.pk).exists():
        raise ValidationError("This section contains allocations that cannot be removed within your department scope.")
    ExaminationGroup.objects.filter(
        institution_id=institution_id,
        period_id=period.pk,
    ).delete()
    return allocation_count


@transaction.atomic
def generate_period_allocations(period, actor, *, reason="", regenerate=False, allow_published=False):
    Institution.objects.select_for_update().get(pk=period.institution_id)
    requested_period_id = period.pk
    period_ids = list(ExaminationPeriod.objects.filter(
        institution_id=period.institution_id,
        exam_date=period.exam_date,
        starts_at__lt=period.ends_at,
        ends_at__gt=period.starts_at,
    ).values_list("pk", flat=True))
    locked_periods = list(ExaminationPeriod.objects.select_for_update().filter(
        pk__in=period_ids,
    ).order_by("pk"))
    period = next((item for item in locked_periods if item.pk == requested_period_id), None)
    if period is None:
        raise ValidationError("The examination section changed while allocations were starting. Try again.")
    was_published = period.status == ExaminationPeriod.Status.PUBLISHED
    if was_published and not (regenerate and allow_published):
        raise ValidationError("Published allocations require the controlled post-publication revision action.")
    if was_published and not reason.strip():
        raise ValidationError("Enter a reason before revising published allocations.")
    if period.status != ExaminationPeriod.Status.APPROVED:
        if not was_published:
            raise ValidationError("Approve the timetable period before generating allocations.")
    old_allocations = list(period.allocations.select_related(
        "student", "examination__course", "seat", "hall_assignment__hall", "hall_assignment__group",
    ))
    old_value = [{
        "student_id": item.student_id,
        "course": item.examination.course.code,
        "seat": item.assigned_seat_number or None,
        "hall": item.hall_assignment.hall.name,
        "group": item.hall_assignment.group.number,
    } for item in old_allocations]
    old_by_key = {(item.examination_id, item.student_id): item for item in old_allocations}
    old_reminders = {}
    for dispatch in ExamReminderDispatch.objects.filter(allocation__period=period).select_related("allocation"):
        allocation = dispatch.allocation
        old_reminders[(allocation.examination_id, allocation.student_id, dispatch.channel)] = {
            "scheduled_for": dispatch.scheduled_for,
            "status": dispatch.status,
            "claimed_at": dispatch.claimed_at,
            "delivered_at": dispatch.delivered_at,
            "attempt_count": dispatch.attempt_count,
            "last_error": dispatch.last_error,
        }
    if old_value and not regenerate:
        raise ValidationError("Allocations already exist for this period. Use regenerate to create a new draft.")
    if old_value:
        if period.allocations.filter(is_published=True).exists() and not allow_published:
            raise ValidationError("Published allocations cannot be regenerated.")
        period.allocations.all().delete()
        period.groups.all().delete()

    examinations = list(period.examinations.select_related("course", "period").prefetch_related("hall_assignments__hall").order_by("course__code"))
    if not examinations:
        raise ValidationError("This examination period has no approved courses.")
    student_lists = {exam.pk: _eligible_students(exam) for exam in examinations}
    candidate_counts = {exam.course.code: len(student_lists[exam.pk]) for exam in examinations}
    enrolled_elsewhere = defaultdict(list)
    for exam in examinations:
        for student in student_lists[exam.pk]:
            enrolled_elsewhere[student.pk].append(exam.course.code)
    clashes = {student_id: codes for student_id, codes in enrolled_elsewhere.items() if len(codes) > 1}
    if clashes:
        sample = ", ".join(f"student {student_id}: {', '.join(codes)}" for student_id, codes in list(clashes.items())[:5])
        raise ValidationError(f"Some students are registered for simultaneous courses and cannot receive two seats ({sample}). Correct the timetable or registrations.")
    validate_no_overlapping_candidate_exams(
        institution_id=period.institution_id,
        session=period.academic_session,
        exam_date=period.exam_date,
        starts_at=period.starts_at,
        ends_at=period.ends_at,
        courses=[examination.course for examination in examinations],
        exclude_period_id=period.pk,
    )

    venue_ids = set()
    for exam in examinations:
        known_halls = list(ExaminationHall.objects.filter(
            institution_id=period.institution_id, is_active=True, name__in=exam.venue_names,
        ).order_by("pk"))
        if len(known_halls) != len(set(exam.venue_names)):
            raise ValidationError(f"{exam.course.code} has an unavailable or unregistered venue.")
        venue_ids.update(hall.pk for hall in known_halls)
    all_halls = list(ExaminationHall.objects.select_for_update().filter(
        institution_id=period.institution_id,
        pk__in=venue_ids,
        is_active=True,
    ).order_by("pk"))
    if len(all_halls) != len(venue_ids):
        raise ValidationError("One or more examination halls changed availability during allocation. Try again.")
    config = _configuration_for(period.institution)
    group_course_counts = distribute_course_counts(len(examinations), config.courses_per_group)
    group_count = len(group_course_counts)
    group_number_by_examination = {}
    examination_offset = 0
    for group_number, course_count in enumerate(group_course_counts, start=1):
        for examination in examinations[examination_offset:examination_offset + course_count]:
            group_number_by_examination[examination.pk] = group_number
        examination_offset += course_count
    groups = [ExaminationGroup.objects.create(institution_id=period.institution_id, period=period, number=number) for number in range(1, group_count + 1)]
    period.grouping_calculation = {
        "course_count": len(examinations),
        "available_venue_count": len(venue_ids),
        "candidate_counts": candidate_counts,
        "total_candidate_population": sum(candidate_counts.values()),
        "courses_per_group": min(config.courses_per_group, 2) if len(examinations) <= 10 else config.courses_per_group,
        "institution_max_courses_per_group": config.courses_per_group,
        "group_course_counts": group_course_counts,
        "number_of_groups": group_count,
    }
    period.save(update_fields=["grouping_calculation", "updated_at"])

    seats_by_hall = {
        hall.pk: list(ExaminationSeat.objects.filter(
            institution_id=period.institution_id,
            hall=hall,
            is_active=True,
            block__is_active=True,
        ).select_for_update().select_related("block").order_by("block__display_order", "row_number", "column_number"))
        for hall in all_halls
    }
    overlapping_period_ids = [item.pk for item in locked_periods if item.pk != period.pk]
    occupied_elsewhere = set(StudentExamAllocation.objects.filter(
        institution_id=period.institution_id,
        period_id__in=overlapping_period_ids,
        seat__isnull=False,
    ).values_list("seat_id", flat=True))
    error = None
    final_accepted = None
    maximum_halls = max((len(examination.venue_names or []) for examination in examinations), default=0)
    for attempt in range(max(12, maximum_halls + 1)):
        accepted = []
        loads = _HallLoads()
        trial_seats_by_hall = {hall_id: list(hall_seats) for hall_id, hall_seats in seats_by_hall.items()}
        loads.seat_ids.update(occupied_elsewhere)
        loads.capacity_by_hall = {
            hall_id: sum(seat.pk not in occupied_elsewhere for seat in hall_seats)
            for hall_id, hall_seats in trial_seats_by_hall.items()
        }
        assignment_map = {}
        order = examinations[:]
        random.shuffle(order)
        order.sort(key=lambda exam: len(student_lists[exam.pk]), reverse=True)
        success = True
        for examination in order:
            candidates = student_lists[examination.pk][:]
            random.shuffle(candidates)
            result = _candidate_assignments(
                examination, candidates, group_number_by_examination[examination.pk], groups,
                trial_seats_by_hall, loads, accepted, assignment_map, extra_halls=attempt,
            )
            if result is False:
                success = False
                shortage = max(0, len(candidates) - loads.last_placed_count)
                error = (
                    "Capacity or seating separation rules prevent a complete allocation. "
                    f"{examination.course.code}: {shortage} of {len(candidates)} candidates could not be seated "
                    "using the selected active physical seats."
                )
                break
        if success:
            final_accepted = accepted
            final_assignments = assignment_map
            break
    if final_accepted is None:
        raise ValidationError(error or "Unable to find a valid seating arrangement within the bounded allocation attempts.")

    for assignment in final_assignments.values():
        assignment.save()
    new_by_key = {}
    publication_time = timezone.now() if was_published else None
    for candidate in final_accepted:
        assignment = candidate["assignment"]
        if candidate["seat"]:
            row_number, x_position = _seat_coordinates(candidate["seat"])
            position = {
                "block": candidate["seat"].block.name,
                "block_grid_row": candidate["seat"].block.grid_row,
                "block_grid_column": candidate["seat"].block.grid_column,
                "row": candidate["seat"].row_number,
                "column": candidate["seat"].column_number,
                "y": row_number,
                "x": x_position,
                "seat_number": candidate["seat"].seat_number,
            }
        else:
            position = {"row": None, "x": None, "seat_number": None}
        assignment.planned_candidates += 1
        allocation = StudentExamAllocation.objects.create(
            institution_id=period.institution_id,
            examination=candidate["examination"],
            period=period,
            student=candidate["student"],
            hall_assignment=assignment,
            seat=candidate["seat"],
            position_snapshot=position,
            is_published=was_published,
            published_at=publication_time,
        )
        new_by_key[(candidate["examination"].pk, candidate["student"].pk)] = allocation
    for assignment in final_assignments.values():
        assignment.save(update_fields=["planned_candidates", "updated_at"])
    affected_keys = set()
    for key, old_allocation in old_by_key.items():
        current = new_by_key.get(key)
        if current is None or _allocation_signature(old_allocation) != _allocation_signature(current):
            affected_keys.add(key)
    for key, current in new_by_key.items():
        old_allocation = old_by_key.get(key)
        if old_allocation is None or _allocation_signature(old_allocation) != _allocation_signature(current):
            affected_keys.add(key)
    if was_published:
        _preserve_or_schedule_revision_reminders(period, new_by_key, old_by_key, old_reminders, affected_keys)
        affected_student_ids = {student_id for _examination_id, student_id in affected_keys}
        DailyExamCard.objects.filter(
        institution_id=period.institution_id,
        student_id__in=affected_student_ids,
        exam_date=period.exam_date,
        is_superseded=False,
    ).update(is_superseded=True)
        for key in set(old_by_key) - set(new_by_key):
            old_allocation = old_by_key[key]
            transaction.on_commit(lambda allocation=old_allocation: _notify_removed_allocation(allocation))
    ExamAllocationAudit.objects.create(
        institution_id=period.institution_id,
        period=period,
        actor=actor,
        action="published_allocation_revised" if was_published else "allocation_regenerated" if old_value else "allocation_generated",
        reason=reason,
        old_value={"allocations": old_value},
        new_value={
            "allocation_count": len(final_accepted),
            "groups": group_count,
            "allocations": [
                {
                    "student_id": allocation.student_id,
                    "course": allocation.examination.course.code,
                    "seat": allocation.assigned_seat_number or None,
                    "hall": allocation.hall_assignment.hall.name,
                    "group": allocation.hall_assignment.group.number,
                }
                for allocation in new_by_key.values()
            ],
        },
    )
    return {
        "allocation_count": len(final_accepted),
        "groups": group_count,
        "courses_per_group": min(config.courses_per_group, 2) if len(examinations) <= 10 else config.courses_per_group,
        "institution_max_courses_per_group": config.courses_per_group,
    }


def _allocation_signature(allocation):
    if allocation.seat_id:
        hall_id = allocation.seat.hall_id
    else:
        hall_id = allocation.hall_assignment.hall_id
    return hall_id, allocation.seat_id, allocation.assigned_seat_number, allocation.hall_assignment.group.number


def _preserve_or_schedule_revision_reminders(period, new_by_key, old_by_key, old_reminders, affected_keys):
    local_start = timezone.make_aware(datetime.combine(period.exam_date, period.starts_at), _institution_zone(period.institution))
    default_due = local_start - timedelta(hours=24)
    now = timezone.now()
    for key, allocation in new_by_key.items():
        changed = key in affected_keys
        channels = [ExamReminderDispatch.Channel.IN_APP]
        if (allocation.student.email or "").strip():
            channels.append(ExamReminderDispatch.Channel.EMAIL)
        for channel in channels:
            prior = old_reminders.get((key[0], key[1], channel))
            if not changed and prior:
                defaults = prior
                if prior["status"] == ExamReminderDispatch.Status.CLAIMED:
                    defaults = {
                        **prior,
                        "status": ExamReminderDispatch.Status.PENDING,
                        "scheduled_for": now,
                        "claimed_at": None,
                    }
            else:
                defaults = {"scheduled_for": now if changed else default_due}
            ExamReminderDispatch.objects.get_or_create(
                institution_id=period.institution_id,
                allocation=allocation,
                channel=channel,
                defaults=defaults,
            )


def _notify_removed_allocation(allocation):
    from django.urls import reverse

    body = (
        "An examination arrangement has been withdrawn.\n"
        f"Course: {allocation.examination.course.code}\n"
        f"Date: {allocation.period.exam_date:%d %B %Y}\n"
        f"Time: {allocation.period.starts_at:%I:%M %p} - {allocation.period.ends_at:%I:%M %p}\n"
        "Please check EduConnect for your updated examination arrangements."
    )
    try:
        create_alert(
            allocation.student, UserAlert.AlertType.EXAMINATION, "Examination allocation updated", body,
            reverse("portal:exam-seat-dashboard"), f"exam-allocation-removed:{allocation.pk}",
        )
        if (allocation.student.email or "").strip():
            send_mail(
                subject=f"EduConnect examination allocation update: {allocation.examination.course.code}",
                message=body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[allocation.student.email],
                fail_silently=False,
            )
    except Exception:
        logger.exception("Unable to notify student about removed exam allocation allocation_id=%s", allocation.pk)


def _institution_zone(institution):
    try:
        return ZoneInfo(institution.timezone or settings.TIME_ZONE)
    except ZoneInfoNotFoundError:
        return ZoneInfo(settings.TIME_ZONE)


@transaction.atomic
def publish_period_allocations(period, actor):
    period = ExaminationPeriod.objects.select_for_update().get(pk=period.pk, institution_id=period.institution_id)
    if period.status == ExaminationPeriod.Status.PUBLISHED:
        return period.allocations.count()
    examinations = list(period.examinations.select_related("course").order_by("course__code"))
    if not examinations:
        raise ValidationError("Add at least one course to this section before publishing.")
    allocations = list(period.allocations.select_related(
        "student", "examination__course", "hall_assignment__hall", "seat",
    ))
    if not allocations:
        raise ValidationError("Generate valid seat allocations before publishing this period.")
    allocations_by_exam = defaultdict(list)
    for allocation in allocations:
        allocations_by_exam[allocation.examination_id].append(allocation)
        if not allocation.seat_id or not allocation.seat.is_active:
            raise ValidationError("Every candidate must have an active physical seat before this section can be published.")
    for examination in examinations:
        eligible_count = eligible_exam_candidate_count(examination.course, period.academic_session)
        allocated_count = len(allocations_by_exam[examination.pk])
        if allocated_count != eligible_count:
            mismatch = (
                f"{eligible_count - allocated_count} eligible candidates do not have a seat"
                if allocated_count < eligible_count
                else f"{allocated_count - eligible_count} candidates no longer have an active registration"
            )
            raise ValidationError(
                f"{examination.course.code} allocations do not match the current registrations: {mismatch}. "
                "Regenerate allocations before publishing."
            )
    now = timezone.now()
    StudentExamAllocation.objects.filter(pk__in=[allocation.pk for allocation in allocations]).update(is_published=True, published_at=now)
    period.status = ExaminationPeriod.Status.PUBLISHED
    period.save(update_fields=["status", "updated_at"])
    local_exam_start = timezone.make_aware(datetime.combine(period.exam_date, period.starts_at), _institution_zone(period.institution))
    reminder_at = local_exam_start - timedelta(hours=24)
    for allocation in allocations:
        ExamReminderDispatch.objects.get_or_create(
            institution_id=period.institution_id,
            allocation=allocation,
            channel=ExamReminderDispatch.Channel.IN_APP,
            defaults={"scheduled_for": reminder_at},
        )
        if (allocation.student.email or "").strip():
            ExamReminderDispatch.objects.get_or_create(
                institution_id=period.institution_id,
                allocation=allocation,
                channel=ExamReminderDispatch.Channel.EMAIL,
                defaults={"scheduled_for": reminder_at},
            )
    ExamAllocationAudit.objects.create(
        institution_id=period.institution_id,
        period=period,
        actor=actor,
        action="allocation_published",
        new_value={"allocation_count": len(allocations)},
    )
    return len(allocations)


def _reminder_content(allocation):
    examination = allocation.examination
    period = allocation.period
    seat_line = f"Your allocated seat: {allocation.assigned_seat_number}." if allocation.seat_id else "No physical seat allocation."
    group = allocation.hall_assignment.group.number
    return (
        "EDUCONNECT EXAMINATION REMINDER\n"
        "Your examination is tomorrow.\n"
        f"Course: {examination.course.code} — {examination.title}\n"
        f"Date: {period.exam_date:%d %B %Y}.\n"
        f"Time: {period.starts_at:%I:%M %p} – {period.ends_at:%I:%M %p}.\n"
        f"Venue: {allocation.hall_assignment.hall.name}.\n"
        f"Group: {group}.\n{seat_line}\n"
        "Your daily examination card is available in EduConnect."
    )


def dispatch_due_exam_reminders(now=None, limit=500):
    now = now or timezone.now()
    summary = {"attempted": 0, "sent": 0, "failed": 0}
    stale_claim_before = now - timedelta(minutes=10)
    with transaction.atomic():
        due = list(ExamReminderDispatch.objects.filter(
            allocation__is_published=True,
        ).filter(
            Q(
                status=ExamReminderDispatch.Status.PENDING,
                scheduled_for__lte=now,
            )
            | Q(
                status=ExamReminderDispatch.Status.CLAIMED,
                claimed_at__lte=stale_claim_before,
            )
        ).select_related(
            "allocation__student", "allocation__examination__course", "allocation__period__institution",
            "allocation__hall_assignment__hall", "allocation__hall_assignment__group",
        ).order_by("scheduled_for", "pk").select_for_update(skip_locked=True)[:max(1, min(limit, 1000))])
        for dispatch in due:
            dispatch.status = ExamReminderDispatch.Status.CLAIMED
            dispatch.claimed_at = now
            dispatch.attempt_count += 1
            dispatch.save(update_fields=["status", "claimed_at", "attempt_count", "updated_at"])

    for dispatch in due:
        summary["attempted"] += 1
        try:
            allocation = dispatch.allocation
            content = _reminder_content(allocation)
            if dispatch.channel == ExamReminderDispatch.Channel.IN_APP:
                alert = create_alert(
                    allocation.student,
                    UserAlert.AlertType.EXAMINATION,
                    "Your examination is tomorrow",
                    content,
                    reverse(
                        "portal:student-daily-exam-card",
                        args=[allocation.period.exam_date.isoformat()],
                    ),
                    f"exam-reminder:{allocation.pk}",
                )
                if not alert:
                    raise RuntimeError("The in-app examination reminder could not be created.")
            else:
                send_mail(
                    subject=f"EduConnect examination reminder: {allocation.examination.course.code}",
                    message=content,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[allocation.student.email],
                    fail_silently=False,
                )
            ExamReminderDispatch.objects.filter(pk=dispatch.pk).update(
                status=ExamReminderDispatch.Status.SENT,
                claimed_at=None,
                delivered_at=timezone.now(),
                last_error="",
            )
            summary["sent"] += 1
        except Exception as exc:
            logger.exception("Examination reminder failed dispatch_id=%s", dispatch.pk)
            retry = dispatch.attempt_count < 5
            ExamReminderDispatch.objects.filter(pk=dispatch.pk).update(
                status=ExamReminderDispatch.Status.PENDING if retry else ExamReminderDispatch.Status.FAILED,
                claimed_at=None,
                scheduled_for=now + timedelta(minutes=5) if retry else dispatch.scheduled_for,
                last_error=exc.__class__.__name__,
            )
            summary["failed"] += 1
    return summary


def card_for_student_day(student, session, exam_date):
    latest = DailyExamCard.objects.filter(
        institution_id=student.institution_id,
        student=student,
        exam_date=exam_date,
        is_superseded=False,
    ).order_by("-version").first()
    if latest:
        return latest
    version = (DailyExamCard.objects.filter(
        institution_id=student.institution_id,
        student=student,
        exam_date=exam_date,
    ).order_by("-version").values_list("version", flat=True).first() or 0) + 1
    return DailyExamCard.objects.create(
        institution_id=student.institution_id,
        student=student,
        academic_session=session,
        exam_date=exam_date,
        version=version,
    )
