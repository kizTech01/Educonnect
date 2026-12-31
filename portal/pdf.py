from __future__ import annotations

import struct
import zlib
from io import BytesIO
from math import ceil


PAGE_WIDTH = 612
PAGE_HEIGHT = 792
LEFT_MARGIN = 54
TOP_MARGIN = 72
BOTTOM_MARGIN = 54
LINE_HEIGHT = 14
TITLE_SIZE = 16
BODY_SIZE = 11

CARD_WIDTH = 760
CARD_HEIGHT = 430
CARD_MARGIN = 24

def _rgb(red: float, green: float, blue: float) -> str:
    return f"{red:.3f} {green:.3f} {blue:.3f}"


def _escape_pdf_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _estimate_text_width(text: str, size: float, *, bold: bool = False) -> float:
    if not text:
        return 0
    factor = 0.56 if bold else 0.52
    return len(text) * size * factor


def _fit_font_size(text: str, max_width: float, start_size: float, *, bold: bool = False, minimum: float = 6.5) -> float:
    estimated_width = _estimate_text_width(text, start_size, bold=bold)
    if estimated_width <= max_width:
        return start_size
    scaled = start_size * max_width / estimated_width
    return max(minimum, scaled)


def _wrap_pdf_text(text: str, max_width: float, size: float, *, bold: bool = False, max_lines: int | None = None) -> list[str]:
    value = (text or "").strip()
    if not value:
        return [""]

    words = value.split()
    lines: list[str] = []
    current = words[0]

    for word in words[1:]:
        candidate = f"{current} {word}"
        if _estimate_text_width(candidate, size, bold=bold) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word

    lines.append(current)

    if max_lines is not None and len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1].rstrip()
        if not last.endswith("..."):
            last = f"{last}..."
        lines[-1] = last

    return lines


def _text_lines(x: float, y: float, text: str, *, font: str = "F1", size: float = 10, color: str | None = None):
    commands = []
    if color:
        commands.append(f"{color} rg")
    commands.extend(
        [
            "BT",
            f"/{font} {size} Tf",
            f"{x:.2f} {y:.2f} Td",
            f"({_escape_pdf_text(text)}) Tj",
            "ET",
        ]
    )
    return commands


def _centered_text(center_x: float, y: float, text: str, *, font: str = "F1", size: float = 10, color: str | None = None, bold: bool = False):
    width = _estimate_text_width(text, size, bold=bold)
    return _text_lines(max(0, center_x - (width / 2)), y, text, font=font, size=size, color=color)


def _rect_commands(
    x: float,
    y: float,
    width: float,
    height: float,
    *,
    fill: str | None = None,
    stroke: str | None = None,
    line_width: float | None = None,
):
    commands = []
    if line_width is not None:
        commands.append(f"{line_width} w")
    if fill:
        commands.append(f"{fill} rg")
    if stroke:
        commands.append(f"{stroke} RG")
    commands.append(f"{x:.2f} {y:.2f} {width:.2f} {height:.2f} re")
    if fill and stroke:
        commands.append("B")
    elif fill:
        commands.append("f")
    else:
        commands.append("S")
    return commands


def _line_commands(x1: float, y1: float, x2: float, y2: float, *, stroke: str, line_width: float = 1):
    return [
        f"{line_width} w",
        f"{stroke} RG",
        f"{x1:.2f} {y1:.2f} m",
        f"{x2:.2f} {y2:.2f} l",
        "S",
    ]


def _load_png_bytes(data: bytes):
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None

    position = 8
    width = height = bit_depth = color_type = None
    idat_parts: list[bytes] = []

    while position + 8 <= len(data):
        length = struct.unpack(">I", data[position : position + 4])[0]
        position += 4
        chunk_type = data[position : position + 4]
        position += 4
        chunk_data = data[position : position + length]
        position += length + 4

        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(">IIBBBBB", chunk_data)
            if compression != 0 or filter_method != 0 or interlace != 0:
                return None
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if not width or not height or bit_depth != 8 or color_type not in {2, 6}:
        return None

    raw = zlib.decompress(b"".join(idat_parts))
    channels = 3 if color_type == 2 else 4
    stride = width * channels
    pixels = bytearray()
    previous_row = bytearray(stride)
    index = 0

    for _ in range(height):
        if index >= len(raw):
            return None
        filter_type = raw[index]
        index += 1
        row = bytearray(raw[index : index + stride])
        index += stride

        if filter_type == 1:
            for i in range(channels, stride):
                row[i] = (row[i] + row[i - channels]) & 0xFF
        elif filter_type == 2:
            for i in range(stride):
                row[i] = (row[i] + previous_row[i]) & 0xFF
        elif filter_type == 3:
            for i in range(stride):
                left = row[i - channels] if i >= channels else 0
                up = previous_row[i]
                row[i] = (row[i] + ((left + up) // 2)) & 0xFF
        elif filter_type == 4:
            for i in range(stride):
                left = row[i - channels] if i >= channels else 0
                up = previous_row[i]
                up_left = previous_row[i - channels] if i >= channels else 0
                predictor = left + up - up_left
                pa = abs(predictor - left)
                pb = abs(predictor - up)
                pc = abs(predictor - up_left)
                nearest = left if pa <= pb and pa <= pc else up if pb <= pc else up_left
                row[i] = (row[i] + nearest) & 0xFF
        elif filter_type != 0:
            return None

        if channels == 4:
            for i in range(0, stride, 4):
                red, green, blue, alpha = row[i : i + 4]
                pixels.extend(
                    [
                        (red * alpha + 255 * (255 - alpha)) // 255,
                        (green * alpha + 255 * (255 - alpha)) // 255,
                        (blue * alpha + 255 * (255 - alpha)) // 255,
                    ]
                )
        else:
            pixels.extend(row)

        previous_row = row

    return width, height, zlib.compress(bytes(pixels)), "FlateDecode"


def _load_png_image(image_bytes: bytes | None):
    if not image_bytes:
        return None
    try:
        return _load_png_bytes(image_bytes)
    except (ValueError, struct.error, zlib.error):
        return None


def _load_jpeg_image(data: bytes | None):
    if not data:
        return None
    if not data.startswith(b"\xff\xd8"):
        return None

    position = 2
    sof_markers = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    while position + 9 <= len(data):
        if data[position] != 0xFF:
            position += 1
            continue
        while position < len(data) and data[position] == 0xFF:
            position += 1
        if position >= len(data):
            break
        marker = data[position]
        position += 1
        if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            continue
        if position + 2 > len(data):
            break
        segment_length = struct.unpack(">H", data[position : position + 2])[0]
        if segment_length < 2 or position + segment_length > len(data):
            break
        if marker in sof_markers:
            height, width = struct.unpack(">HH", data[position + 3 : position + 7])
            components = data[position + 7]
            if width and height and components == 3:
                return width, height, data, "DCTDecode"
            return None
        position += segment_length
    return None


def _load_passport_photo(passport_photo_bytes: bytes | None):
    return _load_png_image(passport_photo_bytes) or _load_jpeg_image(passport_photo_bytes)


def _load_logo(logo_bytes: bytes | None):
    """Load only the logo supplied for the institution issuing this document."""
    return _load_png_image(logo_bytes) or _load_jpeg_image(logo_bytes)


def _make_qr_code(verification_url: str | None):
    """Return a PDF-compatible QR PNG for the public card verification URL."""
    if not verification_url:
        return None
    try:
        import qrcode

        image = qrcode.make(verification_url)
        output = BytesIO()
        image.convert("RGB").save(output, format="PNG")
        return _load_png_bytes(output.getvalue())
    except (ImportError, OSError, ValueError):
        # The card remains usable if a deployment has not yet installed the
        # optional QR renderer; requirements installs it in normal deployments.
        return None


def _build_image_object(image_data: bytes, width: int, height: int, image_filter: str) -> bytes:
    return (
        f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
        f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /{image_filter} "
        f"/Length {len(image_data)} >>\nstream\n".encode("ascii")
        + image_data
        + b"\nendstream"
    )


def build_exam_card_pdf(
    *,
    school_name: str,
    card_title: str,
    session_label: str | None = None,
    fields: list[tuple[str, str]],
    registered_courses: list[str] | None = None,
    portrait_text: str | None = None,
    passport_photo_bytes: bytes | None = None,
    school_logo_bytes: bytes | None = None,
    verification_url: str | None = None,
    a4: bool = False,
    courses_heading: str = "REGISTERED COURSES",
    examinations: list[dict[str, str]] | None = None,
) -> bytes:
    student_rows = [(label, value) for label, value in fields if label not in {"Department", "Clearance"}][:7] or [("Details", "")]
    page_width = 595 if a4 else CARD_WIDTH
    examinations = [item for item in (examinations or []) if isinstance(item, dict)]
    course_entries = [course.strip() for course in (registered_courses or []) if course and course.strip()]
    if not course_entries and not examinations:
        course_entries = ["No registered courses found."]
    wrapped_courses = [_wrap_pdf_text(course, page_width - (CARD_MARGIN * 2) - 32, 9.0, max_lines=2) for course in course_entries]
    course_line_count = sum(len(lines) for lines in wrapped_courses)
    if examinations:
        course_line_count = len(examinations) * 4
    student_height = 166
    context_height = 50
    section_gap = 16
    if a4:
        course_y = 24
        context_y = 500
        student_y = context_y - student_height - section_gap
        desired_course_height = 32 + (len(examinations) * 42) if examinations else max(94, 44 + (course_line_count * 14))
        course_box_height = min(student_y - section_gap - course_y, max(94, desired_course_height))
        card_height = PAGE_HEIGHT + 50
        page_height = 842
    else:
        course_y = 24
        course_box_height = max(94, 28 + (course_line_count * 14))
        student_y = course_y + course_box_height + section_gap
        context_y = student_y + student_height + section_gap
        card_height = context_y + context_height + 128
        page_height = card_height

    logo = _load_logo(school_logo_bytes)
    passport_photo = _load_passport_photo(passport_photo_bytes)
    qr_code = _make_qr_code(verification_url)

    commands: list[str] = ["q"]
    commands.extend(_rect_commands(0, 0, page_width, page_height, fill=_rgb(0.998, 0.999, 0.996), stroke=_rgb(0.13, 0.52, 0.22), line_width=2.2))
    commands.extend(_rect_commands(0, page_height - 12, page_width, 12, fill=_rgb(0.13, 0.52, 0.22)))

    if logo:
        logo_width, logo_height, _, _ = logo
        render_width = 52
        render_height = render_width * (logo_height / logo_width)
        logo_x = (page_width - render_width) / 2
        logo_y = page_height - 70
        commands.extend(
            [
                "q",
                f"{render_width:.2f} 0 0 {render_height:.2f} {logo_x:.2f} {logo_y:.2f} cm",
                "/Im1 Do",
                "Q",
            ]
        )
    else:
        commands.extend(
            [
                "0.13 0.52 0.22 rg",
                f"{(page_width / 2) - 18:.2f} {page_height - 70:.2f} 36 24 re f",
            ]
        )
        school_mark = "".join(part[0] for part in school_name.split()[:3]).upper() or "EC"
        commands.extend(_centered_text(page_width / 2, page_height - 62, school_mark, font="F2", size=10, color=_rgb(1, 1, 1), bold=True))

    school_y = page_height - 92
    title_y = page_height - 112

    commands.extend(_centered_text(page_width / 2, school_y, school_name, font="F2", size=13.0, color=_rgb(0.08, 0.18, 0.10), bold=True))
    commands.extend(_centered_text(page_width / 2, title_y, card_title.upper(), font="F2", size=9.8, color=_rgb(0.13, 0.52, 0.22), bold=True))
    if qr_code:
        qr_width, qr_height, _, _ = qr_code
        render_size = 58
        scale = min(render_size / qr_width, render_size / qr_height)
        rendered_width, rendered_height = qr_width * scale, qr_height * scale
        qr_x, qr_y = page_width - CARD_MARGIN - rendered_width, page_height - 112
        commands.extend(_rect_commands(qr_x - 3, qr_y - 3, rendered_width + 6, rendered_height + 6, fill=_rgb(1, 1, 1), stroke=_rgb(0.40, 0.55, 0.42), line_width=0.5))
        commands.extend(["q", f"{rendered_width:.2f} 0 0 {rendered_height:.2f} {qr_x:.2f} {qr_y:.2f} cm", "/Im3 Do", "Q"])
        commands.extend(_centered_text(qr_x + (rendered_width / 2), qr_y - 11, "SCAN TO VERIFY", font="F2", size=5.2, color=_rgb(0.13, 0.52, 0.22), bold=True))

    context_x = CARD_MARGIN
    context_w = page_width - (CARD_MARGIN * 2)
    context_columns = [
        ("DEPARTMENT", next((value for label, value in fields if label == "Department"), "-")),
        ("SESSION", session_label or "-"),
    ]
    context_col_w = context_w / len(context_columns)
    commands.extend(_rect_commands(context_x, context_y, context_w, context_height, fill=_rgb(0.94, 0.98, 0.94), stroke=_rgb(0.13, 0.52, 0.22), line_width=0.9))
    for index, (label, value) in enumerate(context_columns):
        column_x = context_x + (index * context_col_w)
        if index:
            commands.extend(_line_commands(column_x, context_y, column_x, context_y + context_height, stroke=_rgb(0.62, 0.75, 0.63), line_width=0.6))
        commands.extend(_text_lines(column_x + 12, context_y + 31, label, font="F2", size=7.4, color=_rgb(0.13, 0.52, 0.22)))
        value_size = _fit_font_size(value, context_col_w - 24, 8.8, bold=True)
        commands.extend(_text_lines(column_x + 12, context_y + 13, value or "-", font="F2", size=value_size, color=_rgb(0.12, 0.12, 0.12)))

    photo_x = CARD_MARGIN + 2
    photo_y = student_y + 12
    photo_w = 122
    photo_h = student_height - 20
    commands.extend(_rect_commands(photo_x, photo_y, photo_w, photo_h, fill=_rgb(0.985, 0.995, 0.985), stroke=_rgb(0.38, 0.38, 0.38), line_width=1.0))
    commands.extend(_rect_commands(photo_x + 4, photo_y + 4, photo_w - 8, photo_h - 8, fill=_rgb(1, 1, 1), stroke=_rgb(0.72, 0.72, 0.72), line_width=0.6))
    if passport_photo:
        photo_width, photo_height, _, _ = passport_photo
        available_width = photo_w - 8
        available_height = photo_h - 8
        scale = min(available_width / photo_width, available_height / photo_height)
        render_width = photo_width * scale
        render_height = photo_height * scale
        render_x = photo_x + 4 + ((available_width - render_width) / 2)
        render_y = photo_y + 4 + ((available_height - render_height) / 2)
        commands.extend(
            [
                "q",
                f"{render_width:.2f} 0 0 {render_height:.2f} {render_x:.2f} {render_y:.2f} cm",
                "/Im2 Do",
                "Q",
            ]
        )
    else:
        portrait_label = portrait_text or "STUDENT"
        initials = "".join(part[0] for part in portrait_label.split()[:2]).upper() or "ST"
        commands.extend(_centered_text(photo_x + (photo_w / 2), photo_y + 78, initials, font="F2", size=26, color=_rgb(0.13, 0.52, 0.22), bold=True))
        commands.extend(_centered_text(photo_x + (photo_w / 2), photo_y + 18, "UPLOAD PASSPORT", font="F2", size=7.1, color=_rgb(0.3, 0.3, 0.3), bold=True))

    table_x = 172
    table_y = student_y + 12
    table_w = page_width - table_x - CARD_MARGIN - 2
    table_h = student_height - 20
    row_h = table_h / len(student_rows)
    label_w = 150
    value_w = table_w - label_w

    commands.extend(_text_lines(table_x, table_y + table_h + 7, "STUDENT INFORMATION", font="F2", size=8.0, color=_rgb(0.13, 0.52, 0.22)))

    for index, (label, value) in enumerate(student_rows):
        row_y = table_y + table_h - ((index + 1) * row_h)
        row_fill = _rgb(0.995, 0.998, 0.994) if index % 2 else _rgb(1, 1, 1)
        commands.extend(_rect_commands(table_x, row_y, table_w, row_h, fill=row_fill, stroke=_rgb(0.58, 0.58, 0.58), line_width=0.8))
        commands.extend(_rect_commands(table_x, row_y, label_w, row_h, fill=_rgb(0.92, 0.97, 0.93), stroke=_rgb(0.58, 0.58, 0.58), line_width=0.8))
        commands.extend(_line_commands(table_x + label_w, row_y, table_x + label_w, row_y + row_h, stroke=_rgb(0.58, 0.58, 0.58), line_width=0.6))

        label_size = _fit_font_size(label, label_w - 12, 9.0, bold=True)
        value_size = _fit_font_size(value, value_w - 14, 9.4)
        baseline = row_y + (row_h / 2) - 3.4
        commands.extend(_text_lines(table_x + 10, baseline, label, font="F2", size=label_size, color=_rgb(0.1, 0.1, 0.1)))
        commands.extend(_text_lines(table_x + label_w + 10, baseline, value or "-", font="F1", size=value_size, color=_rgb(0.18, 0.18, 0.18)))

    commands.extend(_rect_commands(CARD_MARGIN, course_y, page_width - (CARD_MARGIN * 2), course_box_height, fill=_rgb(0.98, 0.99, 0.98), stroke=_rgb(0.58, 0.58, 0.58), line_width=0.9))
    commands.extend(_rect_commands(CARD_MARGIN, course_y + course_box_height - 24, page_width - (CARD_MARGIN * 2), 24, fill=_rgb(0.13, 0.52, 0.22), stroke=_rgb(0.13, 0.52, 0.22), line_width=0.9))
    commands.extend(_text_lines(CARD_MARGIN + 14, course_y + course_box_height - 8, courses_heading, font="F2", size=8.4, color=_rgb(1, 1, 1)))

    if examinations:
        entry_top = course_y + course_box_height - 30
        seat_x = page_width - CARD_MARGIN - 146
        text_x = CARD_MARGIN + 18
        text_width = seat_x - text_x - 12
        for index, examination in enumerate(examinations):
            entry_bottom = entry_top - 40 - (index * 42)
            commands.extend(_rect_commands(
                CARD_MARGIN + 8, entry_bottom, page_width - (CARD_MARGIN * 2) - 16, 40,
                fill=_rgb(1, 1, 1), stroke=_rgb(0.72, 0.79, 0.73), line_width=0.65,
            ))
            commands.extend(_text_lines(text_x, entry_bottom + 31, str(examination.get("time", "")), font="F2", size=6.7, color=_rgb(0.13, 0.52, 0.22)))
            code = str(examination.get("course_code", ""))
            code_size = _fit_font_size(code, text_width, 10.5, bold=True)
            commands.extend(_text_lines(text_x, entry_bottom + 19, code, font="F2", size=code_size, color=_rgb(0.08, 0.18, 0.10)))
            title = str(examination.get("course_title", ""))
            title_lines = _wrap_pdf_text(title, text_width, 6.6, max_lines=1)
            commands.extend(_text_lines(text_x, entry_bottom + 9, title_lines[0] if title_lines else "", font="F1", size=6.6, color=_rgb(0.20, 0.20, 0.20)))
            venue_line = f"VENUE: {examination.get('venue', '')}  |  GROUP: {examination.get('group', '')}"
            venue_lines = _wrap_pdf_text(venue_line, text_width, 5.8, max_lines=1)
            commands.extend(_text_lines(text_x, entry_bottom + 1, venue_lines[0] if venue_lines else "", font="F1", size=5.8, color=_rgb(0.25, 0.25, 0.25)))
            commands.extend(_rect_commands(seat_x, entry_bottom + 7, 130, 25, fill=_rgb(0.91, 0.97, 0.92), stroke=_rgb(0.13, 0.52, 0.22), line_width=0.7))
            seat_number = str(examination.get("seat_number", "") or "NO PHYSICAL SEAT ALLOCATION")
            if seat_number == "NO PHYSICAL SEAT ALLOCATION":
                commands.extend(_centered_text(seat_x + 65, entry_bottom + 18, seat_number, font="F2", size=5.8, color=_rgb(0.13, 0.35, 0.2), bold=True))
            else:
                commands.extend(_centered_text(seat_x + 65, entry_bottom + 25, "SEAT NUMBER", font="F2", size=5.2, color=_rgb(0.13, 0.52, 0.22), bold=True))
                commands.extend(_centered_text(seat_x + 65, entry_bottom + 12, seat_number, font="F2", size=10.8, color=_rgb(0.08, 0.18, 0.10), bold=True))
    else:
        course_text_y = course_y + course_box_height - 40
        for index, lines in enumerate(wrapped_courses, start=1):
            for line_index, line in enumerate(lines):
                prefix = f"{index}. " if line_index == 0 else "   "
                line_size = 9.0 if line_index == 0 else 8.6
                commands.extend(
                    _text_lines(
                        CARD_MARGIN + 16,
                        course_text_y,
                        f"{prefix}{line}",
                        font="F1",
                        size=line_size,
                        color=_rgb(0.18, 0.18, 0.18),
                    )
                )
                course_text_y -= 14

    commands.append("Q")

    content = "\n".join(commands).encode("latin-1", errors="replace")
    objects: list[bytes] = []
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(b"")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")

    image_object_id = None
    if logo:
        logo_width, logo_height, logo_bytes, logo_filter = logo
        image_object_id = len(objects) + 1
        objects.append(_build_image_object(logo_bytes, logo_width, logo_height, logo_filter))

    passport_image_object_id = None
    if passport_photo:
        photo_width, photo_height, photo_bytes, photo_filter = passport_photo
        passport_image_object_id = len(objects) + 1
        objects.append(_build_image_object(photo_bytes, photo_width, photo_height, photo_filter))

    qr_image_object_id = None
    if qr_code:
        qr_width, qr_height, qr_bytes, qr_filter = qr_code
        qr_image_object_id = len(objects) + 1
        objects.append(_build_image_object(qr_bytes, qr_width, qr_height, qr_filter))

    content_object_id = len(objects) + 1
    objects.append(b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n" + content + b"\nendstream")

    page_object_id = len(objects) + 1
    resources = ["/Font << /F1 3 0 R /F2 4 0 R >>"]
    image_resources = []
    if image_object_id:
        image_resources.append(f"/Im1 {image_object_id} 0 R")
    if passport_image_object_id:
        image_resources.append(f"/Im2 {passport_image_object_id} 0 R")
    if qr_image_object_id:
        image_resources.append(f"/Im3 {qr_image_object_id} 0 R")
    if image_resources:
        resources.append(f"/XObject << {' '.join(image_resources)} >>")
    objects.append(
        (
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w} {h}] "
            "/Resources << {resources} >> /Contents {content} 0 R >>"
        ).format(
            w=page_width,
            h=page_height,
            resources=" ".join(resources),
            content=content_object_id,
        ).encode("ascii")
    )
    objects[1] = f"<< /Type /Pages /Kids [{page_object_id} 0 R] /Count 1 >>".encode("ascii")

    pdf = [b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"]
    offsets = [0]
    current_offset = len(pdf[0])
    for object_number, body in enumerate(objects, start=1):
        obj_bytes = f"{object_number} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
        offsets.append(current_offset)
        pdf.append(obj_bytes)
        current_offset += len(obj_bytes)

    xref_offset = current_offset
    xref = [f"xref\n0 {len(objects) + 1}\n".encode("ascii"), b"0000000000 65535 f \n"]
    for offset in offsets[1:]:
        xref.append(f"{offset:010d} 00000 n \n".encode("ascii"))
    xref.append(
        (
            "trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{startxref}\n%%EOF\n"
        ).format(size=len(objects) + 1, startxref=xref_offset).encode("ascii")
    )

    pdf.extend(xref)
    return b"".join(pdf)


def build_exam_timetable_pdf(
    *,
    institution_name: str,
    department_name: str,
    session_name: str,
    semester_name: str,
    rows: list[dict],
    school_logo_bytes: bytes | None = None,
) -> bytes:
    """Render an institution-branded, grid-based examination timetable."""
    page_width = 595
    page_height = 842
    left = 28
    table_width = page_width - (left * 2)
    day_column_width = 96
    navy = _rgb(0.08, 0.16, 0.34)
    light_blue = _rgb(0.92, 0.94, 0.97)
    grid = _rgb(0.57, 0.64, 0.74)
    body = _rgb(0.14, 0.15, 0.17)
    grouped_rows = rows or []
    time_slots = sorted({slot for row in grouped_rows for slot in row.get("slots", {})})
    if not time_slots:
        time_slots = [(None, None)]
    slot_groups = [time_slots[index:index + 3] for index in range(0, len(time_slots), 3)]
    if not slot_groups:
        slot_groups = [[(None, None)]]

    expanded_rows: list[dict] = []
    for row in grouped_rows:
        largest_cell = max((len(examinations) for examinations in row.get("slots", {}).values()), default=0)
        continuation_count = max(1, ceil(largest_cell / 8))
        for continuation_index in range(continuation_count):
            start = continuation_index * 8
            end = start + 8
            expanded_rows.append({
                "date": row["date"],
                "continued": continuation_index > 0,
                "slots": {
                    slot: row.get("slots", {}).get(slot, [])[start:end]
                    for slot in time_slots
                },
            })

    pages: list[tuple[list[dict], list[tuple]]] = []
    table_top = 638
    available_height = 470
    for slots in slot_groups:
        page_rows: list[dict] = []
        used_height = 0
        for row in expanded_rows:
            max_entries = max((len(row.get("slots", {}).get(slot, [])) for slot in slots), default=0)
            row_height = max(68, 50 * max_entries + 10)
            if page_rows and used_height + row_height > available_height:
                pages.append((page_rows, slots))
                page_rows = []
                used_height = 0
            page_rows.append({**row, "_height": min(row_height, available_height)})
            used_height += min(row_height, available_height)
        if page_rows or not grouped_rows:
            pages.append((page_rows, slots))

    logo = _load_logo(school_logo_bytes)
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>"]
    logo_object_id = None
    if logo:
        logo_width, logo_height, logo_bytes, logo_filter = logo
        logo_object_id = len(objects) + 1
        objects.append(_build_image_object(logo_bytes, logo_width, logo_height, logo_filter))

    page_object_ids: list[int] = []
    for page_number, (page_rows, slots) in enumerate(pages, start=1):
        commands: list[str] = ["q"]
        if logo:
            logo_width, logo_height, _, _ = logo
            render_width = 42
            render_height = min(42, render_width * logo_height / logo_width)
            render_width = render_height * logo_width / logo_height
            commands.extend(["q", f"{render_width:.2f} 0 0 {render_height:.2f} {(page_width - render_width) / 2:.2f} 777 cm", "/TimetableLogo Do", "Q"])
        else:
            initials = "".join(word[0] for word in institution_name.split()[:3]).upper() or "EC"
            commands.extend(_rect_commands(page_width / 2 - 19, 782, 38, 28, fill=navy))
            commands.extend(_centered_text(page_width / 2, 791, initials, font="F2", size=11, color=_rgb(1, 1, 1), bold=True))
        title = f"{semester_name} Examination Timetable" if semester_name else "Examination Timetable"
        commands.extend(_centered_text(page_width / 2, 751, institution_name, font="F2", size=_fit_font_size(institution_name, table_width - 20, 19, bold=True), color=navy, bold=True))
        commands.extend(_centered_text(page_width / 2, 724, title, font="F2", size=13, color=body, bold=True))
        department_line = department_name or "All Departments"
        detail_line = f"{department_line} · All Levels · {session_name} Session"
        commands.extend(_centered_text(page_width / 2, 702, detail_line, font="F1", size=_fit_font_size(detail_line, table_width - 24, 9.8), color=body))
        if len(slot_groups) > 1:
            commands.extend(_centered_text(page_width / 2, 684, f"Time slots {slot_groups.index(slots) + 1} of {len(slot_groups)}", font="F1", size=8, color=body))

        slot_column_width = (table_width - day_column_width) / len(slots)
        header_y = table_top - 36
        commands.extend(_rect_commands(left, header_y, day_column_width, 36, fill=navy, stroke=grid, line_width=0.75))
        commands.extend(_centered_text(left + day_column_width / 2, header_y + 14, "Day / Date", font="F2", size=9.5, color=_rgb(1, 1, 1), bold=True))
        for index, slot in enumerate(slots):
            x = left + day_column_width + (index * slot_column_width)
            commands.extend(_rect_commands(x, header_y, slot_column_width, 36, fill=navy, stroke=grid, line_width=0.75))
            if slot[0] is None:
                label = "Examinations"
            else:
                start = slot[0].strftime("%I:%M %p").lstrip("0")
                end = slot[1].strftime("%I:%M %p").lstrip("0")
                label = f"{start} – {end}"
            commands.extend(_centered_text(x + slot_column_width / 2, header_y + 14, label, font="F2", size=_fit_font_size(label, slot_column_width - 8, 9.3, bold=True), color=_rgb(1, 1, 1), bold=True))

        current_y = header_y
        if not page_rows:
            empty_height = 60
            commands.extend(_rect_commands(left, current_y - empty_height, table_width, empty_height, fill=_rgb(1, 1, 1), stroke=grid, line_width=0.75))
            commands.extend(_centered_text(page_width / 2, current_y - 34, "No examination courses have been scheduled for this session.", font="F1", size=9.5, color=body))
            current_y -= empty_height
        for row in page_rows:
            row_height = row["_height"]
            row_bottom = current_y - row_height
            exam_date = row["date"]
            commands.extend(_rect_commands(left, row_bottom, day_column_width, row_height, fill=light_blue, stroke=grid, line_width=0.75))
            date_label = exam_date.strftime("%d %b %Y")
            day_label = exam_date.strftime("%A") + (" (continued)" if row.get("continued") else "")
            commands.extend(_centered_text(left + day_column_width / 2, row_bottom + (row_height / 2) + 4, day_label, font="F2", size=_fit_font_size(day_label, day_column_width - 8, 9.6, bold=True), color=body, bold=True))
            commands.extend(_centered_text(left + day_column_width / 2, row_bottom + (row_height / 2) - 11, date_label, font="F1", size=8.5, color=body))
            for index, slot in enumerate(slots):
                x = left + day_column_width + (index * slot_column_width)
                commands.extend(_rect_commands(x, row_bottom, slot_column_width, row_height, fill=_rgb(1, 1, 1), stroke=grid, line_width=0.75))
                examinations = row.get("slots", {}).get(slot, [])
                top = current_y - 11
                content_width = slot_column_width - 12
                for examination in examinations:
                    code = str(examination.get("code", ""))
                    title_lines = _wrap_pdf_text(str(examination.get("title", "")), content_width, 7.3, max_lines=2)
                    halls = str(examination.get("halls", "")) or "Hall to be confirmed"
                    hall_lines = _wrap_pdf_text(halls, content_width, 6.6, max_lines=2)
                    commands.extend(_centered_text(x + slot_column_width / 2, top, code, font="F2", size=_fit_font_size(code, content_width, 10.2, bold=True), color=navy, bold=True))
                    text_y = top - 12
                    for title_line in title_lines:
                        commands.extend(_centered_text(x + slot_column_width / 2, text_y, title_line, font="F1", size=7.3, color=body))
                        text_y -= 9
                    for hall_line in hall_lines:
                        commands.extend(_centered_text(x + slot_column_width / 2, text_y, hall_line, font="F1", size=6.6, color=_rgb(0.35, 0.36, 0.39)))
                        text_y -= 8
                    top = text_y - 5
        commands.extend(_text_lines(left, 54, "Be seated 30 minutes before each paper. Bring your student ID card and exam clearance.", font="F1", size=8.2, color=body))
        commands.extend(_line_commands(left, 35, left + 90, 35, stroke=body, line_width=0.65))
        commands.extend(_text_lines(left, 23, "Exam Officer", font="F1", size=8, color=body))
        commands.extend(_line_commands(page_width - left - 90, 35, page_width - left, 35, stroke=body, line_width=0.65))
        commands.extend(_text_lines(page_width - left - 72, 23, "Head of Department", font="F1", size=8, color=body))
        if len(pages) > 1:
            commands.extend(_centered_text(page_width / 2, 23, f"Page {page_number} of {len(pages)}", font="F1", size=7.5, color=body))
        commands.append("Q")
        content = "\n".join(commands).encode("latin-1", errors="replace")
        content_object_id = len(objects) + 1
        objects.append(b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n" + content + b"\nendstream")
        page_object_id = len(objects) + 1
        page_object_ids.append(page_object_id)
        image_resources = f"/XObject << /TimetableLogo {logo_object_id} 0 R >>" if logo_object_id else ""
        objects.append((
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_width} {page_height}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> {image_resources} >> /Contents {content_object_id} 0 R >>"
        ).encode("ascii"))
    kids = " ".join(f"{page_id} 0 R" for page_id in page_object_ids)
    objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_object_ids)} >>".encode("ascii")
    pdf = [b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"]
    offsets = [0]
    current_offset = len(pdf[0])
    for object_number, body in enumerate(objects, start=1):
        object_bytes = f"{object_number} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
        offsets.append(current_offset)
        pdf.append(object_bytes)
        current_offset += len(object_bytes)
    xref_offset = current_offset
    xref = [f"xref\n0 {len(objects) + 1}\n".encode("ascii"), b"0000000000 65535 f \n"]
    xref.extend(f"{offset:010d} 00000 n \n".encode("ascii") for offset in offsets[1:])
    xref.append(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii"))
    pdf.extend(xref)
    return b"".join(pdf)


def _build_content_stream(title: str, subtitle: str | None, lines: list[str], page_number: int, page_total: int) -> bytes:
    commands = [
        "BT",
        "/F1 16 Tf",
        f"{LEFT_MARGIN} {PAGE_HEIGHT - TOP_MARGIN} Td",
        f"({_escape_pdf_text(title)}) Tj",
    ]
    if subtitle:
        commands.extend(
            [
                "/F1 10 Tf",
                f"0 -18 Td",
                f"({_escape_pdf_text(subtitle)}) Tj",
            ]
        )

    commands.extend(
        [
            f"/F1 {BODY_SIZE} Tf",
            f"0 -26 Td",
        ]
    )

    for line in lines:
        commands.append(f"({_escape_pdf_text(line)}) Tj")
        commands.append(f"0 -{LINE_HEIGHT} Td")

    commands.extend(
        [
            "/F1 9 Tf",
            f"0 -10 Td",
            f"(Page {page_number} of {page_total}) Tj",
            "ET",
        ]
    )
    return "\n".join(commands).encode("latin-1", errors="replace")


def build_pdf_document(title: str, lines: list[str], subtitle: str | None = None) -> bytes:
    usable_height = PAGE_HEIGHT - TOP_MARGIN - BOTTOM_MARGIN - 70
    lines_per_page = max(1, usable_height // LINE_HEIGHT)
    total_pages = max(1, ceil(len(lines) / lines_per_page))
    chunks = [lines[index : index + lines_per_page] for index in range(0, len(lines), lines_per_page)]
    if not chunks:
        chunks = [[]]

    objects: list[bytes] = []
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")

    # Placeholder for the pages tree. The kids array is filled after page objects are known.
    pages_index = len(objects) + 1
    objects.append(b"")

    font_object_id = len(objects) + 1
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    page_object_ids: list[int] = []
    content_object_ids: list[int] = []

    for page_number, chunk in enumerate(chunks, start=1):
        content_object_ids.append(len(objects) + 1)
        content = _build_content_stream(title, subtitle, chunk, page_number, total_pages)
        objects.append(b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n" + content + b"\nendstream")

        page_object_ids.append(len(objects) + 1)
        objects.append(
            (
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w} {h}] "
                "/Resources << /Font << /F1 {font} 0 R >> >> /Contents {content} 0 R >>"
            ).format(w=PAGE_WIDTH, h=PAGE_HEIGHT, font=font_object_id, content=content_object_ids[-1]).encode("ascii")
        )

    kids = " ".join(f"{page_id} 0 R" for page_id in page_object_ids)
    objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_object_ids)} >>".encode("ascii")

    pdf = [b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"]
    offsets = [0]
    current_offset = len(pdf[0])

    for object_number, body in enumerate(objects, start=1):
        obj_bytes = f"{object_number} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
        offsets.append(current_offset)
        pdf.append(obj_bytes)
        current_offset += len(obj_bytes)

    xref_offset = current_offset
    xref = [f"xref\n0 {len(objects) + 1}\n".encode("ascii"), b"0000000000 65535 f \n"]
    for offset in offsets[1:]:
        xref.append(f"{offset:010d} 00000 n \n".encode("ascii"))
    xref.append(
        (
            "trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{startxref}\n%%EOF\n"
        ).format(size=len(objects) + 1, startxref=xref_offset).encode("ascii")
    )

    pdf.extend(xref)
    return b"".join(pdf)
