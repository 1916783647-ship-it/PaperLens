"""Offline checks for the integrated package and its public boundaries."""

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import paperlens
from paperlens.dispatch.agent import scan_batch
from paperlens.dispatch.messages import envelope
from paperlens.gateway.defaults import default_config
from paperlens.numeric.compute import compute_batch
from paperlens.numeric.sources import Sources
from paperlens.review.agent import eligible


def test_no_old_runtime_imports():
    old = {
        "numeric_v06",
        "numeric_v061",
        "numeric_agent",
        "numeric_review",
        "coordinator",
        "paper_anomaly",
        "llm_gateway",
        "vendor",
        "numeric_gateway_client",
    }
    for path in Path(paperlens.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.Import):
                assert not old.intersection(alias.name.split(".")[0] for alias in node.names), path
            elif isinstance(node, ast.ImportFrom) and not node.level:
                assert node.module.split(".")[0] not in old, path


def test_dispatch_uses_actual_json_messages():
    calls = []

    def ask(stage, messages):
        calls.append(stage)
        assert "JSON" in messages[0]["content"]
        assert json.loads(messages[1]["content"]) == {"batch_id": "demo"}
        return '{"candidates":[]}'

    client = SimpleNamespace(backend="api", config=default_config("api"), ask=ask)
    assert scan_batch(None, {"batch_id": "demo"}, client) == []
    assert calls == ["dispatch"]
    with pytest.raises(ValueError):
        envelope('{"lookup":{}, "lookup":{}}')


def test_review_only_for_successful_undetermined_checks():
    for status in ("ok", "error"):
        for verdict in ("supported", "refuted", "undetermined", None):
            assert eligible(dict(execution_status=status, verdict=verdict)) == (
                status == "ok" and verdict == "undetermined"
            )


@pytest.mark.parametrize(
    "header,first,second,component",
    [
        ("EM/F1", "60/84", "72/90", "F1"),
        ("Accuracy", "80 ± 2", "84 ± 3", "center"),
        ("Parameters", "10.2M", "10.9M", None),
    ],
)
def test_numeric_component_evidence(header, first, second, component):
    table = dict(
        table_id="T",
        table_caption="Results",
        table_column_names=["Method", header],
        table_content_values=[["P", first], ["Q", second]],
    )
    src = Sources(
        dict(
            task_type="table",
            task_id="demo",
            claim="Q has a higher value than P.",
            source={},
            tables=[table],
        )
    )
    args = dict(left_cell="r2c2", right_cell="r1c2", relation="gt")
    if component:
        args.update(left_component=component, right_component=component)
    (fact,) = compute_batch(src, [dict(check_id="one", tool="compare_cells", arguments=args)])
    assert fact["arithmetic_passed"] is True
    assert [item["cell"] for item in fact["operands"]] == ["T::r2c2", "T::r1c2"]
    assert [item["source_reading"]["raw"] for item in fact["operands"]] == [second, first]
