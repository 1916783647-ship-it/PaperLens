"""Numerical verification, optional supplemental checks and isolated voting."""

from collections import Counter
from copy import deepcopy
from types import SimpleNamespace

from . import protocol
from .client import MAX_REQUESTS, StageError
from .compute import compute_batch
from .messages import messages
from .sources import Sources
from .table.schema import Invalid, clean

ENGINE = "numeric_agent_v061"


def _need(ok, message):
    if not ok:
        raise Invalid(message)


class Workflow:
    def __init__(self, sources, client, trace, result):
        self.sources, self.client, self.trace, self.result = sources, client, trace, result
        self.paper = deepcopy(
            sources.model_input()
        )  # fresh fallback must not see selections added by a previous stage
        self.original_catalog = deepcopy(sources.evidence_catalog())
        self.used_ids = set()
        # Facade used only by the original independent-vote display checker.
        # All actual arithmetic is dispatched through Sources.read_value.
        self.table = SimpleNamespace(
            cells={
                key: SimpleNamespace(raw=card["raw"], text=clean(card["raw"]))
                for key, card in self.original_catalog.items()
            }
        )

    def _vote(self, obj):
        if obj.get("verdict") not in protocol.VERDICTS:
            raise Invalid("Unknown independent verdict")
        entries = obj.get("evidence")
        _need(isinstance(entries, list), "Independent evidence must be a list")
        normalized = []
        for entry in entries:
            _need(isinstance(entry, dict), "Expected independent source evidence")
            ref = entry.get("ref", entry.get("cell"))
            if isinstance(ref, str) and ref not in self.original_catalog:
                matching = [
                    bid for bid, block in self.sources.blocks.items() if block.get("evidence_id") == ref
                ]
                if len(matching) == 1:
                    ref = matching[0]
            _need(isinstance(ref, str) and ref in self.original_catalog, "Independent source not found")
            card = self.original_catalog[ref]
            copied = entry.get("value")
            if card["kind"] == "block":
                _need(
                    isinstance(copied, str) and copied.strip() and copied in card["raw"],
                    "Passage quote differs from source",
                )
            else:
                _need(
                    protocol.same_display(self.table.cells[ref], copied),
                    "Copied numerical evidence differs from source",
                )
            normalized.append(dict(cell=ref, value=card["raw"], quote=copied))
        return {**obj, "evidence": normalized}

    def request(self, stage, **prior):
        stages = self.trace["stages"]
        _need(len(stages) < MAX_REQUESTS, "Per-task request budget exhausted")
        packet = messages(stage, self.paper, **prior)
        row = dict(
            stage=stage,
            request_no=len(stages) + 1,
            messages=packet,
            content=None,
            parsed=None,
            error=None,
        )
        stages.append(row)
        self.trace["requests_attempted"] = len(stages)
        try:
            row["content"] = self.client.request(stage, packet)
            row["parsed"] = protocol.object_reply(row["content"])
            if stage == "analysis":
                return protocol.analysis_input(row["parsed"], row)
            if stage == "fallback":
                return self._vote(row["parsed"])
            return row["parsed"]
        except (StageError, Invalid) as exc:
            row["error"] = str(exc)
            raise

    def compute(self, phase, checks):
        batch = dict(phase=phase, checks=deepcopy(checks), facts=[], error=None)
        self.trace["batches"].append(batch)
        try:
            batch["facts"] = compute_batch(self.sources, checks, used_ids=self.used_ids)
            self.trace["facts"].extend(batch["facts"])
        except Invalid as exc:
            batch["error"] = str(exc)
        self.used_ids.update(
            x["check_id"] for x in checks if isinstance(x, dict) and isinstance(x.get("check_id"), str)
        )
        self.result["checks"] = self.trace["facts"]

    def decide(self, obj):
        catalog = self.sources.evidence_catalog()
        verdict = obj.get("verdict")
        _need(verdict in ("supported", "refuted"), "Determination requires supported or refuted")
        refs = protocol.strings(obj, "evidence_refs")
        issues = protocol.strings(obj, "remaining_questions")
        reason = protocol.text_field(obj, "summary")
        ids = (
            protocol.strings(obj, "evidence_check_ids")
            if obj.get("action") == "decide" or "evidence_check_ids" in obj
            else []
        )
        _need(len(ids) == len(set(ids)), "Missing or duplicate decisive evidence")
        if obj["action"] == "text_decide":
            quotes = obj.get("evidence_quotes", [])
            _need(
                isinstance(quotes, list) and quotes,
                "A textual judgment must quote its documentary evidence",
            )
            for item in quotes:
                _need(
                    isinstance(item, dict)
                    and item.get("ref") in refs
                    and catalog.get(item["ref"], {}).get("kind") == "block"
                    and isinstance(item.get("quote"), str)
                    and item["quote"].strip()
                    and item["quote"] in catalog[item["ref"]]["raw"],
                    "A cited passage must match the original block",
                )
            claim = " ".join(self.sources.claim.casefold().split())
            excerpts = [" ".join(item["quote"].casefold().split()) for item in quotes]
            independent = any(v and v not in claim and claim not in v for v in excerpts)
            _need(
                not ids and independent,
                "A textual determination requires a separate documentary passage",
            )
            method, verification = "text_evidence", "none"
        else:
            facts = {}
            for f in self.trace["facts"]:
                facts.setdefault(f.get("check_id"), f)
            _need(ids, "A numeric determination requires at least one executed check")
            for cid in ids:
                f = facts.get(cid)
                _need(
                    f
                    and f["execution_status"] == "ok"
                    and type(f["arithmetic_passed"]) is bool
                    and f["admissibility"] in ("confirmed", "uncertain"),
                    f"{cid}: no usable executed fact",
                )
                operands = {o.get("source_id", o.get("cell")) for o in f["operands"]}
                if f.get("has_model_extracted_inputs"):
                    # The check ID already links the actual input records. A claimed prose
                    # location is optional and can never certify the extracted number.
                    continue
                structures = set(f.get("structural_sources", [])) - operands
                linked = set(refs).intersection(operands | structures)
                _need(linked, f"{cid}: missing linked source citation")
                if f["admissibility"] == "uncertain":
                    # All sides can also be traced through a qualified table header or their original prose block.
                    def origin(key):
                        location = catalog[key]["location"]
                        return location.get("table_id") or location.get("block_id")

                    sides = {origin(k) for k in operands if k in catalog}
                    cited_operands = {origin(k) for k in operands.intersection(refs)}
                    cited_context = {origin(k) for k in structures.intersection(refs)}
                    _need(
                        sides and sides <= cited_operands and sides <= cited_context,
                        f"{cid}: cite operands and related structural evidence for each source",
                    )
            method, verification = "main", "full"
        self.result.update(
            execution_status="ok",
            reason_code=method + "_" + verdict,
            verdict=verdict,
            summary=reason,
            unresolved_parts=issues,
            model_evidence=refs,
            evidence_check_ids=ids,
            decision_method=method,
            tool_verification=verification,
        )

    def main(self):
        analysis = self.request("analysis")
        self.trace["analysis"] = protocol.analysis_reply(
            analysis, protocol.strings(analysis, "evidence_refs")
        )
        plan = self.request("plan", analysis=analysis)
        self.trace["plan"] = protocol.plan_reply(plan)
        self.compute("initial", plan["checks"])
        supplement = None
        for stage in ("synthesis", "final"):
            facts = dict(
                checks=self.trace["facts"],
                batch_errors=[b["error"] for b in self.trace["batches"] if b["error"]],
            )
            decision = self.request(
                stage, analysis=analysis, plan=plan, facts=facts, supplement=supplement
            )
            self.trace["decisions"].append(decision)
            action = decision.get("action")
            if action in ("decide", "text_decide"):
                self.decide(decision)
                return
            reason = protocol.text_field(decision, "reason")
            self.result["unresolved_parts"] = protocol.strings(decision, "remaining_questions")
            if action == "fallback":
                self.fallback(reason)
                return
            checks = decision.get("checks")
            _need(
                stage == "synthesis" and action == "supplement" and isinstance(checks, list) and checks,
                "Only one nonempty supplemental batch is allowed",
            )
            self.compute("supplement", checks)
            supplement = decision

    def fallback(self, reason):
        self.result["fallback_reason"] = reason
        votes = self.result["fallback_votes"]
        failures = []
        for _ in range(3):
            attempt = dict(valid=False, reply=None, error=None, kind=None)
            self.trace["fallback_attempts"].append(attempt)
            try:
                # Fresh original task only; no prior vote, stage payload or failure detail.
                reply = self.request("fallback")
                attempt["reply"] = reply
                protocol.vote_reply(reply, self.table)
                votes.append(reply)
                attempt["valid"] = True
                self.trace["vote_tally"] = dict(Counter(v["verdict"] for v in votes))
            except (Invalid, StageError) as exc:
                attempt["error"] = self.trace["stages"][-1]["error"] = str(exc)
                attempt["kind"] = exc.kind if isinstance(exc, StageError) else "protocol_error"
                failures.append(attempt["kind"])
                if isinstance(exc, StageError) and exc.fatal:
                    raise
            if len(votes) >= 2 and votes[-1]["verdict"] == votes[-2]["verdict"]:
                break
        if len(votes) < 2:
            service = any(k != "protocol_error" for k in failures)
            self.result.update(
                reason_code="api_error" if service else "invalid_fallback",
                summary="有效的独立回复不足两份。请查阅各次调用和协议错误。",
            )
            return
        counts = Counter(v["verdict"] for v in votes)
        winner = next((v for v in protocol.VERDICTS if counts[v] >= 2), None)
        verdict = winner or "undetermined"
        considered = [v for v in votes if winner is None or v["verdict"] == winner]
        issues = list(dict.fromkeys(q for v in considered for q in v["unresolved_parts"]))
        evidence = [e for v in considered for e in v["evidence"]]
        summary = (
            "独立模型多数判断，说明中的计算未经工具完整复算。" + considered[0]["basis"]
            if winner
            else "有效的独立判断未形成多数。"
        )
        self.result.update(
            execution_status="ok",
            verdict=verdict,
            decision_method="fallback",
            summary=summary,
            unresolved_parts=issues,
            model_evidence=evidence,
            evidence_cells=sorted({e["cell"] for e in evidence}),
            reason_code="fallback_" + (winner or "disagreement"),
        )

    def finish(self):
        r = self.result
        catalog = self.sources.evidence_catalog()
        refs = [e.get("cell") if isinstance(e, dict) else e for e in r["model_evidence"]]
        for f in self.trace["facts"]:
            if f.get("check_id") in r["evidence_check_ids"] and f.get("execution_status") == "ok":
                refs.extend(o.get("source_id", o.get("cell")) for o in f.get("operands", []))
        r["evidence_sources"] = [
            dict(source_id=k, **{n: v for n, v in catalog[k].items() if n != "source_id"})
            for k in dict.fromkeys(refs)
            if k in catalog
        ]
        r["evidence_cells"] = [x["source_id"] for x in r["evidence_sources"] if x["kind"] == "cell"]
        local = any(
            f["execution_status"] == "ok"
            and type(f["arithmetic_passed"]) is bool
            and f["admissibility"] in ("confirmed", "uncertain")
            for f in self.trace["facts"]
        )
        if r["decision_method"] == "fallback" and local:
            r["tool_verification"] = "partial"
        if r["execution_status"] != "ok":
            state = "execution_error"
        elif r["verdict"] == "undetermined":
            state = "insufficient_evidence"
        else:
            state = {
                "main": "tool_verified",
                "text_evidence": "textual_judgment",
                "fallback": "model_vote",
            }[r["decision_method"]]
        adopted_text = any(
            f.get("has_model_extracted_inputs") and f["check_id"] in r["evidence_check_ids"]
            for f in self.trace["facts"]
        )
        r["verification_scope"] = (
            "python_arithmetic_on_model_extracted_inputs" if adopted_text else r["decision_method"]
        )
        r["verification_state"] = "arithmetic_on_unverified_prose" if adopted_text else state
        return r


def verify(task, client, trace):
    """Run an original single-table or multi-source task with an injected stage client."""
    obj = task if isinstance(task, dict) else {}
    result = dict(
        task_id=obj.get("task_id"),
        table_id=obj.get("table_id"),
        source=deepcopy(obj.get("source", {})),
        mode=getattr(client, "mode", "offline_mock"),
        execution_status="error",
        reason_code="invalid_input",
        verdict=None,
        summary="",
        checks=[],
        evidence_cells=[],
        evidence_sources=[],
        evidence_check_ids=[],
        decision_method="none",
        tool_verification="none",
        verification_state="execution_error",
        model_evidence=[],
        unresolved_parts=[],
        fallback_votes=[],
        fallback_reason=None,
    )
    trace.update(
        engine=ENGINE,
        stages=[],
        requests_attempted=0,
        analysis=None,
        plan=None,
        batches=[],
        facts=[],
        decisions=[],
        fallback_attempts=[],
        vote_tally={},
        main_error=None,
    )
    try:
        sources = Sources(task)
        result.update(
            task_type=sources.task["task_type"],
            table_ids=list(sources.tables),
            table_id=next(iter(sources.tables)) if len(sources.tables) == 1 else None,
        )
        flow = Workflow(sources, client, trace, result)
    except (Invalid, KeyError, ValueError, TypeError) as exc:
        result["summary"] = str(exc)
        return result
    try:
        try:
            flow.main()
        except (Invalid, StageError) as exc:
            if isinstance(exc, StageError) and exc.fatal:
                raise
            trace["main_error"] = str(exc)
            if trace["stages"]:
                trace["stages"][-1]["error"] = str(exc)
            flow.fallback(str(exc))
    except StageError as exc:
        trace["fatal_error"] = dict(kind=exc.kind, detail=str(exc), fatal=exc.fatal)
        result.update(execution_status="error", verdict=None, reason_code="api_error", summary=str(exc))
    return flow.finish()
