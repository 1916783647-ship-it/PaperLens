import json
import threading
import time

import pymupdf
import pytest
from fastapi.testclient import TestClient

from paperlens.images.image_batches import StartBatch, control_batch, get_batch, start_batch
from paperlens.images.image_checks import detect_duplicate_images
from paperlens.images.item_review import ImageWorkspace as Workspace
from paperlens.images.model_budget import budget_status
from paperlens.images.model_gateway import VisionGateway
from paperlens.pdf.parser import parse_paper
from paperlens.pdf.workspace import RevisionRequest, WorkspaceError
from paperlens.web import create_app


@pytest.fixture
def batch_case(sample_pdf, tmp_path, monkeypatch):
    with pymupdf.open(sample_pdf) as document:
        png = document.extract_image(document[0].get_images()[0][0])["image"]
        page = document.new_page(width=600, height=800)
        page.insert_image((40, 100, 460, 420), stream=png)
        page.insert_text((40, 455), "Figure 3: Experimental output.")
        source = tmp_path / "batch.pdf"
        document.save(source)
    parse_paper(source, output_root=tmp_path, run_id="batch")
    workspace = Workspace(tmp_path)
    bundle = workspace.save(
        "batch", RevisionRequest(base_revision=1, actor="测试", confirmed=True, acknowledged=True)
    )
    result = detect_duplicate_images(workspace, bundle)
    ids = [m["match_id"] for m in result["matches"]][:2]
    assert len(ids) == 2
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-key")
    return workspace, StartBatch(base_revision=2, match_ids=ids, consent=True)


def response():
    return {
        "text": json.dumps(
            {
                "status": "insufficient",
                "reason": "需核对用途",
                "geometry_relation": "other",
                "observations": ["图像相近"],
                "caption_quotes": [],
                "limitations": ["需要人工核对"],
            }
        ),
        "usage": {"total_tokens": 20},
        "finish_reason": "stop",
        "warning": "仅供参考",
    }


def wait_finished(workspace, job):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        current = get_batch(workspace, "batch", job["job_id"])
        if current["status"] not in {"running", "pausing"}:
            return current
        time.sleep(0.02)
    pytest.fail("batch did not finish")


def test_pause_resume_no_repeat_and_budget(batch_case, monkeypatch):
    workspace, request = batch_case
    entered, release = threading.Event(), threading.Event()
    calls = []

    def describe(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(10)
        return response()

    monkeypatch.setattr(VisionGateway, "describe", describe)
    job = start_batch(workspace, "batch", request)
    assert entered.wait(10)
    with pytest.raises(WorkspaceError, match="已有批量任务"):
        start_batch(workspace, "batch", request)
    paused = control_batch(workspace, "batch", job["job_id"])
    assert paused["status"] == "pausing"
    release.set()
    paused = wait_finished(workspace, job)
    assert paused["status"] == "paused" and len(calls) == 1
    assert [i["status"] for i in paused["items"]] == ["completed", "pending"]
    with pytest.raises(WorkspaceError, match="重新确认"):
        control_batch(workspace, "batch", job["job_id"], resume=True)
    resumed = control_batch(workspace, "batch", job["job_id"], resume=True, consent=True)
    completed = wait_finished(workspace, resumed)
    assert completed["status"] == "completed" and len(calls) == 2
    assert budget_status(workspace, "batch")["used"] == 2
    start_again = start_batch(workspace, "batch", request)
    cached = wait_finished(workspace, start_again)
    assert all(i["cached"] for i in cached["items"]) and len(calls) == 2


def test_stale_revision_stops_next_item(batch_case, monkeypatch):
    workspace, request = batch_case
    calls = []

    def describe(*args, **kwargs):
        calls.append(1)
        workspace.save("batch", RevisionRequest(base_revision=2, actor="修改"))
        return response()

    monkeypatch.setattr(VisionGateway, "describe", describe)
    job = start_batch(workspace, "batch", request)
    done = wait_finished(workspace, job)
    assert done["status"] == "stale" and len(calls) == 1
    assert done["items"][1]["status"] == "pending"


def test_http_confirmation_required(batch_case, monkeypatch):
    workspace, request = batch_case
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: pytest.fail("must not send"))
    with TestClient(create_app(workspace.root)) as client:
        url = "/api/runs/batch/image-batches"
        headers = {"X-Workspace-Token": client.get("/api/config").json()["token"]}
        assert client.post(url, json=request.model_dump()).status_code == 403
        assert (
            client.post(
                url, headers=headers, json={**request.model_dump(), "consent": False}
            ).status_code
            == 422
        )
        assert client.get(url + "/latest").json() is None


def test_budget_stops_queue_and_does_not_retry(batch_case, monkeypatch):
    from paperlens.images.model_budget import RequestAttempt

    workspace, request = batch_case
    for index in range(7):
        with RequestAttempt(workspace, "batch", model="test", revision=2, match_id=str(index)):
            pass
    calls = []

    def describe(*args, **kwargs):
        calls.append(1)
        return response()

    monkeypatch.setattr(VisionGateway, "describe", describe)
    job = start_batch(workspace, "batch", request)
    done = wait_finished(workspace, job)
    assert done["status"] == "budget_exhausted" and len(calls) == 1
    assert done["items"][1]["status"] == "pending"
    assert budget_status(workspace, "batch")["used"] == 8


def test_interrupted_progress_resumes_only_after_consent_and_reads_cache(batch_case, monkeypatch):
    import uuid

    workspace, request = batch_case
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: response())
    done = wait_finished(workspace, start_batch(workspace, "batch", request))
    # Simulate a checkpoint from a service killed after saving the second review.
    done["job_id"] = uuid.uuid4().hex
    done["status"] = "running"
    done["items"][1]["status"] = "running"
    folder = workspace.run_dir("batch") / "image-batches"
    (folder / (done["job_id"] + ".json")).write_text(json.dumps(done), "utf-8")
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: pytest.fail("must use cache"))
    interrupted = get_batch(workspace, "batch", done["job_id"])
    assert interrupted["status"] == "interrupted"
    assert interrupted["items"][1]["status"] == "pending"
    assert budget_status(workspace, "batch")["used"] == 2
    with pytest.raises(WorkspaceError):
        control_batch(workspace, "batch", done["job_id"], resume=True)
    resumed = control_batch(workspace, "batch", done["job_id"], resume=True, consent=True)
    final = wait_finished(workspace, resumed)
    assert final["status"] == "completed" and final["items"][1]["cached"]
    assert budget_status(workspace, "batch")["used"] == 2
