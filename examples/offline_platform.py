"""Synthetic UI fixture and in-process stage replies. No transport or credentials."""

import json

import pymupdf

from paperlens.gateway.models import Reply
from paperlens.numeric.messages import PROMPTS
from paperlens.review.messages import PROMPTS as REVIEW


def fixture(path):
    from examples.generate_sample import generate_sample

    generate_sample(path)
    with pymupdf.open(path) as doc:
        doc[1].insert_text((45, 500), "Model A has a statistically significant advantage.", fontsize=10)
        doc[1].insert_text((45, 545), "Model B shows a significant gain.", fontsize=10)
        doc[1].insert_text((45, 595), "The paired test for Model A reports p < 0.01.", fontsize=10)
        doc.saveIncr()
    return path


class Mock:
    backend = "offline"

    def __init__(self, role, config):
        self.role, self.config = role, config

    def validate_input(self, packet):
        assert [k["role"] for k in packet] == ["system", "user"]

    def request(self, packet):
        system = packet[0]["content"]
        data = json.loads(packet[1]["content"])
        if self.role == "dispatch":
            rows = []
            for bid, paragraph in data["primary"]:
                for phrase in (
                    "Model A obtains 92.5% accuracy on the test split.",
                    "Model A has a statistically significant advantage.",
                    "Model B shows a significant gain.",
                ):
                    if phrase not in paragraph:
                        continue
                    table = data["catalog"][0]["id"]
                    rows.append(
                        dict(
                            claim_spans=[dict(block_id=bid, quote=phrase)],
                            task_type="single_table",
                            table_ids=[table],
                            text_block_ids=[],
                            header_selections={table: {"rows": [1]}},
                            association_reason="Use the experiment table for the named systems.",
                        )
                    )
            answer = {"candidates": rows}
        elif self.role == "numeric":
            stage = next(k for k, v in PROMPTS.items() if v == system)
            tid = data["paper"]["tables"][0]["table_id"]
            ref = tid + "::r1c2"
            if stage == "analysis":
                answer = dict(
                    interpretation="Assess the accuracy or statistical assertion.",
                    verification_goals=["Inspect the test scores."],
                    evidence_refs=[ref],
                    calculation_approach="Use the specified accuracy cell.",
                    open_questions=[],
                )
            elif stage == "plan":
                checks = (
                    [
                        dict(
                            tool="verify_value",
                            check_id="c1",
                            purpose="Check the stated accuracy.",
                            arguments=dict(
                                cell=dict(type="cell", table_id=tid, ref="r1c2"),
                                target="92.5",
                                unit="percent",
                            ),
                        )
                    ]
                    if "92.5" in data["paper"]["claim"]
                    else []
                )
                answer = dict(checks=checks, open_questions=[], adjustments=[])
            elif stage == "synthesis" and "92.5" in data["paper"]["claim"]:
                answer = dict(
                    action="decide",
                    verdict="supported",
                    summary="The selected accuracy equals the report.",
                    evidence_check_ids=["c1"],
                    evidence_refs=[ref],
                    remaining_questions=[],
                )
            elif stage == "fallback":
                answer = dict(
                    verdict="undetermined",
                    basis="The accuracy table provides no paired test.",
                    evidence=[],
                    unresolved_parts=["The statistical comparison needs a reported test."],
                )
            else:
                answer = dict(
                    action="fallback",
                    reason="The accuracy table gives no test.",
                    remaining_questions=["Find statistical evidence."],
                )
        else:
            if system == REVIEW["review_plan"]:
                answer = dict(
                    analysis="Find the reported paired test.",
                    actions=[dict(tool="search_text", arguments=dict(query="paired test"))],
                )
            else:
                card = next(c for c in data["evidence"] if "paired test" in c.get("text", ""))
                answer = dict(
                    action="finish",
                    status="approved",
                    reason_type="supported",
                    reason="A separate paragraph reports the paired test for Model A.",
                    evidence_ids=[card["id"]],
                    resolved_issues=["Reported test located."],
                    remaining_issues=[],
                    limitations=[],
                )
        return Reply(json.dumps(answer), "fixture", "offline", self.config.model, actual_model=None)


def offline_app(root):
    from paperlens.images.model_gateway import ModelError, VisionGateway
    from paperlens.web import create_app

    def offline(*args, **kwargs):
        raise ModelError("离线演示未启用视觉外发。")

    VisionGateway.describe = offline
    return create_app(root, binder=Mock)


def main():
    import argparse
    from pathlib import Path

    import uvicorn

    p = argparse.ArgumentParser()
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--port", type=int, default=8000)
    a = p.parse_args()
    a.root.mkdir(parents=True, exist_ok=True)
    path = a.root / "teaching-example.pdf"
    if not path.exists():
        fixture(path)
    print("Offline demo PDF:", path)
    uvicorn.run(offline_app(a.root), host="127.0.0.1", port=a.port)


if __name__ == "__main__":
    main()
