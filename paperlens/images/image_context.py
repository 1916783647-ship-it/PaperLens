"""Bounded local retrieval of figure references and nearby prose, never full papers."""

import hashlib
import json
import re

FIGURE = re.compile(r"(?:\bfig(?:ure)?s?\.?\s*|图\s*)(\d+)(?!\d)", re.I)
VERSION = "figure-context-v1"


def related_text(bundle, match):
    images = match["images"]
    pages = {i["page"] for i in images}
    captions = {i.get("caption_block_id") for i in images}
    caption_text = {i.get("caption", "").strip() for i in images}
    numbers = {m.group(1) for i in images for m in FIGURE.finditer(i.get("caption") or "")}
    ranked = []
    for block in bundle.texts:
        text = block.text
        if (
            block.block_id in captions
            or text.strip() in caption_text
            or not text.strip()
            or block.content_kind in {"title", "heading", "formula"}
            or re.match(r"^\s*(?:figure|fig\.?|图)\s*\d+\s*[:：.]", text, re.I)
        ):
            continue
        references = [m for m in FIGURE.finditer(text) if m.group(1) in numbers]
        distance = min(abs(block.page - page) for page in pages)
        if not references and distance > 1:
            continue
        score = 100 if references else (40 if distance == 0 else 10)
        nearby = min(
            (
                abs((block.bbox[1] + block.bbox[3]) / 2 - (i["bbox"][1] + i["bbox"][3]) / 2)
                for i in images
                if i["page"] == block.page and i.get("bbox") and block.bbox
            ),
            default=1,
        )
        if references:
            reason = "正文提及候选图号"
        elif distance == 0:
            reason = "与候选图片同页，按位置接近程度排列"
        else:
            reason = "候选图片相邻页，相关性待人工判断"
        start = max(0, references[0].start() - 150) if references else 0
        end = min(len(text), start + 600)
        eligible = (
            not block.needs_review
            and bool(bundle.confirmed or block.reviewed_at)
            and block.text_quality == "plain"
        )
        ranked.append(
            (
                (-score, nearby, block.page, block.block_id),
                {
                    "block_id": block.block_id,
                    "evidence_id": block.evidence_id,
                    "page": block.page,
                    "bbox": block.bbox,
                    "text": text[start:end],
                    "excerpt_start": start,
                    "excerpt_end": end,
                    "truncated": start > 0 or end < len(text),
                    "reason": reason,
                    "eligible_for_model": eligible,
                    "exclusion_reason": "" if eligible else "正文尚未核对，或提取质量需要视觉复核",
                },
            )
        )
    ranked.sort(key=lambda item: item[0])
    paragraphs = [item for _, item in ranked[:6]]
    body = {
        "retrieval_version": VERSION,
        "bundle_revision": bundle.bundle_revision,
        "match_id": match["match_id"],
        "paragraphs": paragraphs,
        "omitted_count": max(0, len(ranked) - 6),
        "note": "本机按图号及邻近位置检索，最多六段、每段六百字；相关性须人工核对，不是全文检索结论。",
    }
    body["context_key"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    return body
