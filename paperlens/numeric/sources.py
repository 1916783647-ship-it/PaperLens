"""Task sources. Distinguish verifiable table reads from model-extracted prose."""

import json
from copy import deepcopy
from decimal import DecimalException
from hashlib import sha256

from .table import comparability, expressions, formats, numeric, single_table
from .table.schema import Invalid, Review, Table

COLUMN_FIELDS = (
    "table_id",
    "table_column_names",
    "table_content_values",
    "table_caption",
    "table_notes",
    "context",
)


LOC_FIELDS = ("page", "bbox", "evidence_id", "precision", "block_id", "table_id", "row", "col")


SOURCE_FIELDS = (
    "document_id",
    "paper_id",
    "pdf_sha256",
    "run_id",
    "bundle_revision",
    "bundle_sha256",
    "table_ref",
    "claim_ref",
)


def require(condition, message):
    if not condition:
        raise Invalid(message)


def _identifier(value, what):
    require(isinstance(value, str) and value.strip() and "::" not in value, f"Invalid {what}")
    return value


def _pin(record, origin):
    for name in ("snapshot", "source"):
        if name in record and record[name] != origin:
            raise Invalid("Source document, revision or snapshot identity differs")


def _location(record):
    return {k: deepcopy(record[k]) for k in LOC_FIELDS if k in record}


def from_legacy(task):
    """Wrap a single-table task verbatim in the unified source format."""
    Table(task)
    return dict(
        task_id=task["task_id"],
        claim=task["claim"],
        source=deepcopy(task["source"]),
        task_type="table",
        context=task.get("context", ""),
        tables=[{k: deepcopy(task[k]) for k in COLUMN_FIELDS if k in task}],
        text_evidence=[],
    )


class Sources:
    def __init__(self, task):
        require(isinstance(task, dict), "Expected a task object")
        self.task = deepcopy(task) if "task_type" in task else from_legacy(task)
        t = self.task
        _identifier(t.get("task_id"), "task_id")
        self.claim = t.get("claim")
        require(isinstance(self.claim, str) and self.claim.strip(), "Missing claim")
        self.source = t.get("source")
        require(isinstance(self.source, dict), "Missing task source identity")
        self.identity = {
            k: self.source[k]
            for k in SOURCE_FIELDS
            if k in self.source and type(self.source[k]) in (str, int)
        }
        require(isinstance(t.get("context", ""), str), "Invalid task context")
        self.blocks = {}
        self.tables = {}
        self.text_values = {}
        self._catalog = {}
        tables = t.get("tables", [])
        blocks = t.get("text_evidence", [])
        require(
            isinstance(tables, list) and isinstance(blocks, list),
            "Expected tables and text_evidence arrays",
        )
        required_type = (
            "mixed" if tables and blocks else "text" if blocks else "table" if tables else None
        )
        require(
            required_type and t.get("task_type") == required_type,
            "Evidence arrays do not match task_type",
        )
        for table in tables:
            self._table(table)
        for block in blocks:
            require(isinstance(block, dict), "Invalid text block")
            _pin(block, self.source)
            bid = _identifier(block.get("block_id"), "block_id")
            require(
                bid not in self.blocks and isinstance(block.get("text"), str) and block["text"].strip(),
                "Duplicate block or missing text",
            )
            self.blocks[bid] = block
            self._add(bid, "block", block["text"], dict(snapshot=self.identity, **_location(block)))

    def _add(self, key, kind, raw, loc):
        require(key not in self._catalog, "Duplicate evidence ID " + key)
        self._catalog[key] = dict(kind=kind, raw=raw, location=loc)

    def _table(self, data):
        require(isinstance(data, dict), "Invalid table")
        _pin(data, self.source)
        tid = _identifier(data.get("table_id"), "table_id")
        require(tid not in self.tables, "Duplicate table_id")
        task = {k: deepcopy(data[k]) for k in COLUMN_FIELDS if k in data}
        task.update(task_id=self.task["task_id"], claim=self.claim, source=self.source)
        tab = Table(task)
        self.tables[tid] = tab
        mapping = data.get("cell_map", {})
        require(isinstance(mapping, dict) and set(mapping) <= set(tab.cells), "Unknown mapped cell")
        for key, cell in tab.cells.items():
            location = dict(snapshot=self.identity, table_id=tid, ref=key)
            if key in mapping:
                entry = mapping[key]
                require(isinstance(entry, dict), "Invalid cell map entry")
                _pin(entry, self.source)
                orig = entry.get("origins")
                require(
                    isinstance(orig, list) and all(isinstance(x, dict) for x in orig),
                    "Invalid cell origins",
                )
                if "display" in entry:
                    require(entry["display"] == cell.raw, "Mapped cell display differs")
                for x in orig:
                    _pin(x, self.source)
                    require(
                        isinstance(x.get("text"), str) and x.get("table_id", tid) == tid,
                        "Invalid mapped cell source",
                    )
                if orig:
                    require(
                        " / ".join(x["text"] for x in orig) == str(cell.raw),
                        "Origin text differs from original cell",
                    )
                location["origins"] = [dict(_location(x), text=x["text"]) for x in orig]
                if len(orig) == 1:
                    location.update(_location(orig[0]))
            self._add(tid + "::" + key, "cell", cell.raw, location)
        for suffix, kind, raw in [
            ("caption", "caption", task["table_caption"]),
            ("context", "context", task.get("context", "")),
        ]:
            if raw:
                loc = data.get(suffix + "_location", {})
                _pin(loc, self.source)
                require(loc.get("table_id", tid) == tid, "Text source belongs to another table")
                location = dict(_location(loc), snapshot=self.identity, table_id=tid, field=suffix)
                if suffix == "context" and "context_locations" in data:
                    origins = data["context_locations"]
                    require(isinstance(origins, list), "Invalid source list for table context")
                    location["origins"] = []
                    for origin in origins:
                        require(isinstance(origin, dict), "Invalid table context origin")
                        _pin(origin, self.source)
                        require(origin.get("table_id", tid) == tid, "Cross-table context origin")
                        location["origins"].append(
                            {
                                k: deepcopy(origin[k])
                                for k in (*LOC_FIELDS, "start", "end")
                                if k in origin
                            }
                        )
                self._add(tid + "::" + suffix, kind, raw, location)
        notes = data.get("note_locations")
        if notes is not None:
            require(
                isinstance(notes, list) and len(notes) == len(task.get("table_notes", [])),
                "Table note mapping differs",
            )
        for j, raw in enumerate(task.get("table_notes", [])):
            loc = notes[j] if notes is not None else {}
            _pin(loc, self.source)
            require(loc.get("table_id", tid) == tid, "Note belongs to another table")
            self._add(
                tid + "::note:" + str(j),
                "note",
                raw,
                dict(_location(loc), snapshot=self.identity, table_id=tid, field="table_notes", index=j),
            )

    def evidence_catalog(self):
        return deepcopy(self._catalog)

    def model_input(self):
        table_views = []
        for tid, t in self.tables.items():
            view = t.model_input()
            del view["claim"]
            for row in view["table"]:
                for cell in row:
                    cell["raw"] = t.cells[cell["id"]].raw
                    cell["source_id"] = tid + "::" + cell["id"]
            local_sources = {
                name: tid + "::" + name
                for name in ("caption", "context")
                if tid + "::" + name in self._catalog
            }
            local_sources["notes"] = [tid + "::note:" + str(i) for i in range(len(view["table_notes"]))]
            table_views.append(dict(table_id=tid, source_ids=local_sources, **view))
        blocks = [
            dict(block_id=bid, text=b["text"], **{k: b[k] for k in ("page", "evidence_id") if k in b})
            for bid, b in self.blocks.items()
        ]
        return dict(
            task_id=self.task["task_id"],
            task_type=self.task["task_type"],
            claim=self.claim,
            source=dict(self.identity),
            context=self.task.get("context", ""),
            tables=table_views,
            text_evidence=blocks,
        )

    def _cell(self, ref, sel):
        require(
            set(ref) <= {"type", "table_id", "ref", "row", "col", "component"},
            "Unexpected cell operand field",
        )
        tid = ref.get("table_id")
        if "table_id" not in ref and len(self.tables) == 1:
            tid = next(iter(self.tables))
        require(
            isinstance(tid, str) and tid in self.tables, "An existing, unambiguous table_id is required"
        )
        key = ref.get("ref")
        if "row" in ref or "col" in ref:
            require(
                "ref" not in ref and type(ref.get("row")) is int and type(ref.get("col")) is int,
                "Provide either ref or integral row and col",
            )
            key = f"r{ref['row']}c{ref['col']}"
        table = self.tables[tid]
        require(
            isinstance(key, str) and key in table.cells and table.cells[key].row > 0,
            "Invalid data coordinate",
        )
        view, reads = single_table.operand_view(table, [(key, sel)])
        out = {"operands": []}
        value, sig = expressions.read_operand(view, key, out)
        item = out["operands"][0]
        comparability.quantity(view, key, item, sig)
        meta = reads.get(key, (None, None))[1]
        names = item["measures"]
        if meta and meta.get("format") == "metric_tuple":
            names = [meta["selected"].casefold()]
        full = dict(type="cell", table_id=tid, ref=key)
        if sel is not None:
            full["component"] = sel
        eid = tid + "::" + key
        return dict(
            status="ok",
            value=str(value),
            unit=sig[0],
            raw=table.cells[key].raw,
            source_ref=full,
            ref=full,
            location=deepcopy(self._catalog[eid]["location"]),
            evidence_id=eid,
            metric=names[0] if len(names) == 1 else None,
            measures=names,
            scale=item.get("scale"),
            scale_markers=item["scale_markers"],
            phase=item["phase"],
            row_phases=item["row_phases"],
            averaging=item["averaging"],
            condition=item["condition"],
            block_rows=item["block_rows"],
            component=meta,
            annotation=item.get("annotation"),
            in_claim=False,
        )

    def _read_cell(self, ref):
        """Read one operand. Return a JSON-safe value or an explicit, structured error."""
        try:
            if isinstance(ref, str):
                ref = {"type": "cell", "ref": ref}
            require(isinstance(ref, dict), "Operand must be an original source reference")
            _pin(ref, self.source)
            ref = {k: v for k, v in ref.items() if k not in ("source", "snapshot")}
            sel = ref.get("component")
            require(sel is None or isinstance(sel, str) and sel.strip(), "Invalid component")
            typ = ref.get("type")
            if typ == "cell":
                return self._cell(ref, sel)
            raise Invalid("Unknown operand type")
        except (Invalid, Review, KeyError, ValueError, TypeError, DecimalException) as exc:
            return dict(status="error", source_ref=deepcopy(ref), reason=str(exc))

    def read_value(self, ref):
        if not isinstance(ref, dict) or ref.get("type") != "text_value":
            if isinstance(ref, dict) and ref.get("type") == "text_span":
                raise Invalid("Supply a text_value with its measured value")
            reading = self._read_cell(ref)
            reading["provenance"] = "python_table_cell"
            return reading
        require(bool(self.blocks), "Text operands require a task with prose evidence")
        require(
            not set(ref).intersection({"row", "col", "ref", "table_id", "value_id", "op", "component"}),
            "A prose value cannot replace a table coordinate or refer to a numbered candidate",
        )
        raw = ref.get("value")
        require(type(raw) in (str, int, float), "Expected a numerical text_value.value")
        display = str(raw).strip()
        multiplier = formats.AMOUNT.fullmatch(display.upper())
        if multiplier:
            require(ref.get("unit") == "count", "Scaled prose value needs an explicit count unit")
            scale = formats.scaled(display.upper(), multiplier)
            value, printed_unit = expressions.parse_number(scale["normalized"])[0], "count"
        else:
            scale = None
            value, printed_unit = expressions.parse_number(display)
        unit = ref.get("unit") or printed_unit or "displayed_scalar"
        unit = {"scalar": "displayed_scalar", "%": "percent"}.get(unit, unit)
        require(
            unit in numeric.UNITS | {"ratio", "displayed_scalar", "percentage_points"},
            "Unknown operand unit",
        )
        require(
            not printed_unit or printed_unit == unit, "Unit conflicts with supplied numerical display"
        )
        # A record key identifies the submission, never a located token in the paper.
        key = (
            "llm:"
            + sha256(
                json.dumps(ref, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()[:24]
        )
        loc = dict(snapshot=self.identity, block_id=None, page=None, start=None, end=None)
        reported = {k: deepcopy(v) for k, v in ref.items() if k not in {"type", "value", "unit"}}
        card = dict(
            raw=raw,
            location=loc,
            kind="text_value",
            reported_source=reported,
            provenance="llm_extracted_unverified",
        )
        self._catalog[key] = card
        return dict(
            status="ok",
            source_ref=deepcopy(ref),
            evidence_id=key,
            raw=raw,
            value=str(value),
            unit=unit,
            location=loc,
            reported_source=reported,
            provenance=card["provenance"],
            measures=[],
            metric=None,
            component=None,
            scaled_count=scale,
            in_claim=False,
        )
