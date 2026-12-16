"""Synthetic, answer-known transformation and editing fixtures."""

from pathlib import Path

import cv2
import numpy as np
import pymupdf


def texture(seed):
    rng = np.random.default_rng(seed)
    image = cv2.GaussianBlur(rng.integers(0, 256, (320, 420, 3), dtype=np.uint8), (5, 5), 0)
    for index in range(100):
        x, y = rng.integers([12, 12], [408, 308])
        color = tuple(int(v) for v in rng.integers(0, 256, 3))
        cv2.circle(image, (int(x), int(y)), int(rng.integers(3, 12)), color, -1)
        if index % 4 == 0:
            cv2.putText(
                image, str(index), (int(x), int(y)), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (10, 10, 10), 1
            )
    return image


def fixture_images():
    original = texture(123)
    crop = cv2.resize(original[70:260, 100:330], None, fx=1.4, fy=1.4)
    encoded = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 65])[1]
    crop = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
    rotated = cv2.warpAffine(original, cv2.getRotationMatrix2D((210, 160), 27, 1), (420, 320))
    erased = original.copy()
    erased[100:180, 150:230] = (245, 245, 245)
    replaced = original.copy()
    replaced[100:180, 150:230] = texture(456)[100:180, 150:230]
    spliced = original.copy()
    spliced[:, 330:] = texture(789)[:, 330:]
    copied = texture(987)
    copied[180:290, 260:390] = copied[25:135, 30:160]
    return {
        "original": original,
        "scaled_jpeg_crop": crop,
        "mirrored": cv2.flip(original, 1),
        "flipped_vertical": cv2.flip(original, 0),
        "rotated_27": rotated,
        "erased": erased,
        "replaced": replaced,
        "spliced": spliced,
        "internal_copy": copied,
        "unrelated": texture(555),
    }


def generate_forensics_sample(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with pymupdf.open() as doc:
        for index, (name, rgb) in enumerate(fixture_images().items(), 1):
            page = doc.new_page(width=600, height=800)
            page.insert_text((40, 45), "Self-authored image forensics fixture", fontsize=17)
            pixmap = pymupdf.Pixmap(pymupdf.csRGB, rgb.shape[1], rgb.shape[0], rgb.tobytes(), False)
            page.insert_image((40, 100, 460, 420), stream=pixmap.tobytes("png"))
            page.insert_text((40, 455), f"Figure {index}: Synthetic case {name}.")
        doc.save(path)
    return path


if __name__ == "__main__":
    print(
        generate_forensics_sample(
            Path(__file__).resolve().parents[1] / "data/raw/image_forensics_sample.pdf"
        )
    )
