"""Geometrically verified image-reuse and reference-based editing candidates."""

import cv2
import numpy as np

CONFIG = {
    "maximum_dimension": 1024,
    "maximum_features": 1800,
    "minimum_inliers": 12,
    "ratio_test": 0.72,
    "minimum_inlier_fraction": 0.6,
    "maximum_pixel_error": 20,
    "difference_threshold": 35,
    "minimum_changed_region_fraction": 0.005,
    "difference_closing_size": 9,
    "small_image_feature_side": 256,
    "difference_region_version": "connected-change-envelope-v2",
}


def prepare_image(pixmap):
    rgb = np.frombuffer(pixmap.samples, np.uint8).reshape(pixmap.height, pixmap.width, pixmap.n)
    if pixmap.alpha:
        return None
    scale = min(1, CONFIG["maximum_dimension"] / max(rgb.shape[:2]))
    rgb = cv2.resize(rgb, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    points, descriptors = cv2.SIFT_create(nfeatures=CONFIG["maximum_features"]).detectAndCompute(
        gray, None
    )
    # Small PDF panels lose keypoints at their rendered size. Retry on a bounded
    # interpolated view; this adds no source detail and does not relax matching,
    # geometric verification or pixel-error thresholds.
    if len(points) < CONFIG["minimum_inliers"] and min(gray.shape) < CONFIG["small_image_feature_side"]:
        factor = min(
            3,
            CONFIG["small_image_feature_side"] / min(gray.shape),
            CONFIG["maximum_dimension"] / max(gray.shape),
        )
        enlarged = cv2.resize(rgb, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC)
        retry_points, retry_descriptors = cv2.SIFT_create(
            nfeatures=CONFIG["maximum_features"]
        ).detectAndCompute(cv2.cvtColor(enlarged, cv2.COLOR_RGB2GRAY), None)
        if len(retry_points) > len(points):
            rgb, points, descriptors = enlarged, retry_points, retry_descriptors
    return {"rgb": rgb, "points": points, "descriptors": descriptors}


def box(points, shape):
    height, width = shape[:2]
    low = np.maximum(points.min(axis=0), [0, 0])
    high = np.minimum(points.max(axis=0), [width, height])
    return [
        round(float(low[0] / width), 6),
        round(float(low[1] / height), 6),
        round(float(high[0] / width), 6),
        round(float(high[1] / height), 6),
    ]


def feature_match(left, right):
    if left is None or right is None or left["descriptors"] is None:
        return None
    for mirrored in (False, True):
        candidate = right
        if mirrored:
            if "mirrored" not in right:
                rgb = cv2.flip(right["rgb"], 1)
                points, descriptors = cv2.SIFT_create(
                    nfeatures=CONFIG["maximum_features"]
                ).detectAndCompute(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), None)
                right["mirrored"] = {"rgb": rgb, "points": points, "descriptors": descriptors}
            candidate = right["mirrored"]
        descriptors = candidate["descriptors"]
        if descriptors is None or len(descriptors) < CONFIG["minimum_inliers"]:
            continue
        pairs = cv2.BFMatcher().knnMatch(descriptors, left["descriptors"], k=2)
        good = [
            pair[0]
            for pair in pairs
            if len(pair) == 2 and pair[0].distance < CONFIG["ratio_test"] * pair[1].distance
        ]
        if len(good) < CONFIG["minimum_inliers"]:
            continue
        source = np.float32([candidate["points"][m.queryIdx].pt for m in good])
        target = np.float32([left["points"][m.trainIdx].pt for m in good])
        cv2.setRNGSeed(0)
        matrix, mask = cv2.estimateAffinePartial2D(
            source, target, method=cv2.RANSAC, ransacReprojThreshold=3, maxIters=2000
        )
        if matrix is None or mask is None:
            continue
        keep = mask.ravel().astype(bool)
        count = int(keep.sum())
        fraction = count / len(good)
        if count < CONFIG["minimum_inliers"] or fraction < CONFIG["minimum_inlier_fraction"]:
            continue
        height, width = candidate["rgb"].shape[:2]
        area = cv2.contourArea(cv2.convexHull(source[keep])) / (width * height)
        if area < 0.08:
            continue
        lh, lw = left["rgb"].shape[:2]
        corners = np.float32([[0, 0], [width, 0], [width, height], [0, height]])
        transformed = cv2.transform(corners[None], matrix)[0]
        _, overlap = cv2.intersectConvexConvex(
            transformed.astype(np.float32), np.float32([[0, 0], [lw, 0], [lw, lh], [0, lh]])
        )
        if overlap is None:
            continue
        overlap = overlap.reshape(-1, 2)
        bounds = box(overlap, left["rgb"].shape)
        right_points = cv2.transform(overlap[None], cv2.invertAffineTransform(matrix))[0]
        if mirrored:
            right_points[:, 0] = width - right_points[:, 0]
        right_bounds = box(right_points, right["rgb"].shape)
        if bounds[2] - bounds[0] < 0.05 or bounds[3] - bounds[1] < 0.05:
            continue
        warped = cv2.warpAffine(candidate["rgb"], matrix, (lw, lh))
        valid = cv2.warpAffine(np.ones((height, width), np.uint8), matrix, (lw, lh))
        valid = cv2.erode(valid, np.ones((5, 5), np.uint8)).astype(bool)
        if valid.sum() < 1024:
            continue
        difference = cv2.absdiff(
            cv2.GaussianBlur(left["rgb"], (3, 3), 0), cv2.GaussianBlur(warped, (3, 3), 0)
        )
        mean_error = float(difference[valid].mean())
        if mean_error > CONFIG["maximum_pixel_error"]:
            continue
        changed = ((difference.max(axis=2) > CONFIG["difference_threshold"]) & valid).astype(np.uint8)
        # Textured replacements contain scattered high-error pixels, not solid blocks.
        # Join nearby evidence before component filtering; opening first erased their interiors.
        changed = cv2.morphologyEx(
            changed, cv2.MORPH_CLOSE, np.ones((CONFIG["difference_closing_size"],) * 2, np.uint8)
        )
        changed &= valid.astype(np.uint8)
        _, _, stats, _ = cv2.connectedComponentsWithStats(changed)
        difference_regions = []
        for x, y, w, h, pixels in stats[1:]:
            if pixels >= max(64, valid.sum() * CONFIG["minimum_changed_region_fraction"]):
                difference_regions.append(
                    [float(x / lw), float(y / lh), float((x + w) / lw), float((y + h) / lh)]
                )
        full = valid.sum() / (lw * lh) > 0.7 and area > 0.35
        method = "reference_difference" if full and difference_regions else "transformed_region"
        angle = float(np.degrees(np.arctan2(matrix[1, 0], matrix[0, 0])))
        measurements = {
            "inliers": count,
            "inlier_fraction": round(fraction, 4),
            "mean_aligned_pixel_error": round(mean_error, 4),
            "right_mirrored_horizontally": mirrored,
            "right_rotation_clockwise_degrees": round(angle, 2),
            "right_scale_to_left": round(float(np.hypot(matrix[0, 0], matrix[1, 0])), 4),
            "right_to_left_affine_working_pixels": matrix.round(6).tolist(),
            "working_sizes": [[lw, lh], [width, height]],
            "aligned_difference_regions_left": difference_regions,
        }
        return {
            "method": method,
            "score": round(fraction, 6),
            "regions": [bounds, right_bounds],
            "measurements": measurements,
        }
    return None


def internal_copy(image):
    """Find a displaced repeated textured region within one image."""
    if image is None or image["descriptors"] is None or len(image["descriptors"]) < 20:
        return None
    points = image["points"]
    pairs = cv2.BFMatcher().knnMatch(image["descriptors"], image["descriptors"], k=8)
    matches = []
    for pair in pairs:
        distant = [
            m
            for m in pair
            if np.linalg.norm(np.array(points[m.queryIdx].pt) - points[m.trainIdx].pt) > 32
        ]
        if len(distant) >= 2 and distant[0].distance < 0.65 * distant[1].distance:
            a, b = points[distant[0].queryIdx].pt, points[distant[0].trainIdx].pt
            if a < b:
                matches.append((a, b))
    if len(matches) < 12:
        return None
    source, target = np.float32([m[0] for m in matches]), np.float32([m[1] for m in matches])
    cv2.setRNGSeed(0)
    matrix, mask = cv2.estimateAffinePartial2D(
        source, target, method=cv2.RANSAC, ransacReprojThreshold=2, maxIters=2000
    )
    if matrix is None or mask is None:
        return None
    keep = mask.ravel().astype(bool)
    if keep.sum() < 12:
        return None
    h, w = image["rgb"].shape[:2]
    regions = [box(points, image["rgb"].shape) for points in (source[keep], target[keep])]
    if any((r[2] - r[0]) * (r[3] - r[1]) < 0.015 for r in regions):
        return None
    intersection = max(0, min(regions[0][2], regions[1][2]) - max(regions[0][0], regions[1][0])) * max(
        0, min(regions[0][3], regions[1][3]) - max(regions[0][1], regions[1][1])
    )
    if intersection > 0.001:
        return None
    source_mask = np.zeros((h, w), np.uint8)
    cv2.fillConvexPoly(source_mask, cv2.convexHull(source[keep]).astype(np.int32), 1)
    valid = cv2.warpAffine(source_mask, matrix, (w, h)).astype(bool)
    warped = cv2.warpAffine(image["rgb"], matrix, (w, h))
    if valid.sum() < 256 or float(cv2.absdiff(warped, image["rgb"])[valid].mean()) > 15:
        return None
    return {
        "method": "internal_copy",
        "score": round(float(keep.mean()), 6),
        "regions": regions,
        "measurements": {"inliers": int(keep.sum()), "working_size": [w, h]},
    }
