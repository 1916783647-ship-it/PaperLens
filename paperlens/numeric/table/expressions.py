"""Parse and validate bounded expressions over table cells."""

import re

from . import layout, numeric, targets
from .metrics import GLOSSARY, NAMED
from .schema import Invalid, Review

MAX_DEPTH, MAX_NODES, MAX_LEAVES, MAX_ITEMS = 6, 64, 48, 32
NUMBER = r"[+\-−]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?"
TOKEN = re.compile(rf"(?<![\w./±+\-−])({NUMBER})(?![\w/±]|\.\d)")
MARKED = re.compile(rf"([*†‡])\s*({NUMBER}(?:\s*(?:%|％|ms|s|kg|g|cm|m))?)\s*\1")
AGGREGATES = {"sum", "min", "max"}


def normalize_scalar(text):
    exponent = re.search(r"(?<=\d)[eE][+\-]?(\d+)", text)
    if exponent and len(exponent[1].lstrip("0")) > 3:
        raise Review("数字指数超出支持精度")
    return layout.normalize_scalar(re.sub(r"^([+\-−]?)\.(?=\d)", r"\g<1>0.", text))


def scalar_text(table, cell):
    display = cell.text
    wrapped = MARKED.fullmatch(display)
    if wrapped:
        marker, text = wrapped.groups()
        definition = table.metrics.annotations.get(marker, {})
        if not definition:
            for source, passage in table.metrics.sources.items():
                if re.search(
                    re.escape(marker) + r"\s+(?:represents?|denotes?|indicates?|marks?|means?)\b",
                    passage,
                    re.I,
                ):
                    definition = {"source": source, "quote": passage}
                    break
        return text, {"marker": marker, "notation": display, **definition}
    text, annotation = table.metrics.scalar_text(cell)
    if annotation:
        return text, {"marker": display[-1], "notation": display, **annotation}
    return text, None


def parse_number(text):
    return numeric.number(normalize_scalar(text))


def validate_trees(table, args):
    targets.fields(args, {"left", "right", "relation"})
    if not isinstance(args["relation"], str) or args["relation"] not in numeric.RELATIONS:
        raise Invalid("未知表达式比较关系")
    nodes = leaves = 0

    def visit(expr, depth, refs):
        nonlocal nodes, leaves
        nodes += 1
        if depth > MAX_DEPTH or nodes > MAX_NODES:
            raise Invalid("表达式超过深度或节点总数限制")
        if not isinstance(expr, dict) or not isinstance(expr.get("op"), str):
            raise Invalid("表达式节点必须包含字符串 op")
        op = expr["op"]
        if op == "cell":
            targets.fields(expr, {"op", "ref"})
            ref = expr["ref"]
            if not isinstance(ref, str) or ref not in table.cells or table.cells[ref].row == 0:
                raise Invalid(f"表达式操作数不是原表数据单元格：{ref!r}")
            leaves += 1
            if leaves > MAX_LEAVES:
                raise Invalid("表达式超过操作数总数限制")
            refs.append(ref)
        elif op == "sub":
            targets.fields(expr, {"op", "left", "right"})
            visit(expr["left"], depth + 1, refs)
            visit(expr["right"], depth + 1, refs)
        elif op in AGGREGATES:
            targets.fields(expr, {"op", "items"})
            children = expr["items"]
            if not isinstance(children, list) or not 2 <= len(children) <= MAX_ITEMS:
                raise Invalid(f"{op} 需要 2–{MAX_ITEMS} 个子表达式")
            for child in children:
                visit(child, depth + 1, refs)
        else:
            raise Invalid(f"表达式节点不在白名单中：{op}")

    sides = {"left": [], "right": []}
    for side, refs in sides.items():
        visit(args[side], 1, refs)
    return sides


def leaf_refs(expr):
    """Iterate a previously validated expression in evaluation order."""
    if expr["op"] == "cell":
        yield expr["ref"]
    elif expr["op"] == "sub":
        yield from leaf_refs(expr["left"])
        yield from leaf_refs(expr["right"])
    else:
        for child in expr["items"]:
            yield from leaf_refs(child)


# Facts about a column's quantity come from the header, matrix layout or caption,
# never from the model's claimed answer. Named quantities outrank a caption fallback.
METRIC_WORDS = {
    "accuracy",
    "precision",
    "recall",
    "meteor",
    "ter",
    "auc",
    "throughput",
    "latency",
    "loss",
    "time",
    "memory",
    "f1",
    "f-score",
    "wer",
    "cer",
    "pearson",
    "spearman",
    *(n.casefold() for n in NAMED),
    *(n.casefold() for n in GLOSSARY),
}
METRIC_NAME = re.compile(
    r"(?<![\w])("
    + "|".join(re.escape(t) for t in sorted(METRIC_WORDS, key=len, reverse=True))
    + r")(?![\w])",
    re.I,
)
RATE_UNIT = re.compile(r"\b(?:instances|samples|examples|tokens|words)/s\b", re.I)
DOMAIN_HEADER = re.compile(r"(?:in-domain|out-of-domain|dataset|domain|benchmark)\s+[^\s]+$", re.I)
PHASE = re.compile(r"\b(train(?:ing)?|inference|test(?:ing)?|dev(?:elopment)?)\b", re.I)
SCALE = re.compile(
    r"\b0\s*[-–—,]\s*(?:100|1)\b|[×✕]\s*\d+(?:\.\d+)?|\b(?:thousands?|millions?|billions?)\b", re.I
)
AVERAGING = re.compile(r"\b(macro|micro|weighted|unweighted)\b", re.I)


def parent_header(table, cell, info):
    raw = table.cells[info["header_ref"]].text
    stripped = re.sub(r"(?<=\D)\.\d+$", "", raw)
    hdr = table.cells[info["header_ref"]].row
    return stripped if any(c.text == stripped for c in table.row(hdr)) else raw


def column_quantity(table, cell, info, header):
    """Return a measurement identity, and provenance when derived beyond the header."""
    names = {m[0].casefold() for m in METRIC_NAME.finditer(header)}
    metric = info["metric"].casefold()
    if info["ambiguous_metric"] or len(names) > 1:
        return ("column", cell.col), info["header_ref"]
    if names or metric in METRIC_WORDS or "metric" in info["sources"]:
        if metric == "rouge":
            # ROUGE-1 and ROUGE-2 are separate quantities.
            return ("column", header.casefold()), info["header_ref"]
        name = metric if metric in METRIC_WORDS else next(iter(names), metric)
        return ("metric", name), info["header_ref"]
    caption = table.metrics.sources["table_caption"]
    if cell.col > 1:
        if re.search(r"\bconfusion matrix\b", caption, re.I):
            return ("matrix", "class frequency"), "table_caption"
        if re.search(r"\b(?:total absolute numbers?|counts?) of errors?\b", caption, re.I):
            return ("matrix", "error count"), "table_caption"
        if DOMAIN_HEADER.fullmatch(header) and re.search(
            r"\b(?:datasets?|domains?|benchmarks?)\b", caption, re.I
        ):
            return ("matrix", "shared dataset outcome"), "table_caption"
        # A reported common coefficient over benchmark columns (e.g. in a
        # context block) can compare different benchmarks on the displayed scale.
        if re.search(
            r"\b(?:Spearman|Pearson)(?:[’']s)?\s+(?:[ρr]|correlation|coefficient)\b", caption, re.I
        ):
            if not info["unit"] and re.match(r"\w+\s*:", header):
                return ("matrix", "reported correlation"), "table_caption"
    return ("column", cell.col), info["header_ref"]


def read_operand(table, ref, out):
    cell = table.cells[ref]
    info = table.metrics.column(cell)
    heading_row = table.cells[info["header_ref"]].row
    headers, selected_row = table.row(heading_row), table.row(cell.row)
    if [c.text for c in selected_row] == [c.text for c in headers] or (
        cell.row == info["rows"][0] and layout.secondary_header(headers, selected_row)
    ):
        raise Review(f"{ref} 属于重复表头，不能作为原始数值")
    value, unit = numeric.read_scalar(
        table, ref, out, normalize_scalar=normalize_scalar, scalar_text=scalar_text
    )
    item = out["operands"][-1]
    header = parent_header(table, cell, info)
    identity, source = column_quantity(table, cell, info, header)
    rate = RATE_UNIT.search(header)
    if not rate and re.search(r"\(\s*[A-Za-z]+\s*/\s*[A-Za-z]+\s*\)", header):
        raise Review(f"{ref} 的表头使用暂不支持的比率单位")
    if rate:
        if unit:
            raise Review(f"{ref} 的速率单位与显示单位冲突")
        unit = rate[0].casefold()
    if identity == ("matrix", "error count") and unit not in (None, "count"):
        raise Review(f"{ref} 的显示单位与绝对计数口径冲突")
    if identity == ("matrix", "error count") or (identity == ("matrix", "class frequency") and not unit):
        if value != value.to_integral_value() or value < 0:
            raise Review(f"{ref} 缺少非负计数或明确频率尺度的依据")
        unit = unit or "count"
    unit = unit or "displayed_scalar"
    item.update(
        unit=unit,
        original=cell.original,
        raw_header=info["raw_header"],
        quantity=identity[1],
        quantity_source=source,
        scale=info["scale"],
        block_rows=info["rows"],
    )
    # Distinct parent headings of a repeated-measures table may denote distinct
    # phases (training/inference). The repeated child names identify variants
    # within each phase. Remain conservative across these parent columns.
    phase = tuple(m[1].casefold() for m in PHASE.finditer(header))
    hdr_row = heading_row
    parents = [parent_header(table, h, {"header_ref": h.ref}) for h in headers]
    if not phase and parents.count(header) > 1 and identity[0] == "metric":
        phase = (header.casefold(),)
    scale = tuple(
        "".join(m[0].split()).casefold().replace("–", "-").replace("—", "-")
        for m in SCALE.finditer(header)
    )
    averaging = tuple(m[0].casefold() for m in AVERAGING.finditer(header))
    item.update(scale_markers=list(scale), phase=list(phase), averaging=list(averaging))
    if header != table.cells[info["header_ref"]].text or parents.count(header) > 1:
        if hdr_row + 1 < cell.row:
            child = table.cells[f"r{hdr_row + 1}c{cell.col}"]
            if re.fullmatch(r"[A-Za-z][\w -]*", child.text):
                item.update(subheader_ref=child.ref, subheader=child.raw)
    return value, (unit, identity, tuple(info["rows"]), phase, scale, averaging)
