"""Verified source cards, search methods and supplementary calculations."""

import json
from copy import deepcopy

from paperlens.dispatch import papers
from paperlens.dispatch.grid import map_result
from paperlens.dispatch.material import build, profile
from paperlens.numeric.compute import compute_batch
from paperlens.numeric.sources import Sources

from .cases import validate_case

MAX_ACTIONS = 8


MAX_TOTAL = 16


def _int(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer in [{low},{high}]")
    return value


def _location(where):
    return {
        k: where[k]
        for k in (
            "page",
            "bbox",
            "precision",
            "evidence_id",
            "located_by",
            "block_id",
            "table_id",
            "row",
            "col",
            "image_id",
        )
        if where.get(k) is not None
    }


def _portable(value):
    # The S1 locator provides machine paths for its interactive UI. The review can
    # reopen those resources from the immutable snapshot and page/evidence ID.
    if isinstance(value, dict):
        return {k: _portable(v) for k, v in value.items() if k not in {"preview_path", "source_pdf"}}
    if isinstance(value, list):
        return [_portable(item) for item in value]
    return value


def need(test, message):
    if not test:
        raise ValueError(message)


def canonical_table(snap, tid):
    raw = papers.get_table(snap, tid)
    bid = raw.get("caption_block_id") or snap.bundle["texts"][0]["block_id"]
    block = next(b for b in snap.bundle["texts"] if b["block_id"] == bid)
    span = dict(block_id=bid, quote=block["text"], start=0, end=len(block["text"]))
    rows = profile(snap, tid).get("rows", [1])
    task, _ = build(snap, [span], [tid], {tid: {"rows": rows}}, [])
    return task["tables"][0]


class ReviewStore:
    def __init__(self, snapshot, case):
        task, result = case["task"], case["result"]
        need(
            snapshot.identity == case["snapshot"]
            and task["task_id"] == result["task_id"]
            and task["source"] == result["source"],
            "Detection and paper identity mismatch",
        )
        self.tables = {}
        if "task_type" not in task:
            self._init_single(snapshot, case)
            self.tables[self.mapping["table_id"]] = canonical_table(snapshot, self.mapping["table_id"])
            self.original_blocks = []
        else:
            need(task["source"] == snapshot.identity, "Stale source revision")
            self.snapshot, self.case, self.data = snapshot, case, snapshot.bundle
            self.blocks = {b["block_id"]: b for b in self.data["texts"]}
            self.mapping = case.get("mapping")
            if self.mapping is not None:
                rebuilt, sidecar = build(snapshot, **self.mapping["selection"])
                need(
                    (rebuilt, sidecar) == (task, self.mapping),
                    "Task or mapping differs from original selection",
                )
            Sources(task)
            for t in task["tables"]:
                canonical = canonical_table(snapshot, t["table_id"])
                for k in ("table_column_names", "table_content_values", "table_caption"):
                    need(t[k] == canonical[k], "Grid/caption conflicts with original paper")
                self.tables[t["table_id"]] = canonical
            for b in task["text_evidence"]:
                orig = self.blocks[b["block_id"]]
                need(
                    all(b[k] == orig[k] for k in ("text", "page", "bbox", "evidence_id")),
                    "Prose block differs from paper",
                )
            self.original_blocks = [b["block_id"] for b in task["text_evidence"]]
            self.evidence, self.records, self.calculations = {}, [], []
            self._attempts = self._rounds = 0
            self._next_calc = 1
            adopted = set(result.get("evidence_check_ids", []))
            for fact in result["checks"]:
                self.fact_card(fact, "original_detection", fact["check_id"] in adopted)
            self.initial_ids = list(self.evidence)

    def _init_single(self, snapshot, case):
        validate_case(snapshot, case)
        self.snapshot = snapshot
        self.case = case
        self.mapping = case["mapping"]
        self.data = snapshot.bundle
        self.blocks = {b["block_id"]: b for b in self.data["texts"]}
        self.evidence = {}
        self.records = []
        self.calculations = []
        self._cache = {}
        self._next_calc = 1
        self._attempts = 0
        self._rounds = 0
        task, result = case["task"], case["result"]
        if task["task_id"] != result["task_id"] or task["task_id"] != self.mapping["task_id"]:
            raise ValueError("Detection, mapping and task identities differ")
        if self.mapping["schema"] == "s1.numeric-map.v1":
            map_result(snapshot, self.mapping, result)
        elif self.mapping["schema"] != "r1.historical-map.v1":
            raise ValueError("Unknown historical mapping type")
        adopted = set(result.get("evidence_check_ids", []))
        for fact in result.get("checks", []):
            self._register_fact(
                fact, self.mapping, "original_detection", fact.get("check_id") in adopted
            )
        self.initial_ids = list(self.evidence)

    def view(self, ids=None):
        return [deepcopy(self.evidence[i]) for i in (self.evidence if ids is None else ids)]

    def _source(self, ref):
        where = papers.locate(self.snapshot, ref)
        sid = where.get("block_id") or where.get("evidence_id") or str(ref)
        if where.get("kind") == "table_cell":
            kind = "cell"
        elif where.get("kind") == "text":
            kind = "text"
        elif where.get("table_id"):
            kind = "table_caption"
        else:
            kind = "asset_pointer"
        text = where.get("quote") or ""
        if kind == "text":
            text = self.blocks[where["block_id"]]["text"]
        self.evidence[sid] = dict(
            id=sid,
            kind=kind,
            text=text,
            **_location(where),
            eligible=bool(text.strip())
            and kind != "asset_pointer"
            and where.get("table_id") not in self.snapshot.blocked_tables,
            provenance="paper_snapshot",
        )
        return sid

    def _key(self, mapping, tool, args):
        # Match operands on a fixed table grid. A different row/header convention is not the same operation.
        grid = tuple(
            (ref, tuple(x["evidence_id"] for x in cell["origins"]))
            for ref, cell in sorted(mapping["cells"].items())
        )
        return mapping["table_id"], grid, tool, json.dumps(args, sort_keys=True, ensure_ascii=False)

    def _register_fact(self, fact, mapping, provenance, adopted=False):
        projected = []
        linked = bool(fact.get("operands"))
        for op in fact.get("operands", []):
            ref = op["cell"]
            cell = mapping["cells"].get(ref, {})
            places = []
            for origin in cell.get("origins", []):
                loc = papers.locate(self.snapshot, origin["evidence_id"])
                if (
                    loc.get("table_id") != mapping["table_id"]
                    or loc.get("quote") != origin["text"]
                    or loc.get("row") != origin["row"]
                    or loc.get("col") != origin["col"]
                ):
                    raise ValueError("Mapped operand conflicts with the original paper cell")
                places.append(dict(_location(loc), paper_display=origin["text"]))
            linked = linked and bool(places) and op.get("raw") == cell.get("display")
            projected.append(
                dict(
                    ref=ref,
                    raw=op.get("raw"),
                    value=op.get("value"),
                    unit=op.get("unit"),
                    locations=places,
                )
            )
        eligible = (
            linked
            and fact.get("admissibility") == "confirmed"
            and fact.get("execution_status") == "ok"
            and type(fact.get("arithmetic_passed")) is bool
            and mapping["table_id"] not in self.snapshot.blocked_tables
        )
        eid = f"C{self._next_calc:02d}"
        self._next_calc += 1
        self.evidence[eid] = dict(
            id=eid,
            kind="calculation",
            text=fact.get("basis", ""),
            table_id=mapping["table_id"],
            provenance=provenance,
            eligible=bool(eligible),
            adopted_by_original_detector=adopted,
            check_id=fact.get("check_id"),
            tool=fact.get("tool"),
            arguments=fact.get("arguments"),
            operands=projected,
            arithmetic_passed=fact.get("arithmetic_passed"),
            execution_status=fact.get("execution_status"),
            admissibility=fact.get("admissibility"),
        )
        if (
            linked
            and fact.get("execution_status") == "ok"
            and type(fact.get("arithmetic_passed")) is bool
        ):
            # Reusing arithmetic must never upgrade its epistemic status.
            self._cache[self._key(mapping, fact["tool"], fact["arguments"])] = eid
        return eid

    def _range(self, value):
        pages = self.data["page_count"]
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError("Expected inclusive [first_page,last_page]")
        return [_int(value[0], 1, pages, "first page"), _int(value[1], value[0], pages, "last page")]

    def _page_items(self, record, rows, limit, offset, ceiling):
        if type(limit) is int and limit > ceiling:
            record["details"]["limit_adjustment"] = {"requested": limit, "effective": ceiling}
            limit = ceiling
        limit = _int(limit, 1, ceiling, "limit")
        offset = _int(offset, 0, 100000, "offset")
        record.update(
            matched_count=len(rows), truncated=bool(rows) and (offset > 0 or offset + limit < len(rows))
        )
        record["details"]["returned_range"] = [min(offset, len(rows)), min(offset + limit, len(rows))]
        return rows[offset : offset + limit]

    def _search_text(self, record, query, page_range=None, limit=8, offset=0):
        pages = self._range(page_range if page_range is not None else [1, self.data["page_count"]])
        record["scope"]["pages"] = pages
        hits = papers.search_text(self.snapshot, query, pages)
        record["details"]["matches"] = []
        for hit in self._page_items(record, hits, limit, offset, 16):
            record["evidence_ids"].append(self._source(hit["block_id"]))
            record["details"]["matches"].append(
                {k: hit[k] for k in ("block_id", "page", "field", "start", "end", "quote")}
            )

    def _read_pages(self, record, page_range, limit=24, offset=0):
        first, last = self._range(page_range)
        if last - first >= 4:
            raise ValueError("read_pages takes up to four pages per action")
        record["scope"]["pages"] = [first, last]
        blocks = [b for b in self.data["texts"] if first <= b["page"] <= last]
        for b in self._page_items(record, blocks, limit, offset, 60):
            record["evidence_ids"].append(self._source(b["block_id"]))
        record["details"]["order_guaranteed"] = False
        record["details"]["limitation"] = (
            "Text layer only. Figures, plotted values and formula layout have not been inspected."
        )

    def _context(self, record, groups):
        groups_out = []
        for g in groups:

            def ids(bs):
                result = [self._source(b["block_id"]) for b in bs]
                record["evidence_ids"].extend(result)
                return result

            groups_out.append(
                dict(
                    anchor=ids([g["anchor"]])[0],
                    before=ids(g["before"]),
                    after=ids(g["after"]),
                    order_guaranteed=False,
                    ambiguous=g["ambiguous"],
                    alternatives=[
                        dict(direction=a["direction"], reason=a["reason"], ids=ids(a["blocks"]))
                        for a in g["alternatives"]
                    ],
                )
            )
        record["details"]["context_groups"] = groups_out

    def _read_context(self, record, block_ids, window=1):
        if isinstance(block_ids, str):
            block_ids = [block_ids]
        if not isinstance(block_ids, list) or not 1 <= len(block_ids) <= 4:
            raise ValueError("read_context takes one to four block IDs")
        groups = papers.read_context(self.snapshot, block_ids, _int(window, 0, 3, "window"))
        self._context(record, groups)
        record["matched_count"] = len(set(record["evidence_ids"]))
        record["scope"]["anchors"] = block_ids

    def _candidates(self, record, group):
        captions = [self._source(b["block_id"]) for b in group["caption_blocks"]]
        tables = [self._source(t["table_id"]) for t in group["tables"]]
        record["evidence_ids"].extend(captions + tables)
        return dict(
            printed_number=group["printed_number"],
            status=group["status"],
            caption_ids=captions,
            table_ids=tables,
        )

    def _find_tables(self, record, number):
        out = papers.find_tables(self.snapshot, number)
        record["details"]["candidates"] = self._candidates(record, out)
        record["scope"]["pages"] = [1, self.data["page_count"]]
        record["matched_count"] = len(record["evidence_ids"])

    def _table_references(self, record, block_id):
        refs = papers.table_references(self.snapshot, block_id)
        record["scope"]["block_id"] = block_id
        record["details"]["mentions"] = [
            dict(self._candidates(record, r), start=r["start"], end=r["end"], quote=r["quote"])
            for r in refs
        ]
        record["matched_count"] = len(refs)

    def _table_sources(self, record, table_id):
        sources = papers.table_sources(self.snapshot, table_id, window=1)
        record["scope"]["table_id"] = table_id
        record["evidence_ids"].append(self._source(table_id))
        record["details"]["caption_basis"] = sources["caption_candidate_basis"]
        for key in ("caption_candidates", "mentioning_blocks"):
            record["details"][key] = [self._source(b["block_id"]) for b in sources[key][:12]]
            record["evidence_ids"].extend(record["details"][key])
            record["truncated"] = record["truncated"] or len(sources[key]) > 12
        self._context(record, sources["caption_context_candidates"])
        record["matched_count"] = len(set(record["evidence_ids"]))
        record["details"]["mention_count"] = len(sources["mentioning_blocks"])

    def _get_table(self, record, table_id, limit=80, offset=0):
        table = papers.get_table(self.snapshot, table_id)
        record["scope"].update(table_id=table_id, page=table["page"])
        record["evidence_ids"].append(self._source(table_id))
        record["details"].update(
            shape=[table["row_count"], table["col_count"]],
            blocked_reason=self.snapshot.blocked_tables.get(table_id),
            needs_review=table["needs_review"],
        )
        cells = sorted(table["cells"], key=lambda c: (c["row"], c["col"]))
        for cell in self._page_items(record, cells, limit, offset, 120):
            record["evidence_ids"].append(self._source(cell["evidence_id"]))

    def _locate(self, record, evidence_id):
        eid = self._source(evidence_id)
        entry = self.evidence[eid]
        record["evidence_ids"] = [eid]
        record["matched_count"] = 1
        record["scope"]["page"] = entry["page"]
        if entry["kind"] == "asset_pointer":
            record["details"]["limitation"] = (
                "Only asset location/metadata returned; graphical content not inspected."
            )

    def fact_card(self, fact, origin, adopted=False):
        eid = f"C{self._next_calc:02d}"
        self._next_calc += 1
        operands = []
        for op in fact.get("operands", []):
            ref = op["source_ref"]
            if ref["type"] == "cell":
                card = self.tables[ref["table_id"]]["cell_map"][ref["ref"]]
                need(card["display"] == op["raw"], "Operand display mismatch")
                locations = [
                    _location(papers.locate(self.snapshot, v["evidence_id"])) for v in card["origins"]
                ]
                operands.append(
                    dict(
                        source=ref,
                        raw=op["raw"],
                        unit=op.get("unit"),
                        value=op.get("value"),
                        provenance="python_table_cell",
                        locations=locations,
                    )
                )
            else:
                bid = ref.get("block_id")
                where = _location(papers.locate(self.snapshot, bid)) if bid in self.blocks else None
                operands.append(
                    dict(
                        source=ref,
                        raw=op["raw"],
                        value=op.get("value"),
                        unit=op.get("unit"),
                        provenance="llm_extracted_unverified",
                        reported_block=where,
                        verified_value_location=None,
                    )
                )
        eligible = (
            bool(operands)
            and fact["execution_status"] == "ok"
            and type(fact.get("arithmetic_passed")) is bool
            and fact.get("admissibility") in ("confirmed", "uncertain")
        )
        self.evidence[eid] = dict(
            id=eid,
            kind="calculation",
            text=fact.get("arithmetic_basis") or fact.get("basis", ""),
            provenance=origin,
            eligible=eligible,
            adopted_by_original_detector=adopted,
            check_id=fact["check_id"],
            tool=fact.get("tool"),
            arguments=fact.get("arguments"),
            execution_status=fact["execution_status"],
            admissibility=fact.get("admissibility"),
            arithmetic_passed=fact.get("arithmetic_passed"),
            operands=operands,
        )
        return eid

    def _calculate(self, record, checks, table_ids=None, block_ids=None):
        need(isinstance(checks, list) and 1 <= len(checks) <= 4, "calculate accepts 1..4 checks")
        for ids in (table_ids, block_ids):
            need(
                ids is None or isinstance(ids, list) and all(isinstance(i, str) for i in ids),
                "Expected source ID list",
            )
        for tid in table_ids or []:
            if tid not in self.tables:
                self.tables[tid] = canonical_table(self.snapshot, tid)
        bids = list(dict.fromkeys(self.original_blocks + (block_ids or [])))
        evidence = [
            {k: self.blocks[b][k] for k in ("block_id", "text", "evidence_id", "page", "bbox")}
            for b in bids
        ]
        material = dict(
            task_id=self.case["task"]["task_id"],
            claim=self.case["task"]["claim"],
            source=self.snapshot.identity,
            task_type="mixed" if self.tables and bids else "table" if self.tables else "text",
            tables=list(self.tables.values()),
            text_evidence=evidence,
        )
        facts = compute_batch(Sources(material), checks)
        for fact in facts:
            eid = self.fact_card(fact, "new_python_calculation")
            self.calculations.append(dict(evidence_id=eid, fact=fact))
            record["evidence_ids"].append(eid)
        record["matched_count"] = len(facts)
        record["details"]["failed_checks"] = [
            f["check_id"] for f in facts if f["execution_status"] != "ok"
        ]
