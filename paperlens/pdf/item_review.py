"""Attach parser notes to their actual objects and preserve human review state."""

from __future__ import annotations

from .models import PageReview
from .text_extraction import unsafe_character

MATH_NOTE = "请对照原文核对公式、特殊符号和上下标的完整性。"


def review_id(item):
    for key in ("block_id", "table_id", "image_id", "review_id"):
        if hasattr(item, key):
            return getattr(item, key)
    raise ValueError("unknown review item")


def review_items(bundle):
    return [*bundle.texts, *bundle.tables, *bundle.images, *bundle.page_reviews]


def _message(issue):
    if issue.code == "MATH_LAYOUT":
        return MATH_NOTE
    if issue.code == "TEXT_RENDER_ERROR":
        return "公式区域图生成失败，请打开原文核对或重新提取正文。"
    if issue.code == "NO_TEXT":
        return "本页未提取到文字，请对照原文检查是否为扫描页或存在遗漏。"
    if issue.code == "TEXT_ERROR":
        return "本页正文提取失败，请对照原文检查缺失内容。"
    if issue.code == "TABLE_ERROR":
        return "本页表格提取失败，请对照原文检查并补充表格内容。"
    if issue.code == "TABLE_VALUE_FRAGMENT":
        return "部分单元格只截到了数字片段，请对照原文补全后再使用这些数值。"
    if issue.code == "IMAGE_ERROR":
        return "本页预览或图片提取失败，请打开原文检查并补充图片区域。"
    message = issue.message.lower()
    if "manual rows" in message:
        return "手工表格保留了整表位置，单元格精确位置仍需核对。"
    if "text-aligned" in message:
        return "自动识别的表头与行列可能错位，请逐项核对。"
    if "no table" in message or "could not be structured" in message:
        return "发现表格相关内容，但未提取出完整表格，请对照原文补充。"
    if "no image region" in message:
        return "发现图注，但未提取到对应图片，请对照原文补充区域。"
    if "native image unavailable" in message:
        return "原始嵌入图片读取失败，已保留页面截图，请核对截图内容。"
    return issue.message


def prepare_reviews(bundle, *, separate_children=False):
    """Also upgrades old bundles in memory, without changing saved revisions."""
    items = [*bundle.texts, *bundle.tables, *bundle.images]
    by_id = {review_id(item): item for item in items}
    for item in items:
        item.review_notes = []
    for text in bundle.texts:
        math = text.text_quality == "visual_required" or any(unsafe_character(c) for c in text.text)
        # Old text objects have no review field; a previously accepted whole
        # bundle remains accepted. Explicit per-item states always take priority.
        if "needs_review" not in text.model_fields_set:
            text.needs_review = math and not bundle.confirmed
        if math:
            text.review_notes.append(MATH_NOTE)
    for table in bundle.tables:
        table.review_notes.append("请核对表格标题、表头、行列、数值及单位。")
    for image in bundle.images:
        if image.parent_image_id:
            if separate_children:
                if not bundle.confirmed and not image.reviewed_at:
                    image.needs_review = True
                image.review_notes.append("请单独核对子图范围和图注；所属整图已核对不代表子图已核对。")
            else:
                image.needs_review = False
        else:
            image.review_notes.append("请核对图片范围、完整性及图注对应关系。")

    old_pages = {r.review_id: r for r in bundle.page_reviews}
    page_reviews = {}
    for issue in bundle.issues:
        category = {"text": "text", "tables": "table", "images": "image"}.get(issue.stage, "text")
        candidates = [item for item in items if issue.page is None or item.page == issue.page]
        if issue.code == "MATH_LAYOUT":
            targets = [
                t
                for t in bundle.texts
                if (issue.page is None or t.page == issue.page)
                and (t.text_quality == "visual_required" or any(unsafe_character(c) for c in t.text))
            ]
        elif issue.code == "TEXT_RENDER_ERROR":
            targets = [by_id[i] for i in issue.target_ids if i in by_id] or [
                t
                for t in bundle.texts
                if t.page == issue.page and t.text_quality == "visual_required" and not t.render_path
            ]
        elif issue.code in {"NO_TEXT", "TEXT_ERROR", "TABLE_ERROR", "IMAGE_ERROR"}:
            targets = []
        else:
            explicit = [by_id[i] for i in issue.target_ids if i in by_id]
            explicit = [by_id.get(getattr(item, "parent_image_id", None), item) for item in explicit]
            if explicit:
                targets = explicit
            elif category == "table" and not any(
                x in issue.message.lower() for x in ("no table", "could not be structured")
            ):
                targets = [t for t in candidates if hasattr(t, "table_id")]
            elif category == "image" and "no image region" not in issue.message.lower():
                targets = [i for i in candidates if hasattr(i, "image_id") and not i.parent_image_id]
            else:
                targets = []
        message = _message(issue)
        if targets:
            issue.target_ids = [review_id(t) for t in targets]
            for target in targets:
                if message not in target.review_notes:
                    target.review_notes.append(message)
        else:
            key = f"PAGE-{issue.page or 'ALL'}-{category}"
            if key not in page_reviews:
                previous = old_pages.get(key)
                page_reviews[key] = PageReview(
                    review_id=key,
                    page=issue.page,
                    category=category,
                    needs_review=previous.needs_review if previous else not bundle.confirmed,
                    reviewed_by=previous.reviewed_by if previous else None,
                    reviewed_at=previous.reviewed_at if previous else None,
                )
            if message not in page_reviews[key].review_notes:
                page_reviews[key].review_notes.append(message)
            issue.target_ids = [key]
    bundle.page_reviews = list(page_reviews.values())
    return bundle
