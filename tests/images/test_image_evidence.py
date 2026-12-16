import cv2
import numpy as np
import pytest

from paperlens.images.image_evidence import candidate_evidence
from paperlens.images.item_review import ImageWorkspace as Workspace
from paperlens.images.model_gateway import ModelError


@pytest.fixture
def evidence(tmp_path):
    root = tmp_path / "runs" / "evidence"
    root.mkdir(parents=True)
    canvas = np.zeros((400, 600, 3), np.uint8)
    canvas[:] = (255, 0, 0)
    canvas[100:300, 150:450] = (0, 255, 0)
    cv2.imencode(".png", canvas)[1].tofile(str(root / "figure.png"))
    image = {"asset_path": "runs/evidence/figure.png"}
    match = {"images": [image, image], "regions": [[0.25, 0.25, 0.75, 0.75], [0, 0, 1, 1]]}
    return Workspace(tmp_path), match


def test_context_detail_crops_correct_source_pixels(evidence):
    workspace, match = evidence
    sheets, layout = candidate_evidence(workspace, "evidence", match)
    assert len(sheets) == 2
    assert layout[0]["panels"][1]["source_pixel_bounds"] == [150, 100, 450, 300]
    assert layout[0]["source_dimensions"] == [600, 400]
    first = cv2.imdecode(np.frombuffer(sheets[0], np.uint8), cv2.IMREAD_COLOR)
    second = cv2.imdecode(np.frombuffer(sheets[1], np.uint8), cv2.IMREAD_COLOR)
    assert first.shape[:2] == (512, 1024)
    assert second.shape[:2] == (768, 768)
    # Right panel center must contain the green crop, not the blue outside border.
    assert first[256, 768, 1] > 240 and first[256, 768, 0] < 10


def test_difference_panels_capped_and_omissions_explicit(evidence):
    workspace, match = evidence
    match["measurements"] = {"aligned_difference_regions_left": [[0, 0, 0.1, 0.1]] * 5}
    sheets, layout = candidate_evidence(workspace, "evidence", match)
    assert len(layout[0]["panels"]) == 4
    assert layout[0]["omitted_details"] == 3
    assert layout[1]["omitted_details"] == 0
    assert len(sheets[0]) < 2 * 1024 * 1024


@pytest.mark.parametrize("region", [[-1, 0, 1, 1], [0.8, 0, 0.1, 1], [0, 0, float("nan"), 1], [0, 0, 1]])
def test_invalid_region_rejected(evidence, region):
    workspace, match = evidence
    match["regions"][0] = region
    with pytest.raises(ModelError):
        candidate_evidence(workspace, "evidence", match)
