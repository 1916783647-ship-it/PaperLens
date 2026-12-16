"""Create a lossless crop example and a shared-template negative control."""

import argparse
from pathlib import Path

import pymupdf

CROP = (80, 60, 240, 180)


def generate_image_sample(path, review_case="ambiguous"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    width, height = 320, 240
    pixels = bytes(
        channel
        for y in range(height)
        for x in range(width)
        for channel in ((x * 7 + y * 3) % 256, (x * 2 + y * 11) % 256, (x * y) % 256)
    )
    original = pymupdf.Pixmap(pymupdf.csRGB, width, height, pixels, False)
    crop_pixels = b"".join(
        pixels[y * width * 3 + CROP[0] * 3 : y * width * 3 + CROP[2] * 3]
        for y in range(CROP[1], CROP[3])
    )
    crop = pymupdf.Pixmap(pymupdf.csRGB, 160, 120, crop_pixels, False)
    captions = {
        "ambiguous": (
            "Figure 1: Synthetic output attributed to Model A.",
            "Figure 2: Cropped output attributed to Model B; review reuse.",
        ),
        "explained": (
            "Figure 1: Synthetic output attributed to Model A.",
            "Figure 2: Detail cropped from Figure 1.",
        ),
        "independent": (
            "Figure 1: Independently generated output for Model A.",
            "Figure 2: Independently generated output for Model B.",
        ),
        "missing": ("Figure 1: Synthetic output attributed to Model A.", ""),
    }
    first_caption, second_caption = captions[review_case]
    with pymupdf.open() as doc:
        page = doc.new_page(width=600, height=800)
        page.insert_text((40, 45), "Self-authored image matching fixture", fontsize=17)
        page.insert_image((40, 85, 360, 325), stream=original.tobytes("png"))
        page.insert_text((40, 345), first_caption)
        page.insert_image((40, 395, 200, 515), stream=crop.tobytes("png"))
        if second_caption:
            page.insert_text((40, 540), second_caption)
        page = doc.new_page(width=600, height=800)
        page.insert_text((40, 45), "Negative control: shared axes, different data", fontsize=16)
        for index, bar_height in enumerate((70, 110)):
            with pymupdf.open() as chart_doc:
                chart = chart_doc.new_page(width=240, height=160)
                chart.draw_line((30, 130), (220, 130))
                chart.draw_line((30, 130), (30, 15))
                chart.draw_rect((60, 130 - bar_height, 110, 130), color=None, fill=(0.2, 0.5, 0.7))
                png = chart.get_pixmap().tobytes("png")
            top = 85 + index * 260
            page.insert_image((40, top, 280, top + 160), stream=png)
            page.insert_text((40, top + 185), f"Figure {index + 3}: Different result chart.")
        doc.save(path)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成图像裁剪及图注复核自制样例")
    parser.add_argument(
        "--review-case",
        default="ambiguous",
        choices=["ambiguous", "explained", "independent", "missing"],
    )
    args = parser.parse_args()
    name = "image_crop_sample" if args.review_case == "ambiguous" else f"image_{args.review_case}"
    print(
        generate_image_sample(
            Path(__file__).resolve().parents[1] / f"data/raw/{name}.pdf", args.review_case
        )
    )
