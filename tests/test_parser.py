from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pymupdf
import pytest
from pydantic import ValidationError

from paperlens.pdf import ParseConfig, ParseError, parse_paper
from paperlens.pdf.geometry import normalized_box, unrotated_box
from paperlens.pdf.models import Evidence, load_bundle, save_bundle
from paperlens.pdf.parser import parse_number
from paperlens.pdf.table_extraction import clipped_numeric_cells


def test_complete_pdf_text_table_images_and_roundtrip(sample_pdf, tmp_path):
    before = hashlib.sha256(sample_pdf.read_bytes()).hexdigest()
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="complete")
    assert bundle.page_count == 2
    assert "92.5%" in "\n".join(t.text for t in bundle.texts)
    table = next(t for t in bundle.tables if t.page == 1)
    assert table.row_count == 3 and table.col_count == 3
    cell = next(c for c in table.cells if c.row == 2 and c.col == 2)
    assert (cell.text, cell.value, cell.unit) == ("92.5%", 92.5, "percent")
    compound = next(c for c in table.cells if c.row == 2 and c.col == 3)
    assert "+/-" in compound.text and compound.value is None
    assert table.caption.startswith("Table 1")
    images = [i for i in bundle.images if i.page == 1 and i.image_kind == "embedded"]
    assert len(images) == 2
    assert images[0].xref == images[1].xref
    assert images[0].bbox != images[1].bbox
    assert images[0].image_id != images[1].image_id
    assert any(i.page == 2 and i.image_kind == "figure_region" for i in bundle.images)
    assert bundle.source_sha256 == before == hashlib.sha256(sample_pdf.read_bytes()).hexdigest()
    assert bundle.confirmed is False
    path = tmp_path / "runs/complete/bundle.json"
    assert load_bundle(path) == bundle
    for asset in [p.preview_path for p in bundle.pages] + [i.asset_path for i in bundle.images]:
        assert (tmp_path / asset).is_file()
    assert all(1 <= e.page <= 2 for e in bundle.evidence)
    assert all(0 <= n <= 1 for e in bundle.evidence if e.bbox for n in e.bbox)
    assert (tmp_path / "runs/complete/preview.html").is_file()


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_rotation_keeps_locations_and_crops_aligned(tmp_path, rotation):
    document = pymupdf.open()
    page = document.new_page(width=300, height=400)
    page.insert_text((25, 50), "Rotated evidence", fontsize=12)
    # A known solid-red image, whose rendered crop must still be red after rotation.
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 20, 20), False)
    pix.clear_with(255)
    pix.set_rect(pix.irect, (255, 0, 0))
    page.insert_image((60, 100, 160, 200), stream=pix.tobytes("png"))
    page.set_rotation(rotation)
    source = tmp_path / f"rotated-{rotation}.pdf"
    document.save(source)
    document.close()
    bundle = parse_paper(source, output_root=tmp_path, run_id=f"rotated_{rotation}")
    assert bundle.pages[0].rotation == rotation
    image = bundle.images[0]
    with pymupdf.open(source) as doc:
        expected = normalized_box(doc[0], (60, 100, 160, 200))
        assert image.bbox == expected
        assert tuple(unrotated_box(doc[0], expected)) == pytest.approx((60, 100, 160, 200), abs=0.01)
    rendered = pymupdf.Pixmap(str(tmp_path / image.asset_path))
    center = rendered.pixel(rendered.width // 2, rendered.height // 2)
    assert center[0] > 240 and center[1] < 15 and center[2] < 15


def test_cropped_page_keeps_positions_visible(tmp_path):
    document = pymupdf.open()
    page = document.new_page(width=600, height=800)
    page.insert_text((120, 180), "Visible crop text")
    page.set_cropbox(pymupdf.Rect(100, 100, 500, 700))
    source = tmp_path / "crop.pdf"
    document.save(source)
    document.close()
    bundle = parse_paper(source, output_root=tmp_path)
    assert (bundle.pages[0].width, bundle.pages[0].height) == (400, 600)
    text = next(t for t in bundle.texts if "Visible crop text" in t.text)
    assert text.bbox[0] == pytest.approx(20 / 400, abs=0.001)


def test_empty_text_is_partial_not_a_clean_check(tmp_path):
    document = pymupdf.open()
    document.new_page()
    source = tmp_path / "blank.pdf"
    document.save(source)
    document.close()
    bundle = parse_paper(source, output_root=tmp_path)
    assert bundle.extraction_status == "partial"
    assert any(i.code == "NO_TEXT" for i in bundle.issues)
    assert not bundle.confirmed


def test_table_failure_preserves_other_evidence(sample_pdf, tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("injected table failure")

    monkeypatch.setattr(pymupdf.Page, "find_tables", broken)
    bundle = parse_paper(sample_pdf, output_root=tmp_path)
    assert bundle.extraction_status == "partial"
    assert bundle.texts and bundle.images
    assert any(i.code == "TABLE_ERROR" for i in bundle.issues)


def test_existing_run_is_not_overwritten(sample_pdf, tmp_path):
    parse_paper(sample_pdf, output_root=tmp_path, run_id="same_run")
    path = tmp_path / "runs/same_run/bundle.json"
    original = path.read_bytes()
    with pytest.raises(ParseError, match="already exists"):
        parse_paper(sample_pdf, output_root=tmp_path, run_id="same_run")
    assert path.read_bytes() == original


@pytest.mark.parametrize("identifier", ["../outside", "a/b", "bad id", "", "C:temp"])
def test_reject_unsafe_identifiers(sample_pdf, tmp_path, identifier):
    with pytest.raises(ParseError):
        parse_paper(sample_pdf, output_root=tmp_path, run_id=identifier)


def test_corrupt_missing_encrypted_and_non_pdf_inputs(tmp_path):
    with pytest.raises(ParseError, match="not found"):
        parse_paper(tmp_path / "missing.pdf", output_root=tmp_path)
    corrupt = tmp_path / "bad.pdf"
    corrupt.write_bytes(b"this is not PDF")
    with pytest.raises(ParseError, match="Cannot open"):
        parse_paper(corrupt, output_root=tmp_path)
    document = pymupdf.open()
    document.new_page()
    locked = tmp_path / "locked.pdf"
    document.save(locked, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="reader")
    document.close()
    with pytest.raises(ParseError, match="Encrypted"):
        parse_paper(locked, output_root=tmp_path)


def test_manual_regions_and_rows_have_honest_locations(sample_pdf, tmp_path):
    manifest = tmp_path / "regions.json"
    manifest.write_text(
        json.dumps(
            {
                "regions": [
                    {
                        "kind": "image",
                        "page": 2,
                        "bbox": [0.13, 0.22, 0.68, 0.46],
                        "caption": "Chosen plot",
                    },
                    {
                        "kind": "table",
                        "page": 1,
                        "bbox": [0.075, 0.2, 0.775, 0.324],
                        "rows": [["Method", "Accuracy"], ["Model A", "92.5%"]],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    bundle = parse_paper(sample_pdf, output_root=tmp_path, regions_path=manifest)
    assert any(i.caption == "Chosen plot" and i.image_kind == "manual_crop" for i in bundle.images)
    manual = next(t for t in bundle.tables if t.extraction_method == "manual")
    assert manual.bbox is not None
    assert all(c.bbox is None for c in manual.cells)
    assert manual.cells[-1].value == 92.5


def test_invalid_region_page_is_rejected_before_creating_run(sample_pdf, tmp_path):
    manifest = tmp_path / "invalid.json"
    manifest.write_text(json.dumps({"regions": [{"kind": "image", "page": 99, "bbox": [0, 0, 1, 1]}]}))
    with pytest.raises(ParseError, match="outside"):
        parse_paper(sample_pdf, output_root=tmp_path, run_id="bad_region", regions_path=manifest)
    assert not (tmp_path / "runs/bad_region").exists()


@pytest.mark.parametrize(
    "text,expected",
    [
        ("92.5%", (92.5, "percent")),
        ("1,234.5", (1234.5, None)),
        ("-1.2e-3", (-0.0012, None)),
        ("92.5 ± 0.3", (None, None)),
        ("1/2", (None, None)),
        ("--", (None, None)),
        ("inf", (None, None)),
    ],
)
def test_scalar_parsing_preserves_ambiguity(text, expected):
    assert parse_number(text) == expected


def test_bundle_rejects_dangling_evidence_and_unsafe_paths(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path)
    data = bundle.model_dump()
    data["evidence"] = []
    with pytest.raises(ValidationError, match="missing evidence"):
        type(bundle).model_validate(data)
    with pytest.raises(ValidationError, match="relative"):
        Evidence(evidence_id="x", kind="image_region", page=1, bbox=None, asset_path="../outside.png")
    copy = tmp_path / "copy.json"
    save_bundle(bundle, copy)
    assert load_bundle(copy) == bundle


def test_preview_escapes_pdf_text(tmp_path):
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((30, 50), '<script>alert("example")</script>')
    source = tmp_path / "html.pdf"
    document.save(source)
    document.close()
    bundle = parse_paper(source, output_root=tmp_path)
    html = (tmp_path / "runs" / bundle.run_id / "preview.html").read_text(encoding="utf-8")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_cli_handles_non_ascii_paths_and_inspect(sample_pdf, tmp_path):
    source = tmp_path / "论文 样例.pdf"
    source.write_bytes(sample_pdf.read_bytes())
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).parents[1])
    env["PYTHONUTF8"] = "1"
    command = [
        sys.executable,
        "-m",
        "paperlens.pdf",
        "parse",
        str(source),
        "--output-root",
        str(tmp_path),
        "--run-id",
        "cli_test",
    ]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=env)
    assert result.returncode in (0, 1), result.stderr
    data = json.loads(result.stdout)
    assert data["pages"] == 2
    result = subprocess.run(
        [sys.executable, "-m", "paperlens.pdf", "inspect", data["bundle"]],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    assert json.loads(result.stdout)["run_id"] == "cli_test"


def test_limits_are_reported(sample_pdf, tmp_path):
    with pytest.raises(ParseError, match="Page count"):
        parse_paper(sample_pdf, output_root=tmp_path, config=ParseConfig(max_pages=1))
    bundle = parse_paper(sample_pdf, output_root=tmp_path, config=ParseConfig(max_page_pixels=100))
    assert bundle.texts
    assert bundle.extraction_status == "partial"
    assert any(i.code == "IMAGE_ERROR" for i in bundle.issues)


def test_plot_axes_are_not_accepted_as_a_sparse_table(tmp_path):
    document = pymupdf.open()
    page = document.new_page(width=400, height=500)
    for x in [50, 100, 150, 200]:
        page.draw_line((x, 80), (x, 220), color=(0, 0, 0))
    for y in [80, 130, 180, 220]:
        page.draw_line((50, y), (200, y), color=(0, 0, 0))
    page.insert_text((55, 105), "Accuracy")
    page.insert_text((50, 250), "Figure 1: Result curve")
    source = tmp_path / "plot.pdf"
    document.save(source)
    document.close()
    bundle = parse_paper(source, output_root=tmp_path)
    assert not bundle.tables
    assert any(i.image_kind == "figure_region" for i in bundle.images)


def test_three_rule_table_uses_bounded_text_fallback(tmp_path):
    document = pymupdf.open()
    page = document.new_page(width=500, height=600)
    for y in [100, 130, 220]:
        page.draw_line((50, y), (420, y), color=(0, 0, 0))
    rows = [
        ["Method", "Score", "Count"],
        ["Alpha", "92.5", "100"],
        ["Beta", "90.0", "200"],
        ["Gamma", "88.0", "300"],
    ]
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            page.insert_text((60 + c * 130, 120 + r * 27), value, fontsize=11)
    page.insert_text((50, 245), "Table 1: Evaluation results")
    page.insert_text((50, 290), "Unrelated paragraph must not become part of the table.")
    source = tmp_path / "three-lines.pdf"
    document.save(source)
    document.close()
    bundle = parse_paper(source, output_root=tmp_path)
    table = next(t for t in bundle.tables if t.extraction_method == "text")
    assert table.row_count == 4
    assert any(c.text == "92.5" for c in table.cells)
    assert all("Unrelated paragraph" not in c.text for c in table.cells)


def test_ruled_tables_preserve_whole_numbers_and_separate_neighbors(tmp_path):
    source = tmp_path / "neighboring-tables.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=600, height=520)
        # Matching horizontal rules on the left must stop at their own caption.
        for number, x, top in [(1, 40, 80), (2, 330, 80), (3, 40, 192), (4, 40, 304)]:
            row_count = 1 if number == 3 else 2
            offsets = {3: (0, 24, 54), 4: (24,)}.get(number, (0, 24, 74))
            for offset in offsets:
                page.draw_line((x, top + offset), (x + 220, top + offset))
            if number == 4:
                for divider in (x + 100, x + 164):
                    page.draw_line((divider, top), (divider, top + 24))
                    page.draw_line((divider, top + 24.5), (divider, top + 74))
            page.insert_text((x + 4, top + 16), "Method", fontsize=10)
            page.insert_text((x + 109, top + 16), "Dataset A", fontsize=10)
            page.insert_text((x + 175, top + 16), "Dataset B", fontsize=10)
            for row, label in enumerate(("Model Alpha", "Model Beta")[:row_count]):
                y = top + 42 + row * 20
                page.insert_text((x + 4, y), label, fontsize=10)
                page.insert_text((x + 112, y), "68.62" if row == 0 else "71.04", fontsize=10)
                page.insert_text((x + 178, y), f"{number}{row}.12", fontsize=10)
            page.insert_text((x, top + 89), f"Table {number}: Separate results", fontsize=10)
        document.save(source)

    bundle = parse_paper(source, output_root=tmp_path)
    tables = {t.caption.split(":")[0]: t for t in bundle.tables}
    assert set(tables) == {"Table 1", "Table 2", "Table 3", "Table 4"}
    assert tables["Table 1"].bbox[2] < tables["Table 2"].bbox[0]
    assert tables["Table 1"].bbox[3] < tables["Table 3"].bbox[1]
    assert tables["Table 3"].bbox[3] < tables["Table 4"].bbox[1]
    for number in range(1, 5):
        table = tables[f"Table {number}"]
        assert (table.row_count, table.col_count) == (2 if number == 3 else 3, 3)
        assert [c.text for c in table.cells if c.row == 1] == ["Method", "Dataset A", "Dataset B"]
        assert [c.text for c in table.cells if c.row == 2] == ["Model Alpha", "68.62", f"{number}0.12"]
        decimal = next(c for c in table.cells if c.row == 2 and c.col == 2)
        assert decimal.value == 68.62 and decimal.bbox is not None
        assert next(e for e in bundle.evidence if e.evidence_id == decimal.evidence_id).quote == "68.62"


def test_numeric_fallback_flags_both_sides_of_a_cut_decimal():
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((80, 100), "68.62")
        word = pymupdf.Rect(page.get_text("words")[0][:4])
        boundary = word.x0 + word.width * 0.42
        region = word + (-2, -2, 2, 2)
        halves = [
            [(region.x0, region.y0, boundary, region.y1), (boundary, region.y0, region.x1, region.y1)]
        ]
        assert clipped_numeric_cells(page, region, [["68", ".62"]], halves, parse_number) == {
            (1, 1),
            (1, 2),
        }
