from __future__ import annotations

import pymupdf
import pytest

from paperlens.pdf import parse_paper
from paperlens.pdf.models import PaperBundle
from paperlens.pdf.parser import IMAGE_PARSER_VERSION, _Extraction
from paperlens.pdf.workspace import (
    RevisionConflict,
    RevisionRequest,
    TextRefreshRequest,
    Workspace,
    WorkspaceError,
)


def test_whole_figure_keeps_original_image_placements_as_children(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="whole")
    embedded = [i for i in bundle.images if i.page == 1 and i.image_kind == "embedded"]
    assert len(embedded) == 2 and embedded[0].xref == embedded[1].xref
    assert embedded[0].bbox != embedded[1].bbox
    assert embedded[0].parent_image_id == embedded[1].parent_image_id
    parent = next(i for i in bundle.images if i.image_id == embedded[0].parent_image_id)
    assert parent.image_kind == "figure_region" and parent.needs_review
    assert all(not i.needs_review for i in embedded)
    assert len([i for i in bundle.images if not i.parent_image_id]) == 2
    assert bundle.image_parser_version == IMAGE_PARSER_VERSION


def test_refresh_images_preserves_manual_changes_and_previous_assets(sample_pdf, tmp_path):
    before = parse_paper(sample_pdf, output_root=tmp_path, run_id="refresh_images")
    workspace = Workspace(tmp_path)
    parent = next(i for i in before.images if i.page == 1 and not i.parent_image_id)
    corrected = workspace.save(
        before.run_id,
        RevisionRequest(
            base_revision=1,
            actor="图像核对",
            images=[
                {
                    "image_id": parent.image_id,
                    "page": 1,
                    "bbox": parent.bbox,
                    "caption": "人工核对的完整图注",
                },
                {"page": 2, "bbox": [0.1, 0.65, 0.5, 0.8], "caption": "人工补充区域", "reviewed": True},
            ],
        ),
    )
    original_assets = {i.asset_path: (tmp_path / i.asset_path).read_bytes() for i in corrected.images}
    result = workspace.refresh_images(
        before.run_id, TextRefreshRequest(base_revision=2, actor="图像核对")
    )
    saved = next(i for i in result.images if i.image_id == parent.image_id)
    assert saved.caption == "人工核对的完整图注" and saved.asset_path == parent.asset_path
    manual = next(i for i in result.images if i.caption == "人工补充区域")
    assert not manual.needs_review and manual.reviewed_by == "图像核对"
    assert result.tables == corrected.tables and result.texts == corrected.texts
    assert result.bundle_revision == 3 and not result.confirmed
    assert any(i.parent_image_id == parent.image_id for i in result.images)
    assert len([i for i in result.images if i.page == 1 and not i.parent_image_id]) == 1
    for path, contents in original_assets.items():
        assert (tmp_path / path).read_bytes() == contents
    assert Workspace(tmp_path).load(before.run_id) == result


def test_partial_manual_crop_does_not_capture_new_whole_figure_children(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="partial_manual")
    workspace = Workspace(tmp_path)
    parent = next(i for i in bundle.images if i.page == 1 and not i.parent_image_id)
    x0, y0, x1, y1 = parent.bbox
    workspace.save(
        bundle.run_id,
        RevisionRequest(
            base_revision=1,
            actor="图像核对",
            images=[
                {
                    "image_id": parent.image_id,
                    "page": 1,
                    "bbox": [x0, y0, (x0 + x1) / 2, y1],
                    "caption": "手工局部区域",
                }
            ],
        ),
    )
    after = workspace.refresh_images(
        bundle.run_id, TextRefreshRequest(base_revision=2, actor="图像核对")
    )
    auto = next(
        i
        for i in after.images
        if i.page == 1 and not i.parent_image_id and i.image_id != parent.image_id
    )
    children = [i for i in after.images if i.page == 1 and i.image_kind == "embedded"]
    assert children and all(i.parent_image_id == auto.image_id for i in children)
    assert any(i.image_id == parent.image_id for i in after.images)


@pytest.mark.parametrize("empty_result", [False, True])
def test_refresh_failure_keeps_previous_images_on_failed_page(
    sample_pdf, tmp_path, monkeypatch, empty_result
):
    before = parse_paper(sample_pdf, output_root=tmp_path, run_id="partial_failure")
    original = _Extraction.extract_images

    def fail_second(self, page, *args):
        if page.number == 1:
            if empty_result:
                return
            raise RuntimeError("injected failure")
        return original(self, page, *args)

    monkeypatch.setattr(_Extraction, "extract_images", fail_second)
    after = Workspace(tmp_path).refresh_images(
        before.run_id, TextRefreshRequest(base_revision=1, actor="图像核对")
    )
    assert [i for i in after.images if i.page == 2] == [i for i in before.images if i.page == 2]
    assert any(i.code == "IMAGE_ERROR" and i.page == 2 for i in after.issues)
    assert after.extraction_status == "partial"


def test_refresh_alias_preserves_visibility_of_child_outside_manual_crop(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="narrow_manual")
    parent = next(i for i in bundle.images if i.page == 1 and not i.parent_image_id)
    x0, y0, x1, y1 = parent.bbox
    workspace = Workspace(tmp_path)
    corrected = workspace.save(
        bundle.run_id,
        RevisionRequest(
            base_revision=1,
            actor="图像核对",
            images=[
                {
                    "image_id": parent.image_id,
                    "page": 1,
                    "bbox": [x0, y0, x1 - (x1 - x0) * 0.1, y1],
                    "caption": "略微缩窄的人工区域",
                }
            ],
        ),
    )
    detached = [
        i
        for i in corrected.images
        if i.page == 1 and i.image_kind == "embedded" and not i.parent_image_id
    ]
    assert detached
    after = workspace.refresh_images(
        bundle.run_id, TextRefreshRequest(base_revision=2, actor="图像核对")
    )
    for original in detached:
        replacement = next(
            i
            for i in after.images
            if i.page == original.page and i.image_kind == "embedded" and i.bbox == original.bbox
        )
        assert replacement.parent_image_id is None and replacement.needs_review


def test_refresh_rejects_stale_revision_or_changed_source(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="guards")
    workspace = Workspace(tmp_path)
    with pytest.raises(RevisionConflict):
        workspace.refresh_images(bundle.run_id, TextRefreshRequest(base_revision=99, actor="图像核对"))
    source = workspace.asset(bundle.run_id, bundle.source_path)
    source.write_bytes(source.read_bytes() + b"modified")
    with pytest.raises(WorkspaceError, match="校验"):
        workspace.refresh_images(bundle.run_id, TextRefreshRequest(base_revision=1, actor="图像核对"))
    assert workspace.load(bundle.run_id).bundle_revision == 1


def test_image_parent_links_reject_missing_parent_and_cycles(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="parent_links")
    data = bundle.model_dump()
    data["images"][0]["parent_image_id"] = "missing"
    with pytest.raises(ValueError, match="parent"):
        PaperBundle.model_validate(data)
    data["images"][0]["parent_image_id"] = data["images"][0]["image_id"]
    with pytest.raises(ValueError, match="cyclic"):
        PaperBundle.model_validate(data)
    # Rendering still uses the same normalized page coordinates.
    image = bundle.images[0]
    pix = pymupdf.Pixmap(str(tmp_path / image.asset_path))
    assert (pix.width, pix.height) == (image.width, image.height)


@pytest.mark.parametrize("move_page", [False, True])
def test_manual_parent_changes_detach_children_outside_new_region(sample_pdf, tmp_path, move_page):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="adjust_parent")
    parent = next(i for i in bundle.images if i.page == 1 and not i.parent_image_id)
    children = [i for i in bundle.images if i.parent_image_id == parent.image_id]
    x0, y0, x1, y1 = parent.bbox
    result = Workspace(tmp_path).save(
        bundle.run_id,
        RevisionRequest(
            base_revision=1,
            actor="区域核对",
            images=[
                {
                    "image_id": parent.image_id,
                    "page": 2 if move_page else 1,
                    "bbox": parent.bbox if move_page else [x0, y0, (x0 + x1) / 2, y1],
                    "caption": parent.caption or "",
                }
            ],
        ),
    )
    updated = {i.image_id: i for i in result.images}
    detached = [updated[i.image_id] for i in children if not updated[i.image_id].parent_image_id]
    assert len(detached) == (len(children) if move_page else 1)
    assert all(i.needs_review and i.reviewed_at is None for i in detached)
    PaperBundle.model_validate(result.model_dump())
