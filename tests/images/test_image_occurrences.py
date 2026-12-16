import runpy
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pymupdf
import pytest

from paperlens.images.image_checks import detect_duplicate_images
from paperlens.images.image_occurrences import merge_occurrences
from paperlens.images.item_review import ImageWorkspace as Workspace
from paperlens.pdf.parser import parse_paper
from paperlens.pdf.workspace import RevisionRequest


def test_same_placement_aliases_merge_but_two_occurrences_still_match(tmp_path):
    generate = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "fixtures/generate_context_sample.py")
    )["generate_context_sample"]
    bundle = parse_paper(generate(tmp_path / "pair.pdf"), output_root=tmp_path, run_id="dedup")
    workspace = Workspace(tmp_path)
    bundle = workspace.save(
        bundle.run_id, RevisionRequest(base_revision=1, actor="测试", confirmed=True, acknowledged=True)
    )
    result = detect_duplicate_images(workspace, bundle)
    assert result["checked_image_records"] == 4 and result["checked_images"] == 2
    assert result["deduplication"]["merged_records"] == 2
    assert len(result["matches"]) == 1
    match = result["matches"][0]
    assert all(i["image_kind"] == "embedded" for i in match["images"])
    assert match["images"][0]["bbox"] != match["images"][1]["bbox"]
    assert len(match["related_match_ids"]) == 3
    # Historical advice under the removed representation is retained, never auto-approved.
    import json

    directory = workspace.run_dir(bundle.run_id) / "image-model-reviews"
    directory.mkdir()
    record = {
        "review_id": "old",
        "match_id": match["related_match_ids"][0],
        "evidence_key": "old-evidence",
        "saved_at": "2026-12-01",
        "model": "test",
        "advice": {"reason": "旧记录"},
        "usage": {"total_tokens": 10},
    }
    (directory / "old.json").write_text(json.dumps(record), "utf-8")
    restored = detect_duplicate_images(workspace, bundle)
    assert restored["matches"][0]["model_review"] is None
    assert restored["matches"][0]["previous_model_reviews"][0]["review_id"] == "old"
    assert restored["model_budget"]["used"] == 1


@pytest.mark.parametrize(
    "difference",
    ["other_page", "other_location", "different_pixels", "multiple_children", "missing_child"],
)
def test_ambiguous_records_not_merged(difference):
    pixels = np.random.default_rng(41).integers(0, 256, (128, 128, 3), np.uint8)
    first = pymupdf.Pixmap(pymupdf.csRGB, 128, 128, pixels.tobytes(), False)
    parent = SimpleNamespace(image_id="parent", page=1, bbox=(0.1, 0.1, 0.5, 0.5), parent_image_id=None)
    child = SimpleNamespace(image_id="child", page=1, bbox=parent.bbox, parent_image_id="parent")
    images = [parent, child]
    second = first
    if difference == "other_page":
        child.page = 2
    elif difference == "other_location":
        child.bbox = (0.5, 0.5, 0.9, 0.9)
    elif difference == "different_pixels":
        second = pymupdf.Pixmap(pymupdf.csRGB, 128, 128, (255 - pixels).tobytes(), False)
    elif difference == "multiple_children":
        images.append(SimpleNamespace(image_id="second", parent_image_id="parent"))
    decoded = {"parent": (parent, first, "a"), "child": (child, second, "b")}
    if difference == "missing_child":
        decoded.pop("child")
    kept, _, details = merge_occurrences(SimpleNamespace(images=images), decoded)
    assert len(kept) == len(decoded) and details["merged_records"] == 0
