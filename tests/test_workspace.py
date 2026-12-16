from __future__ import annotations

import hashlib
import json

import pymupdf
import pytest
from pydantic import ValidationError

from paperlens.pdf import parse_paper
from paperlens.pdf.models import load_bundle, save_bundle
from paperlens.pdf.workspace import (
    RevisionConflict,
    RevisionRequest,
    Workspace,
    WorkspaceError,
    matrix,
)


@pytest.fixture
def prepared(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="review")
    return Workspace(tmp_path), bundle


def request(bundle, **kwargs):
    return RevisionRequest(base_revision=bundle.bundle_revision, actor="组员一", **kwargs)


def test_editing_another_cell_does_not_restore_a_withheld_number(prepared):
    workspace, before = prepared
    table = before.tables[0]
    withheld = next(cell for cell in table.cells if cell.text == "92.5%")
    withheld.value = None
    save_bundle(before, workspace.run_dir(before.run_id) / "bundle.json")
    rows = matrix(table)
    rows[2][1] = "91.0%"
    after = workspace.save(
        before.run_id,
        request(
            before,
            tables=[
                {
                    "table_id": table.table_id,
                    "caption": table.caption,
                    "rows": rows,
                }
            ],
        ),
    )
    cells = {(c.row, c.col): c for c in after.tables[0].cells}
    assert cells[withheld.row, withheld.col].value is None
    assert cells[3, 2].value == 91.0


def test_table_correction_updates_evidence_and_preserves_original(prepared):
    workspace, before = prepared
    table = before.tables[0]
    rows = matrix(table)
    rows[1][1] = "97.5%"
    after = workspace.save(
        before.run_id,
        request(
            before,
            tables=[
                {
                    "table_id": table.table_id,
                    "caption": "人工校正的实验表格",
                    "rows": rows,
                }
            ],
        ),
    )
    cell = after.tables[0].cells[4]
    evidence = next(e for e in after.evidence if e.evidence_id == cell.evidence_id)
    assert (cell.text, cell.value, cell.unit) == ("97.5%", 97.5, "percent")
    assert evidence.quote == cell.text and evidence.bbox == cell.bbox
    assert after.bundle_revision == 2 and not after.confirmed
    history = workspace.history(before.run_id)
    assert history[1]["actor"] == "组员一"
    assert history[1]["changes"][1]["before"][1][1] == "92.5%"
    original = json.loads(workspace.snapshots(before.run_id)[0].read_text("utf-8"))["bundle"]
    assert original["tables"][0]["cells"][4]["text"] == "92.5%"
    assert (
        hashlib.sha256(workspace.asset(before.run_id, before.source_path).read_bytes()).hexdigest()
        == before.source_sha256
    )
    assert load_bundle(workspace.run_dir(before.run_id) / "bundle.json") == after


def test_revisions_restore_without_current_cache_and_reject_stale_save(prepared):
    workspace, before = prepared
    after = workspace.save(before.run_id, request(before, confirmed=True, acknowledged=True))
    (workspace.run_dir(before.run_id) / "bundle.json").unlink()
    restored = Workspace(workspace.root).load(before.run_id)
    assert restored == after and restored.confirmed
    assert all(not i.needs_review for i in [*restored.tables, *restored.images])
    with pytest.raises(RevisionConflict):
        workspace.save(before.run_id, request(before))
    assert len(workspace.snapshots(before.run_id)) == 2


def test_structural_table_edits_drop_unreliable_cell_coordinates(prepared):
    workspace, before = prepared
    table = before.tables[0]
    rows = matrix(table)
    rows.insert(1, ["Inserted", "91.2%", "0.3"])
    after = workspace.save(
        before.run_id,
        request(
            before,
            tables=[
                {
                    "table_id": table.table_id,
                    "caption": table.caption,
                    "rows": rows,
                }
            ],
        ),
    )
    assert after.tables[0].row_count == 4
    assert after.tables[0].bbox == table.bbox
    assert all(c.bbox is None for c in after.tables[0].cells)
    assert len({e.evidence_id for e in after.evidence}) == len(after.evidence)


def test_crop_and_caption_edit_create_new_asset_and_keep_old_one(prepared):
    workspace, before = prepared
    image = before.images[0]
    original_bytes = workspace.asset(before.run_id, image.asset_path).read_bytes()
    after = workspace.save(
        before.run_id,
        request(
            before,
            images=[
                {
                    "image_id": image.image_id,
                    "page": image.page,
                    "bbox": [0.1, 0.1, 0.6, 0.4],
                    "caption": "人工修正图注",
                }
            ],
        ),
    )
    edited = after.images[0]
    assert edited.asset_path != image.asset_path
    assert workspace.asset(before.run_id, image.asset_path).read_bytes() == original_bytes
    crop = pymupdf.Pixmap(str(workspace.asset(before.run_id, edited.asset_path)))
    assert (edited.width, edited.height) == (crop.width, crop.height)
    evidence = next(e for e in after.evidence if e.evidence_id == image.evidence_id)
    assert evidence.asset_path == edited.asset_path
    assert evidence.bbox == edited.bbox == (0.1, 0.1, 0.6, 0.4)
    assert evidence.quote == edited.caption == "人工修正图注"


def test_manual_image_addition_and_later_edit_revokes_confirmation(prepared):
    workspace, before = prepared
    confirmed = workspace.save(before.run_id, request(before, confirmed=True, acknowledged=True))
    after = workspace.save(
        before.run_id,
        request(
            confirmed,
            images=[
                {
                    "page": 2,
                    "bbox": [0.2, 0.2, 0.7, 0.5],
                    "caption": "补充区域",
                }
            ],
        ),
    )
    assert after.bundle_revision == 3 and not after.confirmed
    added = after.images[-1]
    assert len(after.images) == len(before.images) + 1
    assert added.image_kind == "manual_crop" and added.needs_review
    assert workspace.asset(before.run_id, added.asset_path).is_file()
    assert len(workspace.history(before.run_id)) == 3


def test_confirmation_requires_acknowledgment_and_keeps_issues(prepared):
    workspace, before = prepared
    with pytest.raises(WorkspaceError, match="核对"):
        workspace.save(before.run_id, request(before, confirmed=True))
    assert not workspace.snapshots(before.run_id)
    after = workspace.save(before.run_id, request(before, confirmed=True, acknowledged=True))
    assert after.issues == before.issues
    assert workspace.save(before.run_id, request(after, confirmed=True, acknowledged=True)) == after


def test_invalid_edits_do_not_publish_revision(prepared):
    workspace, before = prepared
    with pytest.raises(ValidationError):
        request(before, images=[{"page": 1, "bbox": [0.8, 0, 0.2, 1]}])
    with pytest.raises(ValidationError):
        request(before, tables=[{"table_id": "x", "caption": "", "rows": [["a"], ["b", "c"]]}])
    with pytest.raises(WorkspaceError, match="不存在"):
        workspace.save(
            before.run_id,
            request(
                before,
                images=[
                    {
                        "image_id": "unknown",
                        "page": 1,
                        "bbox": [0, 0, 1, 1],
                    }
                ],
            ),
        )
    with pytest.raises(WorkspaceError, match="页码"):
        workspace.save(
            before.run_id,
            request(
                before,
                images=[
                    {
                        "page": 999,
                        "bbox": [0, 0, 1, 1],
                    }
                ],
            ),
        )
    assert workspace.load(before.run_id) == before


def test_assets_cannot_escape_task_and_list_skips_invalid_runs(prepared):
    workspace, before = prepared
    with pytest.raises(WorkspaceError):
        workspace.asset(before.run_id, "pyproject.toml")
    with pytest.raises(WorkspaceError):
        workspace.run_dir("../outside")
    (workspace.root / "runs/broken").mkdir()
    assert workspace.list_runs()[0]["run_id"] == before.run_id
