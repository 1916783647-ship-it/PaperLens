"""Bind a reported value to a unique original claim span and verify the unit."""

import re
from copy import deepcopy
from decimal import Decimal, InvalidOperation

from . import numeric
from .numeric import NUMBER, TOKEN
from .schema import Invalid, Review


def fields(obj, names):
    if not isinstance(obj, dict) or set(obj) != set(names):
        raise Invalid("字段不匹配，要求 " + ", ".join(sorted(names)))


def strings(items):
    return isinstance(items, list) and all(isinstance(s, str) and s.strip() for s in items)


def operand_refs(check):
    return [v for k, v in check["arguments"].items() if k in ("cell", "left_cell", "right_cell")]


CITATION = re.compile(r"\b(?:table|fig(?:ure)?)\s+\d+\b", re.I)


ASSIGNMENT = re.compile(rf"\b(?P<name>[A-Za-z_]\w*)\s*=\s*(?P<value>{NUMBER})(?![\w/%±]|\.\d)")


def quote_span(claim, quote):
    start = claim.index(quote)
    if claim.find(quote, start + 1) != -1:
        raise Review("引文出现多次，请提供足以定位的连续上下文")
    return start, start + len(quote)


def bind_target(table, check, quote, *, number_pattern=NUMBER, tokens=TOKEN):
    """Resolve only a uniquely located, signed Decimal-equivalent source token."""
    args = check["arguments"]
    wanted = args.get("target")
    if not isinstance(wanted, str) or not re.fullmatch(number_pattern, wanted) or len(wanted) > 80:
        raise Invalid("arguments.target 须为原文数值字符串")

    def decimal(text):
        try:
            return Decimal(text.replace("−", "-").replace(",", ""))
        except InvalidOperation as exc:
            raise Invalid("arguments.target 超出支持精度") from exc

    value = decimal(wanted)
    start, end = quote_span(table.claim, quote)
    excluded = [m.span() for m in CITATION.finditer(table.claim)]
    excluded.extend(m.span(1) for m in re.finditer(r"\b[A-Za-z][\w-]*\((\d+)\)", table.claim))
    excluded.extend(
        m.span(1)
        for m in re.finditer(
            rf"\b(?:model|method|run|trial|fold|seed|version|epoch)\s*[-#: ]\s*({number_pattern})\b",
            table.claim,
            re.I,
        )
    )
    excluded.extend(
        m.span()
        for m in re.finditer(rf"(?:{number_pattern})\s*[–±/]\s*(?:{number_pattern})", table.claim)
    )
    for row in range(1, table.height + 1):
        name = table.cells[f"r{row}c1"].text
        if re.search(r"[a-z]", name, re.I) and re.search(r"\d", name):
            excluded.extend(
                m.span()
                for m in re.finditer(r"(?<!\w)" + re.escape(name) + r"(?!\w)", table.claim, re.I)
            )
    matches = [
        m
        for m in tokens.finditer(table.claim)
        if start <= m.start() and m.end() <= end and not any(a <= m.start() < b for a, b in excluded)
    ]
    candidates = [
        m
        for m in matches
        if len(m[1]) <= 80 and decimal(m[1]) == value and decimal(m[1]).is_signed() == value.is_signed()
    ]
    if len(candidates) != 1:
        raise Invalid(
            f"arguments.target={wanted!r} 无唯一原文数值依据（含符号）；可引用 {[(m[1], m.start()) for m in matches]}"
        )
    (token,) = candidates
    return {
        "model_target": wanted,
        "source_token": token[1],
        "claim_span": list(token.span()),
        "source": "cleaned_claim",
    }


def report_scale(tool, unit, observed):
    # No conversion. For unsuffixed numbers the reviewer can identify a score
    # in displayed points; physical and percentage scales need table evidence.
    if tool == "verify_difference" and observed == "percent":
        if unit not in ("percentage_points", "points"):
            raise Review("百分制绝对差值需要百分点口径")
    elif unit == "percentage_points" or (observed and unit != observed):
        raise Review("计划单位与表中显示尺度不一致")
    elif observed is None and unit not in ("scalar", "points"):
        raise Review("表内无该单位尺度的依据")


def quoted(table, text):
    if not isinstance(text, str) or not text.strip() or text not in table.claim:
        raise Invalid("引文必须是完整陈述中的连续原文")
    return text


def run_check(table, original, *, execute, number_pattern=numeric.NUMBER, tokens=numeric.TOKEN):
    fields(original, ("check_id", "claim_part", "tool", "arguments", "context_cells"))
    c = deepcopy(original)
    quote = quoted(table, c["claim_part"])
    tool, args = c["tool"], c["arguments"]
    if not isinstance(tool, str) or tool not in numeric.PARAMS:
        raise Invalid("未知工具")
    fields(args, numeric.PARAMS[tool])
    refs = operand_refs(c)
    if not all(isinstance(r, str) and r in table.cells and table.cells[r].row for r in refs):
        raise Invalid("操作数必须引用原表数据单元格")
    ctx = c["context_cells"]
    if not strings(ctx) or any(r not in table.cells for r in ctx):
        raise Invalid("上下文坐标不存在")
    if tool == "compare_cells" and (
        not isinstance(args["relation"], str) or args["relation"] not in numeric.RELATIONS
    ):
        raise Invalid("非法比较运算符")
    if "target" in args:
        c["target_binding"] = bind_target(table, c, quote, number_pattern=number_pattern, tokens=tokens)
        args["target"] = c["target_binding"]["source_token"]
        end = c["target_binding"]["claim_span"][1]
        if re.match(
            r"\s*(?:km|mm|mg|min|hours?|minutes?|bytes?|[kMG]B|USD|°C|Hz)\b", table.claim[end:], re.I
        ):
            raise Review("目标数带有四工具不支持的显式单位")
        suffix = re.match(
            r"\s*(percentage\s+points?\b|%|％|ms\b|s\b|kg\b|g\b|cm\b|m\b)", table.claim[end:], re.I
        )
        if suffix:
            literal = suffix[1].lower()
            explicit = (
                "percentage_points"
                if literal.startswith("percentage")
                else ("percent" if literal in ("%", "％") else literal)
            )
            if args["unit"] != explicit:
                raise Review("目标数后明确标注的单位与计划不同")
    numeric.validate_arguments(tool, args, quote, tokens=tokens)
    if tool == "verify_extreme" and args["scope"] != "full_column":
        raise Review("极值工具仅支持 full_column，不能执行子集排名")
    c["context_cells"] = sorted(set(ctx) | set(table.structural_context(refs)))
    return execute(table, c, report_scale=report_scale)


def execution_check(check):
    """Adapt only the exact direct-comparison signature. Old malformed fields remain invalid."""
    if not isinstance(check, dict) or check.get("tool") != "compare_cells":
        return check
    args = check.get("arguments")
    if not isinstance(args, dict) or set(args) != {"left_cell", "right_cell", "relation"}:
        return check
    return dict(
        check,
        tool="compare_expressions",
        arguments={
            "left": {"op": "cell", "ref": args["left_cell"]},
            "right": {"op": "cell", "ref": args["right_cell"]},
            "relation": args["relation"],
        },
    )
