"""Generate a self-authored two-page fixture; no third-party paper is redistributed."""

from __future__ import annotations

import argparse
from pathlib import Path

import pymupdf


def generate_sample(path: Path | str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.insert_text((45, 45), "Image Classification Experiment - Parser Fixture", fontsize=17)
    page.insert_text((45, 80), "Self-authored synthetic material for PDF extraction tests.", fontsize=10)
    page.insert_text((45, 115), "Model A obtains 92.5% accuracy on the test split.", fontsize=11)
    page.insert_text((45, 145), "Table 1: Test accuracy on ExampleSet", fontsize=11)
    xs, ys = [45, 205, 335, 465], [160, 193, 226, 259]
    for x in xs:
        page.draw_line((x, ys[0]), (x, ys[-1]), color=(0, 0, 0), width=0.7)
    for y in ys:
        page.draw_line((xs[0], y), (xs[-1], y), color=(0, 0, 0), width=0.7)
    rows = [
        ["Method", "Accuracy", "Uncertainty"],
        ["Model A", "92.5%", "92.5 +/- 0.3"],
        ["Model B", "90.0%", "90.0 +/- 0.4"],
    ]
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            page.insert_text((xs[c] + 7, ys[r] + 21), text, fontsize=10)
    # A tiny chart raster, placed twice to exercise reused-xref/placement handling.
    art = pymupdf.open()
    figure = art.new_page(width=200, height=120)
    figure.draw_rect((0, 0, 200, 120), fill=(0.94, 0.97, 1), color=None)
    figure.draw_line((25, 90), (180, 90), color=(0, 0, 0))
    figure.draw_line((25, 90), (25, 15), color=(0, 0, 0))
    figure.draw_rect((45, 43, 85, 90), fill=(0.2, 0.45, 0.7), color=None)
    figure.draw_rect((110, 25, 150, 90), fill=(0.2, 0.65, 0.5), color=None)
    image_bytes = figure.get_pixmap().tobytes("png")
    art.close()
    xref = page.insert_image((45, 315, 245, 435), stream=image_bytes)
    page.insert_image((300, 315, 500, 435), xref=xref)
    page.insert_text(
        (45, 458), "Figure 1: Synthetic chart, shown twice to test image placements.", fontsize=10
    )
    page.insert_text(
        (45, 510),
        "This page intentionally contains a bordered table and raster images.",
        fontsize=10,
    )
    page = doc.new_page(width=600, height=800)
    page.insert_text((45, 45), "Vector figure extraction", fontsize=16)
    page.insert_text(
        (45, 80), "The plot below is vector content rather than an embedded image.", fontsize=10
    )
    page.draw_rect((80, 180, 400, 360), color=(0, 0, 0), width=0.8)
    page.draw_polyline(
        [(80, 330), (150, 290), (220, 300), (310, 230), (400, 205)], color=(0.1, 0.45, 0.7), width=2
    )
    page.insert_text(
        (80, 385), "Figure 2: Vector result plot (region candidate needs review).", fontsize=10
    )
    doc.save(path)
    doc.close()
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", nargs="?", type=Path, default=Path("data/raw/sample_paper.pdf"))
    print(generate_sample(parser.parse_args().output))
