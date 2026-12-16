"""Conservative caption rules for already measured image matches."""

import re

FIGURE = re.compile(r"\bfig(?:ure)?\.?\s*(\d+)\b|图\s*(\d+)", re.I)
INDEPENDENT = re.compile(
    r"\bindependently generated (?:output|result) for (model\s+[\w-]+)\b"
    r"|独立生成的结果[，,]?\s*(模型\s*[\w-]+)",
    re.I,
)
NEGATION = re.compile(r"\b(?:not|no|never|without)\b|未|不|并非|没有", re.I)
SHARED_REUSE = re.compile(r"\bshown twice\b|同一(?:张)?图(?:片)?(?:展示|显示)两次", re.I)
CROP_REFERENCE = re.compile(
    r"\b(?:detail cropped from|enlarged view of)\s+(?:figure|fig\.?)\s*(\d+)\b"
    r"|图\s*(\d+)\s*的局部(?:放大|展示)",
    re.I,
)


def review_image_match(images, approximate=False):
    """Use explicit, narrowly recognized captions; preserve ambiguous cases."""
    captions = [image.get("caption") or "" for image in images]
    evidence = [
        {
            "image_id": image["image_id"],
            "page": image["page"],
            "evidence_id": image["evidence_id"],
            "caption_block_id": image.get("caption_block_id"),
            "quote": caption,
        }
        for image, caption in zip(images, captions)
        if caption.strip()
    ]
    status = "insufficient"
    reason = "图注未明确说明两处图片的来源关系，需要人工结合正文核对。"
    if not all(caption.strip() for caption in captions):
        reason = "至少一处图片缺少图注，无法核对复用用途。"
    elif any(NEGATION.search(caption) for caption in captions):
        reason = "图注含有否定或限定表述，需要人工核对其具体含义。"
    elif captions[0] == captions[1] and SHARED_REUSE.search(captions[0]):
        status, reason = "explained_reuse", "两处图片共用的图注明确说明同一图展示两次。"
    else:
        independent = [INDEPENDENT.search(caption) for caption in captions]
        figures = [FIGURE.search(caption) for caption in captions]
        crop_refs = [CROP_REFERENCE.search(caption) for caption in captions]
        explained = False
        for index in range(2):
            reference, source = crop_refs[index], figures[1 - index]
            if reference and source:
                target = reference.group(1) or reference.group(2)
                number = source.group(1) or source.group(2)
                explained = explained or target == number
        if explained and not any(independent):
            status, reason = "explained_reuse", "一处图注明确指出是另一处图的局部展示。"
        elif all(independent) and not any(crop_refs):
            methods = [(match.group(1) or match.group(2)).casefold() for match in independent]
            if methods[0] != methods[1]:
                status = "review_required"
                reason = "两处图注明确声称是不同模型独立生成的结果，但检测到相同像素区域。"
                if approximate:
                    reason = "两处图注明确声称是不同模型独立生成的结果，但检测到整图高度相似。"
    return {"status": status, "reason": reason, "evidence": evidence, "source": "caption_rules_v1"}
