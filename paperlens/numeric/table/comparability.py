"""Separate mathematical relations from the comparability of their sources."""

import re
from decimal import DecimalException, Inexact, localcontext

from . import expressions as base
from . import numeric, targets
from .schema import Invalid, Review

EMPTY = {"", "[empty]"}
ROW_AXIS = {"metric", "measure", "metric name", "metric type"}
TOTAL = re.compile(r"\b(?:all|overall|total|subtotal)\b", re.I)
# Only literal field declarations, not free-form claim interpretation.
DECLARATION = r"\s*(?:reports?|measures?|denotes?|represents?|[:=])\s+"
METRIC = re.compile(base.METRIC_NAME.pattern + r"|\bF-measure\b", re.I)


def metric_name(name):
    return {"f-score": "f1", "f-measure": "f1"}.get(name.casefold(), name.casefold())


def source_metrics(table, header):
    declared = {}
    field = re.compile(r"(?<![\w])" + re.escape(header) + r"(?![\w])" + DECLARATION, re.I)
    for ref, text in table.metrics.sources.items():
        for match in field.finditer(text):
            name = METRIC.match(text, match.end())
            if name:
                declared[ref] = {*declared.get(ref, ()), metric_name(name[0])}
    return declared


def row_measure(table, data, info):
    """Use a labelled measure axis, or a coherent unlabelled axis keyed by caption initials."""
    headers = table.row(table.cells[info["header_ref"]].row)
    caption_terms = {m[0].casefold() for m in METRIC.finditer(table.metrics.sources["table_caption"])}
    start, end = info["rows"]
    for h in headers:
        label = h.text.casefold()
        named_axis = label in ROW_AXIS
        if h.col == data.col or not (named_axis or (h.col == 1 and label in EMPTY)):
            continue

        def identify(token):
            if METRIC.fullmatch(token):
                return metric_name(token)
            if len(token) == 1:
                matches = {metric_name(t) for t in caption_terms if t.startswith(token.casefold())}
                if len(matches) == 1:
                    return matches.pop()
            return None

        if not named_axis:
            members = {table.cells[f"r{i}c{h.col}"].text for i in range(start, end + 1)}
            members = {s for s in members if s.casefold() not in EMPTY}
            if len(members) < 2 or not all(identify(m) for m in members):
                continue
        source = current = table.cells[f"r{data.row}c{h.col}"]
        while source.text.casefold() in EMPTY and source.row > start:
            source = table.cells[f"r{source.row - 1}c{h.col}"]
        name = identify(source.text)
        if not name and named_axis and source.text.casefold() not in EMPTY:
            # An expressly named measure axis distinguishes even unfamiliar measures.
            name = source.text.casefold()
        if name:
            abbreviated = len(source.text) == 1
            refs = {source.ref, current.ref}
            if abbreviated:
                refs.add("table_caption")
            return name, refs, abbreviated or source.ref != current.ref
    return None, set(), False


def quantity(table, ref, item, signature):
    cell = table.cells[ref]
    info = table.metrics.column(cell)
    header = base.parent_header(table, cell, info)
    original = signature[1]
    known = set()
    sources = set()
    if original[0] in ("metric", "matrix") or original[0] == "column" and isinstance(original[1], str):
        if original != ("matrix", "shared dataset outcome"):
            known.add(metric_name(original[1]))
            sources.add(item["quantity_source"])
    declarations = source_metrics(table, header)
    for source, terms in declarations.items():
        known.update(terms)
        sources.add(source)
    row_name, row_sources, indirect = row_measure(table, cell, info)
    if row_name:
        known.add(row_name)
        sources.update(row_sources)
    row_phases = set()
    for h in table.row(table.cells[info["header_ref"]].row):
        if h.text.casefold() in ("split", "phase", "stage"):
            selector = table.cells[f"r{cell.row}c{h.col}"]
            if base.PHASE.fullmatch(selector.text):
                row_phases.add(selector.text.casefold())
                sources.add(selector.ref)
    item.update(
        measures=sorted(known),
        measure_sources=sorted(sources),
        indirect_row_measure=indirect,
        header=header,
        row_phases=sorted(row_phases),
    )


def arithmetic(table, expr, tree, out):
    """Return exact displayed arithmetic and its dimension; leave admissibility to the second pass."""
    op = tree["op"] = expr["op"]
    if op == "cell":
        ref = tree["ref"] = expr["ref"]
        value, signature = base.read_operand(table, ref, out)
        quantity(table, ref, out["operands"][-1], signature)
        unit = signature[0]
    else:
        if op == "sub":
            tree["left"], tree["right"] = {}, {}
            children = [arithmetic(table, expr[k], tree[k], out) for k in ("left", "right")]
        else:
            tree["items"] = [{} for _ in expr["items"]]
            children = [
                arithmetic(table, child, dest, out) for child, dest in zip(expr["items"], tree["items"])
            ]
        values, units = zip(*children)
        unit = units[0] if len(set(units)) == 1 else "mixed"
        if op == "sub":
            value = values[0] - values[1]
            if unit == "percent":
                unit = "percentage_points"
        else:
            value = {"sum": sum, "min": min, "max": max}[op](values)
    tree.update(value=str(value), unit=unit)
    return value, unit


def overlapping_sum(table, expr, by_ref):
    if expr["op"] == "cell":
        return False
    children = [expr["left"], expr["right"]] if expr["op"] == "sub" else expr["items"]
    if expr["op"] == "sum":
        refs = list(base.leaf_refs(expr))
        # Look for total/part labels along the axis actually being added.
        for axis, category in (("row", "column"), ("col", "row")):
            groups = {}
            for ref in refs:
                cell, item = table.cells[ref], by_ref[ref]
                if category == "column":
                    label = (
                        table.cells[item["subheader_ref"]].text
                        if "subheader_ref" in item
                        else item["header"]
                    ).casefold()
                else:
                    label = table.cells[f"r{cell.row}c1"].text.casefold()
                groups.setdefault(getattr(cell, axis), set()).add(label)
            if any(
                {bool(TOTAL.search(label)) for label in labels} == {True, False}
                for labels in groups.values()
            ):
                return True
    return any(overlapping_sum(table, child, by_ref) for child in children)


def decision(status, reason, *, groups=(), reviewable=False):
    return dict(
        status=status, reason=reason, reviewable=reviewable, source_groups=[sorted(g) for g in groups]
    )


def admissibility(table, args, operands, units):
    if "mixed" in units or len(set(units)) != 1:
        return decision("conflict", "表达式单位或衍生单位不一致")
    for key, reason in (
        ("scale_markers", "数值尺度"),
        ("block_rows", "实验区块"),
        ("phase", "训练或评估阶段"),
        ("row_phases", "行级实验阶段"),
        ("averaging", "指标汇总口径"),
    ):
        if len({tuple(o[key]) for o in operands}) != 1:
            return decision("conflict", f"操作数的{reason}不同")
    measures = {m for o in operands for m in o["measures"]}
    if len(measures) > 1:
        return decision("conflict", "原表明确指向不同度量：" + " / ".join(sorted(measures)))
    by_ref = {o["cell"]: o for o in operands}
    if any(overlapping_sum(table, args[side], by_ref) for side in ("left", "right")):
        return decision("provisional", "同一求和混入整体与分项，复核需要另选不重叠的范围或保留疑问")
    headers = {o["header_ref"] for o in operands}
    if all(o["measures"] for o in operands):
        if not any(o["indirect_row_measure"] for o in operands):
            return decision("confirmed", "操作数的度量和数值尺度在表内一致")
        anchors = {r for o in operands for r in o["measure_sources"]}
        groups = [{r} for r in sorted(anchors | headers)]
        return decision(
            "provisional", "行轴的指标缩写或空白延续须由复核说明其范围", groups=groups, reviewable=True
        )
    if len(headers) == 1 and not measures:
        return decision("confirmed", "来自同一量纲及实验区块的同一物理列")
    # A generic dataset/domain header names a condition. It cannot establish a metric.
    # A documented shared evaluation gives a reviewer a candidate basis for matching columns.
    passages = []
    dataset_columns = all(base.DOMAIN_HEADER.fullmatch(o["header"]) for o in operands)
    if dataset_columns and any(
        len({metric_name(m[0]) for m in METRIC.finditer(text)}) > 1
        for text in table.metrics.sources.values()
    ):
        return decision("provisional", "来源含多种指标，缺少把各条件列绑定到同一度量的充分依据")
    for key, text in table.metrics.sources.items():
        if not text.strip():
            continue
        if dataset_columns:
            marks = {metric_name(m[0]) for m in METRIC.finditer(text)}
            common = re.search(r"\b(?:same|common|shared)\s+(?:task|metric|measure)\b", text, re.I)
            if common and len(marks) <= 1:
                passages.append(key)
        elif len({metric_name(m[0]) for m in METRIC.finditer(text)}) == 1 and all(
            o["header"].casefold() in text.casefold() for o in operands
        ):
            passages.append(key)
    if passages:
        return decision(
            "provisional",
            "跨列指标身份需要结合各列表头和共同评价设置复核",
            groups=[*({h} for h in sorted(headers)), passages],
            reviewable=True,
        )
    return decision("provisional", "原表缺少能将这些列关联到同一度量的依据")


def run_check(table, check):
    if not isinstance(check, dict) or check.get("tool") != "compare_expressions":
        raise Invalid("Expected a comparison expression")
    targets.fields(check, {"check_id", "tool", "claim_part", "arguments", "context_cells"})
    targets.quoted(table, check["claim_part"])
    args = check["arguments"]
    sides = base.validate_trees(table, args)
    context = check["context_cells"]
    if not targets.strings(context) or any(r not in table.cells for r in context):
        raise Invalid("上下文坐标不存在")
    refs = sides["left"] + sides["right"]
    evidence = set(refs) | set(context) | set(table.structural_context(refs))
    out = dict(
        check_id=check["check_id"],
        tool=check["tool"],
        arguments=args,
        operands=[],
        left_expression={},
        right_expression={},
        arithmetic_passed=None,
        passed=None,
    )
    try:
        with localcontext() as ctx:
            ctx.prec = 256
            ctx.traps[Inexact] = True
            left, lu = arithmetic(table, args["left"], out["left_expression"], out)
            right, ru = arithmetic(table, args["right"], out["right_expression"], out)
        out["arithmetic_passed"] = numeric.RELATIONS[args["relation"]](left, right)
        out["arithmetic_basis"] = f"{left} {numeric.SYMBOLS[args['relation']]} {right}"
        result = admissibility(table, args, out["operands"], [lu, ru])
    except Review as exc:
        result = decision("unavailable", str(exc))
    except DecimalException:
        result = decision("unavailable", "表达式结果超出可精确表示的范围")
    out["comparability"] = result
    out["basis"] = result["reason"]
    if result["status"] == "confirmed":
        out.update(passed=out["arithmetic_passed"], basis=out["arithmetic_basis"] + f" ({lu})")
    for item in out["operands"]:
        evidence.update(r for r in item.get("measure_sources", []) if r in table.cells)
        if "subheader_ref" in item:
            evidence.add(item["subheader_ref"])
    return out, evidence
