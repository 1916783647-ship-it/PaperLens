"""Keep prose readable and retain mathematical layout as source-backed regions."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

import pymupdf

MATH_FONT = re.compile(
    r"(?:CMMI|CMSY|CMEX|MSAM|MSBM|CambriaMath|STIX.*Math|Symbol|Math|MTMI|MTSY)", re.I
)
MATH_SYMBOL = re.compile(r"[=∑∏∫√∂∇≤≥≠≈∞∈∩∪⟨⟩]")
CAPTION_START = re.compile(r"^(?:Fig(?:ure)?\.?\s*\d+|Table\s*\d+|图\s*\d+|表\s*\d+)", re.I)
SECTION_NUMBER = r"(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)[.)]?"
SECTION_START = re.compile(rf"^{SECTION_NUMBER}\s+[A-Za-z\u3400-\u9fff]")
KNOWN_HEADING = re.compile(
    r"^(?:Abstract|References|Bibliography|Acknowledg(?:e)?ments|Appendix(?:\s+[A-Z])?"
    r"|摘要|参考文献|致谢|附录(?:\s*[A-Z一二三四五六七八九十])?)$",
    re.I,
)


def _spans(lines):
    return [s for line in lines for s in line["spans"] if s["text"].strip()]


def _font_size(lines):
    spans = _spans(lines)
    if not spans:
        return 0.0
    return sum(s["size"] * len(s["text"].strip()) for s in spans) / sum(
        len(s["text"].strip()) for s in spans
    )


def _bold_ratio(lines):
    spans = _spans(lines)
    total = sum(len(s["text"].strip()) for s in spans)
    bold = sum(
        len(s["text"].strip())
        for s in spans
        if s.get("flags", 0) & 16 or re.search(r"Bold|Medi|CMBX", s["font"], re.I)
    )
    return bold / max(1, total)


def _body_font_size(blocks):
    sizes = Counter()
    regular = Counter()
    for block in blocks:
        if block["type"] != 0:
            continue
        for line in block["lines"]:
            if abs(line.get("dir", (1, 0))[0]) < 0.8:
                continue
            for span in _spans([line]):
                if not MATH_FONT.search(span["font"]):
                    size = round(span["size"] * 2) / 2
                    count = len(span["text"].strip())
                    sizes[size] += count
                    if not span.get("flags", 0) & 16 and not re.search(
                        r"Bold|Medi|CMBX", span["font"], re.I
                    ):
                        regular[size] += count
    if sum(regular.values()) >= 20:
        sizes = regular
    return sizes.most_common(1)[0][0] if sizes else 10.0


def _line_text(line):
    return "".join(s["text"] for s in line["spans"]).strip()


def _line_box(line):
    if "bbox" in line:
        return pymupdf.Rect(line["bbox"])
    boxes = [pymupdf.Rect(s["bbox"]) for s in line["spans"] if "bbox" in s]
    if not boxes:
        return None
    rect = boxes[0]
    for box in boxes[1:]:
        rect |= box
    return rect


def _coalesce_heading_rows(lines, block_box):
    """Join a heading number and name split into separate same-baseline lines."""
    result = []
    for index, original in enumerate(lines):
        line = {**original, "_indices": [index]}
        previous = result[-1] if result else None
        left = _line_box(previous) if previous else None
        right = _line_box(line)
        if previous and left is not None and right is not None:
            size = _font_size([previous])
            previous_number = bool(re.fullmatch(SECTION_NUMBER, _line_text(previous)))
            current_number = bool(re.fullmatch(SECTION_NUMBER, _line_text(line)))
            row = abs((left.y0 + left.y1 - right.y0 - right.y1) / 2) <= max(1.5, size * 0.2)
            first, second = (previous, line) if left.x0 <= right.x0 else (line, previous)
            gap = max(left.x0, right.x0) - min(left.x1, right.x1)
            number_first = previous_number if first is previous else current_number
            if (
                number_first
                and previous_number != current_number
                and row
                and 0 <= gap <= size * 3.5
                and (
                    _bold_ratio([previous]) >= 0.8
                    and _bold_ratio([line]) >= 0.8
                    and abs(size - _font_size([line])) <= size * 0.08
                )
            ):
                separator = {**first["spans"][-1], "text": " "}
                previous["spans"] = [*first["spans"], separator, *second["spans"]]
                previous["bbox"] = tuple(left | right)
                previous["_indices"].extend(line["_indices"])
                continue
        if right is None:
            line["bbox"] = tuple(block_box)
        result.append(line)
    return result


def _line_kind(line, body_size, page):
    text = _line_text(line)
    if not text or CAPTION_START.match(text) or abs(line.get("dir", (1, 0))[0]) < 0.8:
        return None
    rect = _line_box(line)
    size, bold = _font_size([line]), _bold_ratio([line])
    width, height = page.cropbox.width, page.cropbox.height
    words = re.findall(r"[A-Za-z]{2,}|[\u3400-\u9fff]", text)
    centered = abs((rect.x0 + rect.x1) / 2 - width / 2) <= width * 0.12
    if (
        getattr(page, "number", 0) == 0
        and rect.y0 <= height * 0.3
        and centered
        and rect.width >= width * 0.30
        and size >= max(12, body_size * 1.3)
        and (bold >= 0.6 or size >= body_size * 1.65)
        and len(words) >= 2
        and len(text) >= 8
        and not KNOWN_HEADING.fullmatch(text)
        and "@" not in text
        and not re.search(r"\b(?:University|Institute|Department|Laboratory)\b", text, re.I)
    ):
        return "title"
    if len(text) > 140 or text.endswith((".", ":", ";", "。", "：", "；")):
        return None
    if KNOWN_HEADING.fullmatch(text):
        return "heading" if bold >= 0.5 or size >= body_size * 1.08 else None
    if bold >= 0.8 and SECTION_START.match(text):
        return "heading"
    if bold >= 0.9 and size >= body_size * 1.12 and 1 <= len(words) <= 12:
        return "heading"
    return None


def _semantic_blocks(block, body_size, page):
    """Split a heading appended to a paragraph, retaining source line indices."""
    lines = _coalesce_heading_rows(block["lines"], pymupdf.Rect(block["bbox"]))
    groups = []
    for line in lines:
        kind = _line_kind(line, body_size, page)
        previous = groups[-1] if groups else None
        if previous and previous["kind"] == kind:
            separate = kind == "heading" and (
                SECTION_START.match(_line_text(line)) or KNOWN_HEADING.fullmatch(_line_text(line))
            )
            if not separate:
                previous["lines"].append(line)
                continue
        groups.append({"kind": kind, "lines": [line]})
    for group in groups:
        selected = group["lines"]
        rect = pymupdf.Rect(selected[0]["bbox"])
        for line in selected[1:]:
            rect |= line["bbox"]
        indices = [i for line in selected for i in line["_indices"]]
        yield {
            **block,
            "lines": selected,
            "bbox": tuple(rect),
            "_kind": group["kind"],
            "_indices": indices,
            "_raw_text": "\n".join(_line_text(block["lines"][i]) for i in indices),
        }


def unsafe_character(char):
    return (
        char == "\ufffd"
        or unicodedata.category(char) in {"Co", "Cs"}
        or (unicodedata.category(char) == "Cc" and char not in "\n\r\t")
    )


def clean_text(text):
    return "".join("[未解码符号]" if unsafe_character(c) else c for c in text)


def readable_lines(lines):
    """Remove PDF line wrapping, while keeping explicit headings and soft hyphens."""
    output = ""
    previous_size = None
    for line in lines:
        text = "".join(s["text"] for s in line["spans"]).strip()
        if not text:
            continue
        size = max((s["size"] for s in line["spans"]), default=0)
        heading = bool(re.match(r"^(?:\d+(?:\.\d+)*\s+[A-Z]|Abstract$|References$|Appendix$)", text))
        if not output:
            output = text
        elif (
            previous_size is not None
            and size > previous_size * 1.08
            and (heading or all(re.search(r"Bold|Medi", s["font"], re.I) for s in line["spans"]))
        ):
            output += "\n\n" + text
        elif output.endswith("\u00ad"):
            output = output[:-1] + text
        elif output.endswith("-") and re.match(r"[a-z]", text):
            output += text
        elif re.search(r"[\u3400-\u9fff]$", output) and re.match(r"[\u3400-\u9fff]", text):
            output += text
        else:
            output += " " + text
        previous_size = size
    return clean_text(output)


@dataclass
class TextRegion:
    rect: pymupdf.Rect
    lines: list
    raw_text: str
    text: str
    kind: str
    needs_source: bool
    render_rect: pymupdf.Rect | None = None


def _region(block):
    lines = block["lines"]
    spans = [s for line in lines for s in line["spans"]]
    raw = block.get(
        "_raw_text", "\n".join("".join(s["text"] for s in line["spans"]) for line in lines)
    ).strip()
    if not raw:
        return None
    mathematical = [s for s in spans if MATH_FONT.search(s["font"])]
    bad = any(unsafe_character(c) for c in raw)
    scripts = any(s.get("flags", 0) & 1 for s in spans)
    # Ordinary words in normal fonts distinguish inline mathematics from equations.
    prose = " ".join(s["text"] for s in spans if not MATH_FONT.search(s["font"]))
    long_words = re.findall(r"[A-Za-z]{3,}|[\u3400-\u9fff]{2,}", prose)
    math = bool(
        mathematical
        or bad
        or scripts
        or MATH_SYMBOL.search(raw)
        or (len("".join(long_words)) <= 12 and re.search(r"[+^]|^\(\d+[a-z]?\)$", raw))
    )
    formula = math and len("".join(long_words)) <= 12
    return TextRegion(
        rect=pymupdf.Rect(block["bbox"]),
        lines=lines,
        raw_text=raw,
        text=readable_lines(lines),
        kind=block.get("_kind") or ("formula" if formula else "mixed" if math else "paragraph"),
        needs_source=math,
    )


def _can_merge(a, b, width):
    if a.kind != b.kind or a.kind == "paragraph":
        return False
    vertical_gap = max(0, a.rect.y0 - b.rect.y1, b.rect.y0 - a.rect.y1)
    horizontal_gap = max(0, a.rect.x0 - b.rect.x1, b.rect.x0 - a.rect.x1)
    if a.kind in {"title", "heading"}:
        size = _font_size(a.lines)
        compatible = abs(size - _font_size(b.lines)) <= max(0.5, size * 0.08)
        if not compatible:
            return False
        if a.kind == "title":
            centers = abs((a.rect.x0 + a.rect.x1 - b.rect.x0 - b.rect.x1) / 2)
            same_column = centers <= max(8, width * 0.04)
            return same_column and vertical_gap <= size * 0.65 and abs(a.rect.y0 - b.rect.y0) <= size * 2
        number = re.fullmatch(SECTION_NUMBER, a.text) or re.fullmatch(SECTION_NUMBER, b.text)
        same_row = abs((a.rect.y0 + a.rect.y1 - b.rect.y0 - b.rect.y1) / 2) <= size * 0.2
        return bool(number) and same_row and horizontal_gap <= size * 3.5
    if a.kind == "formula":
        if (a.rect.x1 < width * 0.49 and b.rect.x0 > width * 0.51) or (
            b.rect.x1 < width * 0.49 and a.rect.x0 > width * 0.51
        ):
            return False
        return vertical_gap <= 3 and horizontal_gap <= max(55, width * 0.15)
    # Inline superscripts can split one paragraph into vertically overlapping blocks.
    overlap = min(a.rect.y1, b.rect.y1) - max(a.rect.y0, b.rect.y0)
    return overlap > 0 and abs(a.rect.x0 - b.rect.x0) <= 8 and abs(a.rect.x1 - b.rect.x1) <= 12


def extract_text_regions(page, clip=None):
    native = page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT, sort=True, clip=clip)["blocks"]
    # Font ascender/descender boxes can overlap the prose above a fraction.
    # Tight glyph outlines prevent the cropped formula from containing cut-off
    # neighboring lines. Keep the metric boxes for stable grouping and evidence.
    previous = pymupdf.TOOLS.unset_quad_corrections()
    try:
        pymupdf.TOOLS.unset_quad_corrections(True)
        precise = page.get_text(
            "dict", flags=pymupdf.TEXTFLAGS_TEXT | pymupdf.TEXT_ACCURATE_BBOXES, sort=True, clip=clip
        )["blocks"]
    finally:
        pymupdf.TOOLS.unset_quad_corrections(previous)
    precise_blocks = {b["number"]: b for b in precise if b["type"] == 0 and "number" in b}
    outlines = {
        b["number"]: pymupdf.Rect(b["bbox"]) for b in precise if b["type"] == 0 and "number" in b
    }
    regions = []
    body_size = _body_font_size(native)
    for b in native:
        if b["type"] != 0:
            continue
        for segment in _semantic_blocks(b, body_size, page):
            r = _region(segment)
            if r is None:
                continue
            precise_block = precise_blocks.get(b.get("number"))
            exact_lines = precise_block["lines"] if precise_block else []
            indices = segment["_indices"]
            if exact_lines and all(i < len(exact_lines) for i in indices):
                rect = pymupdf.Rect(exact_lines[indices[0]]["bbox"])
                for i in indices[1:]:
                    rect |= exact_lines[i]["bbox"]
                r.render_rect = rect
            else:
                r.render_rect = outlines.get(b.get("number"), pymupdf.Rect(r.rect))
            regions.append(r)
    # Connected components use original boxes, so a growing rectangle cannot
    # accidentally bridge a column gutter or absorb intervening prose.
    parents = list(range(len(regions)))

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    for i, a in enumerate(regions):
        for j in range(i):
            if _can_merge(a, regions[j], page.cropbox.width):
                parents[root(i)] = root(j)
    groups = {}
    for i, region in enumerate(regions):
        groups.setdefault(root(i), []).append(region)
    result = []
    for group in groups.values():
        if len(group) == 1:
            result.append(group[0])
            continue
        group.sort(key=lambda r: (r.rect.y0, r.rect.x0))
        rect = pymupdf.Rect(group[0].rect)
        render_rect = pymupdf.Rect(group[0].render_rect)
        for r in group[1:]:
            rect |= r.rect
            render_rect |= r.render_rect
        raw = "\n".join(r.raw_text for r in group)
        result.append(
            TextRegion(
                rect=rect,
                lines=[line for r in group for line in r.lines],
                raw_text=raw,
                text=" ".join(r.text for r in group),
                kind=group[0].kind,
                needs_source=any(r.needs_source for r in group),
                render_rect=render_rect,
            )
        )
    for r in result:
        if not r.needs_source:
            continue
        above, below = 2.0, 2.0
        ink = r.render_rect
        for other in result:
            if other is r:
                continue
            nearby = other.render_rect
            if min(ink.x1, nearby.x1) <= max(ink.x0, nearby.x0):
                continue
            if nearby.y1 <= ink.y0:
                above = min(above, (ink.y0 - nearby.y1) / 2)
            if nearby.y0 >= ink.y1:
                below = min(below, (nearby.y0 - ink.y1) / 2)
        r.render_rect = ink + (-2, -above, 2, below)
    return sorted(result, key=lambda r: (round(r.rect.y0, 1), r.rect.x0))
