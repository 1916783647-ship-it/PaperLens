import runpy
from pathlib import Path

import pymupdf

from paperlens.images.image_checks import detect_duplicate_images
from paperlens.images.image_similarity import rotate_rgb, whole_image_similarity
from paperlens.images.item_review import ImageWorkspace as Workspace
from paperlens.pdf.parser import parse_paper
from paperlens.pdf.workspace import RevisionRequest


def test_resized_jpeg_images_and_shared_axes_negative(tmp_path):
    generator = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "fixtures/generate_similarity_sample.py")
    )
    source = generator["generate_similarity_sample"](tmp_path / "similarity.pdf")
    bundle = parse_paper(source, output_root=tmp_path, run_id="similarity")
    workspace = Workspace(tmp_path)
    bundle = workspace.save(
        bundle.run_id,
        RevisionRequest(
            base_revision=1,
            actor="测试",
            confirmed=True,
            acknowledged=True,
        ),
    )
    result = detect_duplicate_images(workspace, bundle)
    assert len(result["matches"]) == 3
    assert {tuple(sorted(i["page"] for i in match["images"])) for match in result["matches"]} == {
        (1, 2),
        (1, 3),
        (2, 3),
    }
    assert all(match["method"] == "normalized_whole_image" for match in result["matches"])
    assert all(0.99 < match["score"] <= 1 for match in result["matches"])


def test_flat_transparent_and_different_aspect_images_are_not_approximate_matches():
    flat = pymupdf.Pixmap(pymupdf.csRGB, 100, 100, bytes([255, 0, 0] * 10000), False)
    assert whole_image_similarity(flat, flat) is None
    transparent = pymupdf.Pixmap(flat, True)
    assert whole_image_similarity(transparent, transparent) is None
    wide = pymupdf.Pixmap(flat, 200.0, 100.0)
    assert whole_image_similarity(flat, wide) is None


def test_clockwise_rotation_direction():
    # Rows [1,2], [3,4], [5,6] become [5,3,1], [6,4,2].
    pixels = bytes(value for number in range(1, 7) for value in (number,) * 3)
    rotated, width, height = rotate_rgb(pixels, 2, 3, 90)
    assert (width, height) == (3, 2)
    assert list(rotated[::3]) == [5, 3, 1, 6, 4, 2]
    assert rotate_rgb(rotated, width, height, 270)[0] == pixels


def test_rotated_pdf_placements_and_negative_control(tmp_path):
    generator = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "fixtures/generate_similarity_sample.py")
    )
    source = generator["generate_similarity_sample"](tmp_path / "rotated.pdf", rotations=True)
    bundle = parse_paper(source, output_root=tmp_path, run_id="rotated")
    workspace = Workspace(tmp_path)
    bundle = workspace.save(
        bundle.run_id, RevisionRequest(base_revision=1, actor="测试", confirmed=True, acknowledged=True)
    )
    matches = detect_duplicate_images(workspace, bundle)["matches"]
    assert len(matches) == 6
    assert all(match["method"] == "rotated_whole_image" for match in matches)
    assert all(image["page"] <= 4 for match in matches for image in match["images"])
    angles = {
        tuple(image["page"] for image in match["images"]): match["measurements"][
            "right_rotation_clockwise"
        ]
        for match in matches
    }
    assert angles[(1, 2)] == 90
    assert angles[(1, 3)] == 180
    assert angles[(1, 4)] == 270
