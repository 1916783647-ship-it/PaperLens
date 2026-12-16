from __future__ import annotations

from types import SimpleNamespace

import pymupdf
import pytest

from paperlens.pdf.figure_extraction import detect_figure_regions
from paperlens.pdf.geometry import normalized_box, unrotated_box


def blocks(page):
    return [
        SimpleNamespace(text=b[4].strip(), bbox=normalized_box(page, b[:4]), block_id=f"B{i}")
        for i, b in enumerate(page.get_text("blocks", flags=pymupdf.TEXTFLAGS_TEXT, sort=True))
    ]


def raster():
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 20, 20), False)
    pix.clear_with(255)
    pix.set_rect(pix.irect, (255, 0, 0))
    return pix.tobytes("png")


def concept_diagram(page):
    page.insert_text(
        (50, 55),
        "A preceding paragraph explains the model and its context in the experiment.",
        fontsize=11,
    )
    # White PDF canvas is larger than the visible figure and must not include caption.
    page.draw_rect((35, 90, 570, 310), color=None, fill=(1, 1, 1))
    for x, name in [(70, "Inputs"), (250, "Encoder"), (430, "Output")]:
        page.draw_rect((x, 130, x + 120, 240), color=(0.15, 0.15, 0.15), fill=(0.93, 0.96, 0.98))
        page.insert_text((x + 10, 160), name, fontsize=9)
        page.insert_text((x + 10, 220), "(a)" if x == 70 else "(b)" if x == 250 else "(c)", fontsize=9)
    for left, right in [(190, 250), (370, 430)]:
        page.draw_line((left, 185), (right, 185), color=(0, 0, 0))
        page.draw_polyline([(right - 7, 181), (right, 185), (right - 7, 189)], color=(0, 0, 0))
    page.insert_image((95, 170, 115, 190), stream=raster())
    page.insert_text((70, 256), "Shared legend: red patch is an input example", fontsize=8)
    page.insert_text((55, 285), "Figure 1: Complete three-stage architecture", fontsize=11)
    page.insert_text(
        (50, 345),
        "A following paragraph describes the experiment and must remain outside the image.",
        fontsize=11,
    )


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_composite_keeps_arrows_text_raster_and_excludes_caption_and_body(rotation):
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    concept_diagram(page)
    page.set_rotation(rotation)
    found = detect_figure_regions(page, blocks(page))
    assert len(found) == 1
    figure = found[0]
    assert figure.rectangle.x0 <= 70 and figure.rectangle.x1 >= 550
    assert figure.rectangle.y0 <= 130 and figure.rectangle.y1 >= 256
    assert figure.rectangle.y0 > 60 and figure.rectangle.y1 < 270
    assert figure.graphic_count >= 7 and figure.raster_count == 1
    assert figure.caption.startswith("Figure 1") and figure.caption_block_id.startswith("B")
    # Returned source-space geometry can always round-trip to the parser contract.
    normalized = normalized_box(page, figure.rectangle)
    assert tuple(unrotated_box(page, normalized)) == pytest.approx(tuple(figure.rectangle), abs=0.001)
    doc.close()


def test_separate_captions_keep_side_by_side_figures_separate():
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.draw_rect((50, 130, 240, 260), color=(0, 0, 0))
    page.draw_line((65, 230), (220, 170), color=(0, 0.3, 0.6))
    page.draw_rect((350, 130, 540, 260), color=(0, 0, 0))
    page.draw_line((365, 230), (520, 170), color=(0, 0.3, 0.6))
    page.insert_text((50, 290), "Figure 1: Left result", fontsize=10)
    page.insert_text((350, 290), "Figure 2: Right result", fontsize=10)
    figures = detect_figure_regions(page, blocks(page))
    assert len(figures) == 2
    left, right = sorted(figures, key=lambda f: f.rectangle.x0)
    assert left.rectangle.x1 < 300 < right.rectangle.x0
    assert left.caption.startswith("Figure 1") and right.caption.startswith("Figure 2")
    doc.close()


def test_caption_and_prose_separate_stacked_figures():
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.draw_rect((80, 80, 500, 220), color=(0, 0, 0))
    page.insert_text((80, 250), "Figure 1: First plot", fontsize=10)
    page.insert_text(
        (50, 310),
        "The experiment uses a separate second figure with different settings and results.",
        fontsize=11,
    )
    page.draw_rect((80, 380, 500, 530), color=(0, 0, 0))
    page.insert_text((80, 565), "Figure 2: Second plot", fontsize=10)
    figures = detect_figure_regions(page, blocks(page))
    assert len(figures) == 2
    assert figures[0].rectangle.y1 < 240
    assert figures[1].rectangle.y0 > 320
    doc.close()


def test_table_and_its_text_are_not_absorbed_into_figure():
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    table = pymupdf.Rect(50, 60, 550, 170)
    page.draw_rect(table, color=(0, 0, 0))
    page.draw_line((50, 110), (550, 110), color=(0, 0, 0))
    page.insert_text((60, 95), "Method Score Count", fontsize=10)
    page.insert_text((60, 145), "Alpha 92.5 1000", fontsize=10)
    page.insert_text((50, 195), "Table 1: Dataset statistics", fontsize=10)
    page.draw_rect((100, 255, 500, 390), color=(0, 0, 0))
    page.draw_line((110, 375), (490, 270), color=(0.1, 0.3, 0.7))
    page.insert_text((100, 425), "Figure 1: Result curve", fontsize=10)
    figures = detect_figure_regions(page, blocks(page), [table])
    assert len(figures) == 1
    assert figures[0].rectangle.y0 > 220
    assert not (figures[0].rectangle & table).get_area()
    doc.close()


def test_shared_caption_combines_rasters_without_erasing_their_placements():
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    xref = page.insert_image((80, 150, 220, 260), stream=raster())
    page.insert_image((270, 150, 410, 260), xref=xref)
    page.insert_text((80, 290), "Figure 1: Shared comparison of two panels", fontsize=10)
    figures = detect_figure_regions(page, blocks(page))
    assert len(figures) == 1 and figures[0].raster_count == 2
    # This function reads only, allowing the caller to retain both native placements.
    placements = page.get_image_info(xrefs=True)
    assert len(placements) == 2 and placements[0]["bbox"] != placements[1]["bbox"]
    doc.close()


def test_nearest_component_seed_does_not_discard_earlier_component():
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    # Drawing order differs from distance order: the second component is nearer
    # the caption, but the first remains part of the caption's composite figure.
    page.draw_rect((80, 120, 220, 240), color=(0, 0, 0))
    page.draw_rect((260, 160, 400, 260), color=(0, 0, 0))
    page.insert_text((80, 300), "Figure 1: Comparison of two panels", fontsize=10)
    figures = detect_figure_regions(page, blocks(page))
    assert len(figures) == 1
    assert figures[0].rectangle.x0 <= 80
    assert figures[0].rectangle.y0 <= 120
    assert figures[0].rectangle.x1 >= 400
    doc.close()


def test_caption_above_figure_is_supported():
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.insert_text((80, 90), "Figure 1: Caption above diagram", fontsize=11)
    page.draw_rect((80, 120, 500, 270), color=(0, 0, 0))
    page.draw_line((90, 255), (480, 145), color=(0.2, 0.3, 0.8))
    page.insert_text(
        (50, 330),
        "The following discussion belongs to the paper and remains separate from the diagram.",
        fontsize=11,
    )
    figures = detect_figure_regions(page, blocks(page))
    assert len(figures) == 1
    assert figures[0].rectangle.y0 > 100 and figures[0].rectangle.y1 < 300
    doc.close()


def test_uncaptioned_vector_content_does_not_become_an_arbitrary_figure():
    doc = pymupdf.open()
    page = doc.new_page()
    page.draw_line((70, 100), (400, 100))
    page.insert_text((70, 150), "An equation or document separator.")
    assert detect_figure_regions(page, blocks(page)) == []
    doc.close()
