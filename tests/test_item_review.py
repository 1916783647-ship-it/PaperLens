from __future__ import annotations

import json

import pymupdf
import pytest

from paperlens.pdf import parse_paper
from paperlens.pdf.item_review import prepare_reviews, review_id, review_items
from paperlens.pdf.models import PaperBundle
from paperlens.pdf.workspace import (
    RevisionRequest,
    TextRefreshRequest,
    Workspace,
    WorkspaceError,
    matrix,
)


@pytest.fixture
def prepared(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="item_reviews")
    return Workspace(tmp_path), bundle


def request(bundle, **kwargs):
    return RevisionRequest(base_revision=bundle.bundle_revision, actor="核对组员", **kwargs)


def test_review_reasons_link_to_objects_and_leave_plain_title_unflagged(prepared):
    _, bundle = prepared
    title = bundle.texts[0]
    assert not title.needs_review and not title.review_notes
    math = next(t for t in bundle.texts if t.text_quality == "visual_required")
    assert math.needs_review and len(math.review_notes) == 1
    issue = next(i for i in bundle.issues if i.code == "MATH_LAYOUT")
    assert math.block_id in issue.target_ids and title.block_id not in issue.target_ids
    assert bundle.tables[0].needs_review and bundle.tables[0].review_notes
    assert bundle.images[0].needs_review and bundle.images[0].review_notes
    assert not bundle.page_reviews


def test_item_acknowledgments_persist_without_removing_parser_notes(prepared):
    workspace, before = prepared
    math = next(t for t in before.texts if t.needs_review)
    selected = [math, before.tables[0], before.images[0]]
    after = workspace.save(
        before.run_id,
        request(
            before, reviews=[{"target_id": review_id(item), "needs_review": False} for item in selected]
        ),
    )
    restored = Workspace(workspace.root).load(before.run_id)
    ids = {review_id(item) for item in selected}
    for item in review_items(restored):
        if review_id(item) in ids:
            assert not item.needs_review and item.reviewed_by == "核对组员" and item.reviewed_at
    assert after == restored
    assert after.issues == before.issues and not after.confirmed
    assert any(
        i.needs_review for i in restored.images if not i.parent_image_id and i.image_id not in ids
    )
    assert workspace.history(before.run_id)[-1]["changes"][0]["field"] == "needs_review"


def test_editing_a_reviewed_table_reopens_only_that_item_and_can_be_acknowledged(prepared):
    workspace, before = prepared
    accepted = workspace.save(before.run_id, request(before, confirmed=True, acknowledged=True))
    table = accepted.tables[0]
    rows = matrix(table)
    rows[1][1] = "97.5%"
    edited = workspace.save(
        before.run_id,
        request(
            accepted,
            tables=[
                {
                    "table_id": table.table_id,
                    "caption": table.caption,
                    "rows": rows,
                }
            ],
        ),
    )
    assert edited.tables[0].needs_review and edited.tables[0].reviewed_at is None
    assert not any(i.needs_review for i in edited.images)
    assert not any(t.needs_review for t in edited.texts)
    rows[1][1] = "92.5%"
    checked = workspace.save(
        before.run_id,
        request(
            edited,
            tables=[
                {
                    "table_id": table.table_id,
                    "caption": table.caption,
                    "rows": rows,
                }
            ],
            reviews=[{"target_id": table.table_id, "needs_review": False}],
        ),
    )
    assert not checked.tables[0].needs_review and checked.tables[0].reviewed_at


def test_reextracting_text_resets_text_review_and_keeps_other_acknowledgments(prepared):
    workspace, before = prepared
    accepted = workspace.save(before.run_id, request(before, confirmed=True, acknowledged=True))
    refreshed = workspace.refresh_text(
        before.run_id,
        TextRefreshRequest(
            base_revision=accepted.bundle_revision,
            actor="核对组员",
        ),
    )
    assert any(t.needs_review for t in refreshed.texts)
    assert not any(t.needs_review for t in refreshed.tables)
    assert not any(i.needs_review for i in refreshed.images)
    assert refreshed.images[0].reviewed_at == accepted.images[0].reviewed_at


def test_missing_content_warning_stays_in_its_page_and_can_be_acknowledged(tmp_path):
    source = tmp_path / "empty.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.save(source)
    doc.close()
    bundle = parse_paper(source, output_root=tmp_path, run_id="missing_content")
    notice = bundle.page_reviews[0]
    assert (notice.page, notice.category, notice.needs_review) == (1, "text", True)
    assert bundle.issues[0].target_ids == [notice.review_id]
    workspace = Workspace(tmp_path)
    saved = workspace.save(
        bundle.run_id,
        request(
            bundle,
            reviews=[
                {
                    "target_id": notice.review_id,
                    "needs_review": False,
                }
            ],
        ),
    )
    assert not workspace.load(bundle.run_id).page_reviews[0].needs_review
    assert saved.extraction_status == "partial" and saved.issues[0].code == "NO_TEXT"


def test_legacy_data_gets_review_states_without_reopening_confirmed_paper(prepared):
    _, before = prepared
    data = json.loads(before.model_dump_json())
    data.pop("page_reviews")
    for item in data["texts"]:
        for key in ["needs_review", "review_notes", "reviewed_at", "reviewed_by"]:
            item.pop(key)
    unconfirmed = prepare_reviews(PaperBundle.model_validate(data))
    assert any(t.needs_review for t in unconfirmed.texts)
    assert not unconfirmed.texts[0].needs_review
    data["confirmed"] = True
    confirmed = prepare_reviews(PaperBundle.model_validate(data))
    assert not any(t.needs_review for t in confirmed.texts)


def test_unknown_or_duplicate_reviews_do_not_publish_a_revision(prepared):
    workspace, before = prepared
    with pytest.raises(WorkspaceError, match="不存在"):
        workspace.save(
            before.run_id,
            request(
                before,
                reviews=[
                    {
                        "target_id": "unknown",
                        "needs_review": False,
                    }
                ],
            ),
        )
    review = {"target_id": before.tables[0].table_id, "needs_review": False}
    with pytest.raises(WorkspaceError, match="重复"):
        workspace.save(before.run_id, request(before, reviews=[review, review]))
    assert workspace.load(before.run_id).bundle_revision == 1


def test_new_image_can_be_reviewed_before_first_save(prepared):
    workspace, before = prepared
    after = workspace.save(
        before.run_id,
        request(
            before,
            images=[
                {
                    "page": 1,
                    "bbox": [0.1, 0.1, 0.5, 0.3],
                    "caption": "补充区域",
                    "reviewed": True,
                }
            ],
        ),
    )
    assert not after.images[-1].needs_review and after.images[-1].reviewed_by == "核对组员"
