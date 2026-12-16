"""Immutable human review records tied to saved extraction revisions."""

import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Literal

from pydantic import Field

from paperlens.pdf.models import Record
from paperlens.pdf.workspace import RevisionConflict, WorkspaceError

REVIEW_LOCK = threading.RLock()


class ImageReviewRequest(Record):
    advanced: bool = False
    base_revision: int = Field(ge=1)
    match_id: str = Field(min_length=1, max_length=100)
    previous_review_id: str | None = None
    decision: Literal["reasonable_reuse", "retain_concern", "uncertain"]
    actor: str = Field(min_length=1, max_length=80)
    reason: str = Field(min_length=1, max_length=4000)


def review_history(workspace, run_id):
    directory = workspace.run_dir(run_id) / "image-reviews"
    records = [json.loads(path.read_text(encoding="utf-8")) for path in directory.glob("*.json")]
    return sorted(records, key=lambda record: (record["saved_at"], record["review_id"]))


def attach_reviews(workspace, result):
    history = review_history(workspace, result["run_id"])
    result["human_review_history"] = history
    for match in result["matches"]:
        records = [
            record
            for record in history
            if record["match_id"] in {match["match_id"], *match.get("related_match_ids", [])}
        ]
        current = [
            record
            for record in records
            if record["match_id"] == match["match_id"]
            and record["bundle_revision"] == result["bundle_revision"]
            and all(
                record["evidence"].get(key) == match.get(key)
                for key in ("method", "regions", "score", "images", "measurements")
            )
        ]
        match["human_review"] = current[-1] if current else None
        match["previous_reviews"] = [record for record in records if record not in current]
    return result


def save_image_review(workspace, request, detector):
    with REVIEW_LOCK:
        bundle = workspace.load(detector["run_id"])
        if bundle.bundle_revision != request.base_revision:
            raise RevisionConflict("论文已修改，请重新检查后填写复核意见")
        match = next(
            (item for item in detector["matches"] if item["match_id"] == request.match_id), None
        )
        if match is None:
            raise WorkspaceError("匹配结果已变化，请重新运行检查")
        if not request.actor.strip() or not request.reason.strip():
            raise WorkspaceError("请填写复核人和理由")
        attach_reviews(workspace, detector)
        previous = match["human_review"]
        if (previous["review_id"] if previous else None) != request.previous_review_id:
            raise RevisionConflict("这条意见已被更新，请重新运行检查后再保存")
        record = {
            "review_id": uuid.uuid4().hex,
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "bundle_revision": bundle.bundle_revision,
            "match_id": request.match_id,
            "run_id": bundle.run_id,
            "decision": request.decision,
            "actor": request.actor.strip(),
            "reason": request.reason.strip(),
            "evidence": {
                key: value
                for key, value in match.items()
                if key not in {"human_review", "previous_reviews"}
            },
        }
        directory = workspace.run_dir(bundle.run_id) / "image-reviews"
        directory.mkdir(exist_ok=True)
        temporary = directory / f"{record['review_id']}.tmp"
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(directory / f"{record['review_id']}.json")
        return attach_reviews(workspace, detector)
