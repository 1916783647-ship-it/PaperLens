"""Read pinned Stage2 snapshots and retrieve paper material with source locations."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CATALOG = Path(__file__).resolve().parents[2] / "catalog.json"
CAPTION = re.compile(r"^\s*(?:Table\s+|表\s*)([0-9]+)\s*[:.：]", re.IGNORECASE)
TABLE_REF = re.compile(r"\bTable\s+(\d+)\b|表\s*(\d+)", re.IGNORECASE)


class SnapshotError(ValueError):
    """A catalog or document cannot establish the requested snapshot identity."""


def _inside(root, relative):
    if not isinstance(relative, str) or not relative:
        raise SnapshotError("Expected a nonempty catalog-relative path")
    part = Path(relative)
    if part.is_absolute() or part.drive or ".." in part.parts:
        raise SnapshotError(f"Path is not catalog-relative: {relative}")
    path = (root / part).resolve()
    if not path.is_relative_to(root):
        raise SnapshotError(f"Resolved path escapes the catalog directory: {relative}")
    return path


def _sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _decode(payload):
    record = json.loads(payload)
    if "bundle" in record:
        bundle = record["bundle"]
        if record.get("revision") != bundle.get("bundle_revision"):
            raise SnapshotError("Workspace revision envelope and bundle disagree")
    else:
        bundle = record
    if bundle.get("schema_version") != "0.1":
        raise SnapshotError("Unsupported PaperBundle schema")
    return bundle


def make_catalog_entry(
    catalog_root,
    asset_root,
    bundle_path,
    pdf_path,
    *,
    title=None,
    external_ids=None,
    blocked_tables=None,
):
    """Build one catalog row from an original bundle or a native Workspace revision envelope.

    Paths may be absolute within catalog_root, or relative to catalog_root. The
    caller writes the entry to its catalog. No external identifier is required.
    """
    root = Path(catalog_root).resolve()

    def relative(value):
        path = (root / value).resolve()
        if not path.is_relative_to(root):
            raise SnapshotError("The resource must be stored inside the catalog root")
        return path.relative_to(root).as_posix()

    bp, pdf, assets = relative(bundle_path), relative(pdf_path), relative(asset_root)
    raw = (root / bp).read_bytes()
    data = _decode(raw)
    source = _sha(root / pdf)
    if source != data["source_sha256"]:
        raise SnapshotError("The source PDF does not match PaperBundle.source_sha256")
    return {
        "document_id": data["document_id"],
        "run_id": data["run_id"],
        "revision": data["bundle_revision"],
        "source_sha256": source,
        "bundle_sha256": hashlib.sha256(raw).hexdigest(),
        "bundle_path": bp,
        "pdf_path": pdf,
        "asset_root": assets,
        "title": title,
        "external_ids": deepcopy(external_ids or {}),
        "blocked_tables": deepcopy(blocked_tables or {}),
    }


@dataclass(frozen=True, eq=False)
class Snapshot:
    document_id: str
    run_id: str
    revision: int
    source_sha256: str
    bundle_sha256: str
    asset_root: Path
    pdf_path: Path
    _entry: dict = field(repr=False)
    _data: dict = field(repr=False)

    @property
    def bundle(self):
        return deepcopy(self._data)

    @property
    def blocked_tables(self):
        return deepcopy(self._entry.get("blocked_tables", {}))

    @property
    def identity(self):
        """Portable provenance for spans and mappings. A fresh value can be serialized by callers."""
        return dict(
            document_id=self.document_id,
            pdf_sha256=self.source_sha256,
            run_id=self.run_id,
            bundle_revision=self.revision,
            bundle_sha256=self.bundle_sha256,
        )


def load_bundle(document_id, run_id, revision, *, catalog_path=DEFAULT_CATALOG):
    """Load exactly one revision. Never silently use the latest run or an identically named document."""
    if type(revision) is not int or revision < 1:
        raise SnapshotError("Revision must be a positive integer")
    path = Path(catalog_path).resolve()
    rows = json.loads(path.read_bytes())["snapshots"]
    matches = [
        r
        for r in rows
        if (r["document_id"], r["run_id"], r["revision"]) == (document_id, run_id, revision)
    ]
    if len(matches) != 1:
        raise SnapshotError(f"Expected one matching snapshot; found {len(matches)}")
    entry = matches[0]
    bp, pdf, assets = (
        _inside(path.parent, entry[key]) for key in ("bundle_path", "pdf_path", "asset_root")
    )
    raw = bp.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != entry["bundle_sha256"]:
        raise SnapshotError("Snapshot bytes have changed")
    data = _decode(raw)
    if (data["document_id"], data["run_id"], data["bundle_revision"]) != (document_id, run_id, revision):
        raise SnapshotError("Catalog identity does not match the actual bundle")
    source_hash = _sha(pdf)
    if source_hash != data["source_sha256"] or source_hash != entry["source_sha256"]:
        raise SnapshotError("Source PDF digest mismatch")
    declared_pdf = _inside(assets, data["source_path"])
    if declared_pdf != pdf and declared_pdf.exists() and _sha(declared_pdf) != source_hash:
        raise SnapshotError("The parser's source PDF copy conflicts with the registered original")
    if any(r["source_sha256"] != source_hash for r in rows if r["document_id"] == document_id):
        raise SnapshotError("This document ID is associated with different source PDF hashes")
    if [p["page"] for p in data["pages"]] != list(range(1, data["page_count"] + 1)):
        raise SnapshotError("Missing or unordered page records")
    blocks = entry.get("blocked_tables", {})
    ids = {t["table_id"] for t in data["tables"]}
    if not isinstance(blocks, dict) or any(
        k not in ids or not isinstance(v, str) or not v.strip() for k, v in blocks.items()
    ):
        raise SnapshotError("Invalid QA block for this snapshot's tables")
    return Snapshot(document_id, run_id, revision, source_hash, digest, assets, pdf, entry, data)


def overview(snapshot):
    data = snapshot._data
    return deepcopy(
        {
            "document_id": snapshot.document_id,
            "run_id": snapshot.run_id,
            "revision": snapshot.revision,
            "source_sha256": snapshot.source_sha256,
            "paper_id": data.get("paper_id"),
            "title": snapshot._entry.get("title"),
            "external_ids": snapshot._entry.get("external_ids", {}),
            "source_filename": data.get("source_filename"),
            "page_count": data["page_count"],
            "extraction_status": data["extraction_status"],
            "confirmed": data["confirmed"],
            "headings": [
                {
                    k: b.get(k)
                    for k in ("block_id", "text", "page", "bbox", "evidence_id", "content_kind")
                }
                for b in data["texts"]
                if b.get("content_kind") in ("heading", "title")
            ],
            "tables": [
                {k: t.get(k) for k in ("table_id", "caption", "page", "bbox", "needs_review")}
                for t in data["tables"]
            ],
            "images": [
                {
                    k: i.get(k)
                    for k in ("image_id", "image_kind", "caption", "page", "bbox", "needs_review")
                }
                for i in data["images"]
            ],
            "issues": data["issues"],
            "page_reviews": data.get("page_reviews", []),
        }
    )


def _fold(text):
    """Fold a base character together with its combining marks and retain half-open source intervals."""
    chars, spans = [], []
    i = 0
    while i < len(text):
        j = i + 1
        while j < len(text) and unicodedata.combining(text[j]):
            j += 1
        for c in unicodedata.normalize("NFKC", text[i:j]).casefold():
            if c.isspace():
                if chars and chars[-1] == " ":
                    spans[-1] = (spans[-1][0], j)
                    continue
                c = " "
            chars.append(c)
            spans.append((i, j))
        i = j
    return "".join(chars), spans


def _block(b):
    return deepcopy(
        {
            k: b.get(k)
            for k in ("block_id", "evidence_id", "text", "page", "bbox", "content_kind", "text_quality")
        }
    )


def search_text(snapshot, query, page_range=None, *, field="text"):
    """Find phrases within a single declared field of a single block; never rewrite the returned quote."""
    if field not in {"text", "raw_text"} or not isinstance(query, str) or not query.strip():
        raise ValueError("Choose text or raw_text and provide a nonempty phrase")
    first, last = (1, snapshot._data["page_count"]) if page_range is None else page_range
    if (
        type(first) is not int
        or type(last) is not int
        or not 1 <= first <= last <= snapshot._data["page_count"]
    ):
        raise ValueError("Invalid inclusive PDF page range")
    term = _fold(query.strip())[0]
    hits = []
    for block in snapshot._data["texts"]:
        text = block.get(field)
        if text is None or not first <= block["page"] <= last:
            continue
        folded, spans = _fold(text)
        at = folded.find(term)
        while at != -1:
            end = at + len(term)
            start_pos, end_pos = spans[at][0], spans[end - 1][1]
            # Do not return a partial character from a casefold/ligature expansion.
            if (at == 0 or spans[at - 1] != spans[at]) and (
                end == len(spans) or spans[end] != spans[end - 1]
            ):
                hits.append(
                    {
                        **_block(block),
                        "snapshot": snapshot.identity,
                        "field": field,
                        "start": start_pos,
                        "end": end_pos,
                        "quote": text[start_pos:end_pos],
                        "field_text": text,
                    }
                )
            at = folded.find(term, at + 1)
    return hits


def _by_id(items, key, value):
    matches = [item for item in items if item[key] == value]
    if not matches:
        raise KeyError(f"Unknown {key}: {value}")
    if len(matches) != 1:
        raise SnapshotError(f"Duplicate {key}: {value}")
    return matches[0]


def _column(box):
    if box is None:
        return None
    if box[2] <= 0.55 and (box[0] + box[2]) / 2 < 0.5:
        return "left"
    if box[0] >= 0.45 and (box[0] + box[2]) / 2 > 0.5:
        return "right"
    return "spanning"


def read_context(snapshot, block_ids, window=1):
    """Return spatial candidates per anchor and direction. 'before' and 'after' refer to page geometry."""
    if isinstance(block_ids, str):
        block_ids = [block_ids]
    if type(window) is not int or window < 0:
        raise ValueError("window must be a nonnegative integer")
    blocks = snapshot._data["texts"]
    result = []
    for block_id in block_ids:
        anchor = _by_id(blocks, "block_id", block_id)
        box = anchor["bbox"]
        col = _column(box)
        record = {
            "anchor": _block(anchor),
            "column_hint": col,
            "before": [],
            "after": [],
            "alternatives": [],
            "order_guaranteed": False,
            "ambiguous": False,
        }
        result.append(record)
        if not window:
            continue
        if box is None:
            record.update(ambiguous=True, reason="anchor_has_no_geometry")
            continue
        page = anchor["page"]
        near = [b for b in blocks if b["page"] == page and b["bbox"] and b is not anchor]
        for direction in ("before", "after"):
            before = direction == "before"
            vertical = [
                b for b in near if (b["bbox"][3] <= box[1] if before else b["bbox"][1] >= box[3])
            ]
            ordered = sorted(vertical, key=lambda b: -b["bbox"][3] if before else b["bbox"][1])
            same = [b for b in ordered if _column(b["bbox"]) == col]
            record[direction] = [_block(b) for b in same[:window]]
            # A full-width item can separate regions on either side of a two-column layout.
            boundaries = (
                [b for b in ordered if _column(b["bbox"]) != "spanning"]
                if col == "spanning"
                else [b for b in ordered if _column(b["bbox"]) == "spanning"]
            )
            if len(same) >= window:
                limit = abs(
                    (same[window - 1]["bbox"][3] - box[1])
                    if before
                    else (same[window - 1]["bbox"][1] - box[3])
                )
                boundaries = [
                    b
                    for b in boundaries
                    if abs((b["bbox"][3] - box[1]) if before else (b["bbox"][1] - box[3])) <= limit
                ]

            groups = [("column_or_spanning_boundary", boundaries)]
            if len(same) < window:
                if (before and col == "right") or (not before and col == "left"):
                    other = [b for b in near if _column(b["bbox"]) == ("left" if before else "right")]
                    groups.append(
                        (
                            "possible_other_column_continuation",
                            sorted(other, key=lambda b: -b["bbox"][3] if before else b["bbox"][1]),
                        )
                    )
                adjacent = [b for b in blocks if b["page"] == page + (-1 if before else 1) and b["bbox"]]
                # Keep the two columns separate. Geometric proximity cannot decide page continuation.
                for hint in ("left", "right", "spanning"):
                    group = [b for b in adjacent if _column(b["bbox"]) == hint]
                    groups.append(
                        (
                            "adjacent_page_" + hint,
                            sorted(group, key=lambda b: -b["bbox"][3] if before else b["bbox"][1]),
                        )
                    )
            for reason, items in groups:
                if items:
                    record["alternatives"].append(
                        {
                            "direction": direction,
                            "reason": reason,
                            "blocks": [_block(b) for b in items[:window]],
                        }
                    )
        overlaps = [
            b
            for b in near
            if _column(b["bbox"]) == col and b["bbox"][1] < box[3] and b["bbox"][3] > box[1]
        ]
        if overlaps:
            record["alternatives"].append(
                {
                    "direction": "unresolved",
                    "reason": "overlapping_vertical_ranges",
                    "blocks": [_block(b) for b in overlaps[:window]],
                }
            )
        record["ambiguous"] = bool(record["alternatives"]) or col == "spanning"
    return result


def _page(snapshot, number):
    pages = snapshot._data["pages"]
    if type(number) is not int or not 1 <= number <= len(pages):
        raise KeyError(f"Unknown PDF page: {number}")
    page = pages[number - 1]
    name = page.get("preview_path")
    path = _inside(snapshot.asset_root, name) if name else None
    return {
        "page": number,
        "page_label": page["page_label"],
        "preview_path": str(path) if path and path.is_file() else None,
        "source_pdf": str(snapshot.pdf_path),
        "coordinate_system": snapshot._data["coordinate_system"],
    }


def get_table(snapshot, table_id):
    return deepcopy(_by_id(snapshot._data["tables"], "table_id", table_id))


def _related_issues(snapshot, page, ids):
    return deepcopy(
        [
            i
            for i in snapshot._data["issues"]
            if set(i.get("target_ids", [])) & ids or (i.get("page") == page and not i.get("target_ids"))
        ]
    )


def find_tables(snapshot, number):
    """Resolve a printed table number to a candidate list, never directly to a selected table."""
    n = str(number)
    if not re.fullmatch("[1-9][0-9]*", n):
        raise ValueError("Expected a positive printed table number")

    def matches(text):
        hit = CAPTION.match(text or "")
        return hit is not None and hit[1] == n

    captions = [_block(b) for b in snapshot._data["texts"] if matches(b["text"])]
    ids = {b["block_id"] for b in captions}
    tables = []
    for t in snapshot._data["tables"]:
        if matches(t.get("caption")) or t.get("caption_block_id") in ids:
            tables.append(
                {
                    **deepcopy(
                        {
                            k: t.get(k)
                            for k in (
                                "table_id",
                                "page",
                                "bbox",
                                "caption",
                                "caption_block_id",
                                "row_count",
                                "col_count",
                                "needs_review",
                                "extraction_method",
                            )
                        }
                    ),
                    "issues": _related_issues(snapshot, t["page"], {t["table_id"]}),
                    "blocked_reason": snapshot.blocked_tables.get(t["table_id"]),
                    **_page(snapshot, t["page"]),
                }
            )
    if tables:
        status = "unique" if len(tables) == 1 else "multiple"
    else:
        status = "caption_only" if captions else "not_found"
    return {
        "printed_number": n,
        "status": status,
        "tables": tables,
        "caption_blocks": captions,
        "caption_issues": deepcopy(
            [
                i
                for i in snapshot._data["issues"]
                if i.get("page") in {b["page"] for b in captions} and i.get("stage") == "tables"
            ]
        ),
    }


def table_references(snapshot, block_id):
    block = _by_id(snapshot._data["texts"], "block_id", block_id)
    refs = []
    for m in TABLE_REF.finditer(block["text"]):
        refs.append(
            dict(
                block_id=block_id,
                snapshot=snapshot.identity,
                field="text",
                start=m.start(),
                end=m.end(),
                quote=m[0],
                **find_tables(snapshot, m[1] or m[2]),
            )
        )
    return refs


def table_sources(snapshot, table_id, *, window=1):
    t = get_table(snapshot, table_id)
    number = CAPTION.match(t.get("caption") or "")
    caption_id = t.get("caption_block_id")
    caption = _by_id(snapshot._data["texts"], "block_id", caption_id) if caption_id else None
    if not number and caption:
        number = CAPTION.match(caption["text"])
    candidates = [caption] if caption else []
    if number and not caption:
        for b in snapshot._data["texts"]:
            printed = CAPTION.match(b["text"])
            if b["page"] == t["page"] and printed and printed[1] == number[1]:
                candidates.append(b)
    refs = []
    if number:
        for b in snapshot._data["texts"]:
            if CAPTION.match(b["text"]):
                continue
            if any((m[1] or m[2]) == number[1] for m in TABLE_REF.finditer(b["text"])):
                refs.append(_block(b))
    return {
        "table": t,
        "page_view": _page(snapshot, t["page"]),
        "caption": t.get("caption"),
        "caption_block": _block(caption) if caption else None,
        "printed_number": number[1] if number else None,
        "caption_candidates": [_block(b) for b in candidates],
        "caption_candidate_basis": "parser_link" if caption else "same_page_and_printed_number",
        "caption_context_candidates": read_context(
            snapshot, [b["block_id"] for b in candidates], window
        ),
        "mentioning_blocks": refs,
        "issues": _related_issues(snapshot, t["page"], {table_id}),
        "blocked_reason": snapshot.blocked_tables.get(table_id),
    }


def locate(snapshot, evidence_id):
    """Locate a real object or page. A missing cell rectangle degrades to a table or page rectangle."""
    data = snapshot._data
    if type(evidence_id) is int:
        return dict(
            requested_id=evidence_id,
            located_by=evidence_id,
            precision="page",
            bbox=None,
            **_page(snapshot, evidence_id),
        )
    for table in data["tables"]:
        if table["table_id"] == evidence_id:
            precision = "table" if table["bbox"] is not None else "page"
            return dict(
                requested_id=evidence_id,
                located_by=evidence_id if table["bbox"] is not None else table["page"],
                precision=precision,
                bbox=deepcopy(table["bbox"]),
                quote=table.get("caption"),
                table_id=evidence_id,
                **_page(snapshot, table["page"]),
            )
    for item in [*data["texts"], *data["images"]]:
        if evidence_id in (item.get("block_id"), item.get("image_id")) and evidence_id is not None:
            return {**locate(snapshot, item["evidence_id"]), "requested_id": evidence_id}
    e = _by_id(data["evidence"], "evidence_id", evidence_id)
    result = {
        **deepcopy(e),
        **_page(snapshot, e["page"]),
        "requested_id": evidence_id,
        "located_by": evidence_id,
    }
    if e["bbox"] is not None:
        result["precision"] = {
            "text": "text_block",
            "table_cell": "cell",
            "image_region": "image_region",
        }[e["kind"]]
        return result
    if e["kind"] == "table_cell":
        table = _by_id(data["tables"], "table_id", e["table_id"])
        if table["bbox"] is not None and table["page"] == e["page"]:
            result.update(precision="table", bbox=deepcopy(table["bbox"]), located_by=table["table_id"])
            return result
    result.update(precision="page", located_by=e["page"])
    return result
