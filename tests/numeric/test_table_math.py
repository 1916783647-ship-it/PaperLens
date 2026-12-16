"""Hand-built calculation plans. These do not evaluate planner or detector accuracy."""

import unittest

from paperlens.numeric.compute import compute_batch
from paperlens.numeric.sources import Sources


def table(tid, metric="Accuracy (%)", rows=None):
    return {
        "table_id": tid,
        "table_column_names": ["Model", metric],
        "table_caption": "Model comparison",
        "table_content_values": rows or [["P", "80"], ["Q", "84"]],
    }


def task(claim, tables=(), blocks=()):
    return Sources(
        dict(
            task_id="probe",
            task_type="mixed" if tables and blocks else "table" if tables else "text",
            claim=claim,
            source={},
            tables=list(tables),
            text_evidence=[
                dict(block_id=f"B{i}", text=t, page=i, evidence_id=f"E{i}")
                for i, t in enumerate(blocks, 1)
            ],
        )
    )


def cell(tid, row):
    return dict(op="cell", table_id=tid, ref=f"r{row}c2")


def calc(src, tool, **args):
    return compute_batch(
        src, [dict(check_id="x", tool=tool, arguments=args, purpose="independent test")]
    )[0]


class MultiCalculationTests(unittest.TestCase):
    def test_qualified_cells_direct_delta_and_limited_extremes(self):
        src = task(
            "The gain is larger in experiment X.",
            [table("X"), table("Y", rows=[["P", "48"], ["Q", "49"]])],
        )
        x0, x1, y0, y1 = cell("X", 1), cell("X", 2), cell("Y", 1), cell("Y", 2)
        f = calc(src, "compare_cells", left_cell=x1, right_cell=y1, relation="gt")
        self.assertIs(f["arithmetic_passed"], True, f)
        self.assertEqual([r["cell"] for r in f["operands"]], ["X::r2c2", "Y::r2c2"])
        for left, right, relation in [
            (dict(op="sub", left=x1, right=x0), dict(op="sub", left=y1, right=y0), "gt"),
            (dict(op="min", items=[x1, y1]), dict(op="max", items=[x0, y0]), "lt"),
        ]:
            f = calc(src, "compare_expressions", left=left, right=right, relation=relation)
            self.assertIs(f["arithmetic_passed"], True, f)
        for ref in ("r1c2", dict(op="cell", table_id="missing", ref="r1c2")):
            self.assertEqual(
                calc(src, "compare_cells", left_cell=x1, right_cell=ref, relation="gt")[
                    "execution_status"
                ],
                "error",
            )
        self.assertEqual(
            calc(src, "verify_extreme", cell="r1c2", scope="full_column", kind="min", unique=False)[
                "execution_status"
            ],
            "error",
        )

    def test_explicit_metric_units_and_phase_conflicts(self):
        for wrong in ("Recall (%)", "Accuracy (ms)", "Test Accuracy (%)"):
            first = "Train Accuracy (%)" if wrong.startswith("Test") else "Accuracy (%)"
            src = task("Compare the results.", [table("X", first), table("Y", wrong)])
            f = calc(
                src, "compare_cells", left_cell=cell("X", 1), right_cell=cell("Y", 1), relation="gt"
            )
            self.assertIn(f["admissibility"], ("failed", "conflict"), f)
