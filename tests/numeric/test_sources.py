"""Offline protocol boundary tests. Deliberately incorrect extractions are test inputs."""

import json
import unittest

from sample_tasks import Client, analysis, cell, decision, plan, table, task, vote

from paperlens.numeric.agent import verify
from paperlens.numeric.compute import compute_batch
from paperlens.numeric.sources import Sources


def prose(value, unit=None, **source):
    leaf = dict(type="text_value", value=value, **source)
    if unit:
        leaf["unit"] = unit
    return leaf


def check(tool, **args):
    return dict(check_id="probe", tool=tool, purpose="offline computation", arguments=args)


def fact(src, tool, **args):
    return compute_batch(src, [check(tool, **args)])[0]


def percent(n, d):
    return dict(op="ratio", display="percent", left=n, right=d)


class ExtractionTests(unittest.TestCase):
    def test_no_inventory_and_no_text_matching(self):
        self.assertFalse(hasattr(Sources, "_register"))
        src = Sources(task())
        self.assertNotIn("text_values", src.model_input())
        # 7.25 is absent from the block. Neither absence nor the wrong block ID inhibits arithmetic.
        c = check(
            "compare_cells",
            left_cell=prose("7.25", block_id="nowhere", quote="invented"),
            right_cell=prose("6.25"),
            relation="gt",
        )
        c["context_refs"] = ["E123", "local count"]
        f = compute_batch(src, [c])[0]
        self.assertTrue(f["arithmetic_passed"], f)
        left = f["operands"][0]
        self.assertEqual(left["raw"], "7.25")
        self.assertEqual(left["reported_source"], dict(block_id="nowhere", quote="invented"))
        self.assertIsNone(left["location"]["start"])
        self.assertIsNone(left["location"]["block_id"])

    def test_ratio_division_and_growth(self):
        s = Sources(task("The reported increase is 20%."))
        a, b = prose("12", "count"), prose("10", "count")
        for op, expected, u in [
            ("div", "1.2", "ratio"),
            ("ratio", "1.2", "ratio"),
            ("relative_change", "20.0", "percent"),
            ("sub", "2", "count"),
        ]:
            with self.subTest(op=op):
                f = fact(
                    s,
                    "compare_expressions",
                    left=dict(op=op, left=a, right=b),
                    right=prose(expected, u),
                    relation="eq",
                )
                self.assertTrue(f["arithmetic_passed"], f)
                self.assertNotEqual(f["admissibility"], "conflict")
        f = fact(
            s,
            "verify_difference",
            left_cell=prose("40%"),
            right_cell=prose("20%"),
            target="20",
            unit="percentage_points",
        )
        # An explicit percent-sign target is not a reported percentage-point change.
        self.assertEqual(f["execution_status"], "error")

    def test_mixed_operands_and_display(self):
        t = task("The margin is 4 percentage points.")
        t.update(task_type="mixed", tables=[table("T")])
        s = Sources(t)
        f = fact(
            s,
            "verify_difference",
            left_cell=prose("84.0%"),
            right_cell=cell("T", 1),
            target="4",
            unit="percentage_points",
        )
        self.assertIs(f["arithmetic_passed"], True, f)
        a, b = f["operands"]
        self.assertEqual(
            [a["provenance"], b["provenance"]], ["llm_extracted_unverified", "python_table_cell"]
        )
        self.assertEqual(b["location"]["ref"], "r1c2")
        self.assertEqual(a["raw"], "84.0%")

    def test_single_and_multiple_tables(self):
        t = task()
        t.update(task_type="table", text_evidence=[], tables=[table("X")])
        for ts in (t["tables"], [table("X"), table("Y")]):
            src = Sources(dict(t, tables=ts))
            f = fact(
                src,
                "compare_cells",
                left_cell=cell("X", 1),
                right_cell=cell(ts[-1]["table_id"], 2),
                relation="lt",
            )
            self.assertIs(f["arithmetic_passed"], True, f)
            self.assertTrue(all(o["provenance"] == "python_table_cell" for o in f["operands"]))
        for bad in (prose("17"), dict(cell("X", 1), value="17"), cell("X", 99)):
            self.assertEqual(
                fact(src, "compare_cells", left_cell=bad, right_cell=cell("X", 1), relation="lt")[
                    "execution_status"
                ],
                "error",
            )

    def test_scaled_counts_and_unverified_explanation(self):
        src = Sources(task())
        f = fact(
            src,
            "compare_cells",
            left_cell=prose("3.50k", "count", description="count"),
            right_cell=prose("3500", "count"),
            relation="eq",
        )
        self.assertTrue(f["arithmetic_passed"], f)
        self.assertEqual(f["operands"][0]["raw"], "3.50k")
        self.assertEqual(
            fact(
                src, "compare_cells", left_cell=prose("3.50k"), right_cell=prose("3500"), relation="eq"
            )["execution_status"],
            "error",
        )

    def test_invalid_math_and_units(self):
        s = Sources(task())
        for bad in [
            prose("NaN"),
            prose("0.7 to 1"),
            prose("33%", "ratio"),
            dict(op="div", left=prose("1"), right=prose("0")),
            dict(op="const", value="2"),
            dict(op="sum", items=[prose("1")] * 100),
        ]:
            self.assertEqual(
                fact(s, "compare_expressions", left=bad, right=prose("7"), relation="eq")[
                    "execution_status"
                ],
                "error",
            )
        f = fact(
            s, "compare_cells", left_cell=prose("3", "kg"), right_cell=prose("4", "ms"), relation="lt"
        )
        self.assertEqual(f["admissibility"], "conflict")

    def test_analysis_aliases_and_main(self):
        a = dict(analysis(), evidence_refs=["E991", "the total in the passage"])
        c = check("verify_value", cell=percent(prose("8"), prose("10")), target="80", unit="percent")
        tr = {}
        r = verify(task(), Client([a, plan([c]), decision([], ["probe"])]), tr)
        self.assertEqual(r["verification_state"], "arithmetic_on_unverified_prose", r)
        self.assertEqual(len(tr["stages"]), 3)
        tr = {}
        r = verify(task(), Client([dict(a, verdict="supported"), vote(), vote()]), tr)
        self.assertEqual(r["decision_method"], "fallback")
        self.assertTrue(tr["main_error"])

    def test_supplement_and_independent_votes(self):
        fix = dict(
            action="supplement",
            reason="Check ratio",
            remaining_questions=[],
            checks=[
                check("verify_value", cell=percent(prose("8"), prose("10")), target="80", unit="percent")
            ],
        )
        fb = dict(
            action="fallback", reason="Independent data missing", remaining_questions=["Replication"]
        )
        other = vote("supported", [dict(ref="E1", value="10 samples")])
        c = Client([analysis(), plan([]), fix, fb, vote(), other, vote()])
        tr = {}
        r = verify(task(), c, tr)
        self.assertEqual((r["verdict"], r["tool_verification"]), ("undetermined", "partial"), r)
        self.assertEqual(len(c.calls), 7)
        self.assertEqual(tr["batches"][-1]["phase"], "supplement")
        self.assertEqual(c.calls[-1], c.calls[-3])
        self.assertEqual(set(json.loads(c.calls[-1][1][1]["content"])), {"paper"})
