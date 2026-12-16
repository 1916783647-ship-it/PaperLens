"""Build one table and its cell mapping and independently trace its numeric evidence to a paper snapshot."""

import json
from copy import deepcopy
from hashlib import sha256

from .papers import get_table, locate


class MappingError(ValueError):
    """The selected material cannot be converted or traced without guessing."""


def _digest(obj):
    serialized = json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return sha256(serialized.encode("utf8")).hexdigest()


def _require(condition, message):
    if not condition:
        raise MappingError(message)


def _span(blocks, selection, identity):
    _require(isinstance(selection, dict), "Each text source needs a block_id, start and end")
    if "snapshot" in selection:
        origin = selection["snapshot"]
        _require(
            isinstance(origin, dict)
            and type(origin.get("bundle_revision")) is int
            and origin == identity,
            "Text selection belongs to another snapshot or has incomplete snapshot identity",
        )
    block = blocks.get(selection.get("block_id"))
    _require(block is not None, "Unknown text block")
    field = selection.get("field", "text")
    _require(field in ("text", "raw_text"), "Unsupported source text field")
    text = block.get(field)
    start, end = selection.get("start"), selection.get("end")
    _require(
        isinstance(text, str)
        and type(start) is int
        and type(end) is int
        and 0 <= start < end <= len(text),
        "Text span is empty, unavailable or outside its original field",
    )
    quote = text[start:end]
    _require(
        quote.strip() and selection.get("quote", quote) == quote, "Source quote does not match text span"
    )
    # Search results can be used directly, including their identity and location.
    for key in ("evidence_id", "page", "bbox"):
        _require(key not in selection or selection[key] == block[key], "Stale text match: " + key)
    return dict(
        block_id=block["block_id"],
        field=field,
        start=start,
        end=end,
        quote=quote,
        evidence_id=block["evidence_id"],
        page=block["page"],
        bbox=block["bbox"],
    )


def _spans(blocks, selections, identity):
    _require(isinstance(selections, (list, tuple)), "Text selections must be a sequence")
    return [_span(blocks, selection, identity) for selection in selections]


def _grid(table, header):
    _require(isinstance(header, dict) and set(header) <= {"rows", "paths"}, "Invalid header selection")
    rows = header.get("rows")
    _require(
        isinstance(rows, list)
        and rows
        and all(type(n) is int for n in rows)
        and rows == list(range(1, len(rows) + 1))
        and len(rows) < table["row_count"],
        "Select contiguous leading header rows; a data row must remain",
    )
    width = table["col_count"]
    cells = {(c["row"], c["col"]): c for c in table["cells"]}
    _require(
        len(cells) == len(table["cells"]) == table["row_count"] * width
        and all((r, j) in cells for r in range(1, table["row_count"] + 1) for j in range(1, width + 1)),
        "Nonrectangular table or ambiguous missing/duplicate cells; review the original",
    )
    _require(
        all(c["page"] == table["page"] for c in cells.values()),
        "Cross-page table requires an explicitly reconciled source table",
    )
    _require(
        all(isinstance(c["text"], str) for c in cells.values()), "A source cell lacks its original text"
    )
    paths = header.get("paths")
    if paths is None:
        paths = [[[r, col] for r in rows] for col in range(1, width + 1)]
        if len(rows) > 1:
            _require(
                all(cells[tuple(rc)]["text"].strip() for path in paths for rc in path),
                "Blank tier in a multilevel header; supply explicit supported header paths or review",
            )
    _require(
        isinstance(paths, list) and len(paths) == width, "One source header path is needed per column"
    )
    headers = []
    for col, path in enumerate(paths, 1):
        _require(isinstance(path, list) and path, "An empty header path cannot locate a column")
        prev = 0
        selected = []
        for rc in path:
            _require(
                isinstance(rc, list)
                and len(rc) == 2
                and all(type(n) is int for n in rc)
                and rc[1] == col
                and rc[0] in rows
                and rc[0] > prev,
                "Header paths require ordered source cells in the selected column; merged parents need review",
            )
            selected.append(cells[tuple(rc)])
            prev = rc[0]
        _require(
            all(not cells[r, col]["text"].strip() or r in [c["row"] for c in selected] for r in rows),
            "Header selection drops a nonempty source tier",
        )
        if len(rows) > 1:
            _require(
                all(c["text"].strip() for c in selected),
                "Empty multilevel header cannot establish a label",
            )
        headers.append(selected)
    return rows, cells, headers


def _cell_origin(cell):
    return {k: deepcopy(cell[k]) for k in ("row", "col", "text", "evidence_id", "page", "bbox")}


def build_numeric_task(snapshot, claim_spans, table_id, header_selection, context_refs=()):
    """Return (NumericTask dictionary, JSON sidecar). Coordinates always belong to this exact snapshot."""
    _require(isinstance(table_id, str) and table_id, "An explicit internal table ID is required")
    if table_id in snapshot.blocked_tables:
        raise MappingError("Table withheld following review: " + snapshot.blocked_tables[table_id])
    bundle = snapshot.bundle
    table = get_table(snapshot, table_id)
    blocks = {b["block_id"]: b for b in bundle["texts"]}
    identity = snapshot.identity
    claims = _spans(blocks, claim_spans, identity)
    _require(claims, "Choose one or more actual claim spans")
    for i, item in enumerate(claims):
        for previous in claims[:i]:
            if (item["field"], item["block_id"]) == (previous["field"], previous["block_id"]):
                _require(
                    item["start"] >= previous["end"], "Claim spans overlap or reverse within a block"
                )
    contexts = _spans(blocks, context_refs, identity)
    for ref, origin in zip(context_refs, contexts):
        _require(ref.get("role") in ("context", "note"), "A context span needs role note or context")
        origin["role"] = ref["role"]

    rows, cells, header_cells = _grid(table, header_selection)
    evidence = {e["evidence_id"]: e for e in bundle["evidence"]}
    for cell in cells.values():
        e = evidence.get(cell["evidence_id"])
        _require(
            e is not None
            and e.get("kind") == "table_cell"
            and e.get("table_id") == table_id
            and e.get("quote") == cell["text"]
            and all(e.get(k) == cell[k] for k in ("page", "bbox", "row", "col")),
            "Source cell is detached from its original evidence record",
        )
    names = [" / ".join(c["text"] for c in path) for path in header_cells]
    mapped = {}
    for col, (name, path) in enumerate(zip(names, header_cells), 1):
        mapped[f"r0c{col}"] = dict(
            display=name,
            numeric_field=["table_column_names", col - 1],
            origins=[_cell_origin(c) for c in path],
        )
    values = []
    for raw_row in range(len(rows) + 1, table["row_count"] + 1):
        r = raw_row - len(rows)
        row = []
        for col in range(1, table["col_count"] + 1):
            cell = cells[raw_row, col]
            row.append(cell["text"])
            mapped[f"r{r}c{col}"] = dict(
                display=cell["text"],
                numeric_field=["table_content_values", r - 1, col - 1],
                origins=[_cell_origin(cell)],
            )
        values.append(row)

    def selector(s):
        return {k: s[k] for k in ("block_id", "field", "start", "end", "role") if k in s}

    selected = dict(
        claim_spans=[selector(s) for s in claims],
        table_id=table_id,
        header_selection=deepcopy(header_selection),
        context_refs=[selector(s) for s in contexts],
    )
    task_id = "s1-" + _digest([identity, selected])
    source = dict(identity, table_id=table_id)
    task = dict(
        task_id=task_id,
        table_id=table_id,
        claim=" ".join(s["quote"] for s in claims),
        table_caption=table.get("caption") or "",
        table_column_names=names,
        table_content_values=values,
        table_notes=[s["quote"] for s in contexts if s["role"] == "note"],
        context="\n".join(s["quote"] for s in contexts if s["role"] == "context"),
        source=source,
    )
    caption = dict(
        text=task["table_caption"],
        table_id=table_id,
        page=table["page"],
        bbox=table["bbox"],
        caption_block_id=table.get("caption_block_id"),
    )
    mapping = dict(
        schema="s1.numeric-map.v1",
        task_id=task_id,
        table_id=table_id,
        snapshot=identity,
        task_sha256=_digest(task),
        selection=selected,
        claims=claims,
        contexts=contexts,
        caption=caption,
        cells=mapped,
        table_needs_review=table.get("needs_review", False),
    )
    return task, mapping


def _leaves(tree, path):
    if not isinstance(tree, dict):
        return
    if tree.get("op") == "cell":
        yield path, tree.get("ref")
    for name in ("left", "right"):
        if name in tree:
            yield from _leaves(tree[name], path + [name])
    for i, child in enumerate(tree.get("items", [])):
        yield from _leaves(child, path + ["items", i])


def map_result(snapshot, mapping, numeric_result):
    """Locate final and local evidence separately, without making a new verdict."""
    _require(
        isinstance(mapping, dict) and isinstance(numeric_result, dict),
        "Expected a mapping and a NumericResult",
    )
    selected = mapping.get("selection")
    _require(
        isinstance(selected, dict)
        and set(selected) == {"claim_spans", "table_id", "header_selection", "context_refs"},
        "Incomplete mapping selection",
    )
    task, rebuilt = build_numeric_task(snapshot, **selected)
    _require(
        rebuilt == mapping, "Mapping differs from this document, run, revision or its selected evidence"
    )
    result = numeric_result
    _require(
        all(result.get(k) == task[k] for k in ("task_id", "table_id", "source")),
        "Result does not belong to the mapped task, table and paper source",
    )

    def mapped_ref(ref):
        _require(isinstance(ref, str), "Malformed source reference")
        if ref in mapped_cells:
            entry = mapped_cells[ref]
            return dict(
                ref=ref,
                display=entry["display"],
                locations=[locate(snapshot, o["evidence_id"]) for o in entry["origins"]],
            )
        if ref == "table_caption" and task["table_caption"]:
            cap = mapping["caption"]
            return dict(
                ref=ref,
                text=cap["text"],
                location=locate(snapshot, cap["caption_block_id"] or cap["table_id"]),
            )
        if ref == "context" and task["context"]:
            return dict(ref=ref, spans=[s for s in mapping["contexts"] if s["role"] == "context"])
        notes = [s for s in mapping["contexts"] if s["role"] == "note"]
        for i, note in enumerate(notes):
            if ref == f"table_notes[{i}]":
                return dict(ref=ref, span=note)
        raise MappingError("Unknown task source: " + ref)

    mapped_cells = mapping["cells"]
    method = result.get("decision_method", "none")
    _require(method in ("main", "fallback", "none"), "Unknown decision source")
    adopted = result.get("evidence_check_ids", [])
    _require(
        isinstance(adopted, list)
        and all(isinstance(i, str) and i for i in adopted)
        and len(adopted) == len(set(adopted)),
        "Invalid adopted check IDs",
    )
    _require(
        not adopted or method == "main", "A local or independent model result cannot adopt Python checks"
    )
    seen = set()
    adopted_checks = []
    local_checks = []
    for fact in result.get("checks", []):
        cid = fact.get("check_id")
        active = cid in adopted and cid not in seen
        seen.add(cid)
        if active:
            _require(
                fact.get("execution_status") == "ok"
                and type(fact.get("arithmetic_passed")) is bool
                and fact.get("admissibility") in ("confirmed", "uncertain"),
                "The result cites an ineligible calculation",
            )
        operands = []
        for operand in fact.get("operands", []):
            ref = operand["cell"]
            entry = mapped_cells.get(ref)
            _require(
                entry is not None
                and ("raw" not in operand or operand["raw"] == entry["display"])
                and ("original" not in operand or operand["original"] == entry["numeric_field"]),
                "Operand coordinate or original value differs from the mapped source",
            )
            operands.append(mapped_ref(ref))
        leaves = []
        for side in ("left_expression", "right_expression"):
            for path, ref in _leaves(fact.get(side), [side]):
                leaves.append(dict(path=path, operand=mapped_ref(ref)))
        origins = [mapped_ref(ref) for ref in fact.get("sources", [])]
        (adopted_checks if active else local_checks).append(
            dict(
                fact=deepcopy(fact),
                operand_locations=operands,
                expression_leaves=leaves,
                source_locations=origins,
            )
        )
    _require(
        set(adopted) <= seen and (method != "main" or adopted),
        "Missing executed check for main decision",
    )

    # NumericResult itself permits clean markup and equivalent decimal displays on votes.
    # Use the same frozen interpretation instead of adding a second normalization rule.
    fallback_table = None

    def model_source(citation):
        nonlocal fallback_table
        if isinstance(citation, str):
            return mapped_ref(citation)
        _require(
            isinstance(citation, dict) and citation.get("cell") in mapped_cells and "value" in citation,
            "Unmapped independent model evidence",
        )
        from paperlens.numeric.protocol import same_display
        from paperlens.numeric.table.schema import Table

        if fallback_table is None:
            fallback_table = Table(task)
        _require(
            same_display(fallback_table.cells[citation["cell"]], citation["value"]),
            "Independent model citation disagrees with the original display",
        )
        return dict(copied_value=citation["value"], source=mapped_ref(citation["cell"]))

    votes = [
        dict(vote=deepcopy(vote), model_locations=[model_source(e) for e in vote.get("evidence", [])])
        for vote in result.get("fallback_votes", [])
    ]
    return dict(
        task_id=task["task_id"],
        snapshot=mapping["snapshot"],
        table_id=task["table_id"],
        decision_method=method,
        verdict=result.get("verdict"),
        execution_status=result.get("execution_status"),
        tool_verification=result.get("tool_verification", "none") if method == "main" else "none",
        summary=result.get("summary", ""),
        adopted_checks=adopted_checks,
        local_checks=local_checks,
        selected_claim=deepcopy(mapping["claims"]),
        selected_context=deepcopy(mapping["contexts"]),
        table_caption=deepcopy(mapping["caption"]),
        result_evidence_cells=[mapped_ref(ref) for ref in result.get("evidence_cells", [])],
        model_sources=[model_source(e) for e in result.get("model_evidence", [])],
        fallback_votes=votes,
        fallback_reason=result.get("fallback_reason"),
        unresolved_parts=deepcopy(result.get("unresolved_parts", [])),
    )
