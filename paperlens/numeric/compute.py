"""Bounded arithmetic over table and prose inputs. Reuse the table evaluator for single grids."""

import re
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal, DecimalException, Inexact, localcontext
from types import SimpleNamespace

from .table import checks, expressions, numeric, single_table, targets
from .table.checks import MAX_CHECKS
from .table.schema import Invalid, Review

AGG = {"sum", "min", "max"}
BINARY = {"sub", "div", "ratio", "relative_change"}
LEAF = {"cell", "text_value", "text_span"}


def require(ok, message):
    if not ok:
        raise Invalid(message)


def fields(obj, required, optional=()):
    require(
        isinstance(obj, dict) and set(required) <= obj.keys() <= set(required) | set(optional),
        f"Expected fields {sorted(required)} and optional {sorted(optional)}",
    )


def source_ref(src, ref, component=None):
    if isinstance(ref, str):
        if "::" in ref:
            tid, local = ref.rsplit("::", 1)
            ref = {"type": "cell", "table_id": tid, "ref": local}
        else:
            ref = {"type": "cell", "ref": ref}
    require(isinstance(ref, dict), "Expected an explicit numerical source reference")
    ref = dict(ref)
    if "op" in ref:
        require("type" not in ref, "Ambiguous source discriminators")
        ref["type"] = ref.pop("op")
    kind = ref.get("type")
    if component is not None:
        require(isinstance(component, str) and "component" not in ref, "Ambiguous component selector")
        ref["component"] = component
    if "component" in ref:
        require(isinstance(ref["component"], str) and ref["component"].strip(), "Invalid component")
    if kind == "cell":
        if "ref" not in ref:
            fields(ref, {"type", "row", "col"}, {"table_id", "component"})
            require(type(ref["row"]) is int and type(ref["col"]) is int, "Row and col must be integers")
            ref["ref"] = f"r{ref.pop('row')}c{ref.pop('col')}"
        fields(ref, {"type", "ref"}, {"table_id", "component"})
        if "table_id" not in ref:
            require(len(src.tables) == 1, "table_id required outside a single-table task")
            ref["table_id"] = next(iter(src.tables))
        tid, local = ref["table_id"], ref["ref"]
        require(isinstance(tid, str) and tid in src.tables, "Unknown table_id")
        require(
            isinstance(local, str)
            and local in src.tables[tid].cells
            and src.tables[tid].cells[local].row > 0,
            "Unknown or header-only body coordinate",
        )
    elif kind == "text_value":
        fields(ref, {"type", "value_id"}, {"component"})
        require(isinstance(ref["value_id"], str), "Invalid value_id")
    elif kind == "text_span":
        fields(ref, {"type", "block_id", "quote"}, {"start", "component"})
    else:
        raise Invalid("Unknown source type")
    return ref


class Trees:
    """Validate the two sides against a shared complexity budget before any evaluation."""

    def __init__(self, sources):
        self.src = sources
        self.nodes = 0
        self.refs = []
        self.single_table_eligible = True

    def parse(self, expr, depth=1, component=None):
        if isinstance(expr, dict):
            kind = expr.get("type", expr.get("op"))
            if kind == "text_span":
                raise Invalid("Use text_value with a concrete value")
            if kind == "text_value":
                require(
                    component is None and not ("type" in expr and "op" in expr),
                    "Ambiguous prose operand",
                )
                self.nodes += 1
                require(
                    self.nodes <= expressions.MAX_NODES and depth <= expressions.MAX_DEPTH,
                    "Expression size/depth limit",
                )
                ref = {k: v for k, v in expr.items() if k != "op"}
                ref["type"] = "text_value"
                self.refs.append(ref)
                require(len(self.refs) <= expressions.MAX_LEAVES, "Too many operands")
                self.single_table_eligible = False
                return {"source": ref}
        self.nodes += 1
        require(
            self.nodes <= expressions.MAX_NODES and depth <= expressions.MAX_DEPTH,
            "Expression size/depth limit",
        )
        op = expr.get("op") if isinstance(expr, dict) else None
        if op is None or isinstance(op, str) and op in LEAF:
            ref = source_ref(self.src, expr, component)
            self.refs.append(ref)
            require(len(self.refs) <= expressions.MAX_LEAVES, "Too many operands")
            self.single_table_eligible &= ref["type"] == "cell"
            return {"source": ref}
        require(isinstance(op, str) and component is None, "Malformed expression")
        if op in BINARY:
            fields(expr, {"op", "left", "right"}, {"display"} if op == "ratio" else ())
            if "display" in expr:
                require(
                    expr["display"] in ("ratio", "percent"), "ratio.display must be ratio or percent"
                )
            self.single_table_eligible &= op == "sub"
            return {
                **expr,
                "left": self.parse(expr["left"], depth + 1),
                "right": self.parse(expr["right"], depth + 1),
            }
        require(op in AGG, "Unsupported expression node " + op)
        fields(expr, {"op", "items"})
        require(
            isinstance(expr["items"], list) and 2 <= len(expr["items"]) <= expressions.MAX_ITEMS,
            "Invalid aggregate size",
        )
        return {"op": op, "items": [self.parse(x, depth + 1) for x in expr["items"]]}


def local_tree(node):
    if "source" in node:
        return {"op": "cell", **{k: v for k, v in node["source"].items() if k in ("ref", "component")}}
    if "items" in node:
        return {"op": node["op"], "items": [local_tree(x) for x in node["items"]]}
    return {"op": node["op"], "left": local_tree(node["left"]), "right": local_tree(node["right"])}


def local_key(tid, key):
    if key == "table_caption":
        key = "caption"
    elif match := re.fullmatch(r"table_notes\[(\d+)\]", key):
        key = "note:" + match[1]
    return f"{tid}::{key}"


def single_table_check(src, check, trees, tid, context):
    table = src.tables[tid]
    a = dict(check["arguments"])
    if check["tool"] == "compare_expressions":
        a.update({key: local_tree(tree) for key, tree in trees.items()})
    else:
        for key, tree in trees.items():
            ref = tree["source"]
            a[key] = ref["ref"]
            if "component" in ref:
                a[
                    {
                        "cell": "component",
                        "left_cell": "left_component",
                        "right_cell": "right_component",
                    }[key]
                ] = ref["component"]
    fact = single_table.compute_batch(table, [dict(check, arguments=a, context_refs=[])])[0]
    catalog = src.evidence_catalog()
    fact["local_sources"] = list(fact["sources"])
    for key in ("structural_sources", "sources"):
        fact[key] = [local_key(tid, r) for r in fact[key] if local_key(tid, r) in catalog]
    for op in fact["operands"]:
        local = op["cell"]
        comp = (op.get("component_reading") or {}).get("selected")
        ref = {"type": "cell", "table_id": tid, "ref": local}
        if comp:
            ref["component"] = comp
        identify = local_key(tid, local)
        # Use the very same frozen legacy calculation, retaining physical identities on every operand.
        old = src.read_value(ref)
        op.update(
            cell=identify,
            source_id=identify,
            table_id=tid,
            local_cell=local,
            source_ref=ref,
            location=catalog[identify]["location"],
        )
        if old.get("status") == "ok":
            op["source_reading"] = old
    fact.update(
        arguments=check["arguments"],
        context_refs=context,
        execution_path="v051_single_table",
        table_id=tid,
        sources=sorted(set(fact["sources"]) | set(context)),
    )
    return fact


def source_anchors(src, readings):
    catalog = src.evidence_catalog()
    anchors = set()
    for r in readings:
        ref = r["source_ref"]
        if ref["type"] == "cell":
            table = src.tables[ref["table_id"]]
            keys = table.structural_context([ref["ref"]])
            anchors.update(local_key(ref["table_id"], k) for k in [*keys, "table_caption"])
        else:
            anchors.add(r["location"].get("block_id", r.get("block_id")))
    return sorted(anchors.intersection(catalog))


def signature_variation(readings, key):
    vals = {str(r[key]).casefold() for r in readings if r.get(key)}
    return len(vals) > 1


def scope(readings):
    """Restrict comparisons on explicit source metadata. Cross-source semantics still need a reading."""
    measures = {
        str(m).casefold()
        for r in readings
        for m in (r.get("measures") or ([r["metric"]] if r.get("metric") else []))
    }
    if len(measures) > 1:
        return "conflict", "Incompatible named measures: " + ", ".join(sorted(measures))
    for key in ("scale_markers", "phase", "row_phases", "averaging"):
        if signature_variation(readings, key):
            return "conflict", "Conflicting original " + key
    spread = [(r.get("component") or {}).get("selected") == "error" for r in readings]
    if any(spread) and (
        not all(spread) or len({(r.get("component") or {}).get("error_kind") for r in readings}) > 1
    ):
        return "conflict", "Error magnitudes and central readings or error definitions differ"
    if len({r["cell"] for r in readings}) > 1:
        return (
            "uncertain",
            "Interpret original variable definitions, conditions and scope at these source positions.",
        )
    return "confirmed", "Single original measurement."


def merge_status(left, right):
    order = {"confirmed": 0, "uncertain": 1, "conflict": 2}
    return max((left, right), key=lambda pair: order[pair[0]])


def common_unit(children):
    units = {c.unit for c in children}
    if len(units) == 1:
        return children[0].unit, ("confirmed", "Consistent displayed units")
    # In prose, one of the original counts can be displayed without its noun.
    # Arithmetic is available, but the original passage must support interpreting it as a count.
    if units == {"displayed_scalar", "count"} and all(
        c.value >= 0 and c.value == c.value.to_integral_value() for c in children
    ):
        return "count", (
            "uncertain",
            "A displayed integer has no explicit count unit; link its referent to the counted population in the source.",
        )
    return "mixed", ("conflict", "Operands have incompatible units: " + ", ".join(sorted(units)))


class Value:
    def __init__(self, value, unit, tree, reads, status=("confirmed", "Original value")):
        self.value = value
        self.unit = unit
        self.tree = dict(tree, value=str(value), unit=unit)
        self.reads = reads
        self.status = status


def calculate(src, node, operands):
    if "source" in node:
        ref = node["source"]
        reading = src.read_value(ref)
        if reading.get("status") != "ok":
            raise Review(str(reading.get("reason") or reading.get("error") or "Unreadable source"))
        eid = reading["evidence_id"]
        reading = dict(reading, source_ref=reading.get("source_ref", ref), cell=eid, source_id=eid)
        operands.append(reading)
        return Value(
            Decimal(reading["value"]),
            reading["unit"],
            dict(op=ref["type"], source_ref=ref, source_id=eid),
            [reading],
        )
    op = node["op"]
    children = (
        [calculate(src, x, operands) for x in node.get("items", [])]
        if op in AGG
        else [calculate(src, node[k], operands) for k in ("left", "right")]
    )
    vals = [c.value for c in children]
    reads = [r for child in children for r in child.reads]
    status = scope(reads)
    for c in children:
        status = merge_status(status, c.status)
    unit, assessment = common_unit(children)
    status = merge_status(status, assessment)
    if op == "sum":
        result = sum(vals, Decimal(0))
        if len({r["cell"] for r in reads}) < len(reads):
            status = ("conflict", "Aggregate reuses the same source occurrence")
    elif op == "min":
        result = min(vals)
    elif op == "max":
        result = max(vals)
    elif op == "sub":
        result = vals[0] - vals[1]
        if unit == "percent":
            unit = "percentage_points"
    else:
        if vals[1] == 0:
            raise Review("Zero denominator or zero relative-change baseline")
        pct = op == "relative_change" or op == "ratio" and node.get("display") == "percent"
        numerator = vals[0] - vals[1] if op == "relative_change" else vals[0]
        result = numerator / vals[1]
        if pct:
            result *= 100
        unit = "percent" if pct else "ratio"
    if op in BINARY and children[0].tree == children[1].tree:
        status = (
            "conflict",
            "The same measurement on both sides of a difference or quotient is tautological",
        )
    tree = dict(op=op)
    if op in AGG:
        tree["items"] = [v.tree for v in children]
    else:
        tree.update(left=children[0].tree, right=children[1].tree)
    if "display" in node:
        tree["display"] = node["display"]
    return Value(result, unit, tree, reads, status)


def match_target(src, check, readings):
    a = check["arguments"]
    quote = check.get("target_quote", src.claim)
    require(
        isinstance(quote, str) and quote.strip() and quote in src.claim,
        "Expected continuous target_quote in the actual claim",
    )
    target = a["target"]
    require(type(target) in (int, float, str), "Invalid source target")
    wanted = str(target)
    if wanted.endswith(("%", "％")):
        require(a["unit"] == "percent", "Explicit % target requires percent unit")
        wanted = wanted[:-1].strip()
    source_tables = list(src.tables.values())
    claim_only = SimpleNamespace(claim=src.claim, height=0, cells={})
    binding = targets.bind_target(
        claim_only,
        {"arguments": {"target": wanted}},
        quote,
        number_pattern=expressions.NUMBER,
        tokens=expressions.TOKEN,
    )
    binding["source"] = "original_claim"
    for table in source_tables:
        refs = [
            r["source_ref"]["ref"]
            for r in readings
            if r["source_ref"].get("table_id") == table.task["table_id"]
        ]
        # _source_target expects offsets in table.claim. Run it against the actual
        # unmodified claim so markup cleanup never shifts a target's excluded span.
        binding_context = SimpleNamespace(
            claim=src.claim, object_index=table.object_index, cells=table.cells, metrics=table.metrics
        )
        checks._source_target(binding_context, {"target_binding": binding}, refs)
    token = binding["source_token"]
    if src.claim[binding["claim_span"][1] :].lstrip().startswith(("%", "％")):
        require(a["unit"] == "percent", "Unit contradicts source target's percent sign")
    return Decimal(token.replace("−", "-").replace(",", "")), binding


def report(src, check, v, operands):
    a = check["arguments"]
    target, binding = match_target(src, check, operands)
    allowed = numeric.UNITS | {"ratio"}
    require(isinstance(a["unit"], str) and a["unit"] in allowed, "Unsupported report unit")
    status = v.status
    unit = "scalar" if v.unit == "displayed_scalar" else v.unit
    if unit != a["unit"]:
        status = ("conflict", f"Reported {a['unit']} does not match observed {unit}")
    if any(r.get("in_claim") and Decimal(r["value"]) == target for r in operands):
        # A distinct token of the same value can be a legitimate operand. Its context must
        # distinguish it from the reported result; exact claim offsets decide when available.
        for r in operands:
            if not r.get("in_claim") or Decimal(r["value"]) != target:
                continue
            if r.get("claim_span") is None or list(r["claim_span"]) == binding["claim_span"]:
                status = (
                    "conflict",
                    "The reported claim token is being used as its own numerical evidence",
                )
    if v.value == target:
        match = True
    elif unit == "count":
        match = False
    else:
        quantum = Decimal(1).scaleb(target.as_tuple().exponent)
        match = v.value.quantize(quantum, rounding=ROUND_HALF_UP) == target
    return (
        match,
        status,
        dict(
            actual=str(v.value),
            unit=v.unit,
            target=str(target),
            target_binding=binding,
            rounding="Displayed-source arithmetic, rounded to the original target precision with ROUND_HALF_UP.",
        ),
    )


def compute_one(src, check):
    fields(check, {"check_id", "tool", "arguments"}, {"purpose", "target_quote", "context_refs"})
    check = dict(check, purpose=check.get("purpose") or check["tool"])
    tool, a = check["tool"], check["arguments"]
    require(
        isinstance(tool, str) and tool in numeric.PARAMS.keys() | {"compare_expressions"}, "Unknown tool"
    )
    require(isinstance(a, dict), "arguments must be an object")
    keys = {"left", "right", "relation"} if tool == "compare_expressions" else numeric.PARAMS[tool]
    comps = {"cell": "component", "left_cell": "left_component", "right_cell": "right_component"}
    fields(a, keys, {comp for key, comp in comps.items() if key in keys})
    context = check.get("context_refs", [])
    context = [k for k in context if isinstance(k, str)] if isinstance(context, list) else []
    catalog = src.evidence_catalog()
    if len(src.tables) == 1:
        tid = next(iter(src.tables))
        context = [
            local_key(tid, k) if k not in catalog and local_key(tid, k) in catalog else k
            for k in context
        ]
    context = [k for k in context if k in catalog]
    if "relation" in a:
        require(
            isinstance(a["relation"], str) and a["relation"] in numeric.RELATIONS, "Invalid relation"
        )
    structure = Trees(src)
    trees = {}
    for key in ("cell", "left_cell", "right_cell", "left", "right"):
        if key not in a:
            continue
        t = structure.parse(a[key], component=a.get(comps[key]) if key in comps else None)
        trees[key] = t
        if tool not in ("compare_expressions", "verify_value"):
            require("source" in t, "Direct operand must refer to an original measurement")
    tids = {r.get("table_id") for r in structure.refs}
    if tool == "verify_extreme":
        require(
            structure.single_table_eligible and len(tids) == 1,
            "Full-column extrema require a named table and data cell",
        )
    if (
        tool in ("compare_cells", "compare_expressions")
        and list(trees.values())[0] == list(trees.values())[1]
    ):
        raise Invalid(
            "A source or expression cannot provide independent evidence by comparison to itself"
        )
    if (
        structure.single_table_eligible
        and len(tids) == 1
        and (tool == "compare_expressions" or all("source" in t for t in trees.values()))
    ):
        return single_table_check(src, check, trees, next(iter(tids)), context)
    operands = []
    with localcontext() as ctx:
        ctx.prec = 256
        ctx.traps[Inexact] = False
        ctx.clear_flags()
        vals = [calculate(src, t, operands) for t in trees.values()]
        sources = {r["cell"] for r in operands}
        structural = source_anchors(src, operands)
        out = dict(
            check_id=check["check_id"],
            tool=tool,
            arguments=a,
            purpose=check["purpose"],
            context_refs=context,
            operands=operands,
            structural_sources=structural,
            sources=sorted(sources | set(context) | set(structural)),
            execution_path="multi_source_decimal",
        )
        if tool in ("compare_cells", "compare_expressions"):
            left, right = vals
            status = merge_status(merge_status(left.status, right.status), scope(operands))
            status = merge_status(status, common_unit(vals)[1])
            if left.tree == right.tree:
                status = ("conflict", "Identical original operands")
            value = numeric.RELATIONS[a["relation"]](left.value, right.value)
            if ctx.flags[Inexact] and left.value == right.value:
                value = None
                status = merge_status(
                    status, ("uncertain", "Finite Decimal precision cannot certify an exact tie")
                )
            out.update(
                left_expression=left.tree,
                right_expression=right.tree,
                arithmetic_basis=f"{left.value} {numeric.SYMBOLS[a['relation']]} {right.value}",
            )
        else:
            v = vals[0]
            if tool == "verify_difference":
                left, right = vals
                unit, assessment = common_unit(vals)
                status = merge_status(scope(operands), assessment)
                v = Value(
                    left.value - right.value,
                    "percentage_points" if unit == "percent" else unit,
                    dict(op="sub", left=left.tree, right=right.tree),
                    operands,
                    status,
                )
            value, status, details = report(src, check, v, operands)
            out.update(
                expression=v.tree,
                arithmetic_basis=f"{v.value} against {details['target']} ({v.unit})",
                **details,
            )
        out.update(
            arithmetic_passed=value,
            admissibility=status[0],
            basis=status[1],
            comparability={"status": status[0], "reason": status[1]},
            execution_status="ok",
            decimal_precision=ctx.prec,
            decimal_rounded=bool(ctx.flags[Inexact]),
        )
    return out


def compute_batch(src, checks, used_ids=()):
    require(
        isinstance(checks, list) and len(checks) <= MAX_CHECKS,
        "At most 16 checks per batch; no truncation",
    )
    ids = Counter(
        c["check_id"] for c in checks if isinstance(c, dict) and isinstance(c.get("check_id"), str)
    )
    previous = set(used_ids)
    facts = []
    for i, raw in enumerate(checks):
        c = raw if isinstance(raw, dict) else {}
        cid = c.get("check_id")
        try:
            require(
                isinstance(cid, str) and cid.strip() and ids[cid] == 1 and cid not in previous,
                "Missing, duplicate or reused check ID",
            )
            fact = compute_one(src, c)
        except (Invalid, Review, DecimalException, ValueError, TypeError, KeyError, IndexError) as exc:
            fact = dict(
                check_id=cid if isinstance(cid, str) else None,
                tool=c.get("tool"),
                arguments=c.get("arguments"),
                purpose=c.get("purpose"),
                admissibility="failed",
                execution_status="error",
                arithmetic_passed=None,
                operands=[],
                sources=[],
                structural_sources=[],
                error_kind=type(exc).__name__,
                basis=str(exc),
            )
        for operand in fact.get("operands", []):
            if operand.get("source_ref", {}).get("type") == "cell":
                operand["provenance"] = "python_table_cell"
        fact["has_model_extracted_inputs"] = any(
            o.get("provenance") == "llm_extracted_unverified" for o in fact.get("operands", [])
        )
        facts.append(dict(fact, batch_index=i))
    return facts
