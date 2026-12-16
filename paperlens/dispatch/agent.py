"""Source selection. The model proposes; only PaperBundle supplies material."""

from . import batches
from .grid import _require
from .material import build, profile, resolve
from .messages import envelope, messages, validate_json


def make_batches(snapshot, full=False):
    windows = batches.make_batches(snapshot)
    blocks = {b["block_id"]: b for b in snapshot.bundle["texts"]}
    for b in windows:
        refs = {t for vals in b["table_mentions"].values() for m in vals for t in m["table_ids"]}
        catalog = []
        grids = {}
        for t in b["tables"]:
            tid = t["table_id"]
            rows = t["rows"]
            p = profile(snapshot, tid)
            catalog.append(
                dict(
                    id=tid,
                    page=t["page"],
                    number=t["printed_number"],
                    caption=t["caption"],
                    headers=rows[: len(p.get("rows", [1]))],
                    verified_rows=p.get("rows"),
                    objects=[line[0] for line in rows[len(p.get("rows", [1])) :][:12]],
                    caption_blocks=t["caption_block_ids"],
                    possible_notes=[
                        [bid, blocks[bid]["text"][:100]]
                        for bid in t["possible_note_blocks"]
                        if bid in blocks
                    ][:3],
                    status=p.get("blocked")
                    or (
                        "blocked"
                        if t["blocked"]
                        else "needs review"
                        if t["needs_review"]
                        else "available"
                    ),
                )
            )
            if tid in refs or full:
                grids[tid] = rows
        primary = [[q["block_id"], q["text"]] for q in b["blocks"]]
        continuation = [[i, blocks[i]["text"]] for i in b["claim_continuation_ids"][:4]]
        yield dict(
            snapshot=b["snapshot"],
            batch_id=b["batch_id"],
            page_range=b["page_range"],
            block_ids=b["block_ids"],
            claim_continuation_ids=b["claim_continuation_ids"],
            primary=primary,
            continuation=continuation,
            catalog=catalog,
            grids=grids,
            lookup_available=True,
            issues=[
                i for i in b["issues"] if i["page"] in range(b["page_range"][0], b["page_range"][1] + 1)
            ],
        )


def supplement(snap, batch, lookup):
    _require(
        isinstance(lookup, dict) and set(lookup) <= {"table_ids", "block_ids", "terms"}, "Invalid lookup"
    )
    arrays = [lookup.get(k, []) for k in ("table_ids", "block_ids", "terms")]
    _require(
        all(
            isinstance(a, list) and len(a) <= 2 and all(isinstance(s, str) and s.strip() for s in a)
            for a in arrays
        ),
        "Lookup supports up to two entries per category",
    )
    tables, ids, terms = arrays
    blocks = {b["block_id"]: b["text"] for b in snap.bundle["texts"]}
    _require(all(i in blocks for i in ids), "Unknown lookup block")
    extra = dict(batch, lookup_available=False, lookup=lookup, grids=dict(batch["grids"]))
    for tid in tables:
        extra["grids"][tid] = batches._table_data(snap, tid)["rows"]
    found = list(ids)
    for term in terms:
        found.extend(b for b in blocks if term.casefold() in blocks[b].casefold())
    extra["extra_blocks"] = [[i, blocks[i]] for i in dict.fromkeys(found)][:12]
    return extra


def candidate(snap, batch, raw, n, table_context=None):
    row = dict(
        candidate_id=f"{snap.document_id}/{snap.run_id}/{snap.revision}/{batch['batch_id']}/{n}",
        proposal=raw,
        status="rejected",
        reason=None,
        task=None,
        mapping=None,
        claim=None,
        claim_spans=[],
    )
    try:
        _require(batch["snapshot"] == snap.identity, "Snapshot mismatch")
        fields = {
            "task_type",
            "claim_spans",
            "table_ids",
            "text_block_ids",
            "header_selections",
            "association_reason",
            "defer_reason",
            "verification_kind",
            "joint_operands",
        }
        _require(isinstance(raw, dict) and set(raw) <= fields, "Unexpected candidate field")
        blocks = {b["block_id"]: b for b in snap.bundle["texts"]}
        spans = []
        allowed = set(batch["block_ids"] + batch["claim_continuation_ids"])
        for spec in raw["claim_spans"]:
            _require(
                isinstance(spec, dict) and spec.get("block_id") in allowed,
                "Unknown or out-of-batch quotation",
            )
            spans.append(resolve(blocks[spec["block_id"]], spec))
        _require(
            spans and spans[0]["block_id"] in batch["block_ids"], "Quote starts outside primary batch"
        )
        row.update(claim_spans=spans, claim=" ".join(x["quote"] for x in spans))
        kind = raw["task_type"]
        tids = raw["table_ids"]
        texts = raw["text_block_ids"]
        why = raw["association_reason"]
        _require(isinstance(why, str) and why.strip(), "Missing association basis")
        _require(
            all(
                isinstance(a, list) and all(isinstance(x, str) for x in a) and len(set(a)) == len(a)
                for a in [tids, texts]
            ),
            "Invalid source lists",
        )
        _require(
            set(tids) <= {t["table_id"] for t in snap.bundle["tables"]} and set(texts) <= blocks.keys(),
            "Unknown selected evidence",
        )
        row.update(
            task_type=kind,
            table_ids=tids,
            text_block_ids=texts,
            basis=why,
            verification_kind=raw.get("verification_kind", "ordinary"),
            joint_operands=raw.get("joint_operands") is True,
        )
        if kind == "deferred":
            reason = raw.get("defer_reason") or why
            row.update(status="deferred", reason=reason)
            return row
        expected = (
            "mixed"
            if tids and texts
            else "multi_table"
            if len(tids) > 1
            else "single_table"
            if tids
            else "text"
            if texts
            else None
        )
        _require(kind == expected, "Task type differs from selected evidence")
        task, mapping = build(snap, spans, tids, raw["header_selections"], texts, table_context)
        row.update(status="built", task=task, mapping=mapping)
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        row["reason"] = str(exc)
    return row


def scan_batch(snapshot, batch, transport):
    """Run one primary scan and at most one explicit request for supporting material."""

    def ask(stage, packet):
        payload = messages(packet)
        validate_json(payload, transport.config, transport.backend)
        return envelope(transport.ask(stage, payload))

    result = ask("dispatch", batch)
    if "lookup" in result:
        batch = supplement(snapshot, batch, result["lookup"])
        result = ask("lookup", batch)
    candidates = result.get("candidates")
    if not isinstance(candidates, list):
        raise ValueError("调度输出缺少候选列表")
    return [candidate(snapshot, batch, proposal, i) for i, proposal in enumerate(candidates, 1)]
