from __future__ import annotations

import hashlib

import pymupdf
import pytest
from fastapi.testclient import TestClient

from paperlens.pdf import parse_paper
from paperlens.pdf.models import PaperBundle
from paperlens.pdf.workspace import (
    RevisionConflict,
    RevisionRequest,
    TextRefreshRequest,
    Workspace,
    WorkspaceError,
    matrix,
)
from paperlens.web import create_app


def request(bundle, **changes):
    return RevisionRequest(base_revision=bundle.bundle_revision, actor="区域核对", **changes)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_text_region_updates_content_evidence_and_rotated_crop(tmp_path, rotation):
    source = tmp_path / "text.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=500)
        page.insert_text((40, 70), "First sentence retained.")
        page.insert_text((40, 150), "Second sentence excluded.")
        page.set_rotation(rotation)
        doc.save(source)
    bundle = parse_paper(source, output_root=tmp_path, run_id="text_region")
    text = bundle.texts[0]
    from paperlens.pdf.geometry import normalized_box

    with pymupdf.open(source) as doc:
        box = normalized_box(doc[0], pymupdf.Rect(30, 45, 230, 90))
    workspace = Workspace(tmp_path)
    updated = workspace.save(
        bundle.run_id,
        request(
            bundle,
            regions=[
                {
                    "target_id": text.block_id,
                    "page": 1,
                    "bbox": box,
                }
            ],
        ),
    )
    result = updated.texts[0]
    assert result.text == "First sentence retained."
    assert "Second" not in result.raw_text
    assert result.region_manual and result.needs_review
    assert result.bbox == result.render_bbox == box
    pix = pymupdf.Pixmap(str(workspace.asset(bundle.run_id, result.render_path)))
    page_info = bundle.pages[0]
    assert abs(pix.width - (box[2] - box[0]) * page_info.width * 3) <= 2
    assert abs(pix.height - (box[3] - box[1]) * page_info.height * 3) <= 2
    evidence = next(e for e in updated.evidence if e.evidence_id == result.evidence_id)
    assert (evidence.bbox, evidence.quote, evidence.asset_path) == (box, result.text, result.render_path)
    assert Workspace(tmp_path).load(bundle.run_id) == updated
    PaperBundle.model_validate(updated.model_dump())


def test_table_region_keeps_corrected_cells_and_invalidates_cell_positions(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="table_region")
    workspace = Workspace(tmp_path)
    table = bundle.tables[0]
    rows = matrix(table)
    rows[1][1] = "98.2%"
    updated = workspace.save(
        bundle.run_id,
        request(
            bundle,
            tables=[{"table_id": table.table_id, "caption": "校正表格", "rows": rows}],
            regions=[{"target_id": table.table_id, "page": 2, "bbox": [0.1, 0.2, 0.8, 0.5]}],
        ),
    )
    result = updated.tables[0]
    assert matrix(result) == rows and result.caption == "校正表格"
    assert result.page == 2 and result.region_manual and result.render_path
    assert all(cell.page == 2 and cell.bbox is None for cell in result.cells)
    evidence = {e.evidence_id: e for e in updated.evidence}
    assert all(
        evidence[c.evidence_id].page == 2 and evidence[c.evidence_id].bbox is None for c in result.cells
    )
    assert updated.texts == bundle.texts and updated.images == bundle.images


def test_manual_text_region_survives_automatic_refresh(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="preserve_region")
    workspace = Workspace(tmp_path)
    text = bundle.texts[0]
    updated = workspace.save(
        bundle.run_id,
        request(
            bundle,
            regions=[
                {
                    "target_id": text.block_id,
                    "page": 1,
                    "bbox": [0.05, 0.04, 0.7, 0.13],
                }
            ],
        ),
    )
    manual = next(t for t in updated.texts if t.block_id == text.block_id)
    original_asset = workspace.asset(bundle.run_id, manual.render_path).read_bytes()
    refreshed = workspace.refresh_text(
        bundle.run_id,
        TextRefreshRequest(
            base_revision=2,
            actor="区域核对",
        ),
    )
    assert next(t for t in refreshed.texts if t.block_id == text.block_id) == manual
    assert workspace.asset(bundle.run_id, manual.render_path).read_bytes() == original_asset
    assert len({t.block_id for t in refreshed.texts}) == len(refreshed.texts)


def test_empty_text_region_keeps_visual_evidence(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="empty_region")
    updated = Workspace(tmp_path).save(
        bundle.run_id,
        request(
            bundle,
            regions=[
                {
                    "target_id": bundle.texts[0].block_id,
                    "page": 1,
                    "bbox": [0.9, 0.9, 0.98, 0.98],
                }
            ],
        ),
    )
    text = updated.texts[0]
    assert text.text == "" and text.text_quality == "visual_required"
    assert text.render_path and text.needs_review


def test_regions_reject_invalid_targets_pages_duplicates_and_changed_pdf(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="region_guard")
    workspace = Workspace(tmp_path)
    region = {"target_id": bundle.texts[0].block_id, "page": 1, "bbox": [0.1, 0.1, 0.6, 0.2]}
    for edits in [[{**region, "target_id": "missing"}], [{**region, "page": 99}], [region, region]]:
        with pytest.raises(WorkspaceError):
            workspace.save(bundle.run_id, request(bundle, regions=edits))
    source = workspace.asset(bundle.run_id, bundle.source_path)
    source.write_bytes(source.read_bytes() + b"modified")
    with pytest.raises(WorkspaceError, match="校验"):
        workspace.save(bundle.run_id, request(bundle, regions=[region]))
    assert not workspace.snapshots(bundle.run_id)


def test_delete_restore_preserves_pdf_and_revisions_and_conflict_guard(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="delete_me")
    workspace = Workspace(tmp_path)
    saved = workspace.save(bundle.run_id, request(bundle, confirmed=True, acknowledged=True))
    with pytest.raises(RevisionConflict):
        workspace.delete(bundle.run_id, 1)
    workspace.delete(bundle.run_id, 2)
    assert workspace.list_runs() == []
    assert workspace.list_runs(deleted=True)[0]["run_id"] == bundle.run_id
    with pytest.raises(FileNotFoundError):
        workspace.load(bundle.run_id)
    assert workspace.restore(bundle.run_id) == saved
    assert Workspace(tmp_path).load(bundle.run_id) == saved
    assert workspace.list_runs(deleted=True) == []
    assert len(workspace.snapshots(bundle.run_id)) == 2
    assert (
        hashlib.sha256(workspace.asset(bundle.run_id, bundle.source_path).read_bytes()).hexdigest()
        == bundle.source_sha256
    )
    with pytest.raises(WorkspaceError):
        workspace.delete("../outside", 1)


def test_http_region_save_delete_and_restore(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="http_regions")
    with TestClient(create_app(tmp_path)) as client:
        headers = {"X-Workspace-Token": client.get("/api/config").json()["token"]}
        response = client.post(
            f"/api/runs/{bundle.run_id}/revisions",
            headers=headers,
            json={
                "base_revision": 1,
                "actor": "区域核对",
                "regions": [
                    {
                        "target_id": bundle.tables[0].table_id,
                        "page": 1,
                        "bbox": [0.1, 0.1, 0.8, 0.5],
                    }
                ],
            },
        )
        assert response.status_code == 200, response.text
        path = response.json()["bundle"]["tables"][0]["render_path"]
        url = f"/api/runs/{bundle.run_id}"
        assert client.get(url + "/asset", params={"path": path}).status_code == 200
        assert client.request("DELETE", url, json={"base_revision": 2}).status_code == 403
        assert (
            client.request("DELETE", url, headers=headers, json={"base_revision": 1}).status_code == 409
        )
        assert (
            client.request("DELETE", url, headers=headers, json={"base_revision": 2}).status_code == 200
        )
        assert client.get(url).status_code == client.get(url + "/export").status_code == 404
        assert client.get(url + "/asset", params={"path": path}).status_code == 404
        assert client.get("/api/runs").json() == []
        assert client.get("/api/deleted-runs").json()[0]["run_id"] == bundle.run_id
        assert client.post(url + "/restore", headers=headers).status_code == 200
        assert client.get(url).json()["bundle"] == response.json()["bundle"]
