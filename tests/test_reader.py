"""Offline presentation tests; records here are deliberately synthetic."""

from paperlens.reader import numeric, picture, reader


def fixture(status="undetermined", execution="ok"):
    return dict(
        finding_id="n",
        modality="numeric",
        source_task_id="t",
        status=status,
        summary="Claim",
        reason="Original reason.",
        original={"execution_status": execution},
        task={},
        provenance={},
        tool_results=[],
    )


def test_technical_results_excluded_from_verdict_and_review():
    f = fixture("refuted", "execution_error")
    assert numeric(f, None)["status"] == "technical" and not numeric(f, None)["eligible"]
    f = fixture()
    assert numeric(f, None)["eligible"]
    assert not numeric(f, "running")["eligible"]
    f["mapping_error"] = "detached"
    assert numeric(f, None)["status"] == "technical"
    for status in ("supported", "refuted"):
        assert not numeric(fixture(status), None)["eligible"]


def test_review_failure_and_missing_support_are_separate():
    f = fixture()
    f["review"] = {"execution_status": "incomplete", "reason": "technical", "reviewed_verdict": None}
    assert numeric(f, "failed")["status"] == "undetermined"
    f["review"] = {
        "execution_status": "completed",
        "reason_type": "insufficient_evidence",
        "reviewed_verdict": "refuted",
    }
    row = numeric(f, "completed")
    assert "缺少必要佐证" in row["explanation"] and row["status"] == "refuted" and not row["eligible"]


def test_unrun_counts_are_unknown_and_skipped_is_outside_scope():
    d = dict(
        analysis_id="a",
        created="",
        state="failed",
        snapshot={"revision": 1},
        reviews={},
        review_state="not_requested",
        scans={},
        findings=[],
        branches={"image": {"state": "skipped"}, "numeric": {"state": "failed"}},
    )
    r = reader(d, {})
    assert r["images"] is None and r["counts"]["refuted"] is None
    assert (r["done"], r["total"]) == (0, 1)
    d["branches"]["numeric"]["state"] = "completed"
    assert reader(d, {})["counts"]["supported"] == 0


def test_preserve_display_and_only_show_genuine_locations():
    f = fixture("supported")
    f["task"] = {
        "tables": [
            dict(
                table_id="t",
                table_caption="Table 1",
                table_column_names=["Model", "Accuracy"],
                table_content_values=[["B", "82.10%"]],
            )
        ]
    }
    f["provenance"] = {
        "locations": {
            "facts": [
                dict(
                    check_id="c",
                    adopted=True,
                    status="ok",
                    computation="82.10 = 82.10",
                    operands=[
                        dict(
                            kind="python_table_cell",
                            table_id="t",
                            ref="r1c2",
                            display="82.10%",
                            origins=[dict(page=2, row=2, col=2, bbox=None)],
                        )
                    ],
                )
            ]
        }
    }
    row = numeric(f, None)
    o = row["facts"][0]["operands"][0]
    assert all(x in o["text"] for x in ("Table 1", "B", "Accuracy", "82.10%"))
    assert o["loc"] == {"page": 2, "bbox": None}


def test_vision_and_human_outcomes_remain_candidates():
    f = dict(
        finding_id="i",
        original={
            "method": "exact_rgb_pixels",
            "model_review": {"advice": {"status": "review_required", "reason": "Inspect"}},
            "human_review": {"decision": "retain_concern", "reason": "See caption"},
        },
    )
    r = picture(f, "a")
    assert r["status"] == "image" and r["human"] == "保留疑点" and r["vision"]
