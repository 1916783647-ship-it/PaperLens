import runpy
from pathlib import Path

import numpy as np
import pymupdf
import pytest
from fastapi.testclient import TestClient

from paperlens.images.image_forensics import feature_match, internal_copy, prepare_image
from paperlens.images.image_occurrences import box_iou
from paperlens.images.image_report import image_report
from paperlens.images.item_review import ImageWorkspace as Workspace
from paperlens.pdf.parser import parse_paper
from paperlens.pdf.workspace import RevisionRequest
from paperlens.web import create_app

GENERATOR = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "fixtures/generate_forensics_sample.py")
)


@pytest.fixture(scope="module")
def features():
    return {
        name: prepare_image(
            pymupdf.Pixmap(pymupdf.csRGB, rgb.shape[1], rgb.shape[0], rgb.tobytes(), False)
        )
        for name, rgb in GENERATOR["fixture_images"]().items()
    }


def test_scaled_compressed_crop_localization(features):
    result = feature_match(features["original"], features["scaled_jpeg_crop"])
    assert result["method"] == "transformed_region"
    assert np.allclose(result["regions"][0], [100 / 420, 70 / 320, 330 / 420, 260 / 320], atol=0.015)
    assert result["measurements"]["inliers"] >= 12
    reversed_result = feature_match(features["scaled_jpeg_crop"], features["original"])
    assert reversed_result is not None
    assert np.allclose(
        reversed_result["regions"][1], [100 / 420, 70 / 320, 330 / 420, 260 / 320], atol=0.02
    )


@pytest.mark.parametrize("case", ["mirrored", "flipped_vertical", "rotated_27"])
def test_flips_and_arbitrary_rotation(features, case):
    result = feature_match(features["original"], features[case])
    assert result["method"] == "transformed_region"
    if case == "rotated_27":
        assert abs(result["measurements"]["right_rotation_clockwise_degrees"] - 27) < 1
    else:
        assert result["measurements"]["right_mirrored_horizontally"]


@pytest.mark.parametrize("case", ["erased", "replaced", "spliced"])
def test_reference_based_editing_regions(features, case):
    result = feature_match(features["original"], features[case])
    assert result["method"] == "reference_difference"
    regions = result["measurements"]["aligned_difference_regions_left"]
    assert regions
    if case != "spliced":
        assert any(
            r[0] < 230 / 420 and r[2] > 150 / 420 and r[1] < 180 / 320 and r[3] > 100 / 320
            for r in regions
        )


def test_internal_copy_and_unrelated_negative(features):
    result = internal_copy(features["internal_copy"])
    assert result["method"] == "internal_copy"
    first, second = result["regions"]
    assert first[2] < second[0]
    assert internal_copy(features["unrelated"]) is None
    assert feature_match(features["original"], features["unrelated"]) is None


@pytest.mark.parametrize("seed", [42, 314, 999])
def test_textured_edit_envelope_and_separate_changes(seed):
    original = GENERATOR["texture"](seed)
    edited = original.copy()
    edited[100:180, 150:230] = GENERATOR["texture"](seed + 1)[100:180, 150:230]

    def prepared(rgb):
        return prepare_image(
            pymupdf.Pixmap(pymupdf.csRGB, rgb.shape[1], rgb.shape[0], rgb.tobytes(), False)
        )

    result = feature_match(prepared(original), prepared(edited))
    assert result["method"] == "reference_difference"
    target = [150 / 420, 100 / 320, 230 / 420, 180 / 320]
    assert (
        max(box_iou(r, target) for r in result["measurements"]["aligned_difference_regions_left"]) >= 0.5
    )
    # A small uniform brightness shift is not a localized editing region.
    brighter = np.clip(original.astype(np.int16) + 5, 0, 255).astype(np.uint8)
    benign = feature_match(prepared(original), prepared(brighter))
    assert benign and not benign["measurements"]["aligned_difference_regions_left"]


def test_extended_web_save_and_report(tmp_path):
    source = GENERATOR["generate_forensics_sample"](tmp_path / "advanced.pdf")
    bundle = parse_paper(source, output_root=tmp_path, run_id="advanced")
    workspace = Workspace(tmp_path)
    bundle = workspace.save(
        bundle.run_id, RevisionRequest(base_revision=1, actor="测试", confirmed=True, acknowledged=True)
    )
    with TestClient(create_app(tmp_path)) as client:
        headers = {"X-Workspace-Token": client.get("/api/config").json()["token"]}
        result = client.post(
            "/api/runs/advanced/image-checks",
            headers=headers,
            json={"base_revision": 2, "advanced": True},
        ).json()
        methods = {m["method"] for m in result["matches"]}
        assert {"internal_copy", "reference_difference", "transformed_region"} <= methods
        internal = next(m for m in result["matches"] if m["method"] == "internal_copy")
        saved = client.post(
            "/api/runs/advanced/image-reviews",
            headers=headers,
            json={
                "base_revision": 2,
                "advanced": True,
                "match_id": internal["match_id"],
                "decision": "uncertain",
                "actor": "测试",
                "reason": "等待原始数据复核",
            },
        )
        assert saved.status_code == 200
        updated = next(m for m in saved.json()["matches"] if m["match_id"] == internal["match_id"])
        assert updated["human_review"]["reason"] == "等待原始数据复核"
        html = image_report(workspace, bundle, saved.json())
        assert "单张图内部重复区域" in html
        assert "参考图对齐后的局部差异" in html


def test_small_uniform_panel_remains_featureless():
    rgb = np.full((72, 96, 3), 150, dtype=np.uint8)
    pix = pymupdf.Pixmap(pymupdf.csRGB, 96, 72, rgb.tobytes(), False)
    prepared = prepare_image(pix)
    assert len(prepared["points"]) == 0
    assert feature_match(prepared, prepared) is None
    assert internal_copy(prepared) is None
