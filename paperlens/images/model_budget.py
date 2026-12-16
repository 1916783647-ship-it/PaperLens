"""Durable per-run request accounting for the single-process local workspace."""

import json
import threading
import uuid
from datetime import datetime, timezone
from time import perf_counter

from paperlens.pdf.workspace import WorkspaceError

REQUEST_LIMIT = 8
LOCK = threading.RLock()


def _read_records(directory):
    records = []
    for path in directory.glob("*.json"):
        try:
            record = json.loads(path.read_text("utf-8"))
            if not isinstance(record, dict):
                raise ValueError
            records.append(record)
        except (ValueError, OSError):
            raise WorkspaceError("模型调用记录无法读取，已停止新调用，请检查任务记录。") from None
    return records


def budget_status(workspace, run_id):
    with LOCK:
        run = workspace.run_dir(run_id)
        events = _read_records(run / "model-requests")
        # Earlier saved opinions represent actual calls made before the ledger existed.
        legacy = [r for r in _read_records(run / "image-model-reviews") if not r.get("request_id")]
        records = events + legacy
        tokens = 0
        unknown = 0
        for record in records:
            usage = record.get("usage") or {}
            value = usage.get("total_tokens") if isinstance(usage, dict) else None
            if type(value) is int and value >= 0:
                tokens += value
            else:
                unknown += 1
        used = len(records)
        return {
            "limit": REQUEST_LIMIT,
            "used": used,
            "remaining": max(0, REQUEST_LIMIT - used),
            "known_tokens": tokens,
            "unknown_usage_requests": unknown,
            "unresolved_requests": sum(r.get("status") == "started" for r in events),
            "failed_requests": sum(r.get("status") == "failed" for r in events),
            "legacy_requests": len(legacy),
            "elapsed_seconds": round(sum(r.get("elapsed_seconds", 0) for r in events), 3),
            "scope": "同一论文任务跨版本累计，失败及超时计入；缓存不计入。",
            "note": "Token 为服务返回的已知用量，不是账单；旧版失败调用未纳入历史记录。",
        }


def budget_view(workspace, run_id):
    try:
        return budget_status(workspace, run_id)
    except WorkspaceError as error:
        return {"limit": REQUEST_LIMIT, "remaining": 0, "error": str(error)}


def followup_attempted(workspace, run_id, parent_review_id):
    return any(
        r.get("purpose") == "image_context_followup" and r.get("parent_review_id") == parent_review_id
        for r in _read_records(workspace.run_dir(run_id) / "model-requests")
    )


class RequestAttempt:
    def __init__(
        self,
        workspace,
        run_id,
        *,
        model,
        revision,
        match_id,
        purpose="image_review",
        parent_review_id=None,
        provider="dashscope-compatible",
    ):
        self.workspace, self.run_id = workspace, run_id
        self.record = {
            "request_id": uuid.uuid4().hex,
            "model": model,
            "provider": provider,
            "bundle_revision": revision,
            "match_id": match_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "status": "started",
            "usage": None,
            "purpose": purpose,
            "parent_review_id": parent_review_id,
        }
        self.directory = workspace.run_dir(run_id) / "model-requests"
        self.started = perf_counter()

    def write(self):
        self.directory.mkdir(exist_ok=True)
        path = self.directory / f"{self.record['request_id']}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.record, ensure_ascii=False, indent=2), "utf-8")
        temporary.replace(path)

    def __enter__(self):
        with LOCK:
            if budget_status(self.workspace, self.run_id)["remaining"] == 0:
                raise WorkspaceError(
                    "本论文任务的 8 次模型调用预算已用尽；可继续查看缓存、人工复核和导出。"
                )
            self.write()  # Reserve before transmission; a crash still consumes this slot.
        return self.record

    def __exit__(self, error_type, error, traceback):
        with LOCK:
            self.record["status"] = "failed" if error_type else "completed"
            self.record["finished_at"] = datetime.now(timezone.utc).isoformat()
            self.record["elapsed_seconds"] = round(perf_counter() - self.started, 3)
            # No raw exception messages or provider response bodies in the accounting log.
            self.record["error_type"] = error_type.__name__ if error_type else None
            self.write()
