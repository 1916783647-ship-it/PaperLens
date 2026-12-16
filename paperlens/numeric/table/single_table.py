"""Read component and scale selections before executing single-table checks."""

import re
from collections import Counter
from copy import copy
from dataclasses import replace
from decimal import DecimalException

from . import checks, comparability, expressions, formats, layout, numeric, targets
from .checks import MAX_CHECKS
from .schema import Invalid, Review


def requests_for(table, tool, args):
    """Strip only documented component fields, retaining the full model request for the trace."""
    operands = []
    nodes = 0

    def visit(node, depth):
        nonlocal nodes
        nodes += 1
        if depth > expressions.MAX_DEPTH or nodes > expressions.MAX_NODES:
            raise Invalid("Expression exceeds its depth or node limit")
        if not isinstance(node, dict):
            return node
        value = dict(node)
        if node.get("op") == "cell":
            component = value.pop("component", None)
            if "component" in node and not isinstance(component, str):
                raise Invalid("component must be a name")
            operands.append((value.get("ref"), component))
        elif node.get("op") == "sub":
            for side in ("left", "right"):
                if side in node:
                    value[side] = visit(node[side], depth + 1)
        elif isinstance(node.get("items"), list):
            if len(node["items"]) > expressions.MAX_ITEMS:
                raise Invalid("Too many aggregate members")
            value["items"] = [visit(x, depth + 1) for x in node["items"]]
        return value

    args = dict(args)
    if tool == "compare_expressions":
        for side in ("left", "right"):
            if side in args:
                args[side] = visit(args[side], 1)
        expressions.validate_trees(table, args)
    elif tool in numeric.PARAMS:
        pairs = (
            (("cell", "component"),)
            if "cell" in numeric.PARAMS[tool]
            else (("left_cell", "left_component"), ("right_cell", "right_component"))
        )
        for key, sel in pairs:
            if sel in args and not isinstance(args[sel], str):
                raise Invalid("component must be a name")
            component = args.pop(sel, None)
            operands.append((args.get(key), component))
        targets.fields(args, numeric.PARAMS[tool])
        if tool == "verify_extreme":
            ref, component = operands[0]
            if isinstance(ref, str) and ref in table.cells and table.cells[ref].row:
                refs, _ = layout.extreme_scope(table, table.cells[ref].col)
                operands = [(r, component) for r in refs]
    return args, operands


def operand_view(table, requests):
    """Make a private read-only-to-callers numeric view. Cell.raw and source offsets stay original."""
    readings = {}
    selectors = {}
    for ref, selector in requests:
        if not isinstance(ref, str) or ref not in table.cells or table.cells[ref].row == 0:
            raise Invalid(f"Invalid body coordinate {ref!r}")
        if ref in selectors and selector != selectors[ref]:
            raise Review(f"{ref}: all reads of a composite coordinate must identify the same component")
        selectors[ref] = selector
        value = formats.read_format(table, table.cells[ref], selector)
        if value:
            if ref in readings and readings[ref] != value:
                raise Review(f"{ref}: distinct components of one cell cannot represent the same measure")
            readings[ref] = value
    if not readings:
        return table, {}
    view = copy(table)
    view.cells = dict(table.cells)
    view.metrics = copy(table.metrics)
    view.metrics.table = view
    view.metrics.columns = dict(table.metrics.columns)
    for ref, (value, meta) in readings.items():
        cell = table.cells[ref]
        view.cells[ref] = replace(cell, text=value)
        info = table.metrics.column(cell)
        key = (info["rows"][0], cell.col)
        if meta["format"] == "uncertainty":
            continue
        metric = "parameter count" if meta["format"] == "scaled_count" else meta["selected"]
        sources = dict(info["sources"], metric=dict(source=meta["source_refs"][0]))
        overrides = dict(metric=metric, sources=sources, ambiguous_metric=False)
        if meta["format"] == "scaled_count":
            if info["unit"] not in (None, "count"):
                raise Review("Parameter header has an incompatible unit")
            overrides["unit"] = "count"
        else:
            # Remove the compound name only in the *numeric* header view, retaining phase/scale markers.
            header = table.cells[info["header_ref"]]
            for decl in meta["declarations"]:
                if decl["source"] == header.ref:
                    view.cells[header.ref] = replace(
                        header, text=header.text.replace(decl["quote"], metric)
                    )
        view.metrics.columns[key] = dict(info, **overrides)
    return view, readings


def bound_report(table, view, check, args, binding, calculation_target):
    """Use a validated original claim token and run the unchanged Decimal report arithmetic."""
    fields = {"check_id", "tool", "purpose", "arguments"}
    if not fields <= set(check) or set(check) - fields - {"target_quote", "context_refs"}:
        raise Invalid("Invalid check fields")
    if not isinstance(check["purpose"], str) or not check["purpose"].strip():
        raise Invalid("Empty purpose")
    ctx = check.get("context_refs", [])
    if not targets.strings(ctx) or any(
        r not in table.cells and not table.metrics.sources.get(r, "").strip() for r in ctx
    ):
        raise Invalid("Invalid context source")
    tool = check["tool"]
    refs = [args["cell"]] if tool == "verify_value" else [args["left_cell"], args["right_cell"]]
    if not isinstance(args["unit"], str) or args["unit"] not in numeric.UNITS:
        raise Invalid("Invalid report unit")
    adapted = dict(check, arguments=dict(args, target=calculation_target), target_binding=binding)
    checks._source_target(table, adapted, refs)
    raw, _ = checks._report_tool(view, adapted, report_scale=targets.report_scale)
    comp = raw["comparability"]
    status = {"provisional": "uncertain", "unavailable": "failed"}.get(comp["status"], comp["status"])
    if isinstance(raw.get("arithmetic_passed"), bool):
        if binding.get("multiplier"):
            qualify_scaled_precision(raw, calculation_target)
        if raw["arithmetic_passed"] is None and status == "confirmed":
            status = "uncertain"
    raw.pop("passed", None)
    structural = set(table.structural_context(refs))
    if raw["operands"]:
        for operand in raw["operands"]:
            structural.update(operand.get("measure_sources", []))
    raw.update(
        target_quote=binding["source_token"],
        tool=tool,
        context_refs=list(ctx),
        purpose=check["purpose"],
        admissibility=status,
        structural_sources=sorted(structural),
        sources=sorted(set(refs) | set(ctx) | structural),
        execution_status="ok"
        if isinstance(raw["arithmetic_passed"], bool) or "rounding_bound" in raw
        else "error",
    )
    return raw


def scaled_binding(table, check, args, refs):
    if args["unit"] != "count" or not all(
        formats.parameter_sources(table, table.cells[r]) for r in refs
    ):
        raise Review("A scaled target needs a documented parameter-count column and unit=count")
    quote = targets.quoted(table, check.get("target_quote", table.claim))
    model_target = args["target"]
    wanted = formats.AMOUNT.fullmatch(model_target)
    token_pattern = re.compile(rf"(?<![\w./±+\-−])({expressions.NUMBER})(?=\s*[KMB]\b)")
    bind_check = dict(check, arguments=dict(args, target=wanted["mantissa"]))
    binding = targets.bind_target(
        table, bind_check, quote, number_pattern=expressions.NUMBER, tokens=token_pattern
    )
    src = formats.AMOUNT.match(table.claim, binding["claim_span"][0])
    _, end = targets.quote_span(table.claim, quote)
    if not src or src.end() > end or src["multiplier"] != wanted["multiplier"]:
        raise Invalid("No unique original target with this multiplier in the supplied quote")
    if not (
        re.match(r"\s+(?:trainable\s+|model\s+)?param(?:eter)?s?\b", table.claim[src.end() :], re.I)
        or re.search(
            r"\bparam(?:eter)?s?(?:\s+count)?\s*(?:(?:of|is|was)\s+|[=:]\s*)$",
            table.claim[: src.start()],
            re.I,
        )
    ):
        raise Review("The scaled claim value lacks a local parameter-count dimension")
    origin = formats.scaled(table.claim, src)
    binding.update(
        model_target=model_target,
        source_token=src[0],
        claim_span=list(src.span()),
        **{k: v for k, v in origin.items() if k not in ("text", "raw_span")},
    )
    return binding, origin["normalized"]


def uncertainty_binding(table, check, args, readings):
    if check["tool"] != "verify_value" or args["cell"] not in readings:
        return None
    _, meta = readings[args["cell"]]
    if meta["format"] != "uncertainty":
        return None
    wanted = str(args["target"])
    if not re.fullmatch(expressions.NUMBER, wanted):
        return None
    quote = targets.quoted(table, check.get("target_quote", table.claim))
    lo, hi = targets.quote_span(table.claim, quote)
    target = expressions.parse_number(wanted)[0]
    pair = re.compile(
        rf"(?<![\w./±+\-−])(?P<center>{expressions.NUMBER})\s*(?P<pct>[%％]?)\s*"
        rf"(?P<paren>\()?\s*±\s*(?P<error>{expressions.NUMBER})(?P<pct2>[%％]?)(?(paren)\))"
        rf"(?![\w/±]|\.\d)"
    )
    matches = []
    for m in pair.finditer(table.claim):
        if not lo <= m.start() or not m.end() <= hi:
            continue
        role = meta["selected"]
        token = m[role]
        n = expressions.parse_number(token)[0]
        if n == target and n.is_signed() == target.is_signed():
            if (m["pct"] or m["pct2"]) and args["unit"] != "percent":
                raise Review("Reported ± pair explicitly uses %")
            matches.append(
                dict(
                    source_token=token,
                    model_target=args["target"],
                    source="cleaned_claim",
                    claim_span=list(m.span(role)),
                    component=role,
                    pair_span=list(m.span()),
                )
            )
        else:
            other = m["error" if role == "center" else "center"]
            if expressions.parse_number(other)[0] == target:
                raise Invalid("Target is in the opposite ± component")
    if not matches:
        return None
    # A second explicit occurrence in this quotation could denote a different requirement.
    if len(matches) != 1 or any(
        expressions.parse_number(m[1])[0] == target
        and not matches[0]["pair_span"][0] <= m.start() + lo < matches[0]["pair_span"][1]
        for m in expressions.TOKEN.finditer(quote)
    ):
        raise Invalid("Ambiguous source for reported ± component")
    return matches[0], matches[0]["source_token"]


def qualify_scaled_precision(raw, target):
    # Integer counts without a multiplier are exact. A printed 10.9M has a 0.1M display step.
    from decimal import Decimal

    if raw.get("arithmetic_passed") is not False:
        return
    target = Decimal(target)
    values = [Decimal(o["value"]) for o in raw["operands"]]
    bound = sum(numeric.half_step(v) for v in [*values, target] if v.as_tuple().exponent > 0)
    if bound and abs(Decimal(raw["actual"]) - target) <= bound:
        raw.update(arithmetic_passed=None, rounding_bound=str(bound))
        raw["basis"] += "; scaled display precision overlaps the reported value"
        raw["arithmetic_basis"] = raw["basis"]


def execute(table, check):
    if (
        not isinstance(check, dict)
        or not isinstance(check.get("tool"), str)
        or not isinstance(check.get("arguments"), dict)
    ):
        raise Invalid("Expected a named tool and argument object")
    tool = check["tool"]
    args, requests = requests_for(table, tool, check["arguments"])
    view, readings = operand_view(table, requests)
    scaled_target = (
        tool in ("verify_value", "verify_difference")
        and isinstance(args["target"], str)
        and formats.AMOUNT.fullmatch(args["target"])
    )
    binding = (
        scaled_binding(table, check, args, [ref for ref, _ in requests])
        if scaled_target
        else uncertainty_binding(table, check, args, readings)
    )
    if binding:
        out = bound_report(table, view, check, args, *binding)
    else:
        out = checks._run(view, dict(check, arguments=args))
        if (
            tool in ("verify_value", "verify_difference")
            and out.get("target")
            and any(m["format"] == "scaled_count" for _, m in readings.values())
        ):
            qualify_scaled_precision(out, out["target"])
            if out["arithmetic_passed"] is None and out["admissibility"] == "confirmed":
                out["admissibility"] = "uncertain"
    out["arguments"] = check["arguments"]
    if not readings:
        return out
    if "target" in args and tool in ("verify_value", "verify_difference"):
        quote = targets.quoted(table, check.get("target_quote", table.claim))
        roles = {m["selected"] for _, m in readings.values() if m["format"] == "metric_tuple"}
        mentioned = {
            formats.ALIASES[m[0].casefold()]
            for m in re.finditer(rf"(?<![\w-]){formats.LABEL}(?![\w-])", quote, re.I)
        }
        for _, meta in readings.values():
            if meta["format"] == "metric_tuple":
                mentioned.update(
                    label
                    for label in meta["names"]
                    if re.search(r"(?<![\w-])" + re.escape(label) + r"(?![\w-])", quote, re.I)
                )
        if roles and (not mentioned or not mentioned <= roles):
            raise Review(
                "Target quote mentions another metric; supply an exact narrower target_quote linking the value to its component"
            )
    structural = set(out.get("structural_sources", []))
    for operand in out["operands"]:
        ref = operand["cell"]
        if ref not in readings:
            continue
        _, meta = readings[ref]
        operand.update(component_reading=meta, display=table.cells[ref].text, raw=table.cells[ref].raw)
        structural.update(meta["source_refs"])
        if meta["format"] == "scaled_count":
            operand["scale"] = "base parameter count"
        if meta["format"] == "metric_tuple":
            operand["measure_sources"] = sorted(
                set(operand.get("measure_sources", [])) | set(meta["source_refs"])
            )
            operand["quantity_source"] = meta["declarations"][0]["source"]
    if tool == "compare_cells" and "execution" in out:
        for side in ("left", "right"):
            selector = check["arguments"].get(side + "_component")
            if selector is not None:
                out["execution"]["arguments"][side]["component"] = selector
    for side in ("left_expression", "right_expression"):
        tree = out.get(side)
        if tree:
            pending = [tree]
            while pending:
                node = pending.pop()
                if node.get("op") == "cell" and node.get("ref") in readings:
                    meta = readings[node["ref"]][1]
                    if "selected" in meta:
                        node["component"] = meta["selected"]
                pending.extend(
                    n for n in (node.get("left"), node.get("right"), *node.get("items", [])) if n
                )
    out["structural_sources"] = sorted(structural)
    out["sources"] = sorted(set(out["sources"]) | structural)
    # Unary formats do not provide a licence to compare distinct variables or a spread to a center.
    kinds = {m["selected"] for _, m in readings.values() if m["format"] == "metric_tuple"}
    count_formats = sum(m["format"] == "scaled_count" for _, m in readings.values())
    spread = {
        r for r, (_, m) in readings.items() if m["format"] == "uncertainty" and m["selected"] == "error"
    }
    error_types = {m["error_kind"] for _, m in readings.values() if m.get("selected") == "error"}
    if (
        len(kinds) > 1
        or len(error_types) > 1
        or (spread and set(r for r, _ in requests) != spread)
        or (
            count_formats
            and any(not formats.parameter_sources(table, table.cells[r]) for r, _ in requests)
        )
    ):
        reason = "Operands identify different metric components, uncertainty roles or count dimensions"
        out.update(
            admissibility="conflict",
            comparability=comparability.decision("conflict", reason),
            basis=reason,
        )
    return out


def compute_batch(table, checks, used_ids=()):
    """Validate identifiers and execute one batch of table checks."""
    if not isinstance(checks, list) or len(checks) > MAX_CHECKS:
        raise Invalid(f"checks must be an array of at most {MAX_CHECKS} entries; batch not executed")
    counts = Counter(
        c["check_id"] for c in checks if isinstance(c, dict) and isinstance(c.get("check_id"), str)
    )
    used = set(used_ids)
    results = []
    for pos, c in enumerate(checks):
        c = c if isinstance(c, dict) else {}
        cid = c.get("check_id")
        try:
            if not isinstance(cid, str) or not cid.strip() or counts[cid] != 1 or cid in used:
                raise Invalid("Missing, duplicate or previously used check_id.")
            out = execute(table, c)
        except (Invalid, Review, DecimalException) as exc:
            out = dict(
                check_id=cid if isinstance(cid, str) else None,
                tool=c.get("tool"),
                arguments=c.get("arguments"),
                purpose=c.get("purpose"),
                operands=[],
                sources=[],
                structural_sources=[],
                arithmetic_passed=None,
                admissibility="failed",
                execution_status="error",
                error_kind=type(exc).__name__,
                basis=str(exc),
            )
        results.append(dict(out, batch_index=pos))
    return results
