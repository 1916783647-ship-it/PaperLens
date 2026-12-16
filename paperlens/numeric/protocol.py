"""JSON parsing, evidence fields and independent vote validation."""

import json
from decimal import Decimal, InvalidOperation

from .table.schema import Invalid, clean

VERDICTS = ("supported", "refuted", "undetermined")


def text_field(obj, name):
    value = obj.get(name)
    if not isinstance(value, str) or not value.strip():
        raise Invalid(f"{name} must be nonempty text")
    return value


def strings(obj, name):
    value = obj.get(name)
    if not isinstance(value, list) or any(not isinstance(s, str) or not s.strip() for s in value):
        raise Invalid(f"{name} must be a list of nonempty strings")
    return value


def references(obj, name, allowed):
    refs = strings(obj, name)
    missing = [ref for ref in refs if ref not in allowed]
    if missing:
        raise Invalid(f"Unknown {name}: {missing}")
    return refs


def object_reply(content):
    def distinct_keys(items):
        obj = {}
        for k, v in items:
            if k in obj:
                raise Invalid(f"Duplicate JSON key: {k}")
            obj[k] = v
        return obj

    def invalid_constant(name):
        raise Invalid(f"Invalid JSON constant: {name}")

    if not isinstance(content, str):
        raise Invalid("Expected JSON text")
    try:
        obj = json.loads(content, object_pairs_hook=distinct_keys, parse_constant=invalid_constant)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise Invalid(f"Invalid JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise Invalid("Reply must be a JSON object")
    return obj


def analysis_reply(obj, allowed):
    # The analysis stage has no decision field. Do not reinterpret free prose as a vote.
    expected = {
        "interpretation",
        "verification_goals",
        "evidence_refs",
        "calculation_approach",
        "open_questions",
    }
    if set(obj) != expected:
        raise Invalid(
            "Analysis must use the five evidence-planning fields only, without a preliminary verdict"
        )
    for key in ("interpretation", "calculation_approach"):
        text_field(obj, key)
    goals = strings(obj, "verification_goals")
    questions = strings(obj, "open_questions")
    references(obj, "evidence_refs", allowed)
    if any(
        s.strip().casefold() in VERDICTS
        for s in [*(v for v in obj.values() if isinstance(v, str)), *goals, *questions]
    ):
        raise Invalid("Analysis must not give a preliminary verdict")
    return obj


def plan_reply(obj):
    if not isinstance(obj.get("checks"), list):
        raise Invalid("checks must be a list")
    strings(obj, "open_questions")
    strings(obj, "adjustments")
    return obj


def same_display(cell, copied):
    """An exact copy, cleaned formatting, or equivalent pure number on the same scale."""
    if type(copied) not in (str, int, float, type(None)):
        return False
    if cell.raw == copied or cell.text == clean(copied):
        return True
    if copied is None or cell.raw is None:
        return False
    try:
        left, right = Decimal(cell.text), Decimal(clean(copied))
        return left.is_finite() and right.is_finite() and left == right
    except (InvalidOperation, ValueError):
        return False


def vote_reply(obj, table):
    verdict = obj.get("verdict")
    if verdict not in VERDICTS:
        raise Invalid("Invalid independent verdict")
    text_field(obj, "basis")
    strings(obj, "unresolved_parts")
    evidence = obj.get("evidence")
    if not isinstance(evidence, list) or (verdict != "undetermined" and not evidence):
        raise Invalid("Independent determination requires original cell evidence")
    for e in evidence:
        if not isinstance(e, dict) or not isinstance(e.get("cell"), str) or "value" not in e:
            raise Invalid("Each cited cell needs its coordinate and a copied value")
        cell = table.cells.get(e["cell"])
        if cell is None or not same_display(cell, e["value"]):
            raise Invalid(f"Copied evidence disagrees with the original table: {e['cell']}")
    return obj


def analysis_input(parsed, stage_record):
    """Remove one known envelope annotation. All business validation still runs in Workflow.main."""
    if parsed.get("type") != "json_object":
        return parsed
    normalized = {key: value for key, value in parsed.items() if key != "type"}
    stage_record["normalizations"] = [
        {"field": "type", "original": "json_object", "action": "omit_response_format_metadata"}
    ]
    stage_record["normalized"] = normalized
    return normalized
