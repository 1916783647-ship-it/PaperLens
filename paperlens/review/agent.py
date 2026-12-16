"""Selective review: retrieve independently, decide, optionally supplement once."""

import json
from copy import deepcopy

from paperlens.dispatch import papers
from paperlens.gateway import GatewayError

from .actions import execute, feedback
from .cases import digest_json
from .messages import packet
from .references import References
from .retrieval import ReviewStore, need


class ReviewError(ValueError):
    """Evidence identity, retrieval limits or reply protocol prevent release."""


def require(condition, message):
    if not condition:
        raise ReviewError(message)


def _nonempty(value, name):
    require(isinstance(value, str) and value.strip(), f"Missing {name}")
    return value


def _texts(value, name):
    require(
        isinstance(value, list) and all(isinstance(s, str) and s.strip() for s in value),
        f"Expected an array of nonempty strings in {name}",
    )
    return value


def _actions(obj, *, supplement=False):
    actions = obj.get("actions")
    require(isinstance(actions, list), "A plan must specify actions as a list")
    require(len(actions) <= 8, "Retrieval budget exceeded: at most eight actions per pass")
    require(not supplement or actions, "A supplementary search must request specific actions")
    return actions


REASONS = {
    "approved": {"supported"},
    "rejected_contradiction": {"numerical_contradiction", "evidence_contradiction"},
    "rejected_insufficient_evidence": {"insufficient_evidence"},
    "review_incomplete": {"technical_limitation"},
}


def eligible(result):
    return result.get("execution_status") == "ok" and result.get("verdict") == "undetermined"


def select(report, mode="none", task_ids=()):
    """Select only executed, undecided cases. Unknown IDs in an explicit request are errors."""
    wanted = list(task_ids)
    need(
        mode in ("none", "all", "specified")
        and len(set(wanted)) == len(wanted)
        and (mode == "specified" or not wanted),
        "Invalid review selection",
    )
    cases = {}
    for paper in report["papers"]:
        tasks = {c["task"]["task_id"]: c for c in paper["candidates"] if c["status"] == "built"}
        for e in paper["executions"]:
            if not eligible(e["result"]):
                continue
            tid = e["task_id"]
            c = tasks[tid]
            need(tid not in cases and tid == e["result"]["task_id"], "Ambiguous task identity")
            cases[tid] = dict(
                case_id=tid,
                task=c["task"],
                result=e["result"],
                mapping=c["mapping"],
                snapshot=paper["snapshot"],
            )
    need(set(wanted) <= cases.keys(), "Unknown, unexecuted, failed or already decided selection")
    return deepcopy([cases[k] for k in (cases if mode == "all" else wanted)])


def merge(report, reviews=()):
    """Return the full paper report with a separate review and effective outcome per execution."""
    output = deepcopy(report)
    rows = list(reviews)
    by_id = {r["task_id"]: r for r in rows}
    need(len(rows) == len(by_id), "Duplicate review result")
    for p in output["papers"]:
        summary = []
        tasks = {c["task"]["task_id"]: c["task"] for c in p["candidates"] if c["status"] == "built"}
        for e in p["executions"]:
            r = e["result"]
            tid = e["task_id"]
            audit = by_id.pop(tid, None)
            verdict = r.get("verdict") if r.get("execution_status") == "ok" else None
            if audit is not None:
                need(
                    eligible(r)
                    and audit["snapshot"] == p["snapshot"]
                    and audit["original_result"] == r
                    and audit["task_digest"] == digest_json(tasks[tid]),
                    "Review lineage mismatch",
                )
                if audit["execution_status"] == "completed":
                    need(
                        audit["reviewed_verdict"] in ("supported", "refuted")
                        and audit["reason_type"] in REASONS[audit["review_status"]]
                        and audit["reviewed_verdict"]
                        == ("supported" if audit["review_status"] == "approved" else "refuted")
                        and audit["review_status"] != "review_incomplete",
                        "Invalid completed review",
                    )
                    verdict = audit["reviewed_verdict"]
                else:
                    need(
                        audit["execution_status"] == "incomplete" and audit["reviewed_verdict"] is None,
                        "Invalid incomplete review",
                    )
            summary.append(
                dict(
                    task_id=tid,
                    initial_verdict=r.get("verdict"),
                    review=deepcopy(audit),
                    final_verdict=verdict,
                    review_state=audit["execution_status"]
                    if audit
                    else "not_selected"
                    if eligible(r)
                    else "not_eligible",
                )
            )
        p["review_outcomes"] = summary
    need(not by_id, "Unknown review task")
    return output


def _prepare(snapshot, case):
    need(eligible(case["result"]), "Only an executed Undetermined detection can be reviewed")
    store = ReviewStore(snapshot, case)
    initial_sources = [store._source(bid) for bid in store.original_blocks]
    initial_sources.extend(store._source(tid) for tid in store.tables)
    o = papers.overview(snapshot)
    task = case["task"]
    if "task_type" in task:
        from paperlens.numeric.sources import Sources

        material = Sources(task).model_input()
    else:
        material = {
            k: task[k]
            for k in (
                "task_id",
                "claim",
                "table_id",
                "table_caption",
                "table_column_names",
                "table_content_values",
                "table_notes",
                "context",
            )
            if k in task
        }
        material["pdf_table_id"] = case["mapping"]["table_id"]
    detection = {
        k: case["result"].get(k)
        for k in (
            "verdict",
            "summary",
            "reason_code",
            "unresolved_parts",
            "evidence_check_ids",
            "decision_method",
            "tool_verification",
            "model_evidence",
        )
    }
    return store, dict(
        snapshot=snapshot.identity,
        task=material,
        prior_detection=detection,
        prior_calculations=store.view(store.initial_ids),
        original_sources=store.view(initial_sources),
        paper={k: o[k] for k in ("page_count", "headings", "tables", "images", "issues", "title")},
    )


def setup(snapshot, case):
    store, old = _prepare(snapshot, case)
    refs = References(store)
    intake = refs.intake(old)
    intake["original_sources"] = [
        refs.card(k) for k in dict.fromkeys([*store.initial_ids, *store.original_blocks])
    ]
    return refs, intake


def different_location(store, card):
    """Only accept a located paper block distinct from every verified claim origin."""
    spans = (store.mapping or {}).get("claims") or store.case["task"].get("claim_spans", [])
    block = store.blocks.get(card.get("block_id"))
    if not block or not spans or card.get("provenance") != "paper_snapshot":
        return False
    if any(card.get(k) != block.get(k) for k in ("page", "bbox", "evidence_id", "text")):
        return False
    for span in spans:
        origin = store.blocks.get(span.get("block_id"))
        if not origin or not origin.get("bbox") or not block.get("bbox"):
            return False
        start, end = span.get("start"), span.get("end")
        if (
            type(start) is not int
            or type(end) is not int
            or not (0 <= start < end <= len(origin["text"]))
        ):
            return False
        if origin["text"][start:end] != span.get("quote"):
            return False
        if (
            origin["block_id"] == block["block_id"]
            or origin["evidence_id"] == block["evidence_id"]
            or (origin["page"], origin["bbox"]) == (block["page"], block["bbox"])
        ):
            return False
    return True


def finish(obj, refs, claim, *, other_location=different_location):
    store = refs.store
    keys, log = refs.citations(obj.get("evidence_ids"))
    missing = [r for r in log if not r["canonical"]]
    status = obj.get("status")
    need(
        obj.get("action") == "finish" and isinstance(status, str) and status in REASONS,
        "Invalid finish status",
    )
    reason_type = obj.get("reason_type")
    need(reason_type in REASONS[status], "Final status and reason type disagree")
    reason = _nonempty(obj.get("reason"), "reason")
    lists = {k: _texts(obj.get(k), k) for k in ("resolved_issues", "remaining_issues", "limitations")}
    cards = [store.evidence[k] for k in keys]
    trace_state = (
        ("partial" if keys else "unlocated") if missing else ("complete" if keys else "not_cited")
    )
    outcome = dict(
        review_status=status,
        reviewed_verdict=None
        if status == "review_incomplete"
        else ("supported" if status == "approved" else "refuted"),
        reason_type=reason_type,
        reason=reason,
        execution_status="incomplete" if status == "review_incomplete" else "completed",
        evidence=cards,
        new_evidence_ids=[k for k in keys if k not in store.initial_ids],
        citation_trace=dict(
            state=trace_state,
            references=log,
            ineligible=[refs.primary[k] for k in keys if not store.evidence[k]["eligible"]],
            fully_located_and_eligible=bool(cards) and not missing and all(c["eligible"] for c in cards),
            semantic_sufficiency="requires_independent_evaluation",
        ),
        **lists,
    )
    # Unknown IDs do not become evidence. Keep separate the proposed judgment,
    # its provenance and any independently observable impediment to completion.
    if status == "review_incomplete":
        need(
            lists["remaining_issues"] or lists["limitations"], "Incomplete review needs a named obstacle"
        )
    elif status in ("approved", "rejected_contradiction"):
        need(log, "A determination needs an evidence citation")
        need(all(c["eligible"] for c in cards), "Located evidence includes an ineligible source")
        if not missing:
            need(
                any(
                    c["kind"] != "text"
                    or c["text"].strip() != claim.strip()
                    or (other_location is not None and other_location(store, c))
                    for c in cards
                ),
                "Literal repetition alone is insufficient",
            )
            if reason_type == "numerical_contradiction":
                need(
                    any(c["kind"] in ("calculation", "cell") for c in cards),
                    "Numerical contradiction needs a cell or calculation",
                )
    else:
        cov = obj.get("coverage")
        need(
            lists["remaining_issues"]
            and isinstance(cov, dict)
            and cov.get("decisive_source_unavailable") is False
            and isinstance(cov.get("examined"), str)
            and cov["examined"].strip(),
            "Missing assessment of the decisive gap and search coverage",
        )
        reads = [
            r for r in store.records if r["tool"] != "calculate" and r["status"] in ("ok", "limited")
        ]
        inspected = {
            i
            for r in reads
            for i in r["evidence_ids"]
            if store.evidence[i]["eligible"] and store.evidence[i]["provenance"] == "paper_snapshot"
        }
        need(
            len(inspected) >= 2
            and any(r["status"] == "ok" and not r["truncated"] and r["evidence_ids"] for r in reads),
            "Insufficient search of complementary accessible materials",
        )
        need(inspected.intersection(keys) or missing, "No cited inspected paper material")
        outcome["coverage"] = cov
    return outcome


def review(snapshot, case, request):
    original = case["result"]
    need(eligible(original), "Review requires an executed Undetermined detection")
    out = dict(
        task_id=case["task"]["task_id"],
        case_id=case["case_id"],
        snapshot=deepcopy(case["snapshot"]),
        original_result=deepcopy(original),
        task_digest=digest_json(case["task"]),
        executed=False,
        execution_status="incomplete",
        reviewed_verdict=None,
        reason_type="technical_limitation",
        reason="",
        remaining_issues=deepcopy(original.get("unresolved_parts", [])),
        limitations=[],
        stages=[],
        evidence=[],
        retrieval_log=[],
        calculations=[],
        evidence_catalog=[],
        citation_trace=None,
        raw_proposal=None,
        error=None,
    )
    refs = None

    def ask(stage, data):
        messages = packet(stage, data)
        entry = dict(stage=stage, messages=messages, content=None)
        out["stages"].append(entry)
        entry["content"] = request(stage, messages)
        obj = json.loads(entry["content"])
        need(isinstance(obj, dict), "Expected JSON object")
        return obj

    def retrieve(plan, supplement=False):
        actions = _actions(plan, supplement=supplement)
        execute(refs, actions)

    try:
        need(snapshot is not None, "Paper snapshot unavailable")
        refs, intake = setup(snapshot, case)
        initial = set(refs.internal.values())
        out["executed"] = True
        plan = ask("review_plan", intake)
        analysis = _nonempty(plan.get("analysis"), "analysis")
        retrieve(plan)
        supplement = None
        for stage in ("review_decision", "review_final"):
            fetched = dict.fromkeys(i for r in refs.store.records for i in r["evidence_ids"])
            obj = ask(
                stage,
                dict(
                    **intake,
                    analysis=analysis,
                    retrieval_log=feedback(refs),
                    evidence=[refs.card(i) for i in fetched],
                    supplement_reason=supplement,
                ),
            )
            if stage == "review_decision" and obj.get("action") == "supplement":
                supplement = _nonempty(obj.get("reason"), "reason")
                retrieve(obj, True)
                continue
            out["raw_proposal"] = deepcopy(obj)
            if isinstance(obj.get("evidence_ids"), list):
                _, log = refs.citations(obj["evidence_ids"])
                out["citation_trace"] = {"references": log, "state": "unassessed"}
            out.update(finish(obj, refs, case["task"]["claim"]))
            out["new_evidence_ids"] = [k for k in out["new_evidence_ids"] if k not in initial]
            break
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, GatewayError) as exc:
        out.update(
            reason=str(exc),
            limitations=[str(exc)],
            error={"kind": getattr(exc, "kind", type(exc).__name__), "detail": str(exc)},
        )
    if refs:
        out.update(
            retrieval_log=refs.store.records,
            calculations=refs.store.calculations,
            evidence_catalog=refs.store.view(),
            reference_directory=refs.archive(),
        )
    return out
