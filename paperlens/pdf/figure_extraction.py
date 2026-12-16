"""Find caption-associated whole figures, including vector/raster/text composites.

All returned rectangles use PyMuPDF's unrotated visible-page coordinates.
This is deliberately a layout heuristic; original components remain useful as
children and callers should keep a manual crop correction path.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import pymupdf

from .geometry import unrotated_box

FIGURE_CAPTION = re.compile(r"^\s*(?:Fig(?:ure)?\.?\s*\d+(?:[.-]\d+)?\s*[:.：]|图\s*\d+)", re.I)
TABLE_CAPTION = re.compile(r"^\s*(?:Table\s+\d+\s*[:.：]|表\s*\d+)", re.I)


@dataclass
class FigureRegion:
    rectangle: pymupdf.Rect
    caption: str
    caption_block_id: str
    graphic_count: int
    raster_count: int


@dataclass
class _Text:
    rectangle: pymupdf.Rect
    text: str
    size: float
    line_count: int


@dataclass
class _Primitive:
    rectangle: pymupdf.Rect
    raster: bool = False


def _intersection_fraction(a, b):
    intersection = a & b
    if intersection.is_empty:
        return 0.0
    return intersection.get_area() / max(a.get_area(), 0.01)


def _overlap_x(a, b):
    return min(a.x1, b.x1) > max(a.x0, b.x0)


def _gap(a, b):
    return max(0, a.x0 - b.x1, b.x0 - a.x1), max(0, a.y0 - b.y1, b.y0 - a.y1)


def _union(rectangles):
    result = pymupdf.Rect(rectangles[0])
    for rect in rectangles[1:]:
        result |= rect
    return result


def _is_white(color):
    return color is not None and all(v >= 0.97 for v in color)


def _text_layout(page):
    records, line_records, weights = [], [], []
    for block in page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT, sort=False)["blocks"]:
        if block["type"] != 0:
            continue
        text = "\n".join("".join(s["text"] for s in line["spans"]) for line in block["lines"]).strip()
        if not text:
            continue
        spans = [s for line in block["lines"] for s in line["spans"]]
        size = max((s["size"] for s in spans), default=10)
        records.append(_Text(pymupdf.Rect(block["bbox"]), text, size, len(block["lines"])))
        for line in block["lines"]:
            content = "".join(s["text"] for s in line["spans"]).strip()
            if content:
                line_records.append(
                    _Text(pymupdf.Rect(line["bbox"]), content, max(s["size"] for s in line["spans"]), 1)
                )
        if not FIGURE_CAPTION.match(text) and not TABLE_CAPTION.match(text):
            for span in spans:
                letters = sum(c.isalpha() for c in span["text"])
                if letters:
                    weights.append((span["size"], letters))
    # Weighted median prevents tiny diagram labels from defining the prose size.
    size, middle, total = 10.0, sum(n for _, n in weights) / 2, 0
    for candidate, amount in sorted(weights):
        total += amount
        if total >= middle:
            size = candidate
            break
    return records, line_records, size


def _caption_anchors(page, blocks, lines):
    """Split side-by-side captions even if MuPDF placed both in one block."""
    result = []
    for block in blocks:
        if not block.bbox or not FIGURE_CAPTION.match(block.text):
            continue
        rect = unrotated_box(page, block.bbox)
        local = [line for line in lines if _intersection_fraction(line.rectangle, rect) > 0.9]
        starts = [line for line in local if FIGURE_CAPTION.match(line.text)]
        if len(starts) <= 1:
            result.append((block.text, rect, block.block_id))
            continue
        for start in starts:
            center = (start.rectangle.x0 + start.rectangle.x1) / 2
            x0, x1, bottom = rect.x0, rect.x1, rect.y1
            for other in starts:
                if other is start:
                    continue
                other_center = (other.rectangle.x0 + other.rectangle.x1) / 2
                if abs(other.rectangle.y0 - start.rectangle.y0) < 20:
                    if other_center < center:
                        x0 = max(x0, (other_center + center) / 2)
                    else:
                        x1 = min(x1, (other_center + center) / 2)
                elif other.rectangle.y0 > start.rectangle.y0:
                    bottom = min(bottom, other.rectangle.y0 - 1)
            lane = pymupdf.Rect(x0, start.rectangle.y0 - 0.5, x1, bottom + 0.5)
            selected = [
                line
                for line in local
                if _intersection_fraction(line.rectangle, lane) > 0.85
                and (line is start or not FIGURE_CAPTION.match(line.text))
            ]
            if start not in selected:
                selected.append(start)
            selected.sort(key=lambda line: (line.rectangle.y0, line.rectangle.x0))
            result.append(
                (
                    " ".join(line.text for line in selected),
                    _union([line.rectangle for line in selected]),
                    block.block_id,
                )
            )
    return result


def _prose(record, font_size, band):
    text = record.text
    if FIGURE_CAPTION.match(text) or TABLE_CAPTION.match(text):
        return True
    if record.size < font_size * 0.84:
        return False
    words = re.findall(r"[A-Za-z]{2,}|[\u3400-\u9fff]", text)
    wide = record.rectangle.width >= band.width * 0.52
    if wide and (len(words) >= 12 or (record.line_count >= 2 and len(text) >= 100)):
        return True
    # Section titles can be short, yet are useful barriers above a figure.
    return (
        record.size >= font_size * 1.15
        and len(text) >= 5
        and not re.match(r"^[\(\[]?[a-zA-Z0-9][\)\].]?$", text.strip())
    )


def _primitives(page, tables, bounds):
    result = []
    for drawing in page.get_drawings():
        if (_is_white(drawing.get("fill")) and drawing.get("color") is None) or (
            drawing.get("fill") is None and _is_white(drawing.get("color"))
        ):
            continue
        rect = pymupdf.Rect(drawing["rect"])
        if rect.width < 0.05 and rect.height < 0.05:
            continue
        # Lines have zero area but are important (arrows, plot axes, connectors).
        if rect.width < 0.5:
            rect += (-0.35, 0, 0.35, 0)
        if rect.height < 0.5:
            rect += (0, -0.35, 0, 0.35)
        rect &= bounds
        if rect.is_empty or any(_intersection_fraction(rect, t) > 0.4 for t in tables):
            continue
        result.append(_Primitive(rect))
    for image in page.get_image_info(xrefs=True):
        rect = pymupdf.Rect(image["bbox"]) & bounds
        if rect.width < 4 or rect.height < 4 or rect.get_area() > bounds.get_area() * 0.85:
            continue
        if any(_intersection_fraction(rect, table) > 0.4 for table in tables):
            continue
        # Repeated placements may appear more than once in native PDF data.
        if any(p.raster and tuple(p.rectangle) == tuple(rect) for p in result):
            continue
        result.append(_Primitive(rect, True))
    return result


def _components(primitives):
    groups = []
    for primitive in primitives:
        matched = []
        for i, group in enumerate(groups):
            if any(all(v <= 5 for v in _gap(primitive.rectangle, p.rectangle)) for p in group):
                matched.append(i)
        merged = [primitive]
        for i in reversed(matched):
            merged.extend(groups.pop(i))
        groups.append(merged)
    return groups


def _window(caption, anchors, records, font_size, bounds, tables, above):
    cap = caption[1]
    x0, x1 = bounds.x0, bounds.x1
    center = (cap.x0 + cap.x1) / 2
    for _, other, _ in anchors:
        if other is cap or abs(other.y0 - cap.y0) > max(28, min(other.height, cap.height) * 0.5):
            continue
        other_center = (other.x0 + other.x1) / 2
        if other_center < center:
            x0 = max(x0, (other_center + center) / 2)
        elif other_center > center:
            x1 = min(x1, (other_center + center) / 2)
    band = pymupdf.Rect(x0, bounds.y0, x1, bounds.y1)
    if above:
        lower, upper = max(bounds.y0, cap.y0 - min(420, bounds.height * 0.6)), cap.y0 - 1.2
    else:
        lower, upper = cap.y1 + 1.2, min(bounds.y1, cap.y1 + min(420, bounds.height * 0.6))
    barriers = [r.rectangle for r in records if _prose(r, font_size, band)] + tables
    for barrier in barriers:
        if not _overlap_x(barrier, band):
            continue
        # The caption itself is the boundary, never a barrier within its window.
        if _intersection_fraction(barrier, cap) > 0.6:
            continue
        if above and barrier.y1 < cap.y0 - 1:
            lower = max(lower, barrier.y1 + 2)
        elif not above and barrier.y0 > cap.y1 + 1:
            upper = min(upper, barrier.y0 - 2)
    return pymupdf.Rect(x0, lower, x1, upper)


def _candidate(caption, window, primitives, texts, font_size, above):
    if window.is_empty:
        return None
    cap = caption[1]
    local = []
    for primitive in primitives:
        rect = primitive.rectangle & window
        if rect.is_empty or _intersection_fraction(primitive.rectangle, window) < 0.7:
            continue
        local.append(_Primitive(rect, primitive.raster))
    groups = _components(local)
    candidates = []
    for group in groups:
        rect = _union([p.rectangle for p in group])
        # Ignore isolated page separators while keeping connected plot axes.
        if len(group) == 1 and rect.height <= 2 and rect.width > window.width * 0.7:
            continue
        if rect.width < 8 or rect.height < 8 or not _overlap_x(rect, cap):
            continue
        distance = cap.y0 - rect.y1 if above else rect.y0 - cap.y1
        if 0 <= distance <= 72:
            candidates.append((distance, rect, group))
    if not candidates:
        return None
    distance, rect, seed_group = min(candidates, key=lambda value: value[0])
    selected = list(seed_group)
    remaining = [g for g in groups if g is not seed_group]
    # Shared captions can describe disconnected subplots and pipeline branches.
    changed = True
    while changed:
        changed = False
        for group in list(remaining):
            if any(p in selected for p in group):
                remaining.remove(group)
                continue
            other = _union([p.rectangle for p in group])
            gx, gy = _gap(rect, other)
            isolated_rule = len(group) == 1 and other.height <= 2 and other.width > window.width * 0.7
            if not isolated_rule and gx <= max(24, window.width * 0.2) and gy <= max(25, font_size * 3):
                rect |= other
                selected.extend(group)
                remaining.remove(group)
                changed = True
    # Include legends, axis labels, node text and subfigure labels beside vectors.
    # Prose barriers and the caption boundary prevent this from creeping into body.
    for record in texts:
        other = record.rectangle
        if _intersection_fraction(other, window) < 0.9 or _prose(record, font_size, window):
            continue
        gx, gy = _gap(rect, other)
        if gx <= 14 and gy <= 16:
            rect |= other
    rect = (rect + (-2, -2, 2, 2)) & window
    if rect.width < 35 or rect.height < 20:
        return None
    return distance, FigureRegion(
        rectangle=rect,
        caption=caption[0],
        caption_block_id=caption[2],
        graphic_count=sum(not p.raster for p in selected),
        raster_count=sum(p.raster for p in selected),
    )


def detect_figure_regions(page, blocks, table_rectangles=()):
    """Return complete candidates around figure captions, in PDF coordinates.

    ``blocks`` are the parser's located TextBlock objects. Raster placements are
    not removed or deduplicated by this function; callers can retain them as
    children of the returned whole figures.
    """
    bounds = page.rect * page.derotation_matrix
    texts, lines, font_size = _text_layout(page)
    anchors = _caption_anchors(page, blocks, lines)
    if not anchors:
        return []
    tables = [pymupdf.Rect(t) for t in table_rectangles]
    primitives = _primitives(page, tables, bounds)
    figures = []
    for caption in anchors:
        possibilities = []
        for above in (True, False):
            window = _window(caption, anchors, texts, font_size, bounds, tables, above)
            result = _candidate(caption, window, primitives, texts, font_size, above)
            if result:
                possibilities.append(result)
        if possibilities:
            figure = min(possibilities, key=lambda result: result[0])[1]
            if not any(
                _intersection_fraction(figure.rectangle, old.rectangle) > 0.9
                and _intersection_fraction(old.rectangle, figure.rectangle) > 0.9
                for old in figures
            ):
                figures.append(figure)
    return figures
