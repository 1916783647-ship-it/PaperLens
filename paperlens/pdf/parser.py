"""Extract a complete PDF while retaining original evidence and explicit limitations."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pymupdf

from .figure_extraction import detect_figure_regions
from .geometry import normalized_box, overlap_ratio, unrotated_box
from .item_review import prepare_reviews
from .models import (
    Cell,
    Evidence,
    Image,
    Issue,
    PageInfo,
    PaperBundle,
    Table,
    TextBlock,
    save_bundle,
)
from .table_extraction import TABLE_CAPTION, caption_table_regions, clipped_numeric_cells, word_grid
from .text_extraction import extract_text_regions

TEXT_PARSER_VERSION = "0.3.0"
IMAGE_PARSER_VERSION = "0.2.0"

ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
FIGURE_CAPTION = re.compile(r"^\s*(?:Fig(?:ure)?\.?\s*\d+\s*[:.：]|图\s*\d+)", re.I)
NUMBER = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+|\d*\.\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?$")


class ParseError(ValueError):
    """An input or output problem that can be explained to the caller."""


@dataclass(frozen=True)
class ParseConfig:
    dpi: int = 120
    max_pages: int = 200
    max_file_mb: int = 100
    max_page_pixels: int = 30_000_000
    table_strategy: str = "auto"
    detect_vector_figures: bool = True

    def __post_init__(self):
        if not 72 <= self.dpi <= 300:
            raise ParseError("dpi must be within 72..300")
        if self.table_strategy not in {"auto", "lines", "text"}:
            raise ParseError("table_strategy must be auto, lines or text")
        if min(self.max_pages, self.max_file_mb, self.max_page_pixels) <= 0:
            raise ParseError("resource limits must be positive")


def parse_number(text: str) -> tuple[float | None, str | None]:
    """Only parse unambiguous scalar literals; preserve compound strings unchanged."""
    value = text.strip().replace("−", "-").replace("％", "%")
    unit = "percent" if value.endswith("%") else None
    scalar = value[:-1].strip() if unit else value
    if not NUMBER.fullmatch(scalar):
        return None, unit
    try:
        result = float(scalar.replace(",", ""))
        if result not in (float("inf"), float("-inf")):
            return result, unit
    except ValueError:
        pass
    return None, unit


def _identifier(value: str, name: str) -> str:
    if not ID_PATTERN.fullmatch(value):
        raise ParseError(
            f"{name} must be 1..80 ASCII letters, digits, '_' or '-', starting alphanumeric"
        )
    return value


def _caption(page, rectangle, blocks, pattern):
    target = normalized_box(page, rectangle)
    candidates = []
    if target is None:
        return None, None
    for block in blocks:
        if not pattern.match(block.text) or block.bbox is None:
            continue
        b = block.bbox
        if min(target[2], b[2]) <= max(target[0], b[0]):
            continue
        distance = min(abs(target[1] - b[3]), abs(target[3] - b[1]))
        if distance <= 0.20:
            candidates.append((distance, block))
    if not candidates:
        return None, None
    block = min(candidates, key=lambda pair: pair[0])[1]
    return block.text, block.block_id


def _read_regions(path: Path | None, page_count: int):
    if path is None:
        return []
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        regions = data["regions"]
        if not isinstance(regions, list):
            raise ValueError("regions must be an array")
        for region in regions:
            if region["kind"] not in {"image", "table"}:
                raise ValueError("kind must be image or table")
            if type(region["page"]) is not int or not 1 <= region["page"] <= page_count:
                raise ValueError("region page is outside the PDF")
            bounds = region["bbox"]
            if len(bounds) != 4 or not (
                0 <= bounds[0] < bounds[2] <= 1 and 0 <= bounds[1] < bounds[3] <= 1
            ):
                raise ValueError("region bbox must have positive area inside 0..1")
            if region.get("strategy", "text") not in {"lines", "text"}:
                raise ValueError("region strategy must be lines or text")
            rows = region.get("rows")
            if rows is not None and (
                region["kind"] != "table"
                or not isinstance(rows, list)
                or not rows
                or any(not isinstance(row, list) or not row for row in rows)
            ):
                raise ValueError("rows must be a nonempty array of table rows")
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise ParseError(f"Invalid regions file: {exc}") from exc
    return regions


def _crop_pixmap(full: pymupdf.Pixmap, box, path: Path):
    rect = (
        pymupdf.Rect(
            box[0] * full.width,
            box[1] * full.height,
            box[2] * full.width,
            box[3] * full.height,
        ).irect
        & full.irect
    )
    if rect.is_empty:
        raise ValueError("empty rendered region")
    cropped = pymupdf.Pixmap(full.colorspace, rect, False)
    cropped.copy(full, rect)
    cropped.set_origin(0, 0)
    cropped.save(path)
    return cropped.width, cropped.height


def _credible_table(matrix, *, captioned, min_density=0.45):
    nonempty = [str(c).strip() for row in matrix for c in row if c and str(c).strip()]
    count = sum(len(row) for row in matrix)
    numeric = sum(parse_number(c)[0] is not None for c in nonempty)
    return (
        len(matrix) >= 2
        and max(map(len, matrix), default=0) >= 2
        and len(nonempty) / max(1, count) >= min_density
        and not any(c.count("\n") >= 4 for c in nonempty)
        and (numeric >= 2 or captioned)
    )


def _has_stacked_numbers(matrix):
    for row in matrix:
        for cell in row:
            parts = str(cell).splitlines()
            if len(parts) > 1 and all(parse_number(part)[0] is not None for part in parts):
                return True
    return False


class _Extraction:
    def __init__(self, root: Path, run_dir: Path, config: ParseConfig):
        self.root, self.run_dir, self.config = root, run_dir, config
        self.text_asset_dir = run_dir / "texts"
        self.image_asset_dir = run_dir / "images"
        self.texts, self.tables, self.images, self.evidence, self.issues = [], [], [], [], []

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def issue(self, page, stage, message, *, code="NEEDS_REVIEW", severity="warning", target_ids=None):
        self.issues.append(
            Issue(
                page=page,
                stage=stage,
                message=message,
                code=code,
                severity=severity,
                target_ids=target_ids or [],
            )
        )

    def add_evidence(self, **kwargs):
        evidence = Evidence(evidence_id=f"E{len(self.evidence) + 1:06d}", **kwargs)
        self.evidence.append(evidence)
        return evidence.evidence_id

    def extract_text(self, page):
        current = []
        for region in extract_text_regions(page):
            box = normalized_box(page, region.rect)
            if box is None:
                continue
            block_id = f"P{page.number + 1:04d}-T{len(current) + 1:04d}"
            eid = self.add_evidence(
                kind="text",
                page=page.number + 1,
                bbox=box,
                quote=region.text,
                block_id=block_id,
            )
            current.append(
                TextBlock(
                    block_id=block_id,
                    text=region.text,
                    page=page.number + 1,
                    bbox=box,
                    evidence_id=eid,
                    raw_text=region.raw_text,
                    content_kind=region.kind,
                    text_quality="visual_required" if region.needs_source else "plain",
                    needs_review=region.needs_source,
                    render_bbox=normalized_box(page, region.render_rect)
                    if region.needs_source
                    else None,
                )
            )
        self.texts.extend(current)
        return current

    def render_text_regions(self, page, full, blocks):
        pending = [b for b in blocks if b.text_quality == "visual_required" and b.bbox]
        if not pending:
            return
        directory = self.text_asset_dir
        directory.mkdir(parents=True, exist_ok=True)
        # Render formulas sharply enough to zoom, within the same resource limit.
        pixels = page.rect.width * page.rect.height * 9
        if pixels <= self.config.max_page_pixels:
            full = page.get_pixmap(dpi=216, alpha=False, colorspace=pymupdf.csRGB)
        for block in pending:
            try:
                x0, y0, x1, y1 = block.bbox
                pad_x, pad_y = 2 / page.rect.width, 2 / page.rect.height
                bounds = block.render_bbox or (
                    max(0, x0 - pad_x),
                    max(0, y0 - pad_y),
                    min(1, x1 + pad_x),
                    min(1, y1 + pad_y),
                )
                target = directory / f"{block.block_id}.png"
                _crop_pixmap(full, bounds, target)
                block.render_path, block.render_bbox = self.relative(target), bounds
                evidence = next(e for e in self.evidence if e.evidence_id == block.evidence_id)
                evidence.asset_path = block.render_path
            except Exception:
                self.issue(
                    page.number + 1,
                    "text",
                    "公式原文区域渲染失败，请打开 PDF 核对。",
                    code="TEXT_RENDER_ERROR",
                    severity="error",
                    target_ids=[block.block_id],
                )
        self.issue(
            page.number + 1,
            "text",
            "含公式的内容以原文区域图显示；纯文本无法可靠保留二维公式结构，需对照原文核对。",
            code="MATH_LAYOUT",
            target_ids=[b.block_id for b in pending],
        )

    def add_table(
        self,
        page,
        rectangle,
        matrix,
        cell_boxes,
        method,
        blocks,
        caption=None,
        *,
        caption_block_id=None,
        clipped_numbers=(),
    ):
        if not matrix or max((len(row) for row in matrix), default=0) == 0:
            return
        table_id = (
            f"P{page.number + 1:04d}-TB{1 + sum(t.page == page.number + 1 for t in self.tables):03d}"
        )
        found_caption, caption_id = _caption(page, rectangle, blocks, TABLE_CAPTION)
        cells = []
        columns = max(len(row) for row in matrix)
        for row_no, row in enumerate(matrix, 1):
            for col_no in range(1, columns + 1):
                raw = row[col_no - 1] if col_no <= len(row) else None
                text = str(raw) if raw is not None else ""
                rectangle_cell = None
                if cell_boxes and row_no <= len(cell_boxes) and col_no <= len(cell_boxes[row_no - 1]):
                    rectangle_cell = cell_boxes[row_no - 1][col_no - 1]
                box = normalized_box(page, rectangle_cell)
                value, unit = parse_number(text)
                if (row_no, col_no) in clipped_numbers:
                    value = None
                eid = self.add_evidence(
                    kind="table_cell",
                    page=page.number + 1,
                    bbox=box,
                    quote=text,
                    table_id=table_id,
                    row=row_no,
                    col=col_no,
                )
                cells.append(
                    Cell(
                        page=page.number + 1,
                        bbox=box,
                        row=row_no,
                        col=col_no,
                        text=text,
                        value=value,
                        unit=unit,
                        evidence_id=eid,
                    )
                )
        self.tables.append(
            Table(
                table_id=table_id,
                page=page.number + 1,
                bbox=normalized_box(page, rectangle),
                caption=caption if caption is not None else found_caption,
                caption_block_id=caption_block_id or caption_id,
                row_count=len(matrix),
                col_count=columns,
                cells=cells,
                extraction_method=method,
            )
        )
        if clipped_numbers:
            self.issue(
                page.number + 1,
                "tables",
                "Some numeric cells contain only fragments of "
                "source numbers; numeric values were withheld.",
                code="TABLE_VALUE_FRAGMENT",
                target_ids=[table_id],
            )

    def extract_tables(self, page, blocks, regions):
        found_rectangles = []
        strategy = self.config.table_strategy
        method = "lines" if strategy == "auto" else strategy
        candidates = caption_table_regions(page, blocks) if strategy != "lines" else []
        found = page.find_tables(strategy=method).tables if method == "lines" else []
        figure_boxes = None
        for native in found:
            rectangle = pymupdf.Rect(native.bbox)
            overlaps = [
                candidate
                for candidate in candidates
                if overlap_ratio(rectangle, candidate.rectangle) > 0.5
            ]
            if len(overlaps) > 1:
                continue
            anchored = overlaps[0] if overlaps else None
            if anchored and (rectangle & anchored.rectangle).get_area() < 0.9 * max(
                rectangle.get_area(), anchored.rectangle.get_area()
            ):
                continue
            matrix = native.extract()
            caption, _ = _caption(page, native.bbox, blocks, TABLE_CAPTION)
            if not _credible_table(matrix, captioned=caption is not None or anchored is not None):
                continue
            if anchored and _has_stacked_numbers(matrix):
                grid = word_grid(page, anchored)
                if (
                    grid
                    and len(grid[0]) > len(matrix)
                    and len(grid[0][0]) == len(matrix[0])
                    and _credible_table(grid[0], captioned=True)
                ):
                    # A visual separator can enclose several aligned data rows.
                    # Let the word-based pass recover their individual cells.
                    continue
            if not (caption or anchored):
                if figure_boxes is None:
                    figure_boxes = [f.rectangle for f in detect_figure_regions(page, blocks)]
                if any(
                    (box & rectangle).get_area() >= 0.9 * rectangle.get_area() for box in figure_boxes
                ):
                    continue
            boxes = [row.cells for row in native.rows]
            self.add_table(
                page,
                rectangle,
                matrix,
                boxes,
                method,
                blocks,
                anchored.caption if anchored else None,
                caption_block_id=anchored.caption_block_id if anchored else None,
                clipped_numbers=clipped_numeric_cells(page, rectangle, matrix, boxes, parse_number),
            )
            found_rectangles.append(rectangle)
        for candidate in candidates:
            rectangle = candidate.rectangle
            if any(overlap_ratio(rectangle, old) > 0.8 for old in found_rectangles):
                continue
            grid = word_grid(page, candidate)
            if grid and _credible_table(grid[0], captioned=True, min_density=0.25):
                grids = [(rectangle, *grid, set())]
            else:
                grids = []
                for native in page.find_tables(clip=rectangle, strategy="text").tables:
                    paired = [
                        (row, bounds.cells)
                        for row, bounds in zip(native.extract(), native.rows)
                        if any(c and str(c).strip() for c in row)
                    ]
                    matrix = [row for row, _ in paired]
                    if not _credible_table(matrix, captioned=True):
                        continue
                    boxes = [bounds for _, bounds in paired]
                    bounds = pymupdf.Rect(native.bbox)
                    clipped = clipped_numeric_cells(page, bounds, matrix, boxes, parse_number)
                    grids.append((bounds, matrix, boxes, clipped))
            for bounds, matrix, boxes, clipped in grids:
                self.add_table(
                    page,
                    bounds,
                    matrix,
                    boxes,
                    "text",
                    blocks,
                    candidate.caption,
                    caption_block_id=candidate.caption_block_id,
                    clipped_numbers=clipped,
                )
                found_rectangles.append(bounds)
                self.issue(
                    page.number + 1,
                    "tables",
                    "Text-aligned table candidate needs row/column and header confirmation.",
                    target_ids=[self.tables[-1].table_id],
                )
            if not grids:
                self.issue(
                    page.number + 1,
                    "tables",
                    f"{candidate.caption[:80]}: No table could be structured in its region.",
                )
        for region in regions:
            if region["page"] != page.number + 1 or region["kind"] != "table":
                continue
            rectangle = unrotated_box(page, tuple(region["bbox"]))
            if "rows" in region:
                self.add_table(
                    page, rectangle, region["rows"], None, "manual", blocks, region.get("caption")
                )
                found_rectangles.append(rectangle)
                self.issue(
                    page.number + 1,
                    "tables",
                    "Manual rows retain table region; cell regions are unknown.",
                    target_ids=[self.tables[-1].table_id],
                )
            else:
                selected = page.find_tables(
                    clip=rectangle, strategy=region.get("strategy", "text")
                ).tables
                for native in selected:
                    bounds = pymupdf.Rect(native.bbox)
                    if any(overlap_ratio(bounds, other) > 0.85 for other in found_rectangles):
                        continue
                    matrix = native.extract()
                    boxes = [r.cells for r in native.rows]
                    self.add_table(
                        page,
                        bounds,
                        matrix,
                        boxes,
                        region.get("strategy", "text"),
                        blocks,
                        region.get("caption"),
                        clipped_numbers=clipped_numeric_cells(page, bounds, matrix, boxes, parse_number),
                    )
                    found_rectangles.append(bounds)
                if not selected:
                    self.issue(
                        page.number + 1,
                        "tables",
                        "Selected table region could not be structured; provide manual rows.",
                    )
        if not candidates and not found_rectangles and any(TABLE_CAPTION.match(b.text) for b in blocks):
            self.issue(
                page.number + 1,
                "tables",
                "Table caption found but no table extracted; manual region/rows required.",
            )
        return found_rectangles

    def add_image(self, page, rectangle, full, blocks, kind, *, xref=None, caption=None):
        box = normalized_box(page, rectangle)
        if box is None:
            return
        image_id = (
            f"P{page.number + 1:04d}-IM{1 + sum(i.page == page.number + 1 for i in self.images):03d}"
        )
        self.image_asset_dir.mkdir(parents=True, exist_ok=True)
        destination = self.image_asset_dir / f"{image_id}.png"
        width, height = _crop_pixmap(full, box, destination)
        original = None
        if xref:
            try:
                extracted = page.parent.extract_image(xref)
                target = self.image_asset_dir / f"xref-{xref}.{extracted['ext']}"
                if not target.exists():
                    target.write_bytes(extracted["image"])
                original = self.relative(target)
            except Exception as exc:
                self.issue(
                    page.number + 1,
                    "images",
                    f"Native image unavailable ({type(exc).__name__}); rendered region retained.",
                    target_ids=[image_id],
                )
        found_caption, caption_id = _caption(page, rectangle, blocks, FIGURE_CAPTION)
        eid = self.add_evidence(
            kind="image_region",
            page=page.number + 1,
            bbox=box,
            asset_path=self.relative(destination),
            image_id=image_id,
        )
        image = Image(
            image_id=image_id,
            page=page.number + 1,
            bbox=box,
            caption=caption if caption is not None else found_caption,
            caption_block_id=caption_id,
            asset_path=self.relative(destination),
            source_asset_path=original,
            image_kind=kind,
            width=width,
            height=height,
            xref=xref,
            evidence_id=eid,
        )
        self.images.append(image)
        return image

    def extract_images(self, page, full, blocks, table_rectangles, regions):
        rectangles = []
        whole_figures = []
        if self.config.detect_vector_figures:
            candidates = detect_figure_regions(page, blocks, table_rectangles)
            figure_pixels = full
            if candidates and page.rect.width * page.rect.height * 9 <= self.config.max_page_pixels:
                figure_pixels = page.get_pixmap(dpi=216, alpha=False, colorspace=pymupdf.csRGB)
            for figure in candidates:
                image = self.add_image(
                    page,
                    figure.rectangle,
                    figure_pixels,
                    blocks,
                    "figure_region",
                    caption=figure.caption,
                )
                if image:
                    image.caption_block_id = figure.caption_block_id
                    whole_figures.append((figure.rectangle, image))
                    rectangles.append(figure.rectangle)
        for info in page.get_image_info(xrefs=True):
            rectangle = pymupdf.Rect(info["bbox"])
            if rectangle.width < 8 or rectangle.height < 8:
                continue
            image = self.add_image(page, rectangle, full, blocks, "embedded", xref=info.get("xref"))
            containers = [
                (bounds.get_area(), parent)
                for bounds, parent in whole_figures
                if (rectangle & bounds).get_area() / max(rectangle.get_area(), 0.01) >= 0.9
            ]
            if image and containers:
                image.parent_image_id = min(containers, key=lambda item: item[0])[1].image_id
                image.needs_review = False
            rectangles.append(rectangle)
        if self.config.detect_vector_figures:
            for rectangle in page.cluster_drawings():
                if rectangle.width < 45 or rectangle.height < 25:
                    continue
                if any(overlap_ratio(rectangle, other) > 0.75 for other in table_rectangles):
                    continue
                if any(overlap_ratio(rectangle, other) > 0.85 for other in rectangles):
                    continue
                caption, _ = _caption(page, rectangle, blocks, FIGURE_CAPTION)
                if caption is None:
                    continue
                self.add_image(page, rectangle, full, blocks, "figure_region")
                rectangles.append(rectangle)
        for region in regions:
            if region["page"] == page.number + 1 and region["kind"] == "image":
                rectangle = unrotated_box(page, tuple(region["bbox"]))
                self.add_image(
                    page, rectangle, full, blocks, "manual_crop", caption=region.get("caption")
                )
                rectangles.append(rectangle)
        if any(FIGURE_CAPTION.match(b.text) for b in blocks) and not rectangles:
            self.issue(
                page.number + 1,
                "images",
                "Figure caption found but no image region extracted; manual crop required.",
            )


def parse_paper(
    pdf_path: str | Path,
    *,
    output_root: str | Path = ".",
    paper_id: str | None = None,
    document_id: str | None = None,
    run_id: str | None = None,
    config: ParseConfig | None = None,
    regions_path: str | Path | None = None,
    source_url: str | None = None,
) -> PaperBundle:
    """Return a validated bundle and persist it under output_root/runs/run_id.

    Asset paths are relative to output_root. Existing runs are never overwritten.
    PDF content is local data: this function performs no network/model calls.
    """
    config = config or ParseConfig()
    source = Path(pdf_path).expanduser().resolve()
    if not source.is_file():
        raise ParseError(f"PDF file not found: {source.name}")
    if source.stat().st_size > config.max_file_mb * 1024 * 1024:
        raise ParseError(f"PDF exceeds {config.max_file_mb} MB limit")
    source_bytes = source.read_bytes()
    digest = hashlib.sha256(source_bytes).hexdigest()
    paper_id = _identifier(f"paper_{digest[:12]}" if paper_id is None else paper_id, "paper_id")
    document_id = _identifier(
        f"doc_{digest[:12]}" if document_id is None else document_id, "document_id"
    )
    run_id = _identifier("run_" + uuid.uuid4().hex[:16] if run_id is None else run_id, "run_id")
    try:
        # Open the bytes already hashed: malformed files must not leave a Windows
        # file handle alive in a long-running worker, and parsing/copying agree.
        document = pymupdf.open(stream=source_bytes, filetype="pdf")
    except Exception as exc:
        raise ParseError(f"Cannot open PDF ({type(exc).__name__})") from exc
    with document:
        if not document.is_pdf:
            raise ParseError("Input must be a PDF document")
        if document.needs_pass:
            raise ParseError("Encrypted PDF requires decryption before parsing")
        if not 1 <= document.page_count <= config.max_pages:
            raise ParseError(f"Page count must be within 1..{config.max_pages}")
        regions = _read_regions(Path(regions_path) if regions_path else None, document.page_count)
        root = Path(output_root).expanduser().resolve()
        run_dir = root / "runs" / run_id
        try:
            run_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise ParseError(f"Run already exists: {run_id}; use a new run_id") from exc
        (run_dir / "pages").mkdir()
        (run_dir / "images").mkdir()
        extraction = _Extraction(root, run_dir, config)
        source_copy = run_dir / "source.pdf"
        source_copy.write_bytes(source_bytes)
        pages = []
        for index in range(document.page_count):
            page = document[index]
            page_info = PageInfo(
                page=index + 1,
                page_label=page.get_label() or str(index + 1),
                width=page.rect.width,
                height=page.rect.height,
                rotation=page.rotation,
            )
            pages.append(page_info)
            blocks = []
            try:
                blocks = extraction.extract_text(page)
                page_info.has_text = bool(blocks)
                if not blocks:
                    extraction.issue(
                        index + 1,
                        "text",
                        "No extractable text; scanned/blank page needs manual review or OCR.",
                        code="NO_TEXT",
                    )
            except Exception as exc:
                extraction.issue(
                    index + 1,
                    "text",
                    f"Text extraction failed ({type(exc).__name__}).",
                    code="TEXT_ERROR",
                    severity="error",
                )
            table_rectangles = []
            try:
                table_rectangles = extraction.extract_tables(page, blocks, regions)
            except Exception as exc:
                extraction.issue(
                    index + 1,
                    "tables",
                    f"Table extraction failed ({type(exc).__name__}).",
                    code="TABLE_ERROR",
                    severity="error",
                )
            try:
                pixel_count = page.rect.width * page.rect.height * (config.dpi / 72) ** 2
                if pixel_count > config.max_page_pixels:
                    raise ValueError("page rendering exceeds pixel limit")
                full = page.get_pixmap(dpi=config.dpi, alpha=False, colorspace=pymupdf.csRGB)
                preview = run_dir / "pages" / f"page-{index + 1:04d}.png"
                full.save(preview)
                page_info.preview_path = extraction.relative(preview)
                extraction.render_text_regions(page, full, blocks)
                extraction.extract_images(page, full, blocks, table_rectangles, regions)
            except Exception as exc:
                extraction.issue(
                    index + 1,
                    "images",
                    f"Page/image rendering failed ({type(exc).__name__}).",
                    code="IMAGE_ERROR",
                    severity="error",
                )
        bundle = PaperBundle(
            paper_id=paper_id,
            document_id=document_id,
            run_id=run_id,
            source_sha256=digest,
            source_filename=source.name,
            source_path=extraction.relative(source_copy),
            source_url=source_url,
            created_at=datetime.now(timezone.utc).isoformat(),
            parser_version=TEXT_PARSER_VERSION,
            image_parser_version=IMAGE_PARSER_VERSION,
            pymupdf_version=pymupdf.__version__,
            extraction_status="partial" if extraction.issues else "ok",
            page_count=len(pages),
            pages=pages,
            texts=extraction.texts,
            tables=extraction.tables,
            images=extraction.images,
            evidence=extraction.evidence,
            issues=extraction.issues,
        )
        prepare_reviews(bundle)
        save_bundle(bundle, run_dir / "bundle.json")
        from .preview import build_preview

        build_preview(bundle, root, run_dir / "preview.html")
        return bundle
