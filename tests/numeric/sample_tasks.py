import json
from copy import deepcopy


class Client:
    mode = "synthetic"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def request(self, stage, packet):
        self.calls.append((stage, deepcopy(packet)))
        return json.dumps(self.replies.pop(0))


def analysis():
    return dict(
        interpretation="Compare stated quantities",
        verification_goals=["Check source"],
        evidence_refs=["B"],
        calculation_approach="Use observed counts.",
        open_questions=[],
    )


def plan(checks):
    return dict(checks=checks, open_questions=[], adjustments=[])


def decision(refs, ids):
    return dict(
        action="decide",
        verdict="supported",
        summary="Count ratio agrees with the report",
        evidence_refs=refs,
        evidence_check_ids=ids,
        remaining_questions=[],
    )


def vote(verdict="undetermined", evidence=None):
    return dict(
        verdict=verdict,
        basis="Check original materials.",
        evidence=evidence or [],
        unresolved_parts=["Missing replication"] if verdict == "undetermined" else [],
    )


def task(claim="The matching share was 80%.", text="The audit had 10 samples with 8 samples matched."):
    return dict(
        task_id="fixture",
        task_type="text",
        claim=claim,
        tables=[],
        source={},
        text_evidence=[dict(block_id="B", text=text, page=1, evidence_id="E1")],
    )


def table(tid, metric="Accuracy (%)", rows=None):
    return {
        "table_id": tid,
        "table_column_names": ["Model", metric],
        "table_caption": "Model comparison",
        "table_content_values": rows or [["P", "80"], ["Q", "84"]],
    }


def cell(tid, row):
    return dict(op="cell", table_id=tid, ref=f"r{row}c2")
