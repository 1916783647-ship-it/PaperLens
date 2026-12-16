"""Framework-independent, revisioned human correction of extracted paper data."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

import pymupdf
from pydantic import Field, field_validator

from .geometry import unrotated_box
from .item_review import prepare_reviews, review_id, review_items
from .models import (
    Cell,
    Evidence,
    Image,
    Located,
    PaperBundle,
    Record,
    load_bundle,
    save_bundle,
)
from .parser import (
    ID_PATTERN,
    IMAGE_PARSER_VERSION,
    TEXT_PARSER_VERSION,
    ParseConfig,
    _crop_pixmap,
    _Extraction,
    parse_number,
    parse_paper,
)
from .text_extraction import extract_text_regions


class WorkspaceError(ValueError):
    pass


class RevisionConflict(WorkspaceError):
    pass


class TableEdit(Record):
    table_id: str
    caption: str = Field(max_length=20_000)
    rows: list[list[str]] = Field(min_length=1, max_length=500)

    @field_validator("rows")
    @classmethod
    def rectangular(cls, rows):
        width = len(rows[0])
        if not 1 <= width <= 100 or any(len(r) != width for r in rows):
            raise ValueError("表格必须具有相同列数，且不超过 100 列")
        if any(len(c) > 20_000 for r in rows for c in r):
            raise ValueError("单元格内容过长")
        return rows


class ImageEdit(Located):
    image_id: str | None = None
    caption: str = Field(default="", max_length=20_000)
    reviewed: bool = False

    @field_validator("bbox")
    @classmethod
    def required_box(cls, value):
        if value is None:
            raise ValueError("图片区域不能为空")
        return value


class ReviewEdit(Record):
    target_id: str
    needs_review: bool


class RegionEdit(Located):
    target_id: str

    @field_validator("bbox")
    @classmethod
    def required_box(cls, value):
        if value is None:
            raise ValueError("截取区域不能为空")
        return value


class DeleteRequest(Record):
    base_revision: Annotated[int, Field(ge=1)]


class RevisionRequest(Record):
    base_revision: Annotated[int, Field(ge=1)]
    actor: str = Field(min_length=1, max_length=80)
    confirmed: bool = False
    acknowledged: bool = False
    tables: list[TableEdit] = Field(default_factory=list, max_length=200)
    images: list[ImageEdit] = Field(default_factory=list, max_length=1000)
    reviews: list[ReviewEdit] = Field(default_factory=list, max_length=5000)
    regions: list[RegionEdit] = Field(default_factory=list, max_length=2000)

    @field_validator("actor")
    @classmethod
    def named_actor(cls, value):
        if not value.strip():
            raise ValueError("请填写修改人")
        return value.strip()


class TextRefreshRequest(Record):
    base_revision: Annotated[int, Field(ge=1)]
    actor: str = Field(min_length=1, max_length=80)

    @field_validator("actor")
    @classmethod
    def named_actor(cls, value):
        if not value.strip():
            raise ValueError("请填写修改人")
        return value.strip()


def matrix(table):
    rows = [[""] * table.col_count for _ in range(table.row_count)]
    for c in table.cells:
        rows[c.row - 1][c.col - 1] = c.text
    return rows


class Workspace:
    _prepare = staticmethod(prepare_reviews)

    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()

    def run_dir(self, run_id):
        if not ID_PATTERN.fullmatch(run_id):
            raise WorkspaceError("无效的任务编号")
        path = self.root / "runs" / run_id
        if not path.resolve().is_relative_to(self.root / "runs"):
            raise WorkspaceError("任务路径超出工作目录")
        return path

    def asset(self, run_id, relative):
        run = self.run_dir(run_id)
        path = (self.root / relative).resolve()
        if not path.is_relative_to(run.resolve()) or not path.is_file():
            raise WorkspaceError("文件不存在或超出任务目录")
        return path

    def snapshots(self, run_id):
        directory = self.run_dir(run_id) / "revisions"
        if not directory.exists():
            return []
        return sorted(p for p in directory.glob("*.json") if p.stem.isdigit())

    def load(self, run_id, *, include_deleted=False):
        if not include_deleted and (self.run_dir(run_id) / ".deleted.json").exists():
            raise FileNotFoundError("论文已删除，可从已删除论文中恢复")
        snapshots = self.snapshots(run_id)
        if snapshots:
            bundle = PaperBundle.model_validate(json.loads(snapshots[-1].read_text("utf-8"))["bundle"])
        else:
            bundle = load_bundle(self.run_dir(run_id) / "bundle.json")
        if bundle.run_id != run_id:
            raise WorkspaceError("任务编号与数据不一致")
        return self._prepare(bundle)

    def history(self, run_id):
        return [
            {k: v for k, v in json.loads(p.read_text("utf-8")).items() if k != "bundle"}
            for p in self.snapshots(run_id)
        ]

    def list_runs(self, *, deleted=False):
        runs = self.root / "runs"
        results = []
        if runs.exists():
            for path in runs.iterdir():
                if path.is_dir() and ID_PATTERN.fullmatch(path.name):
                    try:
                        marker = path / ".deleted.json"
                        if marker.exists() != deleted:
                            continue
                        b = self.load(path.name, include_deleted=deleted)
                        results.append(
                            {
                                "run_id": b.run_id,
                                "filename": b.source_filename,
                                "created_at": b.created_at,
                                "revision": b.bundle_revision,
                                "confirmed": b.confirmed,
                                "pages": b.page_count,
                            }
                        )
                    except (ValueError, OSError, KeyError):
                        continue
        return sorted(results, key=lambda r: r["created_at"], reverse=True)

    def delete(self, run_id, base_revision):
        bundle = self.load(run_id)
        if bundle.bundle_revision != base_revision:
            raise RevisionConflict("论文已更新，请刷新列表后再删除")
        marker = self.run_dir(run_id) / ".deleted.json"
        temporary = marker.with_name(f".deleted-{uuid.uuid4().hex}.tmp")
        temporary.write_text(json.dumps({"deleted_at": datetime.now(timezone.utc).isoformat()}), "utf-8")
        temporary.replace(marker)

    def restore(self, run_id):
        bundle = self.load(run_id, include_deleted=True)
        (self.run_dir(run_id) / ".deleted.json").unlink(missing_ok=True)
        return bundle

    def _region_asset(self, bundle, page_number, bbox, revision, target_id):
        source = self.asset(bundle.run_id, bundle.source_path).read_bytes()
        if hashlib.sha256(source).hexdigest() != bundle.source_sha256:
            raise WorkspaceError("原始 PDF 校验失败，请核对文件后再保存")
        directory = self.run_dir(bundle.run_id) / "regions" / f"revision-{revision:06d}"
        directory.mkdir(parents=True, exist_ok=True)
        # User-provided IDs never become path segments.
        target = directory / f"region-{uuid.uuid4().hex}.png"
        with pymupdf.open(stream=source, filetype="pdf") as document:
            page = document[page_number - 1]
            dpi = 216 if page.rect.width * page.rect.height * 9 <= ParseConfig().max_page_pixels else 120
            if page.rect.width * page.rect.height * (dpi / 72) ** 2 > ParseConfig().max_page_pixels:
                raise WorkspaceError("页面超过渲染像素限制")
            full = page.get_pixmap(dpi=dpi, alpha=False, colorspace=pymupdf.csRGB)
            width, height = _crop_pixmap(full, bbox, target)
        return target.relative_to(self.root).as_posix(), width, height

    def _snapshot(self, bundle, actor, changes):
        directory = self.run_dir(bundle.run_id) / "revisions"
        directory.mkdir(exist_ok=True)
        target = directory / f"{bundle.bundle_revision:06d}.json"
        if target.exists():
            raise RevisionConflict("该版本已存在，请重新加载后再保存")
        record = {
            "revision": bundle.bundle_revision,
            "actor": actor,
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "confirmed": bundle.confirmed,
            "changes": changes,
            "bundle": bundle.model_dump(mode="json"),
        }
        temporary = directory / f".{uuid.uuid4().hex}.tmp"
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), "utf-8")
        temporary.replace(target)  # Immutable snapshot is the authoritative commit point.

    def save(self, run_id, request: RevisionRequest):
        current = self.load(run_id)
        if request.base_revision != current.bundle_revision:
            raise RevisionConflict("数据已被另一个页面更新，请重新加载后再修改")
        if request.confirmed and not request.acknowledged:
            raise WorkspaceError("请先确认已核对原文、提取内容和待处理记录")
        tables = {t.table_id: t for t in current.tables}
        images = {i.image_id: i for i in current.images}
        located = {review_id(i): i for i in [*current.texts, *current.tables, *current.images]}
        region_ids = [r.target_id for r in request.regions]
        if len(region_ids) != len(set(region_ids)):
            raise WorkspaceError("提交中包含重复区域")
        if any(r.target_id not in located for r in request.regions):
            raise WorkspaceError("区域引用了不存在的对象")
        if any(r.page > current.page_count for r in request.regions):
            raise WorkspaceError("区域页码超出原文范围")
        for region in request.regions:
            if region.target_id in images:
                if any(i.image_id == region.target_id for i in request.images):
                    raise WorkspaceError("同一图片不能重复提交区域")
                request.images.append(
                    ImageEdit(
                        image_id=region.target_id,
                        page=region.page,
                        bbox=region.bbox,
                        caption=images[region.target_id].caption or "",
                    )
                )
        table_ids = [t.table_id for t in request.tables]
        image_ids = [i.image_id for i in request.images if i.image_id is not None]
        if len(table_ids) != len(set(table_ids)) or len(image_ids) != len(set(image_ids)):
            raise WorkspaceError("提交中包含重复对象")
        if any(t not in tables for t in table_ids) or any(i not in images for i in image_ids):
            raise WorkspaceError("提交引用了不存在的对象")
        if any(i.page > current.page_count for i in request.images):
            raise WorkspaceError("图片页码超出原文范围")
        review_ids = [r.target_id for r in request.reviews]
        known_reviews = {review_id(item) for item in review_items(current)}
        if len(review_ids) != len(set(review_ids)):
            raise WorkspaceError("提交中包含重复核对项")
        if any(target not in known_reviews for target in review_ids):
            raise WorkspaceError("提交引用了不存在的核对项")

        bundle = current.model_copy(deep=True)
        edits = []
        reviewed_at = datetime.now(timezone.utc).isoformat()

        def change(target, field, before, after):
            if before != after:
                edits.append({"target": target, "field": field, "before": before, "after": after})

        evidence = {e.evidence_id: e for e in bundle.evidence}
        for edit in request.tables:
            table = next(t for t in bundle.tables if t.table_id == edit.table_id)
            old_rows = matrix(table)
            change(table.table_id, "caption", table.caption or "", edit.caption)
            change(table.table_id, "rows", old_rows, edit.rows)
            if (table.caption or "") != edit.caption:
                table.caption, table.caption_block_id = edit.caption or None, None
            if old_rows != edit.rows:
                same_shape = (len(edit.rows), len(edit.rows[0])) == (table.row_count, table.col_count)
                old_cells = {(c.row, c.col): c for c in table.cells}
                old_ids = {c.evidence_id for c in table.cells}
                bundle.evidence = [e for e in bundle.evidence if e.evidence_id not in old_ids]
                table.cells = []
                for r, row in enumerate(edit.rows, 1):
                    for c, text in enumerate(row, 1):
                        previous = old_cells.get((r, c))
                        eid = previous.evidence_id if previous else f"EM{uuid.uuid4().hex}"
                        bbox = previous.bbox if previous and same_shape else None
                        if previous and previous.text == text:
                            value, unit = previous.value, previous.unit
                        else:
                            value, unit = parse_number(text)
                        table.cells.append(
                            Cell(
                                row=r,
                                col=c,
                                text=text,
                                value=value,
                                unit=unit,
                                page=table.page,
                                bbox=bbox,
                                evidence_id=eid,
                            )
                        )
                        bundle.evidence.append(
                            Evidence(
                                evidence_id=eid,
                                kind="table_cell",
                                quote=text,
                                table_id=table.table_id,
                                row=r,
                                col=c,
                                page=table.page,
                                bbox=bbox,
                            )
                        )
                table.row_count, table.col_count = len(edit.rows), len(edit.rows[0])
                table.extraction_method = "manual"
            if old_rows != edit.rows or (tables[edit.table_id].caption or "") != edit.caption:
                table.needs_review = True
                table.reviewed_by = table.reviewed_at = None

        revision = current.bundle_revision + 1
        for region in request.regions:
            if region.target_id in images:
                continue
            item = next(i for i in [*bundle.texts, *bundle.tables] if review_id(i) == region.target_id)
            if (item.page, item.bbox) == (region.page, region.bbox):
                continue
            change(region.target_id, "page", item.page, region.page)
            change(region.target_id, "bbox", item.bbox, region.bbox)
            item.page, item.bbox = region.page, region.bbox
            item.region_manual = True
            item.needs_review = True
            item.reviewed_by = item.reviewed_at = None
            item.render_path, _, _ = self._region_asset(
                bundle, region.page, region.bbox, revision, region.target_id
            )
            if hasattr(item, "block_id"):
                source = self.asset(run_id, bundle.source_path)
                with pymupdf.open(source) as document:
                    parts = extract_text_regions(
                        document[region.page - 1],
                        clip=unrotated_box(document[region.page - 1], region.bbox),
                    )
                new_text = "\n\n".join(p.text for p in parts)
                change(region.target_id, "text", item.text, new_text)
                item.text = new_text
                item.raw_text = "\n".join(p.raw_text for p in parts)
                item.text_quality = (
                    "visual_required" if not parts or any(p.needs_source for p in parts) else "plain"
                )
                item.render_bbox = region.bbox
                e = evidence[item.evidence_id]
                e.page, e.bbox, e.quote, e.asset_path = item.page, item.bbox, item.text, item.render_path
                for captioned in [*bundle.tables, *bundle.images]:
                    if captioned.caption_block_id == item.block_id:
                        captioned.caption_block_id = None
            else:
                # A moved table cannot retain old per-cell coordinates. Keep the
                # already corrected matrix and require a fresh visual check.
                item.caption_block_id = None
                for cell in item.cells:
                    cell.page, cell.bbox = item.page, None
                    e = next(e for e in bundle.evidence if e.evidence_id == cell.evidence_id)
                    e.page, e.bbox = item.page, None
        for edit in request.images:
            if edit.image_id is None:
                image_id = f"P{edit.page:04d}-IM-M{uuid.uuid4().hex[:10]}"
                image = Image(
                    image_id=image_id,
                    page=edit.page,
                    bbox=edit.bbox,
                    caption=edit.caption or None,
                    asset_path="placeholder.png",
                    width=1,
                    height=1,
                    image_kind="manual_crop",
                    evidence_id=f"EM{uuid.uuid4().hex}",
                )
                bundle.images.append(image)
                e = Evidence(
                    evidence_id=image.evidence_id,
                    kind="image_region",
                    image_id=image_id,
                    page=edit.page,
                    bbox=edit.bbox,
                )
                bundle.evidence.append(e)
                evidence[image.evidence_id] = e
                change(image_id, "added", None, edit.model_dump(mode="json"))
                crop = True
            else:
                image = next(i for i in bundle.images if i.image_id == edit.image_id)
                change(image.image_id, "caption", image.caption or "", edit.caption)
                change(image.image_id, "page", image.page, edit.page)
                change(image.image_id, "bbox", list(image.bbox) if image.bbox else None, list(edit.bbox))
                crop = image.page != edit.page or image.bbox != edit.bbox
                if (image.caption or "") != edit.caption:
                    image.caption_block_id = None
                    image.parent_image_id = None
                    image.needs_review = True
                    image.reviewed_by = image.reviewed_at = None
            image.caption = edit.caption or None
            image.page, image.bbox = edit.page, edit.bbox
            e = evidence[image.evidence_id]
            e.page, e.bbox, e.quote = image.page, image.bbox, image.caption
            if crop:
                image.asset_path, image.width, image.height = self._region_asset(
                    bundle, image.page, image.bbox, revision, image.image_id
                )
                image.image_kind, image.xref, image.source_asset_path = "manual_crop", None, None
                image.parent_image_id = None
                image.needs_review = True
                image.reviewed_by = image.reviewed_at = None
                e.asset_path = image.asset_path
                for child in bundle.images:
                    if child.parent_image_id != image.image_id:
                        continue
                    overlap = 0.0
                    if child.page == image.page and child.bbox:
                        child_rect = pymupdf.Rect(child.bbox)
                        overlap = (child_rect & pymupdf.Rect(image.bbox)).get_area() / max(
                            child_rect.get_area(), 0.000001
                        )
                    if overlap < 0.9:
                        change(child.image_id, "parent_image_id", child.parent_image_id, None)
                        child.parent_image_id = None
                        child.needs_review = True
                        child.reviewed_by = child.reviewed_at = None
            if edit.image_id is None and edit.reviewed:
                image.needs_review = False
                image.reviewed_by, image.reviewed_at = request.actor, reviewed_at

        by_id = {review_id(item): item for item in review_items(bundle)}
        for review in request.reviews:
            item = by_id[review.target_id]
            change(review.target_id, "needs_review", item.needs_review, review.needs_review)
            item.needs_review = review.needs_review
            item.reviewed_by = None if review.needs_review else request.actor
            item.reviewed_at = None if review.needs_review else reviewed_at
        if request.confirmed:
            # The existing whole-paper confirmation explicitly accepts all items;
            # draft saves only accept the objects marked by the user.
            for item in review_items(bundle):
                if item.needs_review:
                    change(review_id(item), "needs_review", True, False)
                    item.reviewed_by, item.reviewed_at = request.actor, reviewed_at
                item.needs_review = False
        change("bundle", "confirmed", current.confirmed, request.confirmed)
        if not edits:
            return current
        bundle.confirmed = request.confirmed
        bundle.bundle_revision = revision
        self._prepare(bundle)
        bundle = PaperBundle.model_validate(bundle.model_dump())
        # Keep the first automatic result, all old values, and old assets intact.
        if not self.snapshots(run_id):
            self._snapshot(current, "parser", [])
        self._snapshot(bundle, request.actor, edits)
        save_bundle(bundle, self.run_dir(run_id) / "bundle.json")
        return bundle

    def refresh_text(self, run_id, request: TextRefreshRequest):
        current = self.load(run_id)
        if current.bundle_revision != request.base_revision:
            raise RevisionConflict("数据已被另一个页面更新，请重新加载后再提取")
        bundle = current.model_copy(deep=True)
        extraction = _Extraction(self.root, self.run_dir(run_id), ParseConfig())
        revision = current.bundle_revision + 1
        extraction.text_asset_dir /= f"revision-{revision:06d}-{uuid.uuid4().hex[:8]}"
        source_bytes = self.asset(run_id, current.source_path).read_bytes()
        if hashlib.sha256(source_bytes).hexdigest() != current.source_sha256:
            raise WorkspaceError("原始 PDF 校验失败，请核对文件后再提取")
        with pymupdf.open(stream=source_bytes, filetype="pdf") as document:
            for page in document:
                blocks = extraction.extract_text(page)
                info = bundle.pages[page.number]
                info.has_text = bool(blocks)
                if not blocks:
                    extraction.issue(
                        page.number + 1, "text", "本页没有可提取文字，请对照原文核对。", code="NO_TEXT"
                    )
                pending = [b for b in blocks if b.text_quality == "visual_required"]
                if pending:
                    try:
                        if page.rect.width * page.rect.height * 9 > extraction.config.max_page_pixels:
                            raise WorkspaceError("页面超过公式渲染像素限制")
                        full = page.get_pixmap(dpi=120, alpha=False, colorspace=pymupdf.csRGB)
                        extraction.render_text_regions(page, full, blocks)
                    except Exception:
                        extraction.issue(
                            page.number + 1,
                            "text",
                            "公式区域渲染失败，请打开原文核对。",
                            code="TEXT_RENDER_ERROR",
                            severity="error",
                        )
        # Retain manually framed text and its screenshot when automatic text is
        # refreshed; do not silently replace the user's region correction.
        protected = [t for t in current.texts if t.region_manual]
        retained_ids = {t.evidence_id for t in protected}
        pairs = []
        for text, e in zip(extraction.texts, extraction.evidence):
            covered = False
            if text.bbox:
                rect = pymupdf.Rect(text.bbox)
                for saved in protected:
                    if saved.page != text.page or not saved.bbox:
                        continue
                    other = pymupdf.Rect(saved.bbox)
                    ratio = (rect & other).get_area() / max(
                        min(rect.get_area(), other.get_area()), 0.000001
                    )
                    if ratio >= 0.5:
                        covered = True
                        break
            if not covered:
                if any(saved.block_id == text.block_id for saved in protected):
                    text.block_id = e.block_id = f"{text.block_id}-R{revision:06d}"
                pairs.append((text, e))
        # Keep every table / image ID, manual correction, and non-text evidence.
        old_text_ids = {t.evidence_id for t in current.texts}
        bundle.evidence = [
            e
            for e in bundle.evidence
            if e.evidence_id not in old_text_ids or e.evidence_id in retained_ids
        ]
        for text, evidence in pairs:
            eid = f"ET{uuid.uuid4().hex}"
            text.evidence_id = evidence.evidence_id = eid
        bundle.texts = sorted(
            [*protected, *(t for t, e in pairs)], key=lambda t: (t.page, (t.bbox or (0, 0))[1])
        )
        bundle.evidence.extend(e for t, e in pairs)
        bundle.issues = [i for i in bundle.issues if i.stage != "text"] + extraction.issues
        bundle.page_reviews = [r for r in bundle.page_reviews if r.category != "text"]
        bundle.extraction_status = "partial" if bundle.issues else "ok"
        bundle.parser_version = TEXT_PARSER_VERSION
        bundle.bundle_revision, bundle.confirmed = revision, False
        # Resolve old caption references to the new block locations when possible.
        previous_blocks = {t.block_id: t for t in current.texts}
        for item in [*bundle.tables, *bundle.images]:
            old = previous_blocks.get(item.caption_block_id)
            item.caption_block_id = None
            if old and old.bbox:
                for text in bundle.texts:
                    if (
                        text.page == old.page
                        and text.bbox
                        and (
                            text.bbox[0] <= old.bbox[0] + 0.002
                            and text.bbox[1] <= old.bbox[1] + 0.002
                            and text.bbox[2] >= old.bbox[2] - 0.002
                            and text.bbox[3] >= old.bbox[3] - 0.002
                        )
                    ):
                        item.caption_block_id = text.block_id
                        break
        self._prepare(bundle)
        bundle = PaperBundle.model_validate(bundle.model_dump())
        if not self.snapshots(run_id):
            self._snapshot(current, "parser", [])
        changes = [
            {
                "target": "bundle",
                "field": "text_reextracted",
                "before": {"parser_version": current.parser_version, "text_count": len(current.texts)},
                "after": {"parser_version": bundle.parser_version, "text_count": len(bundle.texts)},
            }
        ]
        self._snapshot(bundle, request.actor, changes)
        save_bundle(bundle, self.run_dir(run_id) / "bundle.json")
        return bundle

    def refresh_images(self, run_id, request: TextRefreshRequest):
        current = self.load(run_id)
        if current.bundle_revision != request.base_revision:
            raise RevisionConflict("数据已被另一个页面更新，请重新加载后再提取")
        source_bytes = self.asset(run_id, current.source_path).read_bytes()
        if hashlib.sha256(source_bytes).hexdigest() != current.source_sha256:
            raise WorkspaceError("原始 PDF 校验失败，请核对文件后再提取")
        bundle = current.model_copy(deep=True)
        revision = current.bundle_revision + 1
        extraction = _Extraction(self.root, self.run_dir(run_id), ParseConfig())
        extraction.image_asset_dir /= f"revision-{revision:06d}-{uuid.uuid4().hex[:8]}"
        manual_ids = {i.image_id for i in current.images if i.image_kind == "manual_crop"}
        for record in self.history(run_id):
            manual_ids.update(
                change["target"]
                for change in record["changes"]
                if change["field"] in {"caption", "bbox", "page", "added"}
            )
        failed_pages = set()
        with pymupdf.open(stream=source_bytes, filetype="pdf") as document:
            for page in document:
                counts = len(extraction.images), len(extraction.evidence), len(extraction.issues)
                try:
                    if (
                        page.rect.width * page.rect.height * (120 / 72) ** 2
                        > extraction.config.max_page_pixels
                    ):
                        raise WorkspaceError("页面超过图片渲染像素限制")
                    full = page.get_pixmap(dpi=120, alpha=False, colorspace=pymupdf.csRGB)
                    blocks = [t for t in bundle.texts if t.page == page.number + 1]
                    tables = [
                        unrotated_box(page, t.bbox)
                        for t in bundle.tables
                        if t.page == page.number + 1 and t.bbox
                    ]
                    extraction.extract_images(page, full, blocks, tables, [])
                    if len(extraction.images) == counts[0] and any(
                        image.page == page.number + 1 for image in current.images
                    ):
                        raise WorkspaceError("本页未重新提取到已有图片")
                    info = bundle.pages[page.number]
                    if not info.preview_path:
                        extraction.image_asset_dir.mkdir(parents=True, exist_ok=True)
                        target = extraction.image_asset_dir / f"page-{page.number + 1:04d}.png"
                        full.save(target)
                        info.preview_path = extraction.relative(target)
                except Exception:
                    extraction.images = extraction.images[: counts[0]]
                    extraction.evidence = extraction.evidence[: counts[1]]
                    extraction.issues = extraction.issues[: counts[2]]
                    failed_pages.add(page.number + 1)
                    extraction.issue(
                        page.number + 1,
                        "images",
                        "本页图片更新失败，已保留原有图片，请核对原文。",
                        code="IMAGE_ERROR",
                        severity="error",
                    )

        protected = [i for i in bundle.images if i.image_id in manual_ids or i.page in failed_pages]
        protected_ids = {i.image_id for i in protected}
        for image in protected:
            if image.parent_image_id not in protected_ids:
                image.parent_image_id = None
        aliases = {}
        dropped = set()
        external_parents = {}
        for image in extraction.images:
            if image.parent_image_id or not image.bbox:
                continue
            rect = pymupdf.Rect(image.bbox)
            for saved in protected:
                if saved.page != image.page or saved.parent_image_id or not saved.bbox:
                    continue
                other = pymupdf.Rect(saved.bbox)
                union = rect.get_area() + other.get_area() - (rect & other).get_area()
                if (rect & other).get_area() / max(union, 0.000001) >= 0.88:
                    if image.image_kind == "embedded":
                        image.parent_image_id = saved.image_id
                        external_parents[image.image_id] = saved.image_id
                    else:
                        aliases[image.image_id] = saved.image_id
                        dropped.add(image.image_id)
                    break
        fresh = [i for i in extraction.images if i.image_id not in dropped]
        id_map = {i.image_id: f"{i.image_id}-R{revision:06d}" for i in fresh}
        new_evidence = {e.evidence_id: e for e in extraction.evidence}
        fresh_evidence = []
        for image in fresh:
            original_id = image.image_id
            if image.parent_image_id:
                image.parent_image_id = (
                    external_parents.get(original_id)
                    or aliases.get(image.parent_image_id)
                    or id_map[image.parent_image_id]
                )
            image.image_id = id_map[original_id]
            evidence = new_evidence[image.evidence_id]
            image.evidence_id = evidence.evidence_id = f"EI{uuid.uuid4().hex}"
            evidence.image_id = image.image_id
            fresh_evidence.append(evidence)
        old_image_evidence = {i.evidence_id for i in current.images}
        retained_evidence = {i.evidence_id for i in protected}
        bundle.evidence = [
            e
            for e in bundle.evidence
            if e.evidence_id not in old_image_evidence or e.evidence_id in retained_evidence
        ]
        bundle.evidence.extend(fresh_evidence)
        for issue in extraction.issues:
            issue.target_ids = list(
                dict.fromkeys(aliases.get(i, id_map.get(i, i)) for i in issue.target_ids)
            )
        bundle.images = [*protected, *fresh]
        parents = {image.image_id: image for image in bundle.images}
        for image in fresh:
            if not image.parent_image_id:
                continue
            parent = parents[image.parent_image_id]
            child_rect = pymupdf.Rect(image.bbox)
            overlap = (
                (child_rect & pymupdf.Rect(parent.bbox)).get_area()
                / max(child_rect.get_area(), 0.000001)
                if parent.bbox and image.page == parent.page
                else 0
            )
            if overlap < 0.9:
                image.parent_image_id = None
                image.needs_review = True
        bundle.issues = [i for i in bundle.issues if i.stage != "images"] + extraction.issues
        bundle.page_reviews = [r for r in bundle.page_reviews if r.category != "image"]
        bundle.extraction_status = "partial" if bundle.issues else "ok"
        bundle.image_parser_version = IMAGE_PARSER_VERSION
        bundle.bundle_revision, bundle.confirmed = revision, False
        self._prepare(bundle)
        bundle = PaperBundle.model_validate(bundle.model_dump())
        if not self.snapshots(run_id):
            self._snapshot(current, "parser", [])
        self._snapshot(
            bundle,
            request.actor,
            [
                {
                    "target": "bundle",
                    "field": "images_reextracted",
                    "before": {"image_count": len(current.images)},
                    "after": {"image_count": len(bundle.images), "preserved_manual": len(protected)},
                }
            ],
        )
        save_bundle(bundle, self.run_dir(run_id) / "bundle.json")
        return bundle


def parse_uploaded(root, source, filename):
    bundle = parse_paper(source, output_root=root)
    bundle.source_filename = filename
    save_bundle(bundle, Path(root) / "runs" / bundle.run_id / "bundle.json")
    return bundle.model_dump(mode="json")


def save_revision(root, run_id, payload):
    return Workspace(root).save(run_id, RevisionRequest.model_validate(payload)).model_dump(mode="json")


def refresh_text_revision(root, run_id, payload):
    return (
        Workspace(root)
        .refresh_text(run_id, TextRefreshRequest.model_validate(payload))
        .model_dump(mode="json")
    )


def refresh_images_revision(root, run_id, payload):
    return (
        Workspace(root)
        .refresh_images(run_id, TextRefreshRequest.model_validate(payload))
        .model_dump(mode="json")
    )


def delete_run(root, run_id, base_revision):
    Workspace(root).delete(run_id, base_revision)


def restore_run(root, run_id):
    Workspace(root).restore(run_id)
