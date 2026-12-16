"""One case-local citation namespace. Persist full provenance outside the model view."""

import re
from collections import defaultdict
from copy import deepcopy

from .retrieval import need


class References:
    def __init__(self, store):
        self.store = store
        self.primary = {}
        self.internal = {}
        self.aliases = defaultdict(set)

    def add(self, key):
        if key in self.primary:
            return self.primary[key]
        card = self.store.evidence[key]
        ref = f"D{len(self.primary) + 1:04d}"
        self.primary[key] = ref
        self.internal[ref] = key
        names = [key, card.get("evidence_id")]
        kind = card["kind"]
        if kind == "text":
            names.append(card.get("block_id"))
        elif kind == "table_caption":
            names.append(card.get("table_id"))
        elif kind == "asset_pointer":
            names.append(card.get("image_id"))
        elif kind == "calculation":
            names.append(card.get("check_id"))
        for name in filter(None, names):
            self.aliases[name].add(ref)
        return ref

    def source(self, address):
        return self.add(self.store._source(address))

    def sync(self):
        for key in self.store.evidence:
            self.add(key)

    def resolve(self, value):
        targets = set(self.aliases.get(value, ()))
        if value in self.internal:
            targets.add(value)
        return sorted(targets)

    def archive(self):
        return dict(
            canonical_to_card=dict(self.internal),
            aliases={a: sorted(v) for a, v in self.aliases.items()},
        )

    def citations(self, values):
        need(
            isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values),
            "Expected an array of nonempty evidence references",
        )
        log, keys = [], []
        for value in values:
            targets = self.resolve(value)
            ref = targets[0] if len(targets) == 1 else None
            state = (
                ("exact" if ref == value else "alias")
                if ref
                else ("ambiguous" if targets else "unknown")
            )
            log.append(dict(submitted=value, state=state, canonical=ref, candidates=targets))
            if ref and self.internal[ref] not in keys:
                keys.append(self.internal[ref])
        return keys, log

    def address(self, value, field):
        if not isinstance(value, str) or value not in self.internal:
            return value
        c = self.store.evidence[self.internal[value]]
        if field in ("block_id", "block_ids"):
            need(c["kind"] == "text", "Expected a text block reference")
            return c["block_id"]
        if field in ("table_id", "table_ids"):
            need(c["kind"] == "table_caption", "Expected a table reference")
            return c["table_id"]
        return c.get("evidence_id") or c["id"]

    def arguments(self, args, field=""):
        if isinstance(args, dict):
            return {k: self.arguments(v, k) for k, v in args.items()}
        if isinstance(args, list):
            return [self.arguments(x, field) for x in args]
        if field in ("block_id", "table_id", "block_ids", "table_ids", "evidence_id", "context_refs"):
            if field == "context_refs" and isinstance(args, str) and "::" in args:
                head, tail = args.split("::", 1)
                return self.address(head, "table_id") + "::" + tail
            return self.address(args, field)
        return args

    def historical_text(self, text):
        # Replace identifier tokens in detector commentary only. Source quotations stay verbatim.
        def replace(m):
            opts = self.resolve(m[0])
            return opts[0] if len(opts) == 1 else "[prior source]"

        return re.sub(r"(?<![\w-])(?:E\d{6}|P\d{4}-(?:TB|IM|T)\d{3,4}|C\d+)(?![\w-])", replace, text)

    def card(self, key):
        c = self.store.evidence[key]
        out = {
            k: deepcopy(c[k])
            for k in (
                "kind",
                "text",
                "page",
                "bbox",
                "precision",
                "row",
                "col",
                "eligible",
                "provenance",
                "execution_status",
                "admissibility",
                "tool",
                "arithmetic_passed",
                "adopted_by_original_detector",
            )
            if k in c
        }
        out["id"] = self.primary[key]
        if c["kind"] == "cell":
            out["table"] = self.primary.get(c.get("table_id"))
        if c["kind"] == "calculation":
            out["text"] = self.historical_text(out["text"])
            out["operands"] = []
            for o in c.get("operands", []):
                item = {k: o[k] for k in ("raw", "value", "unit", "provenance") if k in o}
                locs = o.get("locations") or ([o["reported_block"]] if o.get("reported_block") else [])
                item["locations"] = [
                    {k: loc[k] for k in ("page", "row", "col", "precision") if k in loc} for loc in locs
                ]
                ref = o.get("source", {})
                item["grid_address"] = ref.get("ref") or o.get("ref")
                tid = ref.get("table_id") or c.get("table_id")
                if tid in self.primary:
                    item["table"] = self.primary[tid]
                out["operands"].append(item)
        return out

    def intake(self, old):
        s = self.store
        self.sync()
        paper = old["paper"]
        inventory = {}
        for group, k in (("tables", "table_id"), ("images", "image_id"), ("headings", "block_id")):
            inventory[group] = []
            for row in paper[group]:
                ref = self.source(row[k])
                inventory[group].append(
                    dict(
                        id=ref,
                        **{
                            x: row[x]
                            for x in ("page", "caption", "text", "needs_review", "image_kind")
                            if x in row
                        },
                    )
                )
        inventory.update(
            title=paper["title"],
            page_count=paper["page_count"],
            issues=[
                {k: v for k, v in i.items() if k in ("code", "page", "message", "severity")}
                for i in paper["issues"]
            ],
        )
        task = s.case["task"]
        original_tables = task["tables"] if "task_type" in task else [task]
        tables = []
        grid_refs = {}
        for t in original_tables:
            native = "task_type" in task
            tid = t["table_id"] if native else s.mapping["table_id"]
            rawmap = s.tables[tid]["cell_map"] if native else s.mapping["cells"]
            grid = []
            for i, row in enumerate([t["table_column_names"], *t["table_content_values"]]):
                line = []
                for j, display in enumerate(row, 1):
                    origins = rawmap[f"r{i}c{j}"]["origins"]
                    ids = list(dict.fromkeys(self.source(o["evidence_id"]) for o in origins))
                    addr = f"r{i}c{j}"
                    grid_refs[f"{tid}::{addr}"] = ids
                    for ident in ids:
                        self.aliases[f"{tid}::{addr}"].add(ident)
                        self.aliases[addr].add(ident)
                    line.append(dict(display=display, sources=ids))
                grid.append(line)
            tables.append(
                dict(
                    id=self.primary[tid],
                    grid=grid,
                    caption=t["table_caption"],
                    notes=t.get("table_notes", []),
                    context=t.get("context", ""),
                )
            )
        for b in s.original_blocks:
            self.source(b)
        d = old["prior_detection"]
        prior = {k: d[k] for k in ("verdict", "reason_code", "decision_method", "tool_verification")}
        prior.update(
            summary=self.historical_text(d["summary"]),
            unresolved_parts=[self.historical_text(v) for v in d["unresolved_parts"]],
        )
        prior["reported_evidence"] = []
        for item in d.get("model_evidence") or []:
            key = item if isinstance(item, str) else item.get("cell", "")
            targets = grid_refs.get(key, self.resolve(key))
            prior["reported_evidence"].append(
                dict(
                    sources=targets if len(targets) == 1 else [],
                    reported_value=item.get("value") if isinstance(item, dict) else None,
                )
            )
        return dict(
            paper=inventory,
            task=dict(
                claim=task["claim"],
                task_type=task.get("task_type", "table"),
                tables=tables,
                context=task.get("context", ""),
                original_text=[self.primary[b] for b in s.original_blocks],
            ),
            prior_detection=prior,
        )

    def projected(self, value):
        """Project retrieval metadata, never register a source via an unobserved identifier."""
        if isinstance(value, list):
            return [self.projected(x) for x in value]
        if isinstance(value, dict):
            return {
                k: self.projected(v)
                for k, v in value.items()
                if k not in ("snapshot", "located_by", "preview", "preview_path", "asset", "evidence_id")
            }
        if isinstance(value, str):
            if value in self.primary:
                return self.primary[value]
            return self.historical_text(value)
        return value

    def records(self):
        return [
            dict(
                tool=r["tool"],
                scope=self.projected(r["scope"]),
                status=r["status"],
                query=r["arguments"].get("query") if isinstance(r["arguments"], dict) else None,
                matched_count=r["matched_count"],
                truncated=r["truncated"],
                sources=[self.primary[k] for k in r["evidence_ids"]],
                details=self.projected(r["details"]),
            )
            for r in self.store.records
        ]
