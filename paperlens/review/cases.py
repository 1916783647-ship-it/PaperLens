"""Select executed results and validate their provenance on one pinned paper revision."""

import json
import unicodedata
from collections import Counter
from copy import deepcopy
from hashlib import sha256

from paperlens.dispatch.grid import build_numeric_task
from paperlens.dispatch.papers import get_table, overview


def digest_json(obj):
    return sha256(
        json.dumps(
            obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf8")
    ).hexdigest()


def _display(value):
    text = str(value)
    if text == "[EMPTY]":
        return ""
    text = text.removeprefix("[BOLD] ")
    # These two glyphs both label the printed percentage-difference column.
    if text in {"Δ%", "∆%"}:
        return "∆%"
    return unicodedata.normalize("NFKC", text)


def historic_mapping(snapshot, task, pdf_table_id):
    """Bridge a caller-identified single source table. Require aligned headers and row keys.

    A coordinate in a dataset task is not itself a PDF coordinate. Empty origins represent
    unresolved source correspondence, never substitute a neighbor with a similar value.
    """
    table = get_table(snapshot, pdf_table_id)
    source = snapshot.bundle
    if task.get("source", {}).get("paper_id") != overview(snapshot).get("external_ids", {}).get("arxiv"):
        raise ValueError("Historical task does not identify this registered source paper")
    values = [task["table_column_names"], *task["table_content_values"]]
    if (
        not values[0]
        or len(values) != table["row_count"]
        or any(len(row) != table["col_count"] for row in values)
    ):
        raise ValueError("Unequal source dimensions: no positional mapping")
    source_cells = {(c["row"], c["col"]): c for c in table["cells"]}
    evidence = {e["evidence_id"]: e for e in source["evidence"]}
    if len(source_cells) != len(values) * len(values[0]):
        raise ValueError("Incomplete source grid")
    header = [_display(c) for c in values[0]]
    if header != [_display(source_cells[(1, i + 1)]["text"]) for i in range(len(header))]:
        raise ValueError("Column identities differ; no positional mapping")
    repeated = Counter(_display(row[0]) for row in values[1:])
    source_keys = Counter(_display(source_cells[(r, 1)]["text"]) for r in range(2, len(values) + 1))
    mapped = {}
    for row_index, row in enumerate(values):
        key = _display(row[0])
        row_bound = row_index == 0 or (
            key
            and repeated[key] == source_keys[key] == 1
            and key == _display(source_cells[(row_index + 1, 1)]["text"])
        )
        for col, value in enumerate(row, 1):
            source_cell = source_cells[(row_index + 1, col)]
            origin = {
                k: deepcopy(source_cell[k])
                for k in ("row", "col", "text", "evidence_id", "page", "bbox")
            }
            ev = evidence[origin["evidence_id"]]
            if (
                ev["kind"] != "table_cell"
                or ev["table_id"] != pdf_table_id
                or ev["quote"] != origin["text"]
                or any(ev[k] != origin[k] for k in ("row", "col", "page", "bbox"))
            ):
                raise ValueError("Original cell and PDF evidence disagree")
            location = []
            if not row_bound:
                match = "row_identity_unconfirmed"
            elif _display(value) != _display(source_cell["text"]):
                match = "display_mismatch"
            else:
                match = "exact" if str(value) == source_cell["text"] else "display_normalized"
                location = [origin]
            ref = f"r{row_index}c{col}"
            mapped[ref] = dict(
                display=str(value),
                origins=location,
                match=match,
                numeric_field=(
                    ["table_column_names", col - 1]
                    if row_index == 0
                    else ["table_content_values", row_index - 1, col - 1]
                ),
            )
    return dict(
        schema="r1.historical-map.v1",
        task_id=task["task_id"],
        task_sha256=digest_json(task),
        snapshot=snapshot.identity,
        historical_table_id=task["table_id"],
        table_id=pdf_table_id,
        cells=mapped,
        claims=[],
        contexts=[],
    )


def validate_case(snapshot, case):
    """Check identities and reconstruct the source mapping before review; leave the old verdict intact."""
    task, result, mapping = (case[k] for k in ("task", "result", "mapping"))
    if case["snapshot"] != snapshot.identity or mapping["snapshot"] != snapshot.identity:
        raise ValueError("Review case belongs to another document, run or revision")
    if any(task[k] != result.get(k) for k in ("task_id", "table_id", "source")):
        raise ValueError("Result does not belong to the task")
    if mapping["schema"] == "s1.numeric-map.v1":
        rebuilt_task, rebuilt_mapping = build_numeric_task(snapshot, **mapping["selection"])
        if rebuilt_task != task or rebuilt_mapping != mapping:
            raise ValueError("Task or evidence mapping differs from selected document sources")
    elif mapping["schema"] == "r1.historical-map.v1":
        if historic_mapping(snapshot, task, mapping["table_id"]) != mapping:
            raise ValueError("Historical table correspondence no longer matches the original display")
    else:
        raise ValueError("Unknown paper mapping format")
