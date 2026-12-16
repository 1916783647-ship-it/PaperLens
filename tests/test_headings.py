from __future__ import annotations

from types import SimpleNamespace

import pymupdf

from paperlens.pdf.text_extraction import extract_text_regions


def line(text, box, *, size=10, font="Times-Roman", flags=4, direction=(1, 0)):
    return {
        "bbox": box,
        "dir": direction,
        "spans": [
            {
                "text": text,
                "bbox": box,
                "font": font,
                "size": size,
                "flags": flags,
            }
        ],
    }


def block(number, *lines):
    rect = pymupdf.Rect(lines[0]["bbox"])
    for row in lines[1:]:
        rect |= row["bbox"]
    return {"number": number, "type": 0, "bbox": tuple(rect), "lines": list(lines)}


def page(blocks, *, number=0):
    return SimpleNamespace(
        number=number,
        rect=pymupdf.Rect(0, 0, 600, 800),
        cropbox=pymupdf.Rect(0, 0, 600, 800),
        get_text=lambda *args, **kwargs: {"blocks": blocks},
    )


def body(number=10):
    return block(
        number,
        line(
            "This ordinary paragraph contains enough normal body words to establish the body font size.",
            (60, 300, 540, 312),
        ),
    )


def test_multiline_paper_title_merges_and_keeps_authors_separate():
    source = page(
        [
            block(
                0,
                line(
                    "A Complete Study of Continual Learning",
                    (90, 80, 510, 98),
                    size=18,
                    font="Times-Bold",
                    flags=20,
                ),
            ),
            block(
                1,
                line(
                    "for Vision Language Models",
                    (145, 101, 455, 119),
                    size=18,
                    font="Times-Bold",
                    flags=20,
                ),
            ),
            block(
                2, line("Alice Author and Bob Author", (190, 155, 410, 165), font="Times-Bold", flags=20)
            ),
            body(),
        ]
    )
    regions = extract_text_regions(source)
    titles = [r for r in regions if r.kind == "title"]
    assert len(titles) == 1
    assert titles[0].text == "A Complete Study of Continual Learning for Vision Language Models"
    assert titles[0].raw_text.count("\n") == 1
    assert tuple(titles[0].rect) == (90, 80, 510, 119)
    assert not titles[0].needs_source
    assert next(r for r in regions if "Alice" in r.text).kind == "paragraph"


def test_heading_number_and_label_split_from_preceding_paragraph():
    source = page(
        [
            block(
                0,
                line("An ordinary paragraph ending here.", (60, 70, 450, 82)),
                line("2", (60, 95, 67, 107), size=12, font="Times-Bold", flags=20),
                line("Related Work", (80, 95, 160, 107), size=12, font="Times-Bold", flags=20),
            ),
            body(),
        ],
        number=2,
    )
    regions = extract_text_regions(source)
    assert regions[0].text == "An ordinary paragraph ending here."
    assert regions[0].kind == "paragraph" and regions[0].rect.y1 == 82
    heading = next(r for r in regions if r.kind == "heading")
    assert heading.text == "2 Related Work"
    assert heading.raw_text == "2\nRelated Work"
    assert tuple(heading.rect) == (60, 95, 160, 107)


def test_same_size_subsection_number_and_name_are_one_heading():
    source = page(
        [
            block(
                0,
                line("3.1", (60, 100, 77, 110), font="Times-Bold", flags=20),
                line("Preliminaries", (85, 100, 155, 110), font="Times-Bold", flags=20),
            ),
            body(),
        ],
        number=2,
    )
    heading = next(r for r in extract_text_regions(source) if r.kind == "heading")
    assert heading.text == "3.1 Preliminaries"


def test_adjacent_headings_and_body_paragraphs_do_not_merge():
    source = page(
        [
            block(0, line("3 Methodology", (60, 100, 200, 112), size=12, font="Times-Bold", flags=20)),
            block(
                1, line("3.1 Preliminaries", (60, 116, 200, 128), size=12, font="Times-Bold", flags=20)
            ),
            block(2, line("First ordinary paragraph.", (60, 145, 450, 157))),
            block(3, line("Second ordinary paragraph.", (60, 160, 450, 172))),
            body(),
        ],
        number=2,
    )
    regions = extract_text_regions(source)
    assert [r.text for r in regions[:4]] == [
        "3 Methodology",
        "3.1 Preliminaries",
        "First ordinary paragraph.",
        "Second ordinary paragraph.",
    ]
    assert [r.kind for r in regions[:4]] == ["heading", "heading", "paragraph", "paragraph"]


def test_caption_affiliation_and_vertical_watermark_are_not_paper_title():
    source = page(
        [
            block(
                0, line("arXiv identifier and revision", (15, 60, 35, 280), size=20, direction=(0, -1))
            ),
            block(
                1,
                line(
                    "Figure 1: Important experiment overview",
                    (80, 70, 520, 88),
                    size=18,
                    font="Times-Bold",
                    flags=20,
                ),
            ),
            block(
                2,
                line(
                    "University of Example Laboratory",
                    (100, 100, 500, 118),
                    size=18,
                    font="Times-Bold",
                    flags=20,
                ),
            ),
            body(),
        ]
    )
    assert not any(r.kind == "title" for r in extract_text_regions(source))


def test_later_page_large_heading_is_not_paper_title():
    source = page(
        [
            block(
                0, line("Experimental Results", (120, 80, 480, 98), size=18, font="Times-Bold", flags=20)
            ),
            body(),
        ],
        number=5,
    )
    regions = extract_text_regions(source)
    assert regions[0].kind == "heading"


def test_heading_splits_preserve_their_own_precise_render_bounds():
    source = page(
        [
            block(
                0,
                line("A paragraph with x = y.", (60, 70, 450, 82)),
                line("4 Evaluation", (60, 100, 200, 112), size=12, font="Times-Bold", flags=20),
            ),
            body(),
        ],
        number=3,
    )
    regions = extract_text_regions(source)
    mixed = next(r for r in regions if r.kind == "mixed")
    assert mixed.render_rect.y1 < 100
    assert next(r for r in regions if r.kind == "heading").text == "4 Evaluation"


def test_title_does_not_set_the_body_font_baseline_on_a_sparse_first_page():
    source = page(
        [
            block(
                0,
                line(
                    "An Important and Rather Long Paper Title About Learning",
                    (70, 80, 530, 98),
                    size=18,
                    font="Times-Bold",
                    flags=20,
                ),
            ),
            block(
                1,
                line("A Second Title Line", (175, 101, 425, 119), size=18, font="Times-Bold", flags=20),
            ),
            block(2, line("Alice and Bob at Example University", (175, 150, 425, 160))),
        ]
    )
    titles = [r for r in extract_text_regions(source) if r.kind == "title"]
    assert len(titles) == 1 and "Second Title Line" in titles[0].text


def test_bold_table_numbers_do_not_become_headings():
    source = page(
        [
            block(0, line("86.99 81.95", (60, 100, 180, 112), size=12, font="Times-Bold", flags=20)),
            block(1, line("0.191", (60, 125, 110, 137), size=12, font="Times-Bold", flags=20)),
            body(),
        ],
        number=7,
    )
    assert not any(r.kind == "heading" for r in extract_text_regions(source))


def test_appendix_section_number_is_joined_with_its_heading():
    source = page(
        [
            block(
                0,
                line("A.1.1", (60, 100, 85, 110), font="Times-Bold", flags=20),
                line("Exemplar selection", (95, 100, 210, 110), font="Times-Bold", flags=20),
            ),
            body(),
        ],
        number=17,
    )
    heading = next(r for r in extract_text_regions(source) if r.kind == "heading")
    assert heading.text == "A.1.1 Exemplar selection"


def test_heading_number_drawn_after_its_name_keeps_visual_reading_order():
    source = page(
        [
            block(
                0,
                line("Related Work", (80, 95, 160, 107), size=12, font="Times-Bold", flags=20),
                line("2", (60, 95, 67, 107), size=12, font="Times-Bold", flags=20),
            ),
            body(),
        ],
        number=2,
    )
    heading = next(r for r in extract_text_regions(source) if r.kind == "heading")
    assert heading.text == "2 Related Work"
    assert heading.raw_text == "Related Work\n2"
