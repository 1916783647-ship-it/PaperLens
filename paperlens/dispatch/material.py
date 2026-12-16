"""Build multi-source materials from selected, revision-pinned PaperBundle sources."""

import json
import re
import unicodedata
from pathlib import Path

from paperlens.numeric.sources import Sources

from .grid import MappingError, _cell_origin, _digest, _require, _spans, build_numeric_task
from .papers import get_table

ROOT = Path(__file__).resolve().parent
LIGATURES = str.maketrans({"ﬁ": "fi", "ﬂ": "fl", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl"})


def projection(text, dehyphen=False):
    """Return text and half-open offsets into the actual field, in Unicode characters."""
    result, index = [], []
    for m in re.finditer(r"(?<=[^\W\d_])-\r?\n(?=[^\W\d_])|\s+|[^\s][\u0300-\u036f]*", text):
        token = m[0]
        if token.startswith("-") and "\n" in token:
            token = "" if dehyphen is True else "- " if dehyphen == "space" else "-"
        part = " " if token.isspace() else unicodedata.normalize("NFC", token).translate(LIGATURES)
        result.append(part)
        index.extend([(m.start(), m.end())] * len(part))
    return "".join(result), index


def resolve(block, spec):
    q = spec.get("quote")
    _require(isinstance(q, str) and q.strip(), "Missing quotation")
    for field, join in (("text", False), ("raw_text", False), ("raw_text", "space"), ("raw_text", True)):
        original = block.get(field)
        if not original:
            continue
        text, offset = projection(original, join)
        needle = projection(q.strip(), join)[0]
        if not needle:
            continue
        hits = []
        pos = text.find(needle)
        while pos >= 0:
            end = pos + len(needle)
            if (pos == 0 or offset[pos - 1] != offset[pos]) and (
                end == len(text) or offset[end - 1] != offset[end]
            ):
                hits.append((offset[pos][0], offset[end - 1][1]))
            pos = text.find(needle, pos + 1)
        if hits:
            n = spec.get("occurrence", 1)
            _require(len(hits) == 1 or "occurrence" in spec, "Ambiguous repeated quote")
            _require(type(n) is int and 1 <= n <= len(hits), "Invalid occurrence")
            a, b = hits[n - 1]
            return dict(
                block_id=block["block_id"],
                field=field,
                start=a,
                end=b,
                quote=original[a:b],
                requested_quote=q,
                match="exact" if q == original[a:b] else "layout",
                **{k: block[k] for k in ("page", "bbox", "evidence_id")},
            )
    raise MappingError("Quote does not occur in " + block["block_id"])


def profile(snapshot, tid):
    return next(
        (
            p
            for p in json.loads((ROOT / "headers.json").read_bytes())
            if p["table_id"] == tid and p["snapshot"] == snapshot.identity
        ),
        {},
    )


def header_paths(table, rows, reviewed):
    width = table["col_count"]
    _require(
        isinstance(rows, list)
        and rows
        and all(type(r) is int for r in rows)
        and rows == list(range(1, len(rows) + 1))
        and len(rows) < table["row_count"],
        "Invalid leading header rows",
    )
    _require(not reviewed.get("blocked"), reviewed.get("blocked", "Unusable grid"))
    if "rows" in reviewed:
        _require(rows == reviewed["rows"], "Selected tiers differ from verified PDF header")
    cells = {(c["row"], c["col"]): c for c in table["cells"]}
    if "parent_columns" in reviewed:
        return [
            [*([cells[1, p]] if p else []), cells[2, j]]
            for j, p in enumerate(reviewed["parent_columns"], 1)
        ]
    paths = []
    for j in range(1, width + 1):
        path = []
        for r in rows:
            c = cells[r, j]
            if len(rows) == 1 or c["text"].strip():
                path.append(c)
                continue
            origins = [
                v
                for v in table["cells"]
                if v["text"].strip()
                and v["row"] <= r < v["row"] + v.get("row_span", 1)
                and v["col"] <= j < v["col"] + v.get("col_span", 1)
            ]
            _require(
                len(origins) == 1,
                "Blank header tier needs an explicit merged origin or verified PDF header",
            )
            if origins[0] not in path:
                path.append(origins[0])
        paths.append(path)
    return paths


def build(snapshot, spans, tids, headers, text_ids, table_context=None):
    identity = snapshot.identity
    table_context = table_context or {}
    _require(
        isinstance(tids, list) and len(set(tids)) == len(tids) and set(headers) == set(tids),
        "Table/header selections differ",
    )
    _require(isinstance(text_ids, list) and len(set(text_ids)) == len(text_ids), "Duplicate text source")
    _require(set(table_context) <= set(tids), "Unbound table context")
    tids = sorted(tids)
    text_ids = sorted(text_ids)
    blocks = {b["block_id"]: b for b in snapshot.bundle["texts"]}
    claims = _spans(blocks, spans, identity)
    _require(claims, "No claim")
    for prev, cur in zip(claims, claims[1:]):
        if prev["block_id"] == cur["block_id"]:
            _require(
                prev["field"] == cur["field"]
                and cur["start"] >= prev["end"]
                and not blocks[cur["block_id"]][cur["field"]][prev["end"] : cur["start"]].strip(),
                "Discontinuous claim",
            )
    tables = []
    rawmaps = {}
    for tid in tids:
        table = get_table(snapshot, tid)
        tier = headers[tid]
        _require(isinstance(tier, dict) and set(tier) == {"rows"}, "Expected rows in header selection")
        rows = tier["rows"]
        paths = header_paths(table, rows, profile(snapshot, tid))
        # S1 validates every original cell against its PaperBundle evidence record.
        base, m = build_numeric_task(snapshot, spans, tid, {"rows": [1]}, table_context.get(tid, []))
        names = [" / ".join(c["text"] for c in path) for path in paths]
        cellmap = {
            f"r0c{j}": dict(display=v, origins=[_cell_origin(c) for c in paths[j - 1]])
            for j, v in enumerate(names, 1)
        }
        data = base["table_content_values"][len(rows) - 1 :]
        for i, line in enumerate(data, 1):
            for j, _ in enumerate(line, 1):
                cellmap[f"r{i}c{j}"] = dict(
                    display=line[j - 1], origins=m["cells"][f"r{i + len(rows) - 1}c{j}"]["origins"]
                )
        row = {k: base[k] for k in ("table_id", "table_caption", "table_notes", "context")}
        row.update(
            table_column_names=names, table_content_values=data, cell_map=cellmap, source=identity
        )

        def loc(b):
            return {k: b[k] for k in ("block_id", "page", "bbox", "evidence_id")}

        cap = blocks.get(table.get("caption_block_id"))
        if cap:
            row["caption_location"] = loc(cap)
        row["note_locations"] = [loc(z) for z in m["contexts"] if z["role"] == "note"]
        row["context_locations"] = [loc(z) for z in m["contexts"] if z["role"] == "context"]
        tables.append(row)
        rawmaps[tid] = cellmap
    evidence = []
    for bid in text_ids:
        _require(bid in blocks, "Unknown text evidence: " + str(bid))
        b = blocks[bid]
        evidence.append({k: b[k] for k in ("block_id", "page", "bbox", "evidence_id", "text")})
    kind = "mixed" if tables and evidence else "table" if tables else "text"
    selection = dict(
        spans=claims, tids=tids, headers=headers, text_ids=text_ids, table_context=table_context
    )
    task = dict(
        task_type=kind,
        claim=" ".join(s["quote"] for s in claims),
        claim_spans=claims,
        source=identity,
        tables=tables,
        text_evidence=evidence,
        context="",
    )
    task["task_id"] = "s21-" + _digest(task)
    Sources(task)
    return task, dict(
        snapshot=identity,
        task_id=task["task_id"],
        task_sha256=_digest(task),
        selection=selection,
        cells=rawmaps,
        blocks=evidence,
        claims=claims,
    )


def map_detection(snapshot, mapping, result):
    task, actual = build(snapshot, **mapping["selection"])
    _require(
        actual == mapping
        and result.get("source") == snapshot.identity
        and result.get("task_id") == task["task_id"],
        "Result or mapping belongs to another task/revision",
    )
    ids = set(result["evidence_check_ids"])
    facts = []
    for f in result["checks"]:
        operands = []
        for o in f.get("operands", []):
            ref = o["source_ref"]
            if ref["type"] == "cell":
                card = mapping["cells"][ref["table_id"]][ref["ref"]]
                _require(card["display"] == o["raw"], "Detached original cell")
                operands.append(
                    dict(kind="python_table_cell", table_id=ref["table_id"], ref=ref["ref"], **card)
                )
            else:
                claimed = o.get("reported_source", {})
                candidate = next(
                    (b for b in task["text_evidence"] if b["block_id"] == claimed.get("block_id")), None
                )
                operands.append(
                    dict(
                        kind="llm_extracted_unverified",
                        value=o["raw"],
                        claimed_source=claimed,
                        reported_block=candidate,
                        verified_value_location=None,
                    )
                )
        facts.append(
            dict(
                check_id=f["check_id"],
                adopted=f["check_id"] in ids,
                status=f["execution_status"],
                computation=f.get("arithmetic_basis"),
                operands=operands,
            )
        )
    return dict(
        snapshot=snapshot.identity,
        claims=mapping["claims"],
        facts=facts,
        model_evidence=result["model_evidence"],
        sources=result["evidence_sources"],
        method=result["decision_method"],
        unresolved_parts=result["unresolved_parts"],
        summary=result["summary"],
    )
