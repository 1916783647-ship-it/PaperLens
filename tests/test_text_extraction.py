from __future__ import annotations

from types import SimpleNamespace

import pymupdf
import pytest

from paperlens.pdf import parse_paper
from paperlens.pdf.models import PaperBundle
from paperlens.pdf.text_extraction import extract_text_regions, readable_lines, unsafe_character
from paperlens.pdf.workspace import (
    RevisionConflict,
    RevisionRequest,
    TextRefreshRequest,
    Workspace,
    WorkspaceError,
)


def native(text, box, font="CMEX10", size=10):
    return {
        "type": 0,
        "bbox": box,
        "lines": [
            {
                "bbox": box,
                "spans": [{"text": text, "font": font, "size": size}],
            }
        ],
    }


def fake_page(blocks, width=600):
    return SimpleNamespace(
        rect=pymupdf.Rect(0, 0, width, 800),
        cropbox=pymupdf.Rect(0, 0, width, 800),
        get_text=lambda *args, **kwargs: {"blocks": blocks},
    )


def test_fragmented_fraction_merges_and_keeps_raw_encoding():
    page = fake_page(
        [
            native("A paragraph preceding the formula.", [50, 70, 500, 82], "Helvetica"),
            native("\x00", [220, 100, 226, 112]),
            native("x + 1", [226, 97, 290, 110], "CMMI10"),
            native("\x01", [291, 100, 297, 112]),
            native("p(y|x) =", [120, 104, 210, 116], "CMMI10"),
            native("x + 2", [226, 113, 290, 125], "CMMI10"),
            native("(1)", [355, 108, 375, 120], "Helvetica"),
            native("The following paragraph remains separate.", [50, 138, 500, 151], "Helvetica"),
        ]
    )
    regions = extract_text_regions(page)
    assert len(regions) == 3
    formula = regions[1]
    assert formula.kind == "formula" and formula.needs_source
    assert "\x00" in formula.raw_text and "\x01" in formula.raw_text
    assert not any(unsafe_character(c) for c in formula.text)
    assert tuple(formula.rect) == (120, 97, 375, 125)
    assert regions[0].kind == regions[2].kind == "paragraph"


def test_math_in_separate_columns_is_not_merged():
    page = fake_page(
        [
            native("x = y", [80, 100, 250, 117], "CMMI10"),
            native("a = b", [330, 100, 500, 117], "CMMI10"),
        ]
    )
    assert len(extract_text_regions(page)) == 2


def test_inline_superscript_paragraph_fragments_merge_without_absorbing_equation():
    first = native("The input x is an image", [50, 100, 500, 125], "Helvetica")
    second = native("whose dimensions are H and W.", [50, 120, 500, 145], "Helvetica")
    for block in [first, second]:
        block["lines"][0]["spans"].append({"text": "x", "font": "CMMI10", "size": 10})
    page = fake_page(
        [
            first,
            second,
            native("x = y", [200, 146, 290, 160], "CMMI10"),
        ]
    )
    regions = extract_text_regions(page)
    assert len(regions) == 2 and regions[0].kind == "mixed"
    assert "dimensions" in regions[0].text


def test_prose_reflows_lines_preserves_heading_and_meaningful_hyphen():
    lines = [
        native("This is a parameter-", [0, 0, 100, 12], "Helvetica")["lines"][0],
        native("efficient method.", [0, 15, 100, 27], "Helvetica")["lines"][0],
        native("3", [0, 35, 10, 47], "Times-Bold", 12)["lines"][0],
        native("Methodology", [20, 35, 150, 47], "Times-Bold", 12)["lines"][0],
    ]
    # Do not silently delete a real hyphen: line-end words are not guessable.
    assert readable_lines(lines) == "This is a parameter-efficient method.\n\n3 Methodology"


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_math_source_regions_render_and_roundtrip(tmp_path, rotation):
    doc = pymupdf.open()
    page = doc.new_page(width=400, height=500)
    page.insert_text((40, 50), "Text before the formula.")
    page.insert_text((100, 120), "a", fontname="symb", fontsize=20, color=(1, 0, 0))
    page.insert_text((40, 190), "Text after the formula.")
    page.set_rotation(rotation)
    source = tmp_path / "math.pdf"
    doc.save(source)
    doc.close()
    bundle = parse_paper(source, output_root=tmp_path, run_id=f"math{rotation}")
    formula = next(t for t in bundle.texts if t.text_quality == "visual_required")
    assert formula.content_kind == "formula" and formula.render_path
    pix = pymupdf.Pixmap(str(tmp_path / formula.render_path))
    pixels = pix.samples
    assert any(pixels[i] > 150 and pixels[i + 1] < 100 for i in range(0, len(pixels), 3))
    evidence = next(e for e in bundle.evidence if e.evidence_id == formula.evidence_id)
    assert evidence.asset_path == formula.render_path
    assert evidence.bbox == formula.bbox
    assert any(i.code == "MATH_LAYOUT" for i in bundle.issues)
    assert PaperBundle.model_validate_json(bundle.model_dump_json()) == bundle
    assert 'class="text-region"' in (tmp_path / f"runs/math{rotation}/preview.html").read_text("utf-8")


def test_refresh_text_keeps_manual_tables_images_and_old_version(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="refresh")
    workspace = Workspace(tmp_path)
    image = bundle.images[0]
    corrected = workspace.save(
        bundle.run_id,
        RevisionRequest(
            base_revision=1,
            actor="组员",
            confirmed=True,
            acknowledged=True,
            images=[
                {
                    "image_id": image.image_id,
                    "page": image.page,
                    "bbox": image.bbox,
                    "caption": "已人工校正的图注",
                }
            ],
        ),
    )
    refreshed = workspace.refresh_text(bundle.run_id, TextRefreshRequest(base_revision=2, actor="组员"))
    assert refreshed.bundle_revision == 3 and not refreshed.confirmed
    assert [t.model_dump(exclude={"caption_block_id"}) for t in refreshed.tables] == [
        t.model_dump(exclude={"caption_block_id"}) for t in corrected.tables
    ]
    assert refreshed.images[0].caption == "已人工校正的图注"
    assert all(t.evidence_id.startswith("ET") for t in refreshed.texts)
    assert len({e.evidence_id for e in refreshed.evidence}) == len(refreshed.evidence)
    assert workspace.history(bundle.run_id)[-1]["changes"][0]["field"] == "text_reextracted"
    with pytest.raises(RevisionConflict):
        workspace.refresh_text(bundle.run_id, TextRefreshRequest(base_revision=2, actor="组员"))
    source = workspace.asset(bundle.run_id, bundle.source_path)
    source.write_bytes(source.read_bytes() + b"changed")
    with pytest.raises(WorkspaceError, match="校验"):
        workspace.refresh_text(bundle.run_id, TextRefreshRequest(base_revision=3, actor="组员"))
