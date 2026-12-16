"""Exact decoded-pixel duplication checks with saved PDF provenance."""

from hashlib import sha256
from itertools import combinations, product

import pymupdf

from paperlens.pdf.workspace import WorkspaceError

from .image_annotations import attach_reviews
from .image_forensics import CONFIG as FORENSICS_CONFIG
from .image_forensics import feature_match, internal_copy, prepare_image
from .image_model_review import attach_model_reviews
from .image_occurrences import merge_occurrences
from .image_review import review_image_match
from .image_similarity import SIMILARITY_CONFIG, whole_image_similarity


def find_crop(large, small):
    """Find an exact, unscaled crop, requiring substantial nonuniform content."""
    if small.width < 64 or small.height < 64:
        return None
    if small.width > large.width or small.height > large.height:
        return None
    if small.n != large.n:
        return None
    raw, template = large.samples, small.samples
    row_size = small.width * small.n
    # Choose the most varied row so a white border cannot dominate candidate search.
    rows = [template[y * row_size : (y + 1) * row_size] for y in range(small.height)]
    anchor_y = max(range(small.height), key=lambda y: len(set(rows[y])))
    if len(set(rows[anchor_y])) < 24:
        return None
    offset = 0
    while True:
        found = raw.find(rows[anchor_y], offset)
        if found < 0:
            return None
        offset = found + 1
        row, column = divmod(found, large.stride)
        x, remainder = divmod(column, large.n)
        y = row - anchor_y
        if remainder or y < 0 or x + small.width > large.width:
            continue
        if y + small.height > large.height:
            continue
        if all(
            raw[(y + r) * large.stride + column : (y + r) * large.stride + column + row_size] == pixels
            for r, pixels in enumerate(rows)
        ):
            return [
                x / large.width,
                y / large.height,
                (x + small.width) / large.width,
                (y + small.height) / large.height,
            ]


def detect_duplicate_images(workspace, bundle, advanced=False):
    groups = {}
    decoded = {}
    skipped = []
    for image in bundle.images:
        if image.needs_review or not (bundle.confirmed or image.reviewed_at):
            skipped.append({"image_id": image.image_id, "reason": "图片尚未核对保存"})
            continue
        path = image.source_asset_path or image.asset_path
        try:
            pixmap = pymupdf.Pixmap(str(workspace.asset(bundle.run_id, path)))
            if pixmap.width * pixmap.height > 30_000_000:
                raise ValueError("图片超过 3000 万像素限制")
            if pixmap.colorspace is None:
                raise ValueError("图片缺少可用色彩信息")
            pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
            # Preserve transparency when comparing decoded image content.
            key = (pixmap.width, pixmap.height, pixmap.alpha, sha256(pixmap.samples).hexdigest())
            groups.setdefault(key, []).append(image)
            decoded[image.image_id] = (image, pixmap, key)
        except (RuntimeError, ValueError, OSError, WorkspaceError) as error:
            skipped.append({"image_id": image.image_id, "reason": str(error)})

    checked_records = len(decoded)
    decoded, aliases, deduplication = merge_occurrences(bundle, decoded)
    groups = {}
    for image, _, key in decoded.values():
        groups.setdefault(key, []).append(image)
    images = {image.image_id: image for image in bundle.images}

    def ancestors(image):
        parents = set()
        while image.parent_image_id:
            parents.add(image.parent_image_id)
            image = images[image.parent_image_id]
        return parents

    matches = []
    # A detected figure and its sole embedded image represent one visual occurrence.
    # Keep the embedded record for matching; retain its parent for PDF browsing.
    child_counts = {}
    for image in bundle.images:
        if image.parent_image_id:
            child_counts[image.parent_image_id] = child_counts.get(image.parent_image_id, 0) + 1
    for group in groups.values():
        for left, right in combinations(group, 2):
            if left.image_id in ancestors(right) or right.image_id in ancestors(left):
                continue
            matches.append(
                {
                    "method": "exact_rgb_pixels",
                    "review_status": "待人工复核图注与用途",
                    "regions": [[0, 0, 1, 1], [0, 0, 1, 1]],
                    "score": 1.0,
                    "images": [image.model_dump(mode="json") for image in (left, right)],
                }
            )
    for left, right in combinations(decoded.values(), 2):
        a, ap, ak = left
        b, bp, bk = right
        if ak == bk or a.image_id in ancestors(b) or b.image_id in ancestors(a):
            continue
        if ap.width * ap.height < bp.width * bp.height:
            a, ap, b, bp = b, bp, a, ap
        region = find_crop(ap, bp)
        if region:
            matches.append(
                {
                    "method": "exact_crop_pixels",
                    "review_status": "待人工复核图注与用途",
                    "score": 1.0,
                    "regions": [region, [0, 0, 1, 1]],
                    "images": [image.model_dump(mode="json") for image in (a, b)],
                }
            )
        elif child_counts.get(a.image_id) != 1 and child_counts.get(b.image_id) != 1:
            for rotation in (0, 90, 180, 270):
                similarity = whole_image_similarity(ap, bp, rotation)
                if similarity:
                    matches.append(
                        {
                            "method": "rotated_whole_image" if rotation else "normalized_whole_image",
                            "review_status": "待人工复核图注与用途",
                            "regions": [[0, 0, 1, 1], [0, 0, 1, 1]],
                            **similarity,
                            "images": [image.model_dump(mode="json") for image in (a, b)],
                        }
                    )
                    break
    if advanced:
        leaves = [entry for entry in decoded.values() if not child_counts.get(entry[0].image_id)]
        # Bound expensive feature matching and clearly report incomplete checks.
        if len(leaves) > 40:
            skipped.append({"image_id": "扩展检查", "reason": "超过 40 张图片，扩展检查仅处理前 40 张"})
        prepared = [(image, prepare_image(pixmap)) for image, pixmap, _ in leaves[:40]]
        for image, features in prepared:
            if features is None or features["descriptors"] is None or len(features["points"]) < 12:
                skipped.append(
                    {
                        "image_id": image.image_id,
                        "reason": "扩展检查缺少足够局部特征；基础像素检查仍保留",
                    }
                )
                continue
            candidate = internal_copy(features)
            if candidate:
                matches.append({**candidate, "images": [image.model_dump(mode="json")] * 2})
        for (left, lf), (right, rf) in combinations(prepared, 2):
            if left.image_id in ancestors(right) or right.image_id in ancestors(left):
                continue
            pair_ids = {left.image_id, right.image_id}
            existing = next(
                (
                    m
                    for m in matches
                    if m["method"] != "internal_copy"
                    and {i["image_id"] for i in m["images"]} == pair_ids
                ),
                None,
            )
            if existing and existing["method"] in {"exact_rgb_pixels", "exact_crop_pixels"}:
                continue
            candidate = feature_match(lf, rf)
            if candidate and (existing is None or candidate["method"] == "reference_difference"):
                if existing:
                    matches.remove(existing)
                matches.append(
                    {**candidate, "images": [i.model_dump(mode="json") for i in (left, right)]}
                )
    for match in matches:
        match["match_id"] = "--".join(sorted(image["image_id"] for image in match["images"]))
        match["representation_aliases"] = [aliases[image["image_id"]] for image in match["images"]]
        match["related_match_ids"] = sorted(
            {"--".join(sorted(pair)) for pair in product(*match["representation_aliases"])}
            - {match["match_id"]}
        )
        match["review"] = review_image_match(
            match["images"],
            approximate=match["method"] in {"normalized_whole_image", "rotated_whole_image"},
        )
        if match["method"] in {"reference_difference", "internal_copy", "transformed_region"}:
            reasons = {
                "reference_difference": "两图几何对齐后存在局部差异区域，请核对擦除、替换、拼接或正常编辑的可能。",
                "internal_copy": "单张图内发现有几何和像素对应的两个区域，请核对是否为合理重复结构。",
                "transformed_region": "检测到变换后对应的局部特征，请对照框选区域和图注人工复核。",
            }
            match["review"] = {
                "status": "insufficient",
                "reason": reasons[match["method"]],
                "source": "geometry_and_pixels",
                "evidence": match["review"]["evidence"],
            }
    result = attach_reviews(
        workspace,
        {
            "run_id": bundle.run_id,
            "bundle_revision": bundle.bundle_revision,
            "method": "exact_crop_and_normalized_whole",
            "advanced": advanced,
            "matches": matches,
            "skipped": skipped,
            "deduplication": deduplication,
            "checked_image_records": checked_records,
            "config": {
                "minimum_crop_width": 64,
                "minimum_crop_height": 64,
                "minimum_anchor_byte_values": 24,
                "whole_similarity": SIMILARITY_CONFIG,
                "whole_image_rotations_clockwise": [0, 90, 180, 270],
                "forensics": FORENSICS_CONFIG if advanced else None,
            },
            "checked_images": sum(map(len, groups.values())),
        },
    )
    return attach_model_reviews(workspace, result)
