"""Version 0.1 interchange format shared by parser, future UI and agents."""

from __future__ import annotations

import json
import math
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PageNumber = Annotated[int, Field(ge=1)]
Box = tuple[float, float, float, float]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Located(Record):
    page: PageNumber
    bbox: Box | None

    @field_validator("bbox")
    @classmethod
    def validate_bbox(cls, value: Box | None) -> Box | None:
        if value is not None:
            if not all(math.isfinite(v) and 0 <= v <= 1 for v in value):
                raise ValueError("bbox coordinates must be finite and within 0..1")
            if value[0] >= value[2] or value[1] >= value[3]:
                raise ValueError("bbox must have positive width and height")
        return value


def check_asset_path(value: str | None) -> str | None:
    if value is not None:
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts or "\\" in value or ":" in value:
            raise ValueError("asset path must be relative to the project root, using '/' separators")
    return value


class Issue(Record):
    code: str
    stage: str
    message: str
    page: PageNumber | None = None
    severity: Literal["warning", "error"] = "warning"
    target_ids: list[str] = Field(default_factory=list)


class PageInfo(Record):
    page: PageNumber
    page_label: str
    width: float
    height: float
    rotation: int
    preview_path: str | None = None
    has_text: bool = False

    _path = field_validator("preview_path")(check_asset_path)


class Reviewable(Located):
    needs_review: bool = False
    review_notes: list[str] = Field(default_factory=list)
    reviewed_by: str | None = None
    reviewed_at: str | None = None


class PageReview(Record):
    review_id: str
    page: PageNumber | None = None
    category: Literal["text", "table", "image"]
    needs_review: bool = True
    review_notes: list[str] = Field(default_factory=list)
    reviewed_by: str | None = None
    reviewed_at: str | None = None


class TextBlock(Reviewable):
    block_id: str
    text: str
    evidence_id: str
    raw_text: str | None = None
    content_kind: Literal["paragraph", "formula", "mixed", "title", "heading"] = "paragraph"
    text_quality: Literal["plain", "visual_required"] = "plain"
    render_path: str | None = None
    render_bbox: Box | None = None
    region_manual: bool = False

    _render_path = field_validator("render_path")(check_asset_path)
    _render_bbox = field_validator("render_bbox")(Located.validate_bbox.__func__)


class Cell(Located):
    row: Annotated[int, Field(ge=1)]
    col: Annotated[int, Field(ge=1)]
    text: str
    value: float | None = None
    unit: str | None = None
    evidence_id: str


class Table(Reviewable):
    table_id: str
    caption: str | None = None
    caption_block_id: str | None = None
    row_count: Annotated[int, Field(ge=1)]
    col_count: Annotated[int, Field(ge=1)]
    cells: list[Cell]
    extraction_method: Literal["lines", "text", "manual"]
    needs_review: bool = True
    render_path: str | None = None
    region_manual: bool = False

    _render_path = field_validator("render_path")(check_asset_path)


class Image(Reviewable):
    image_id: str
    caption: str | None = None
    caption_block_id: str | None = None
    asset_path: str
    source_asset_path: str | None = None
    image_kind: Literal["embedded", "figure_region", "manual_crop"]
    width: Annotated[int, Field(ge=1)]
    height: Annotated[int, Field(ge=1)]
    xref: int | None = None
    parent_image_id: str | None = None
    evidence_id: str
    needs_review: bool = True

    _paths = field_validator("asset_path", "source_asset_path")(check_asset_path)


class Evidence(Located):
    evidence_id: str
    kind: Literal["text", "table_cell", "image_region"]
    quote: str | None = None
    asset_path: str | None = None
    block_id: str | None = None
    table_id: str | None = None
    row: int | None = None
    col: int | None = None
    image_id: str | None = None

    _path = field_validator("asset_path")(check_asset_path)


class PaperBundle(Record):
    schema_version: Literal["0.1"] = "0.1"
    paper_id: str
    document_id: str
    run_id: str
    bundle_revision: Annotated[int, Field(ge=1)] = 1
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_filename: str
    source_path: str
    source_url: str | None = None
    created_at: str
    parser_version: str
    image_parser_version: str | None = None
    pymupdf_version: str
    extraction_status: Literal["ok", "partial"]
    confirmed: bool = False
    page_count: Annotated[int, Field(ge=1)]
    coordinate_system: Literal["rotated_visible_page_top_left_normalized"] = (
        "rotated_visible_page_top_left_normalized"
    )
    pages: list[PageInfo]
    texts: list[TextBlock] = Field(default_factory=list)
    tables: list[Table] = Field(default_factory=list)
    images: list[Image] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)
    page_reviews: list[PageReview] = Field(default_factory=list)

    _source = field_validator("source_path")(check_asset_path)

    @model_validator(mode="after")
    def validate_links(self) -> PaperBundle:
        if [p.page for p in self.pages] != list(range(1, self.page_count + 1)):
            raise ValueError("page records must cover the complete PDF in order")
        evidence = {e.evidence_id: e for e in self.evidence}
        if len(evidence) != len(self.evidence):
            raise ValueError("duplicate evidence IDs")
        all_objects = [*self.texts, *self.images, *(c for t in self.tables for c in t.cells)]
        object_ids = [t.block_id for t in self.texts]
        object_ids += [t.table_id for t in self.tables] + [i.image_id for i in self.images]
        object_ids += [r.review_id for r in self.page_reviews]
        if len(object_ids) != len(set(object_ids)):
            raise ValueError("duplicate object IDs")
        images = {i.image_id: i for i in self.images}
        for image in self.images:
            seen = {image.image_id}
            parent = image.parent_image_id
            while parent:
                if parent not in images or images[parent].page != image.page:
                    raise ValueError("missing parent image or parent is on a different page")
                if parent in seen:
                    raise ValueError("cyclic image parent reference")
                seen.add(parent)
                parent = images[parent].parent_image_id
        for item in [*all_objects, *self.tables, *self.evidence]:
            if item.page > self.page_count:
                raise ValueError("page reference is outside the PDF")
        if any(r.page is not None and r.page > self.page_count for r in self.page_reviews):
            raise ValueError("review page reference is outside the PDF")
        for item in all_objects:
            if item.evidence_id not in evidence:
                raise ValueError("missing evidence reference")
            e = evidence[item.evidence_id]
            if e.page != item.page or e.bbox != item.bbox:
                raise ValueError("object and evidence locations disagree")
        return self


def save_bundle(bundle: PaperBundle, path: Path | str) -> None:
    """Write validated data atomically; the PDF itself is never rewritten."""
    path = Path(path)
    checked = PaperBundle.model_validate(bundle.model_dump())
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(checked.model_dump_json(indent=2), encoding="utf-8")
    temporary.replace(path)


def load_bundle(path: Path | str) -> PaperBundle:
    return PaperBundle.model_validate_json(Path(path).read_text(encoding="utf-8"))


def export_schema(path: Path | str) -> None:
    Path(path).write_text(
        json.dumps(PaperBundle.model_json_schema(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
