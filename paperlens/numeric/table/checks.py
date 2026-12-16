"""Deterministic computations for V0.5. No planning, semantic verdict or model calls."""

import math
import re
from decimal import DecimalException, Inexact, localcontext

from . import comparability, expressions, layout, numeric, scope_rules, targets
from .schema import Invalid, Review

MAX_CHECKS = 16


def _comparability(table, args, operands, units):
    # Locations describe where data were measured. A different block alone does not establish
    # incompatible measurements. Check known dimensions independently before raising a scope doubt.
    unknown = []
    view = [dict(operand) for operand in operands]
    for field in ("block_rows", "phase", "row_phases", "scale_markers", "averaging"):
        values = {tuple(o[field]) for o in operands}
        if len(values) > 1 and (field == "block_rows" or len(values - {()}) == 1):
            unknown.append(field)
            for item in view:
                item[field] = []
    assessment = comparability.admissibility(table, args, view, units)
    if assessment["status"] == "conflict":
        return assessment
    if unknown:
        return comparability.decision(
            "provisional",
            "Verify experimental scope from original sources: " + ", ".join(unknown),
            reviewable=True,
        )
    return assessment


def _source_target(table, check, refs):
    """The target binder validates the signed target, scale suffix and unique source span before calling us."""
    span = tuple(check["target_binding"]["claim_span"])
    # The inherited binding excludes first-column names. Complete table-indexed names can
    # also occur on another identity axis; numbers inside them identify the method.
    names = {
        name.text
        for entry in table.object_index.entries
        for name in entry.names
        if any(ch.isdigit() for ch in name.text)
    }
    for name in names:
        for match in re.finditer(r"(?<!\w)" + re.escape(name) + r"(?!\w)", table.claim, re.I):
            if match.start() <= span[0] and span[1] <= match.end():
                raise Invalid("target occurs inside a table entity name: " + name)
    for assignment in targets.ASSIGNMENT.finditer(table.claim):
        if assignment.span("value") != span:
            continue
        name = assignment["name"].casefold()
        for ref in refs:
            cell = table.cells[ref]
            info = table.metrics.column(cell)
            labels = [
                table.cells[info["header_ref"]].text,
                table.cells[f"r{cell.row}c1"].text,
                *info["aliases"],
            ]
            if name not in {label.casefold() for label in labels}:
                raise Invalid("target is the assigned value of another field: " + assignment[0])


def _report_tool(table, check, *, report_scale):
    """Evaluate reported values, differences and extrema without the cross-column veto."""
    args, tool = check["arguments"], check["tool"]
    refs = [args["left_cell"], args["right_cell"]] if tool == "verify_difference" else [args["cell"]]
    out = dict(
        check_id=check["check_id"],
        tool=tool,
        arguments=args,
        operands=[],
        passed=None,
        arithmetic_passed=None,
    )
    if tool == "verify_extreme":
        refs, skipped = layout.extreme_scope(table, table.cells[args["cell"]].col)
        out.update(scope_cells=refs, skipped_headers=skipped)
        if args["cell"] not in refs:
            raise Invalid("Extreme target is not a data cell.")
    else:
        _source_target(table, check, refs)
        out["target_binding"] = check["target_binding"]
    cells = [dict(op="cell", ref=r) for r in refs]
    # No aggregate nodes here: these arguments are for the shared dimension checker only.
    sides = dict(left=cells[0], right=cells[-1])
    try:
        with localcontext() as ctx:
            ctx.prec = 256
            ctx.traps[Inexact] = True
            reads = [comparability.arithmetic(table, node, {}, out) for node in cells]
            values, units = zip(*reads)
            assessment = _comparability(table, sides, out["operands"], units)
            if tool == "verify_extreme":
                extreme = (max if args["kind"] == "max" else min)(values)
                ties = [r for r, v in zip(refs, values) if v == extreme]
                out.update(
                    extreme=str(extreme),
                    tied_cells=ties,
                    passed=args["cell"] in ties and (not args["unique"] or len(ties) == 1),
                    basis=f"{args['kind']} of {len(refs)} column values = {extreme}; ties {ties}",
                )
            else:
                observed = None if units[0] == "displayed_scalar" else units[0]
                try:
                    report_scale(tool, args["unit"], observed)
                except Review as exc:
                    assessment = comparability.decision("conflict", str(exc))
                actual = values[0] if tool == "verify_value" else values[0] - values[1]
                numeric.verify_report(
                    actual, values, observed, args, out, parse_number=expressions.parse_number
                )
            out.update(
                arithmetic_passed=out["passed"], arithmetic_basis=out["basis"], comparability=assessment
            )
    except (Review, DecimalException) as exc:
        out.update(basis=str(exc), comparability=comparability.decision("unavailable", str(exc)))
    return out, set(refs)


def _run(table, check):
    required = {"check_id", "purpose", "tool", "arguments"}
    if not required <= check.keys() or check.keys() - required - {"target_quote", "context_refs"}:
        raise Invalid(
            "Each check needs check_id, purpose, tool and arguments; optional target_quote, context_refs."
        )
    if not isinstance(check["purpose"], str) or not check["purpose"].strip():
        raise Invalid("purpose must be nonempty text")
    tool, ctx = check["tool"], check.get("context_refs", [])
    if not isinstance(tool, str) or tool not in {*numeric.PARAMS, "compare_expressions"}:
        raise Invalid("Unknown numerical tool.")
    if not targets.strings(ctx) or any(
        r not in table.cells and not table.metrics.sources.get(r, "").strip() for r in ctx
    ):
        raise Invalid("Missing or empty context source.")
    quote = check.get("target_quote", table.claim)
    adapted = targets.execution_check(
        dict(
            check_id=check["check_id"],
            tool=tool,
            arguments=check["arguments"],
            claim_part=quote,
            context_cells=[],
        )
    )
    if adapted["tool"] == "compare_expressions":
        raw, refs = comparability.run_check(table, adapted)
        if isinstance(raw.get("arithmetic_passed"), bool):
            units = [raw[k]["unit"] for k in ("left_expression", "right_expression")]
            raw["comparability"] = _comparability(table, adapted["arguments"], raw["operands"], units)
        if tool == "compare_cells":
            raw["execution"] = dict(tool=adapted["tool"], arguments=adapted["arguments"])
    else:
        if tool == "compare_cells":
            raise Invalid("compare_cells expects left_cell, right_cell and relation.")
        args = adapted["arguments"]
        target = args.get("target") if isinstance(args, dict) else None
        if type(target) in (int, float):
            if isinstance(target, float) and not math.isfinite(target):
                raise Invalid("A numeric target must be finite.")
            adapted = dict(adapted, arguments=dict(args, target=str(target)))
        raw, refs = targets.run_check(
            table,
            adapted,
            execute=_report_tool,
            number_pattern=expressions.NUMBER,
            tokens=expressions.TOKEN,
        )
        if "target_binding" in raw:
            raw["target_binding"]["model_target"] = target
    comp = raw["comparability"]
    if comp["status"] == "unavailable":
        # A display such as '3 s' under an '(ms)' header is internally contradictory.
        # Keep this distinct from an unsupported numeric format without interpreting an error message.
        for operand in raw["operands"]:
            declared = table.metrics.column(table.cells[operand["cell"]])["unit"]
            scalar = numeric.SCALAR.fullmatch(operand.get("display", "").replace("％", "%"))
            if (
                declared
                and scalar
                and scalar[2]
                and declared != {"%": "percent"}.get(scalar[2], scalar[2])
            ):
                comp = raw["comparability"] = comparability.decision("conflict", comp["reason"])
                break
    if comp["status"] == "provisional":
        candidate = scope_rules.comparison_scope(table, raw["operands"])
        if candidate:
            raw["metric_association"] = candidate
    admissibility = {"provisional": "uncertain", "unavailable": "failed"}.get(
        comp["status"], comp["status"]
    )
    if raw["arithmetic_passed"] is None and admissibility == "confirmed":
        admissibility = "uncertain"  # overlapping display-rounding intervals
    actual_refs = [o["cell"] for o in raw["operands"]]
    structural = set(table.structural_context(actual_refs)) if actual_refs else set()
    for operand in raw["operands"]:
        structural.update(operand.get("measure_sources", []))
        if operand.get("subheader_ref"):
            structural.add(operand["subheader_ref"])
        note = (operand.get("annotation") or {}).get("source")
        if note:
            structural.add(note)
    structural.update(item["cell"] for item in raw.get("skipped_headers", []))
    if "metric_association" in raw:
        structural.update(raw["metric_association"]["documents"])
    raw.pop("passed", None)  # only one field for the mathematical relation
    has_calculation = isinstance(raw["arithmetic_passed"], bool) or "rounding_bound" in raw
    raw.update(
        tool=tool,
        arguments=check["arguments"],
        context_refs=list(ctx),
        purpose=check["purpose"],
        structural_sources=sorted(structural),
        sources=sorted(set(refs) | structural | set(ctx)),
        admissibility=admissibility,
        execution_status="ok" if has_calculation else "error",
    )
    return raw
