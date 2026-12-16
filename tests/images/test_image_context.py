from types import SimpleNamespace

from paperlens.images.image_context import related_text
from paperlens.pdf.models import TextBlock


def block(identifier, text, page=1, **kwargs):
    return TextBlock(
        block_id=identifier,
        evidence_id="E" + identifier,
        text=text,
        page=page,
        bbox=(0.1, 0.5, 0.9, 0.6),
        **kwargs,
    )


def test_references_ranked_without_caption_duplicates_or_fig12_confusion():
    texts = [
        block("caption", "Figure 1: Experimental output."),
        block("near", "The nearby experiment uses the default settings."),
        block("wrong", "Figure 12 presents a different test.", page=5),
        block("ref", "As shown in Fig. 1, the image is reused.", page=4),
        block("cn", "对照图1可知，该图重复用于展示。", page=3),
        block("title", "Figure 1 reference", content_kind="heading"),
        block("formula", "Figure 1 x=y", content_kind="formula"),
    ]
    bundle = SimpleNamespace(texts=texts, confirmed=True, bundle_revision=2)
    match = {
        "match_id": "a--b",
        "images": [
            {
                "page": 1,
                "caption": "Figure 1: Experimental output.",
                "caption_block_id": "caption",
                "bbox": [0.1, 0.1, 0.9, 0.4],
            }
        ]
        * 2,
    }
    result = related_text(bundle, match)
    ids = [p["block_id"] for p in result["paragraphs"]]
    assert set(ids[:2]) == {"ref", "cn"}
    assert ids[-1] == "near"
    assert not {"caption", "wrong", "title", "formula"} & set(ids)


def test_bounded_exact_excerpts_and_quality_gate():
    text = "x" * 900 + "Figure 1 repeats the earlier image." + "y" * 900
    texts = [block("long", text, needs_review=True)] + [
        block(str(i), f"See Figure 1: explanation {i}.", text_quality="visual_required")
        for i in range(8)
    ]
    bundle = SimpleNamespace(texts=texts, confirmed=True, bundle_revision=1)
    match = {"match_id": "a", "images": [{"page": 1, "caption": "Figure 1: result"}] * 2}
    result = related_text(bundle, match)
    assert len(result["paragraphs"]) == 6 and result["omitted_count"] == 3
    for p in result["paragraphs"]:
        source = next(b for b in texts if b.block_id == p["block_id"])
        assert p["text"] == source.text[p["excerpt_start"] : p["excerpt_end"]]
        assert len(p["text"]) <= 600 and not p["eligible_for_model"]
    old_key = result["context_key"]
    bundle.bundle_revision = 2
    assert related_text(bundle, match)["context_key"] != old_key
