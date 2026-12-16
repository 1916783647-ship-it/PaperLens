"""Locate ruled tables by caption and reconstruct cells from intact PDF words."""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass
from statistics import median

import pymupdf

from .geometry import unrotated_box

TABLE_CAPTION = re.compile(r"^\s*(?:Table\s+\d+\s*[:.：]|表\s*\d+)", re.I)


@dataclass
class TableRegion:
    rectangle: pymupdf.Rect
    body_top: float
    caption: str
    caption_block_id: str | None


def _line_text(line):
    return "".join(span["text"] for span in line["spans"]).strip()


def _text_lines(page):
    blocks = page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]
    return [line for block in blocks if block["type"] == 0 for line in block["lines"]]


def _captions(page, blocks, lines):
    horizontal = sorted(
        ((pymupdf.Rect(line["bbox"]), _line_text(line)) for line in lines if line["dir"][0] > 0.99),
        key=lambda entry: (entry[0].y0, entry[0].x0),
    )
    located = [(unrotated_box(page, b.bbox), b.block_id) for b in blocks if b.bbox]
    for box, text in horizontal:
        if not TABLE_CAPTION.match(text):
            continue
        block_id = next((key for bounds, key in located if bounds.contains(box.tl + (1, 1))), None)
        parts = [text]
        bottom = box.y1
        for next_box, next_text in horizontal:
            if abs(next_box.x0 - box.x0) > 6 or next_box.y0 < bottom - 1:
                continue
            if next_box.y0 - bottom > box.height * 0.65 or TABLE_CAPTION.match(next_text):
                break
            parts.append(next_text)
            bottom = next_box.y1
        yield pymupdf.Rect(box.x0, box.y0, box.x1, bottom), " ".join(parts), block_id


def _horizontal_overlap(a, b):
    return max(0, min(a.x1, b.x1) - max(a.x0, b.x0)) / max(0.1, min(a.width, b.width))


def caption_table_regions(page, blocks):
    """Bind each caption to one horizontal rule family and stop at adjacent captions."""
    lines = _text_lines(page)
    captions = list(_captions(page, blocks, lines))
    if not captions:
        return []
    drawings = [d["rect"] for d in page.get_drawings() if d.get("color") is not None]
    families = []
    for rule in sorted((r for r in drawings if r.width >= 70 and r.height <= 2), key=lambda r: r.y0):
        family = next(
            (f for f in families if abs(f[0].x0 - rule.x0) <= 4 and abs(f[0].x1 - rule.x1) <= 4),
            None,
        )
        if family is None:
            families.append([rule])
        elif rule.y0 - family[-1].y0 > 1:
            family.append(rule)

    regions = []
    for caption, text, block_id in captions:
        choices = []
        for family in families:
            if _horizontal_overlap(family[0], caption) < 0.65:
                continue
            aligned = [
                c for c, _, _ in captions if c != caption and _horizontal_overlap(family[0], c) >= 0.65
            ]
            above = max((c.y1 for c in aligned if c.y0 < caption.y0), default=0)
            below = min((c.y0 for c in aligned if c.y0 > caption.y0), default=page.cropbox.height)
            for preceding in (True, False):
                if preceding:
                    rules = [r for r in family if above <= r.y0 <= caption.y0 + 4]
                    rules.reverse()
                    gap = caption.y0 - rules[0].y0 if rules else 1000
                else:
                    rules = [r for r in family if caption.y1 - 1 <= r.y0 <= below]
                    gap = rules[0].y0 - caption.y1 if rules else 1000
                if not rules:
                    continue
                end = next(
                    (i for i in range(1, len(rules)) if abs(rules[i].y0 - rules[i - 1].y0) > 110),
                    len(rules),
                )
                rules = sorted(rules[:end], key=lambda r: r.y0)
                if (
                    len(rules) >= 2
                    and gap <= 32
                    and 12 <= rules[-1].y0 - rules[0].y0 <= page.cropbox.height * 0.6
                ):
                    choices.append((abs(gap), rules, preceding, None))
                elif len(rules) == 1 and preceding and gap <= 110:
                    rule = rules[0]
                    vertical = [
                        r
                        for r in drawings
                        if rule.x0 < r.x0 < rule.x1
                        and r.width <= 2
                        and rule.y0 - 40 < r.y0
                        and r.y1 <= caption.y0 + 4
                    ]
                    upper = [r for r in vertical if r.y0 < rule.y0 - 3 and r.y1 >= rule.y0 - 1]
                    lower = [
                        r
                        for r in vertical
                        if r.y1 > rule.y0 + 3 and any(abs(r.x0 - u.x0) <= 1 for u in upper)
                    ]
                    if upper and lower:
                        tail_gap = abs(caption.y0 - max(r.y1 for r in lower))
                        if tail_gap <= 24:
                            choices.append((tail_gap, rules, preceding, [*upper, *lower]))
        if not choices:
            continue
        _, rules, preceding, dividers = min(choices, key=lambda choice: choice[0])
        first, last = rules[0], rules[-1]
        top = first.y0
        bottom = last.y0
        if preceding:
            bottom = max(bottom, min(caption.y0, bottom + 14))
        body_top = rules[1].y0 if len(rules) > 1 else first.y0
        if dividers:
            top = min(r.y0 for r in dividers)
            bottom = max(bottom, max(r.y1 for r in dividers))
        if len(rules) == 2:
            # Some tables have diagonal headers and only a header separator and bottom rule.
            dividers = [
                r.y0
                for r in drawings
                if first.x0 < r.x0 < first.x1
                and r.width <= 2
                and 4 < first.y0 - r.y0 <= 65
                and abs(r.y1 - first.y0) <= 4
            ]
            if dividers:
                top, body_top = min(dividers), first.y0
            elif not any(
                last.y0 < _center_y(pymupdf.Rect(line["bbox"])) < bottom
                and first.x0 < _center_x(pymupdf.Rect(line["bbox"])) < first.x1
                for line in lines
            ):
                body_top = top
        rectangle = pymupdf.Rect(first.x0 - 1, top - 1, first.x1 + 1, bottom + 0.2)
        regions.append(TableRegion(rectangle, body_top, text, block_id))
    return sorted(regions, key=lambda region: (region.rectangle.y0, region.rectangle.x0))


def _center_x(box):
    return (box.x0 + box.x1) / 2


def _center_y(box):
    return (box.y0 + box.y1) / 2


def _word_rows(words, tolerance):
    rows = []
    for word in sorted(words, key=lambda word: _center_y(word[0])):
        if not rows or _center_y(word[0]) - _center_y(rows[-1][0][0]) > tolerance:
            rows.append([])
        rows[-1].append(word)
    return rows


def _groups(words, gap):
    groups = []
    for box, text in sorted(words, key=lambda word: word[0].x0):
        if groups and box.x0 - groups[-1][0].x1 <= gap:
            old_box, old_text = groups[-1]
            groups[-1] = (old_box | box, old_text + " " + text)
        else:
            groups.append((box, text))
    return groups


def _words_in(page, rect):
    # Filter by center rather than clipping the text extraction. The latter may
    # return only the characters on one side of a region or column boundary.
    words = [(pymupdf.Rect(w[:4]), w[4]) for w in page.get_text("words")]
    return [(box, text) for box, text in words if rect.contains((_center_x(box), _center_y(box)))]


def word_grid(page, region):
    """Use repeated body alignment to form columns without splitting a PDF word."""
    words = _words_in(page, region.rectangle)
    body = [(box, text) for box, text in words if _center_y(box) > region.body_top]
    if not body:
        return None
    height = median(box.height for box, _ in body)
    tolerance = min(3.5, max(1.5, height * 0.38))
    gap = min(7, max(3, height * 0.52))
    body_rows = [_groups(row, gap) for row in _word_rows(body, tolerance)]
    dense = [row for row in body_rows if len(row) >= 2]
    if not dense:
        return None
    width = max(map(len, dense))
    reference = next(row for row in dense if len(row) == width)
    edges = [(a[0].x1 + b[0].x0) / 2 for a, b in zip(reference, reference[1:])]

    def column(box):
        center = _center_x(box)
        # A centered heading or a spanning score occupies the first column of
        # its span. Preserve the whole text and its source box.
        for col, edge in enumerate(edges):
            if box.x0 + 1 < edge < box.x1 - 1 and abs(center - edge) <= box.width * 0.25:
                return col
        return bisect_right(edges, center)

    def slots(groups):
        cells = [[] for _ in reference]
        for box, text in groups:
            cells[column(box)].append((box, text))
        return cells

    rows = [slots(row) for row in body_rows]
    if sum(sum(bool(cell) for cell in row) >= 2 for row in rows) < len(rows) * 0.75:
        return None

    header = [(box, text) for box, text in words if _center_y(box) <= region.body_top]
    if len(dense) == 1 and len(header) < 2:
        return None
    diagonal = [[] for _ in reference]
    for line in _text_lines(page) if header else ():
        box = pymupdf.Rect(line["bbox"])
        if abs(line["dir"][1]) < 0.2 or not line["spans"]:
            continue
        origin = line["spans"][0]["origin"]
        if region.rectangle.contains(origin) and origin[1] <= region.body_top:
            col = bisect_right(edges, origin[0])
            label = _line_text(line)
            diagonal[col].append((box, label))
            parts = label.split()
            header = [(w, text) for w, text in header if not (box.contains(w) and text in parts)]

    header_rows = []
    combined = diagonal
    for line in _word_rows(header, tolerance):
        groups = _groups(line, gap)
        line_slots = slots(groups)
        spans = sum(any(box.x0 + 1 < edge < box.x1 - 1 for edge in edges[1:]) for box, _ in groups)
        if spans >= 2:
            header_rows.append(line_slots)
        else:
            for cell, values in zip(combined, line_slots):
                cell.extend(values)
    if any(combined):
        header_rows.append(combined)

    matrix, boxes = [], []
    for row in [*header_rows, *rows]:
        matrix.append([" ".join(text for _, text in cell) for cell in row])
        boxes.append([_bounds(cell) if cell else None for cell in row])
    return matrix, boxes


def _bounds(cell):
    box = pymupdf.Rect(cell[0][0])
    for other, _ in cell[1:]:
        box |= other
    return box


def clipped_numeric_cells(page, rectangle, matrix, boxes, parse_number):
    """Find fallback cells whose apparent number is only part of an original number."""
    words = [
        (box, parse_number(word))
        for box, word in _words_in(page, rectangle)
        if parse_number(word)[0] is not None
    ]
    clipped = set()
    for row, (values, bounds) in enumerate(zip(matrix, boxes), 1):
        for col, (text, bounds_cell) in enumerate(zip(values, bounds), 1):
            value = parse_number(str(text))
            if bounds_cell is None or value[0] is None:
                continue
            cell = pymupdf.Rect(bounds_cell)
            hits = [
                (box, original)
                for box, original in words
                if cell.y0 <= _center_y(box) <= cell.y1 and (box & cell).width > 0.8
            ]
            if any(original == value for _, original in hits):
                continue
            if any(box.x0 < cell.x0 - 0.5 or box.x1 > cell.x1 + 0.5 for box, _ in hits):
                clipped.add((row, col))
    return clipped
