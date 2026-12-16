"""Evaluate only the fixed vocabulary on values read from original table cells."""

import operator
import re
from decimal import Decimal

from .schema import Invalid, Review

NUMBER = r"[+\-−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+\-]?\d+)?"
SCALAR = re.compile(rf"({NUMBER})\s*(%|ms|s|kg|g|cm|m)?")
TOKEN = re.compile(rf"(?<![\w./±+\-−])({NUMBER})(?![\w/±]|\.\d)")
RELATIONS = {k: getattr(operator, k) for k in ("gt", "ge", "lt", "le", "eq", "ne")}
UNITS = {"scalar", "percent", "points", "percentage_points", "count", "s", "ms", "kg", "g", "m", "cm"}
PARAMS = {
    "compare_cells": {"left_cell", "right_cell", "relation"},
    "verify_value": {"cell", "target", "unit"},
    "verify_difference": {"left_cell", "right_cell", "target", "unit"},
    "verify_extreme": {"cell", "scope", "kind", "unique"},
}
SYMBOLS = dict(gt=">", ge="≥", lt="<", le="≤", eq="=", ne="≠")


def number(text):
    if len(text) > 80:
        raise Review("数字超出支持精度")
    match = SCALAR.fullmatch(text.replace("％", "%"))
    if not match:
        raise Review(f"缺失或无法解析的单一数值 {text!r}")
    value = Decimal(match[1].replace(",", "").replace("−", "-"))
    if abs(value.as_tuple().exponent) > 60 or len(value.as_tuple().digits) > 50:
        raise Review("数字超出支持精度")
    return value, {"%": "percent"}.get(match[2], match[2])


def read_scalar(table, ref, out, *, normalize_scalar=None, scalar_text=None):
    """Read one original scalar and its evidence; apply no inter-operand scope policy."""
    cell = table.cells[ref]
    item = {"cell": ref, "raw": cell.raw}
    out["operands"].append(item)
    info = table.metrics.column(cell)
    text, annotation = scalar_text(table, cell) if scalar_text else table.metrics.scalar_text(cell)
    item.update(display=text, header_ref=info["header_ref"], condition=info["condition"])
    if annotation:
        item["annotation"] = annotation
    if normalize_scalar is not None:
        parsed_text = normalize_scalar(text)
        if parsed_text != text:
            item["numeric_text"] = parsed_text
        try:
            value, suffix = number(parsed_text)
        except Review as exc:
            raise Review(f"{ref}: {exc}") from exc
    else:
        value, suffix = number(text)
    declared = info["unit"]
    if declared == "unsupported":
        raise Review("表头包含暂不支持的单位")
    if declared and suffix and declared != suffix:
        raise Review("单元格和表头单位冲突")
    item["value"] = str(value)
    return value, suffix or declared


def validate_arguments(tool, a, part, *, tokens=TOKEN):
    if "target" in a:
        quoted = [m[1] for m in tokens.finditer(part)]
        if not isinstance(a["target"], str) or a["target"] not in quoted:
            raise Invalid(
                f"arguments.target={a['target']!r} must be an exact numeric token in the quote, "
                f"including its sign and printed precision. Tokens: {quoted!r}. "
                "Use a target only for a reported value or difference, never a condition or table value."
            )
        if not isinstance(a["unit"], str) or a["unit"] not in UNITS:
            raise Invalid("未知目标单位")
    if tool == "verify_extreme":
        if a["kind"] not in ("min", "max") or type(a["unique"]) is not bool:
            raise Invalid("非法极值参数")
        if not isinstance(a["scope"], str):
            raise Invalid("scope 必须为字符串")


def half_step(value):
    return Decimal("0.5").scaleb(value.as_tuple().exponent)


def verify_report(actual, values, unit, a, out, *, parse_number=number):
    target = parse_number(a["target"])[0]
    out.update(actual=str(actual), target=str(target), target_quote=a["target"], unit=a["unit"])
    if actual == target:
        out["passed"] = True
    elif unit == "count":
        out["passed"] = False
    else:
        bound = sum(half_step(v) for v in values) + half_step(target)
        out["rounding_bound"] = str(bound)
        if abs(actual - target) > bound:
            out["passed"] = False
    expr = " − ".join(str(v) for v in values)
    reading = f"{expr} = {actual}" if len(values) > 1 else f"{a['cell']} 显示 {actual}"
    out["basis"] = f"{reading}，报告值 {a['target']} ({a['unit']})"
    if out["passed"] is None:
        out["basis"] += "，显示精度的舍入区间相交"
