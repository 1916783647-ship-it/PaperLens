"""Conversion between PyMuPDF's unrotated coordinates and displayed PDF pages."""

from __future__ import annotations

import math

import pymupdf

from .models import Box


def normalized_box(page: pymupdf.Page, rectangle) -> Box | None:
    if rectangle is None:
        return None
    rect = pymupdf.Rect(rectangle) * page.rotation_matrix
    rect = rect & page.rect
    if rect.is_empty or rect.is_infinite or not all(math.isfinite(v) for v in rect):
        return None
    bounds = page.rect
    return tuple(
        round(max(0.0, min(1.0, v)), 8)
        for v in (
            (rect.x0 - bounds.x0) / bounds.width,
            (rect.y0 - bounds.y0) / bounds.height,
            (rect.x1 - bounds.x0) / bounds.width,
            (rect.y1 - bounds.y0) / bounds.height,
        )
    )


def unrotated_box(page: pymupdf.Page, bbox: Box) -> pymupdf.Rect:
    if not (0 <= bbox[0] < bbox[2] <= 1 and 0 <= bbox[1] < bbox[3] <= 1):
        raise ValueError("bbox must be [x0,y0,x1,y1] inside 0..1 with positive area")
    bounds = page.rect
    rotated = pymupdf.Rect(
        bounds.x0 + bbox[0] * bounds.width,
        bounds.y0 + bbox[1] * bounds.height,
        bounds.x0 + bbox[2] * bounds.width,
        bounds.y0 + bbox[3] * bounds.height,
    )
    return rotated * page.derotation_matrix


def overlap_ratio(a, b) -> float:
    a, b = pymupdf.Rect(a), pymupdf.Rect(b)
    intersection = a & b
    if intersection.is_empty:
        return 0.0
    return intersection.get_area() / min(a.get_area(), b.get_area())
