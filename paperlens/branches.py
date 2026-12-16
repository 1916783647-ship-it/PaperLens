"""Adapters to the existing dispatch, numerical, reviewer and image implementations."""

import hashlib
import json
from pathlib import Path

from paperlens.dispatch import agent as dispatch
from paperlens.dispatch.batches import merge_candidates
from paperlens.dispatch.material import map_detection
from paperlens.dispatch.papers import Snapshot, make_catalog_entry
from paperlens.images import image_annotations, image_model_review
from paperlens.images.image_checks import detect_duplicate_images
from paperlens.images.image_findings import image_findings
from paperlens.images.item_review import prepare_reviews
from paperlens.numeric.agent import verify
from paperlens.numeric.client import Client
from paperlens.pdf.models import PaperBundle
from paperlens.review import agent as reviewer

from .store import now
from .transport import Journal


def sha(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def pin(ws, run, revision):
    b = ws.load(run)
    if b.bundle_revision != revision or not b.confirmed:
        raise ValueError("请先在准备页确认当前修订")
    folder = ws.run_dir(run)
    file = folder / "revisions" / f"{revision:06d}.json"
    if not file.exists() and revision == 1:
        file = folder / "bundle.json"
    entry = make_catalog_entry(ws.root, ws.root, file, ws.asset(run, b.source_path))
    if entry["revision"] != revision:
        raise ValueError("修订不符")
    paths = {p for image in b.images for p in (image.asset_path, image.source_asset_path) if p}
    entry["images"] = {p: sha(ws.asset(run, p)) for p in sorted(paths)}
    return entry


def snapshot(ws, entry):
    run = entry["run_id"]
    file = ws.asset(run, entry["bundle_path"])
    raw = file.read_bytes()
    data = json.loads(raw)
    data = data.get("bundle", data)
    pdf = ws.asset(run, data["source_path"])
    if hashlib.sha256(raw).hexdigest() != entry["bundle_sha256"] or sha(pdf) != entry["source_sha256"]:
        raise ValueError("冻结的论文文件已改变")
    return Snapshot(
        data["document_id"],
        run,
        data["bundle_revision"],
        entry["source_sha256"],
        entry["bundle_sha256"],
        ws.root,
        pdf,
        entry,
        data,
    )


class FrozenImages:
    def __init__(self, ws, snap):
        self.ws, self.snap, self.root = ws, snap, ws.root

    def run_dir(self, run):
        if run != self.snap.run_id:
            raise ValueError("Wrong image workspace")
        return self.ws.run_dir(run)

    def load(self, run):
        self.run_dir(run)
        return prepare_reviews(PaperBundle.model_validate(self.snap.bundle))

    def asset(self, run, path):
        self.run_dir(run)
        file = self.ws.asset(run, path)
        if sha(file) != self.snap._entry["images"].get(path):
            raise ValueError("图像与冻结证据不一致")
        return file


def images(service, aid, snap):
    ws = FrozenImages(service.ws, snap)
    raw = detect_duplicate_images(ws, ws.load(snap.run_id), advanced=service.meta(aid)["advanced"])
    service.store.put(aid, "image", "result", raw)
    rows, exported = image_rows(service, aid, snap, raw, refresh=False)
    service.store.put(aid, "image", "saved_export", dict(rows=rows, exported=exported))


def image_rows(service, aid, snap, raw, *, refresh=True):
    ws = FrozenImages(service.ws, snap)
    if refresh:
        raw = image_model_review.attach_model_reviews(ws, image_annotations.attach_reviews(ws, raw))
    exported = image_findings(raw)
    rows = []
    for f, decision, match in zip(
        exported["findings"], exported["review_result"]["decisions"], raw["matches"], strict=True
    ):
        rows.append(
            dict(
                finding_id=f["finding_id"],
                document_id=snap.document_id,
                modality="image",
                source_task_id=match["match_id"],
                finding_type=f["type"],
                status=decision["decision"],
                summary=f["summary"],
                reason=decision["reason"],
                evidence_refs=decision["evidence_ids"],
                provenance=dict(snapshot=snap.identity, locations=f["provenance"]),
                tool_results=f["tool_result"],
                timestamps=dict(created=service.store.get(aid, "branch", "image").get("updated")),
                original=match,
                image_decision=decision,
            )
        )
    return rows, exported


def scan(service, aid, snap):
    store = service.store
    all_rows = []
    for batch in dispatch.make_batches(snap):
        key = batch["batch_id"]
        cached = store.get(aid, "scan", key)
        if cached and cached["state"] == "completed":
            all_rows.extend(cached["rows"])
            continue
        transport = Journal(service, aid, "dispatch", key)

        rows = dispatch.scan_batch(snap, batch, transport)
        store.put(aid, "scan", key, dict(state="completed", pages=batch["page_range"], rows=rows))
        all_rows.extend(rows)
    return merge_candidates(all_rows)


def numeric(service, aid, snap):
    """Execute only built claims. Keep failed attempts and unbuilt candidates visible."""
    store = service.store
    failures = []
    for row in scan(service, aid, snap):
        if row["status"] != "built":
            continue
        task = row["task"]
        tid = task["task_id"]
        prior = store.get(aid, "numeric", tid)
        if prior and prior["original"]["execution_status"] == "ok" and not prior.get("mapping_error"):
            continue
        trace = {}
        tr = Journal(service, aid, "numeric", tid)
        result = verify(task, Client(task, tr, mode=tr.backend, before_request=tr.before), trace)
        mapper_error = None
        try:
            positions = map_detection(snap, row["mapping"], result)
        except (ValueError, KeyError) as exc:
            positions = {}
            mapper_error = str(exc)
        refs = [s["evidence_id"] for s in row["claim_spans"]]
        for fact in positions.get("facts", []):
            for op in fact["operands"]:
                source = op.get("reported_block") or op
                if source.get("evidence_id"):
                    refs.append(source["evidence_id"])
        for source in result.get("evidence_sources", []):
            location = source.get("location") or {}
            for item in [location, *location.get("origins", [])]:
                if item.get("evidence_id"):
                    refs.append(item["evidence_id"])
        store.put(
            aid,
            "numeric",
            tid,
            dict(
                finding_id="N-" + tid,
                document_id=snap.document_id,
                modality="numeric",
                source_task_id=tid,
                finding_type="numerical_claim",
                status=result["verdict"] or "execution_error",
                summary=task["claim"],
                reason=result["summary"],
                evidence_refs=list(dict.fromkeys(refs)),
                provenance=dict(snapshot=snap.identity, locations=positions),
                tool_results=result["checks"],
                timestamps=dict(completed=now()),
                original=result,
                trace=trace,
                task=task,
                mapping=row["mapping"],
                mapping_error=mapper_error,
            ),
        )
        if mapper_error or result["execution_status"] != "ok":
            failures.append(tid)
        if trace.get("fatal_error"):
            break
    if failures:
        raise ValueError("检测或映射未完成: " + ", ".join(failures))


def review(service, aid, snap, f):
    tid = f["source_task_id"]
    case = dict(
        case_id=tid, task=f["task"], result=f["original"], mapping=f["mapping"], snapshot=snap.identity
    )
    return reviewer.review(snap, case, Journal(service, aid, "review", tid).ask)
