"""Controlled resizing, JPEG recompression, and different-data chart examples."""

import argparse
import math
from pathlib import Path

import pymupdf


def generate_similarity_sample(path, rotations=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    width, height = 320, 240
    pixels = bytes(
        value
        for y in range(height)
        for x in range(width)
        for value in (
            int(255 * x / width),
            int(255 * y / height),
            int(127 + 100 * math.sin(x / 25 + y / 35)),
        )
    )
    original = pymupdf.Pixmap(pymupdf.csRGB, width, height, pixels, False)
    resized = pymupdf.Pixmap(original, 160.0, 120.0)
    with pymupdf.open() as doc:
        variants = [
            ("Original", original.tobytes("png")),
            ("Resized", resized.tobytes("png")),
            ("JPEG quality 75", original.tobytes("jpeg", jpg_quality=75)),
        ]
        if rotations:
            variants = [("Original", original.tobytes("png"))]
            # Render rotated PDF placements independently of the comparison rotation helper.
            for angle in (90, 180, 270):
                with pymupdf.open() as art:
                    w, h = (height, width) if angle in (90, 270) else (width, height)
                    rotated_page = art.new_page(width=w, height=h)
                    rotated_page.insert_image(
                        rotated_page.rect, stream=original.tobytes("png"), rotate=angle
                    )
                    variant = rotated_page.get_pixmap()
                    variants.append((f"Rotated placement {angle} degrees", variant.tobytes("png")))
        for number, (label, data) in enumerate(variants, 1):
            page = doc.new_page(width=600, height=800)
            page.insert_text((40, 45), "Self-authored whole-image similarity fixture", fontsize=16)
            page.insert_image((40, 85, 360, 405), stream=data)
            page.insert_text((40, 430), f"Figure {number}: {label}; intentionally reused test image.")
        page = doc.new_page(width=600, height=800)
        page.insert_text((40, 45), "Negative control: same axes, different data", fontsize=16)
        for index, bar_height in enumerate((70, 110)):
            with pymupdf.open() as art:
                chart = art.new_page(width=240, height=160)
                chart.draw_line((30, 130), (220, 130))
                chart.draw_line((30, 130), (30, 15))
                chart.draw_rect((60, 130 - bar_height, 110, 130), color=None, fill=(0.2, 0.5, 0.7))
                data = chart.get_pixmap().tobytes("png")
            top = 85 + index * 260
            page.insert_image((40, top, 280, top + 160), stream=data)
            page.insert_text(
                (40, top + 185), f"Figure {index + len(variants) + 1}: Different result chart."
            )
        doc.save(path)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rotations", action="store_true")
    args = parser.parse_args()
    name = "image_rotation_sample" if args.rotations else "image_similarity_sample"
    print(
        generate_similarity_sample(
            Path(__file__).resolve().parents[1] / f"data/raw/{name}.pdf", args.rotations
        )
    )
