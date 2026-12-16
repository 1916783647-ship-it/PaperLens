"""Two labeled contact sheets retaining full context and bounded local details."""

import math

import cv2
import numpy as np

from .model_gateway import ModelError

PREPROCESS_VERSION = "context-detail-grid-v1"


def valid_region(value):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ModelError("局部证据的区域坐标无效，请重新运行图像检查。")
    if any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in value):
        raise ModelError("局部证据的区域坐标无效。")
    a, b, c, d = value
    if not (0 <= a < c <= 1 and 0 <= b < d <= 1):
        raise ModelError("局部证据的区域坐标超出图片范围。")
    return list(value)


def candidate_evidence(workspace, run_id, match):
    sheets, descriptions = [], []
    for index, image in enumerate(match["images"]):
        path = workspace.asset(run_id, image.get("source_asset_path") or image["asset_path"])
        if path.stat().st_size > 30 * 1024 * 1024:
            raise ModelError("候选原图过大，请先调整图片区域。")
        original = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
        if original is None or original.shape[0] * original.shape[1] > 30_000_000:
            raise ModelError("候选图片无法读取或超过像素限制。")
        height, width = original.shape[:2]
        region = valid_region((match.get("regions") or [[0, 0, 1, 1]] * 2)[index])
        differences = (
            match.get("measurements", {}).get("aligned_difference_regions_left", [])
            if index == 0
            else []
        )
        details = [] if region == [0, 0, 1, 1] else [("MATCH", region)]
        details += [("DIFFERENCE", valid_region(area)) for area in differences]
        selected = details[:3]
        panels = [("FULL", [0, 0, 1, 1]), *selected]
        # No local region: keep the full picture as a single 768px panel.
        tile = 512 if selected else 768
        columns = 2 if selected else 1
        rows = math.ceil(len(panels) / columns)
        canvas = np.full((rows * tile, columns * tile, 3), 245, np.uint8)
        metadata = []
        for panel_index, (kind, bounds) in enumerate(panels):
            a, b, c, d = bounds
            x0, y0 = math.floor(a * width), math.floor(b * height)
            x1, y1 = math.ceil(c * width), math.ceil(d * height)
            crop = original[y0:y1, x0:x1].copy()
            factor = min((tile - 20) / crop.shape[1], (tile - 48) / crop.shape[0])
            resized = cv2.resize(
                crop, (max(1, round(crop.shape[1] * factor)), max(1, round(crop.shape[0] * factor)))
            )
            px = (panel_index % columns) * tile + (tile - resized.shape[1]) // 2
            py = (panel_index // columns) * tile + 32 + (tile - 40 - resized.shape[0]) // 2
            canvas[py : py + resized.shape[0], px : px + resized.shape[1]] = resized
            cv2.putText(
                canvas,
                f"SIDE {index + 1} {kind} {panel_index}",
                ((panel_index % columns) * tile + 10, (panel_index // columns) * tile + 23),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (20, 20, 20),
                1,
                cv2.LINE_AA,
            )
            if kind == "FULL":
                for _, area in selected:
                    a1, b1, c1, d1 = area
                    cv2.rectangle(
                        canvas,
                        (px + round(a1 * resized.shape[1]), py + round(b1 * resized.shape[0])),
                        (px + round(c1 * resized.shape[1]) - 1, py + round(d1 * resized.shape[0]) - 1),
                        (0, 0, 220),
                        2,
                    )
            metadata.append(
                {
                    "panel": panel_index,
                    "kind": kind,
                    "bbox": bounds,
                    "source_pixel_bounds": [x0, y0, x1, y1],
                }
            )
        ok, jpeg = cv2.imencode(".jpg", canvas, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok or jpeg.nbytes > 2 * 1024 * 1024:
            raise ModelError("证据对照图生成失败或超过发送大小限制。")
        sheets.append(jpeg.tobytes())
        descriptions.append(
            {
                "side": index + 1,
                "source_dimensions": [width, height],
                "sheet_dimensions": [canvas.shape[1], canvas.shape[0]],
                "panels": metadata,
                "omitted_details": max(0, len(details) - 3),
            }
        )
    return sheets, descriptions
