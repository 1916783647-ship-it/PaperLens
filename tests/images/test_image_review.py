import pytest

from paperlens.images.image_review import review_image_match


@pytest.mark.parametrize(
    "captions, expected",
    [
        (("Figure 1: Synthetic chart, shown twice to test image placements.",) * 2, "explained_reuse"),
        (("Figure 1: Results.", "Figure 2: Detail cropped from Figure 1."), "explained_reuse"),
        (("Figure 1: Results.", "Figure 2: Detail cropped from Figure 3."), "insufficient"),
        (
            (
                "Figure 1: Independently generated output for Model A.",
                "Figure 2: Independently generated output for Model B.",
            ),
            "review_required",
        ),
        (
            (
                "Figure 1: Independently generated output for Model A.",
                "Figure 2: Independently generated output for Model A.",
            ),
            "insufficient",
        ),
        (
            ("Figure 1: Output attributed to Model A.", "Figure 2: Output attributed to Model B."),
            "insufficient",
        ),
        (("Figure 1: Results.", ""), "insufficient"),
        (("Figure 1: Results.", "Figure 2: Not an enlarged view of Figure 1."), "insufficient"),
        (("图1：实验结果。", "图2：图1的局部放大。"), "explained_reuse"),
    ],
)
def test_caption_evidence_and_conservative_status(captions, expected):
    images = [
        {"image_id": f"I{index}", "page": index + 1, "evidence_id": f"E{index}", "caption": caption}
        for index, caption in enumerate(captions)
    ]
    review = review_image_match(images)
    assert review["status"] == expected
    assert [item["quote"] for item in review["evidence"]] == [s for s in captions if s]
