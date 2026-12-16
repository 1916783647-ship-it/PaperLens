"""Conservative whole-image similarity after resolution normalization."""

import math

import pymupdf

SIMILARITY_CONFIG = {
    "comparison_size": 128,
    "maximum_aspect_error": 0.01,
    "maximum_mean_error": 5.0,
    "maximum_changed_fraction": 0.03,
    "maximum_tile_error": 12.0,
    "changed_pixel_threshold": 24,
    "minimum_intensity_deviation": 12.0,
}


def rotate_rgb(raw, width, height, clockwise):
    """Rotate packed RGB pixels by a right angle without interpolation."""
    turns = clockwise // 90
    for _ in range(turns):
        raw = b"".join(
            raw[((height - 1 - x) * width + y) * 3 : ((height - 1 - x) * width + y) * 3 + 3]
            for y in range(width)
            for x in range(height)
        )
        width, height = height, width
    return raw, width, height


def whole_image_similarity(left, right, clockwise=0):
    if min(left.width, left.height, right.width, right.height) < 64:
        return None
    right_ratio = right.height / right.width if clockwise in (90, 270) else right.width / right.height
    aspect_error = abs((left.width / left.height) / right_ratio - 1)
    if aspect_error > SIMILARITY_CONFIG["maximum_aspect_error"] or left.alpha or right.alpha:
        return None
    size = SIMILARITY_CONFIG["comparison_size"]
    samples = [pymupdf.Pixmap(image, float(size), float(size)).samples for image in (left, right)]
    if clockwise:
        samples[1] = rotate_rgb(samples[1], size, size, clockwise)[0]
    for raw in samples:
        deviations = []
        for channel in range(3):
            values = raw[channel::3]
            mean = sum(values) / len(values)
            deviations.append(math.sqrt(sum((value - mean) ** 2 for value in values) / len(values)))
        if max(deviations) < SIMILARITY_CONFIG["minimum_intensity_deviation"]:
            return None
    differences = [abs(a - b) for a, b in zip(*samples)]
    mean_error = sum(differences) / len(differences)
    changed = sum(
        max(differences[i : i + 3]) > SIMILARITY_CONFIG["changed_pixel_threshold"]
        for i in range(0, len(differences), 3)
    ) / (size * size)
    tiles = [0] * 64
    for y in range(size):
        for x in range(size):
            offset = (y * size + x) * 3
            tiles[(y // 16) * 8 + x // 16] += sum(differences[offset : offset + 3])
    tile_error = max(tiles) / (16 * 16 * 3)
    if (
        mean_error > SIMILARITY_CONFIG["maximum_mean_error"]
        or changed > SIMILARITY_CONFIG["maximum_changed_fraction"]
        or tile_error > SIMILARITY_CONFIG["maximum_tile_error"]
    ):
        return None
    result = {
        "score": round(1 - mean_error / 255, 6),
        "measurements": {
            "mean_pixel_error": round(mean_error, 4),
            "changed_pixel_fraction": round(changed, 6),
            "maximum_tile_error": round(tile_error, 4),
            "aspect_ratio_error": round(aspect_error, 6),
        },
    }
    if clockwise:
        result["measurements"]["right_rotation_clockwise"] = clockwise
    return result
