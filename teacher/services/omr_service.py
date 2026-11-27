"""Template-based OMR reading for the printable offline answer sheet."""

try:
    import cv2
    import numpy as np
except ImportError:  # Keep the rest of Django available until project requirements are installed.
    cv2 = None
    np = None


CANVAS_WIDTH = 1000
CANVAS_HEIGHT = 1414
MARKER_MARGIN_X = 48
MARKER_MARGIN_Y = 48


class OMRProcessingError(ValueError):
    pass


def opencv_available():
    return cv2 is not None and np is not None


def score_answers(student_answers, answer_key, question_ids, question_marks):
    """Return weighted score, maximum marks, percentage, and per-question results."""
    score = 0
    total_marks = 0
    details = {}
    for index, question_id in enumerate(question_ids, start=1):
        key = str(question_id)
        marks = max(1, int(question_marks.get(key, 1)))
        correct = str(answer_key.get(key, "")).strip().upper()
        selected = str(student_answers.get(str(index), "")).strip().upper()
        is_correct = bool(selected and correct and selected == correct)
        total_marks += marks
        score += marks * int(is_correct)
        details[str(index)] = {
            "student_ans": selected or "—",
            "correct_ans": correct,
            "marks": marks,
            "is_correct": is_correct,
        }
    percentage = round(score / total_marks * 100, 1) if total_marks else 0
    return score, total_marks, percentage, details


def _find_markers(binary):
    contours, _ = cv2.findContours(binary, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for contour in contours:
        area = cv2.contourArea(contour)
        if area < binary.shape[0] * binary.shape[1] * 0.00015:
            continue
        perimeter = cv2.arcLength(contour, True)
        polygon = cv2.approxPolyDP(contour, 0.04 * perimeter, True)
        if len(polygon) != 4 or not cv2.isContourConvex(polygon):
            continue
        x, y, width, height = cv2.boundingRect(polygon)
        ratio = width / max(height, 1)
        if 0.75 <= ratio <= 1.25:
            candidates.append((area, (x + width / 2, y + height / 2)))

    # Keep the largest square in each corner region, avoiding inner bubble outlines.
    h, w = binary.shape
    regions = [
        (0, 0, w // 3, h // 3),
        (2 * w // 3, 0, w, h // 3),
        (2 * w // 3, 2 * h // 3, w, h),
        (0, 2 * h // 3, w // 3, h),
    ]
    points = []
    for x1, y1, x2, y2 in regions:
        found = [item for item in candidates if x1 <= item[1][0] < x2 and y1 <= item[1][1] < y2]
        if not found:
            raise OMRProcessingError("Could not locate all four page markers. Re-scan the answer sheet with all corners visible.")
        points.append(max(found, key=lambda item: item[0])[1])
    return np.float32(points)


def _warp_sheet(image_bytes):
    data = np.frombuffer(image_bytes, dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if image is None:
        raise OMRProcessingError("The uploaded file is not a readable image.")
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    binary = cv2.adaptiveThreshold(blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 9)
    source = _find_markers(binary)
    target = np.float32([
        [MARKER_MARGIN_X, MARKER_MARGIN_Y],
        [CANVAS_WIDTH - MARKER_MARGIN_X, MARKER_MARGIN_Y],
        [CANVAS_WIDTH - MARKER_MARGIN_X, CANVAS_HEIGHT - MARKER_MARGIN_Y],
        [MARKER_MARGIN_X, CANVAS_HEIGHT - MARKER_MARGIN_Y],
    ])
    transform = cv2.getPerspectiveTransform(source, target)
    return cv2.warpPerspective(gray, transform, (CANVAS_WIDTH, CANVAS_HEIGHT))


def read_bubbles(image_bytes, question_count):
    """Read the fixed five-column answer grid, returning answers and review flags."""
    if not opencv_available():
        raise OMRProcessingError("OpenCV is missing. Install the project dependencies with `pip install -r requirements.txt` to process OMR sheets.")
    sheet = _warp_sheet(image_bytes)
    answers, review = {}, []
    groups, rows = 5, max(1, int(np.ceil(question_count / 5)))
    # These grid bounds match the printed answer sheet's 12mm horizontal padding
    # and its 195mm-high answer grid. Keep them synchronized with the paper CSS.
    x_start, x_end = 90, 934
    y_start, y_end = 418, 1284
    group_width = (x_end - x_start) / groups
    row_height = (y_end - y_start) / rows
    bubble_radius = max(4, min(8, int(min(group_width / 20, row_height / 10))))
    for qnum in range(1, question_count + 1):
        col, row = (qnum - 1) % groups, (qnum - 1) // groups
        group_x = x_start + (col + 0.5) * group_width
        center_y = y_start + (row + 0.5) * row_height
        spacing = min(28, group_width / 6)
        centers = [int(group_x + (option - 1.5) * spacing) for option in range(4)]
        y = int(center_y)
        scores = []
        for x in centers:
            # Sample only the interior so the printed outline cannot look like a filled mark.
            mask = np.zeros(sheet.shape, dtype=np.uint8)
            cv2.circle(mask, (x, y), bubble_radius, 255, -1)
            values = sheet[mask == 255]
            scores.append(float(np.mean(values < 145)) if values.size else 0.0)
        order = np.argsort(scores)[::-1]
        top = scores[int(order[0])]
        second = scores[int(order[1])]
        # Absolute and relative thresholds intentionally favor review over a wrong score.
        if top < 0.17:
            answers[str(qnum)] = ""
            review.append({"question": qnum, "reason": "blank_or_faint"})
        elif second >= max(0.14, top * 0.72):
            answers[str(qnum)] = ""
            review.append({"question": qnum, "reason": "multiple_marks"})
        else:
            answers[str(qnum)] = "ABCD"[int(order[0])]
    return answers, review


def read_roll_number(image_bytes, digit_count=10):
    """Read a ten-column, 0–9 roll-number grid from the warped answer sheet."""
    if not opencv_available():
        raise OMRProcessingError("OpenCV is missing. Install the project dependencies with `pip install -r requirements.txt` to process OMR sheets.")
    sheet = _warp_sheet(image_bytes)
    # These coordinates match .roll-number-grid in offline_exam_paper.html.
    x_start, x_end = 178, 813
    y_start, row_spacing = 263, 16.6
    column_spacing = (x_end - x_start) / 9
    # The digit labels sit immediately to the right of each bubble; a smaller
    # center sample avoids mistaking those printed labels for filled marks.
    radius = 3
    digits = []
    trailing_blank = False
    for column in range(digit_count):
        scores = []
        x = int(x_start + column * column_spacing)
        for digit in range(10):
            y = int(y_start + digit * row_spacing)
            mask = np.zeros(sheet.shape, dtype=np.uint8)
            cv2.circle(mask, (x, y), radius, 255, -1)
            values = sheet[mask == 255]
            scores.append(float(np.mean(values < 145)) if values.size else 0.0)
        order = np.argsort(scores)[::-1]
        top, second = scores[int(order[0])], scores[int(order[1])]
        if top < 0.17:
            trailing_blank = True
            continue
        if trailing_blank or second >= max(0.14, top * 0.72):
            return "", {"column": column + 1, "reason": "blank_or_ambiguous"}
        digits.append(str(int(order[0])))
    if not digits:
        return "", {"column": 1, "reason": "blank_or_ambiguous"}
    return "".join(digits), None
