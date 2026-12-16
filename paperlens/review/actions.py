"""Action-local retrieval over an immutable snapshot. No model or verdict logic."""

from copy import copy, deepcopy
from inspect import signature

from paperlens.dispatch.papers import SnapshotError
from paperlens.gateway import GatewayError

from .retrieval import MAX_ACTIONS, MAX_TOTAL

TOOLS = frozenset(
    (
        "search_text",
        "read_context",
        "read_pages",
        "find_tables",
        "table_references",
        "table_sources",
        "get_table",
        "locate",
        "calculate",
    )
)


def execute(refs, actions):
    store = refs.store
    if not isinstance(actions, list) or len(actions) > MAX_ACTIONS:
        raise ValueError("Invalid action list or per-pass limit exceeded")
    if store._rounds >= 2 or store._attempts + len(actions) > MAX_TOTAL:
        raise ValueError("Retrieval budget exhausted")
    store._rounds += 1
    current = []
    for action in actions:
        store._attempts += 1
        name = action.get("tool") if isinstance(action, dict) else None
        args = action.get("arguments") if isinstance(action, dict) else None
        record = dict(
            operation_id=f"O{store._attempts:02d}",
            round=store._rounds,
            tool=name,
            raw_action=deepcopy(action),
            arguments=None,
            status="error",
            outcome=None,
            matched_count=0,
            truncated=False,
            evidence_ids=[],
            details={},
            scope={"snapshot": store.snapshot.identity},
        )
        current.append(record)
        store.records.append(record)
        phase = "parameter_error"
        try:
            if not isinstance(action, dict) or set(action) != {"tool", "arguments"}:
                raise ValueError("Expected tool and arguments")
            if not isinstance(name, str) or name not in TOOLS or not isinstance(args, dict):
                raise ValueError("Unknown retrieval tool or invalid arguments")
            # Only result containers are staged. The snapshot and the original task stay shared.
            staged = copy(store)
            staged.evidence = store.evidence.copy()
            staged.tables = store.tables.copy()
            staged.calculations = store.calculations.copy()
            method = getattr(staged, "_" + name)
            signature(method).bind(record, **args)
            phase = "reference_error"
            translated = refs.arguments(args)
            record["arguments"] = translated
            phase = "execution_error"
            method(record, **translated)
            record["evidence_ids"] = list(dict.fromkeys(record["evidence_ids"]))
            record["status"] = (
                "limited" if record["truncated"] else "ok" if record["matched_count"] else "empty"
            )
            record["outcome"] = (
                "truncated"
                if record["truncated"]
                else "calculation_errors"
                if record["details"].get("failed_checks")
                else "evidence"
                if record["evidence_ids"]
                else "empty"
            )
            store.evidence, store.tables = staged.evidence, staged.tables
            store.calculations, store._next_calc = staged.calculations, staged._next_calc
        except (SnapshotError, GatewayError, MemoryError) as exc:
            record.update(
                outcome="global_error",
                matched_count=0,
                truncated=False,
                evidence_ids=[],
                details={"error": str(exc), "exception": type(exc).__name__},
            )
            refs.sync()
            raise
        except Exception as exc:
            # The original tools use ValueError for invalid argument values and
            # KeyError for missing source identifiers. Keep actual failure text.
            outcome = phase
            if phase == "execution_error" and isinstance(exc, (ValueError, KeyError)):
                outcome = "parameter_error"
            record.update(
                outcome=outcome,
                matched_count=0,
                truncated=False,
                evidence_ids=[],
                details={"error": str(exc), "exception": type(exc).__name__},
            )
    refs.sync()
    return current


def feedback(refs):
    """Preserve the previous model view; add the identity, input and outcome of each action."""
    rows = refs.records()
    for row, record in zip(rows, refs.store.records):
        raw = record["raw_action"]
        row.update(
            operation_id=record["operation_id"],
            round=record["round"],
            submitted=raw,
            outcome=record["outcome"],
        )
    return rows
