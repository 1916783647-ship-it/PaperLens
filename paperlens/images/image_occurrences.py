"""Conservatively canonicalize alternative records of one physical PDF placement."""

import numpy as np
import pymupdf

from .image_similarity import whole_image_similarity

POLICY = "same-placement-single-child-v1"


def box_iou(a, b):
    width = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    height = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    intersection = width * height
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - intersection
    return intersection / union if union > 0 else 0


def merge_occurrences(bundle, decoded):
    children = {}
    for image in bundle.images:
        if image.parent_image_id:
            children.setdefault(image.parent_image_id, []).append(image.image_id)
    redirects, proofs = {}, []
    for parent_id, child_ids in children.items():
        if len(child_ids) != 1 or parent_id not in decoded or child_ids[0] not in decoded:
            continue
        parent, pixels, _ = decoded[parent_id]
        child, child_pixels, _ = decoded[child_ids[0]]
        if (
            parent.page != child.page
            or not parent.bbox
            or not child.bbox
            or box_iou(parent.bbox, child.bbox) < 0.95
            or pixels.alpha
            or child_pixels.alpha
        ):
            continue
        if not (
            parent.bbox[0] <= child.bbox[0] < child.bbox[2] <= parent.bbox[2]
            and parent.bbox[1] <= child.bbox[1] < child.bbox[3] <= parent.bbox[3]
        ):
            continue
        # Compare just the child's placement; a small parent border is not image content.
        box = [
            round(
                (child.bbox[k] - parent.bbox[k % 2])
                / (parent.bbox[k % 2 + 2] - parent.bbox[k % 2])
                * (pixels.width if k % 2 == 0 else pixels.height)
            )
            for k in range(4)
        ]
        array = np.frombuffer(pixels.samples, np.uint8).reshape(pixels.height, pixels.width, 3)
        crop = array[box[1] : box[3], box[0] : box[2]].copy()
        if not crop.size:
            continue
        clipped = pymupdf.Pixmap(pymupdf.csRGB, crop.shape[1], crop.shape[0], crop.tobytes(), False)
        comparison = whole_image_similarity(clipped, child_pixels)
        if (
            not comparison
            or comparison["measurements"]["changed_pixel_fraction"] > 0.01
            or comparison["measurements"]["maximum_tile_error"] > 6
        ):
            continue
        redirects[parent_id] = child.image_id
        proofs.append(
            {
                "alias_image_id": parent_id,
                "canonical_image_id": child.image_id,
                "page": child.page,
                "placement_iou": round(box_iou(parent.bbox, child.bbox), 6),
                "comparison": comparison,
            }
        )

    def canonical(identifier):
        seen = set()
        while identifier in redirects and identifier not in seen:
            seen.add(identifier)
            identifier = redirects[identifier]
        return identifier

    aliases = {}
    for identifier in decoded:
        aliases.setdefault(canonical(identifier), []).append(identifier)
    return (
        {i: entry for i, entry in decoded.items() if canonical(i) == i},
        aliases,
        {"policy": POLICY, "merged_records": len(redirects), "representations": proofs},
    )
