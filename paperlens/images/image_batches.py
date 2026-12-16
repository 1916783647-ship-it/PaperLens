"""Explicitly approved sequential image review jobs for a single local service."""

import copy
import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from paperlens.images.item_review import ImageWorkspace as Workspace
from paperlens.pdf.workspace import RevisionConflict, WorkspaceError

from .image_checks import detect_duplicate_images
from .image_model_review import CALL_LOCK, CandidateRequest, evidence_key, review_candidate
from .model_budget import budget_view
from .model_gateway import ModelConfig, ModelError

LOCK = threading.RLock()
ACTIVE = {}


class StartBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_revision: int = Field(ge=1)
    advanced: bool = False
    match_ids: list[str] = Field(min_length=1, max_length=8)
    consent: Literal[True]


class ResumeBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    consent: Literal[True]


def _key(workspace, run_id, job_id):
    return (str(workspace.root.resolve()), run_id, job_id)


def _directory(workspace, run_id):
    return workspace.run_dir(run_id) / "image-batches"


def _save(workspace, job):
    folder = _directory(workspace, job["run_id"])
    folder.mkdir(exist_ok=True)
    path = folder / f"{job['job_id']}.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(job, ensure_ascii=False, indent=2), "utf-8")
    temporary.replace(path)


def get_batch(workspace, run_id, job_id=None):
    with LOCK:
        workspace.load(run_id)
        if job_id is None:
            files = list(_directory(workspace, run_id).glob("*.json"))
            if not files:
                return None
            job_id = max(files, key=lambda p: p.stat().st_mtime_ns).stem
        if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
            raise WorkspaceError("批量任务编号无效")
        key = _key(workspace, run_id, job_id)
        if key in ACTIVE:
            snapshot = copy.deepcopy(ACTIVE[key])
            if snapshot["status"] not in {"running", "pausing"}:
                snapshot["status"] = "pausing"
                snapshot["message"] = "正在保存任务状态，请稍候。"
            return snapshot
        try:
            job = json.loads((_directory(workspace, run_id) / f"{job_id}.json").read_text("utf-8"))
        except (OSError, ValueError):
            raise WorkspaceError("批量任务记录无法读取") from None
        if job["status"] in {"running", "pausing"}:
            job["status"] = "interrupted"
            job["message"] = "服务曾中断；不会自动重发，请确认后继续。"
            for item in job["items"]:
                if item["status"] == "running":
                    item["status"] = "pending"
            _save(workspace, job)
        return job


def _work(workspace, job):
    try:
        for item in job["items"]:
            if item["status"] != "pending":
                continue
            with LOCK:
                if job["pause_requested"] or CALL_LOCK.locked():
                    job["status"] = "paused"
                    job["message"] = "已暂停；当前无新模型请求，可确认后继续。"
                    break
                bundle = workspace.load(job["run_id"])
                if bundle.bundle_revision != job["base_revision"]:
                    job["status"] = "stale"
                    job["message"] = "论文已修改，任务停止；请基于新证据重新勾选。"
                    break
                if budget_view(workspace, job["run_id"])["remaining"] == 0:
                    job["status"] = "budget_exhausted"
                    job["message"] = "任务预算已用尽，未完成项未发送；已有意见保留。"
                    break
                item["status"] = "running"
                _save(workspace, job)
            try:
                result = detect_duplicate_images(workspace, bundle, advanced=job["advanced"])
                candidate = next(
                    (m for m in result["matches"] if m["match_id"] == item["match_id"]), None
                )
                config = ModelConfig.load(workspace.root)
                if (
                    not candidate
                    or evidence_key(workspace, result, candidate) != item["evidence_key"]
                    or config.model != job["model"]
                    or config.base_url != job["base_url"]
                ):
                    with LOCK:
                        item["status"] = "pending"
                        job["status"] = "stale"
                        job["message"] = "候选证据或模型服务配置已变化，未发送此项，请重新确认。"
                    break
                response = review_candidate(
                    workspace,
                    result,
                    CandidateRequest(
                        base_revision=job["base_revision"],
                        advanced=job["advanced"],
                        match_id=item["match_id"],
                        consent=True,
                    ),
                )
                with LOCK:
                    item.update(
                        status="completed",
                        cached=response["cached"],
                        review_id=response["review"]["review_id"],
                        error=None,
                    )
            except (ModelError, WorkspaceError, FileNotFoundError) as error:
                with LOCK:
                    item.update(status="failed", error=str(error))
            with LOCK:
                _save(workspace, job)
        else:
            job["status"] = (
                "completed_with_errors"
                if any(i["status"] == "failed" for i in job["items"])
                else "completed"
            )
            job["message"] = "批量任务已结束；失败项不自动重试。"
    except Exception:
        with LOCK:
            job["status"] = "interrupted"
            job["message"] = "任务意外中断，已保存进度；请核对后手动继续。"
            for item in job["items"]:
                if item["status"] == "running":
                    item["status"] = "pending"
    finally:
        with LOCK:
            if job["status"] in {"running", "pausing"} and not any(
                i["status"] == "pending" for i in job["items"]
            ):
                job["status"] = (
                    "completed_with_errors"
                    if any(i["status"] == "failed" for i in job["items"])
                    else "completed"
                )
            job["updated_at"] = datetime.now(timezone.utc).isoformat()
            _save(workspace, job)
            ACTIVE.pop(_key(workspace, job["run_id"], job["job_id"]), None)


def _launch(workspace, job):
    key = _key(workspace, job["run_id"], job["job_id"])
    ACTIVE[key] = job
    _save(workspace, job)
    threading.Thread(target=_work, args=(Workspace(workspace.root), job), daemon=True).start()
    return copy.deepcopy(job)


def start_batch(workspace, run_id, request):
    if request.consent is not True:
        raise WorkspaceError("请明确确认批量发送范围")
    with LOCK:
        if any(key[0] == str(workspace.root.resolve()) for key in ACTIVE):
            raise WorkspaceError("已有批量任务正在运行，请先暂停或等待完成")
        bundle = workspace.load(run_id)
        if bundle.bundle_revision != request.base_revision:
            raise RevisionConflict("论文已修改，请重新运行检查")
        result = detect_duplicate_images(workspace, bundle, advanced=request.advanced)
        config = ModelConfig.load(workspace.root)
        requested = list(dict.fromkeys(request.match_ids))
        available = {m["match_id"]: m for m in result["matches"]}
        if any(identifier not in available for identifier in requested):
            raise WorkspaceError("勾选候选已变化，请重新检查")
        if budget_view(workspace, run_id)["remaining"] == 0:
            raise WorkspaceError("模型调用预算已用尽")
        job = {
            "job_id": uuid.uuid4().hex,
            "run_id": run_id,
            "base_revision": request.base_revision,
            "advanced": request.advanced,
            "model": config.model,
            "base_url": config.base_url,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "status": "running",
            "pause_requested": False,
            "message": "依次审核勾选项，不自动补查正文。",
            "items": [
                {
                    "match_id": identifier,
                    "evidence_key": evidence_key(workspace, result, available[identifier]),
                    "status": "pending",
                    "cached": False,
                    "review_id": None,
                    "error": None,
                }
                for identifier in requested
            ],
        }
        return _launch(workspace, job)


def control_batch(workspace, run_id, job_id, *, resume=False, consent=False):
    with LOCK:
        job = get_batch(workspace, run_id, job_id)
        key = _key(workspace, run_id, job_id)
        if not resume:
            if key in ACTIVE:
                ACTIVE[key]["pause_requested"] = True
                ACTIVE[key]["status"] = "pausing"
                ACTIVE[key]["message"] = "当前请求完成后暂停，不会撤销已发送请求。"
                _save(workspace, ACTIVE[key])
                return copy.deepcopy(ACTIVE[key])
            return job
        if not consent:
            raise WorkspaceError("继续任务前请重新确认发送未完成项")
        if any(k[0] == key[0] for k in ACTIVE):
            raise WorkspaceError("已有批量任务正在运行")
        if workspace.load(run_id).bundle_revision != job["base_revision"]:
            raise RevisionConflict("论文已变化，请重新选择候选")
        if not any(i["status"] == "pending" for i in job["items"]):
            return job
        if budget_view(workspace, run_id)["remaining"] == 0:
            raise WorkspaceError("模型调用预算已用尽")
        job.update(status="running", pause_requested=False, message="手动继续未完成项，已完成项不重发。")
        return _launch(workspace, job)
