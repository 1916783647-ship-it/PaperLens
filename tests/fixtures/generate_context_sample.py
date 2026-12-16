"""Self-authored samples for prose retrieval and one-round image follow-up."""

from pathlib import Path

import cv2
import numpy as np
import pymupdf


def generate_context_sample(path, scenario="reuse"):
    prose = {
        "reuse": "Figure 2 reuses Figure 1 as a reference view for visual comparison. "
        "It does not represent a new independent experiment.",
        "conflict": "Figure 1 and Figure 2 show independently collected results from "
        "separate experimental runs. Neither image is reused.",
        "missing": "Figure 1 reports one result. The training setup is described in "
        "the methods section. Additional provenance is not provided here.",
    }[scenario]
    rng = np.random.default_rng(31)
    canvas = rng.integers(30, 220, (140, 280, 3), dtype=np.uint8)
    cv2.rectangle(canvas, (35, 25), (100, 110), (40, 180, 80), -1)
    cv2.circle(canvas, (200, 70), 38, (220, 80, 30), -1)
    png = cv2.imencode(".png", canvas)[1].tobytes()
    document = pymupdf.open()
    page = document.new_page(width=600, height=800)
    page.insert_text((40, 35), "Self-authored context retrieval fixture", fontsize=14)
    for number, y in [(1, 65), (2, 310)]:
        page.insert_image(pymupdf.Rect(60, y, 480, y + 210), stream=png)
        page.insert_text((60, y + 230), f"Figure {number}: Experimental output.", fontsize=11)
    page.insert_textbox(pymupdf.Rect(40, 590, 560, 720), prose, fontsize=12)
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    document.save(destination)
    document.close()
    return destination


if __name__ == "__main__":
    for kind in ("reuse", "conflict", "missing"):
        print(generate_context_sample(Path("tmp") / f"context_{kind}.pdf", kind))
