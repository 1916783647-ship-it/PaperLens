import json

import pytest
from fastapi.testclient import TestClient

from paperlens.images.image_checks import detect_duplicate_images
from paperlens.images.image_model_review import CALL_LOCK, CandidateRequest, review_candidate
from paperlens.images.item_review import ImageWorkspace as Workspace
from paperlens.images.model_budget import RequestAttempt, budget_status
from paperlens.images.model_gateway import ModelError, VisionGateway
from paperlens.pdf.parser import parse_paper
from paperlens.pdf.workspace import RevisionConflict, RevisionRequest, WorkspaceError
from paperlens.web import create_app


@pytest.fixture
def candidate(sample_pdf, tmp_path, monkeypatch):
    parse_paper(sample_pdf, output_root=tmp_path, run_id="model_test")
    workspace = Workspace(tmp_path)
    bundle = workspace.save(
        "model_test", RevisionRequest(base_revision=1, actor="测试", confirmed=True, acknowledged=True)
    )
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-secret")
    result = detect_duplicate_images(workspace, bundle)
    request = CandidateRequest(base_revision=2, match_id=result["matches"][0]["match_id"], consent=True)
    return workspace, result, request


def reply(result):
    caption = result["matches"][0]["images"][0]["caption"]
    advice = {
        "status": "explained_reuse",
        "geometry_relation": "other",
        "reason": "图注明确说明复用。",
        "observations": ["两张图具有相同结构。"],
        "caption_quotes": [{"side": 1, "quote": caption}],
        "limitations": ["压缩预览不能代替原始数据核对。"],
    }
    return {
        "text": json.dumps(advice),
        "usage": {"total_tokens": 400},
        "model": "qwen3-vl-plus",
        "finish_reason": "stop",
        "warning": "需人工复核",
    }


def test_candidate_cached_reopened_and_exported(candidate, monkeypatch):
    workspace, result, request = candidate
    calls = []

    def describe(self, prompt, images, **kwargs):
        calls.append(prompt)
        assert len(images) == 2 and images[0].startswith(b"\xff\xd8\xff")
        assert "test-secret" not in prompt
        return reply(result)

    monkeypatch.setattr(VisionGateway, "describe", describe)
    with TestClient(create_app(workspace.root)) as client:
        headers = {"X-Workspace-Token": client.get("/api/config").json()["token"]}
        url = "/api/runs/model_test/image-model-reviews"
        assert client.post(url, json=request.model_dump()).status_code == 403
        no_consent = {**request.model_dump(), "consent": False}
        assert client.post(url, headers=headers, json=no_consent).status_code == 422
        for cached in (False, True):
            response = client.post(url, headers=headers, json=request.model_dump())
            assert response.status_code == 200, response.text
            assert response.json()["cached"] is cached
        assert len(calls) == 1
        restored = client.post(
            "/api/runs/model_test/image-checks", headers=headers, json={"base_revision": 2}
        ).json()
        match = restored["matches"][0]
        assert match["model_review"]["advice"]["status"] == "explained_reuse"
        assert match["human_review"] is None
        html = client.post(
            "/api/runs/model_test/image-report", headers=headers, json={"base_revision": 2}
        ).json()["html"]
        assert "模型辅助意见" in html and "图注明确说明复用" in html
        assert "1 / 8 次" in html and "已知 Token 400" in html
    records = list((workspace.run_dir("model_test") / "image-model-reviews").glob("*.json"))
    assert len(records) == 1 and "test-secret" not in records[0].read_text("utf-8")
    workspace.save("model_test", RevisionRequest(base_revision=2, actor="新版本"))
    changed = detect_duplicate_images(workspace, workspace.load("model_test"))
    assert all(m["model_review"] is None for m in changed["matches"])


@pytest.mark.parametrize("mode", ["bad_json", "invented_quote", "truncated", "empty_reason"])
def test_invalid_advice_not_saved(candidate, monkeypatch, mode):
    workspace, result, request = candidate
    response = reply(result)
    data = json.loads(response["text"])
    if mode == "invented_quote":
        data["caption_quotes"][0]["quote"] = "不存在的图注"
    if mode == "empty_reason":
        data["reason"] = " "
    response["text"] = "not JSON" if mode == "bad_json" else json.dumps(data)
    if mode == "truncated":
        response["finish_reason"] = "length"
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: response)
    with pytest.raises(ModelError):
        review_candidate(workspace, result, request)
    assert not (workspace.run_dir("model_test") / "image-model-reviews").exists()


def test_revision_changes_during_call_not_saved(candidate, monkeypatch):
    workspace, result, request = candidate

    def describe(*args, **kwargs):
        workspace.save("model_test", RevisionRequest(base_revision=2, actor="并发修改"))
        return reply(result)

    monkeypatch.setattr(VisionGateway, "describe", describe)
    with pytest.raises(RevisionConflict):
        review_candidate(workspace, result, request)
    assert not (workspace.run_dir("model_test") / "image-model-reviews").exists()


def test_unknown_candidate_and_busy_never_call(candidate, monkeypatch):
    workspace, result, request = candidate
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: pytest.fail("must not call"))
    with pytest.raises(WorkspaceError):
        review_candidate(workspace, result, request.model_copy(update={"match_id": "missing"}))
    with CALL_LOCK, pytest.raises(WorkspaceError, match="正在运行"):
        review_candidate(workspace, result, request)


def test_provider_failure_not_saved(candidate, monkeypatch):
    workspace, result, request = candidate

    def describe(*args, **kwargs):
        raise ModelError("模拟额度用尽")

    monkeypatch.setattr(VisionGateway, "describe", describe)
    with TestClient(create_app(workspace.root)) as client:
        headers = {"X-Workspace-Token": client.get("/api/config").json()["token"]}
        response = client.post(
            "/api/runs/model_test/image-model-reviews", headers=headers, json=request.model_dump()
        )
        assert response.status_code == 502
        assert "模拟额度用尽" in response.json()["detail"]
    assert not (workspace.run_dir("model_test") / "image-model-reviews").exists()


@pytest.mark.parametrize("correct", [True, False])
def test_crop_relation_verified_against_detector(candidate, monkeypatch, correct):
    workspace, result, request = candidate
    match = result["matches"][0]
    match["method"] = "exact_crop_pixels"
    match["regions"] = [[0.25, 0.25, 0.75, 0.75], [0, 0, 1, 1]]

    def describe(self, prompt, images, **kwargs):
        assert '"verified_geometry_relation": "side_1_contains_side_2"' in prompt
        response = reply(result)
        data = json.loads(response["text"])
        data["geometry_relation"] = "side_1_contains_side_2" if correct else "side_2_contains_side_1"
        response["text"] = json.dumps(data)
        return response

    monkeypatch.setattr(VisionGateway, "describe", describe)
    if correct:
        assert (
            review_candidate(workspace, result, request)["review"]["advice"]["geometry_relation"]
            == "side_1_contains_side_2"
        )
    else:
        with pytest.raises(ModelError):
            review_candidate(workspace, result, request)


def test_preview_local_only_revision_and_budget(candidate, monkeypatch):
    workspace, result, request = candidate
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: pytest.fail("no network"))
    with TestClient(create_app(workspace.root)) as client:
        headers = {"X-Workspace-Token": client.get("/api/config").json()["token"]}
        selection = request.model_dump(exclude={"consent"})
        url = "/api/runs/model_test/image-model-preview"
        assert client.post(url, json=selection).status_code == 403
        response = client.post(url, headers=headers, json=selection)
        assert response.status_code == 200, response.text
        assert len(response.json()["sheets"]) == 2
        assert (
            client.post(url, headers=headers, json={**selection, "base_revision": 1}).status_code == 409
        )
        assert client.get("/api/runs/model_test/model-budget").json()["used"] == 0
    assert not (workspace.run_dir("model_test") / "model-requests").exists()


def test_failure_budget_exhaustion_restart_and_cache(candidate, monkeypatch):
    workspace, result, request = candidate
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: reply(result))
    saved = review_candidate(workspace, result, request)
    assert saved["budget"]["used"] == 1
    assert saved["budget"]["known_tokens"] == 400
    monkeypatch.setenv("PAPERLENS_MODEL", "another-model")
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        raise ModelError("模拟超时")

    monkeypatch.setattr(VisionGateway, "describe", fail)
    for _ in range(7):
        with pytest.raises(ModelError):
            review_candidate(workspace, result, request)
    with pytest.raises(WorkspaceError, match="预算已用尽"):
        review_candidate(workspace, result, request)
    assert len(calls) == 7
    reloaded = Workspace(workspace.root)
    status = budget_status(reloaded, "model_test")
    assert status["used"] == 8 and status["remaining"] == 0
    assert status["failed_requests"] == 7 and status["unknown_usage_requests"] == 7
    assert status["legacy_requests"] == 0
    monkeypatch.setenv("PAPERLENS_MODEL", "qwen3-vl-plus")
    assert review_candidate(reloaded, result, request)["cached"]
    assert budget_status(reloaded, "model_test")["used"] == 8
    workspace.save("model_test", RevisionRequest(base_revision=2, actor="新版本"))
    assert budget_status(workspace, "model_test")["remaining"] == 0


def test_started_call_and_legacy_opinion_counted(candidate):
    workspace, result, request = candidate
    attempt = RequestAttempt(workspace, "model_test", model="test", revision=2, match_id="x")
    attempt.__enter__()  # Simulate service termination after reservation.
    directory = workspace.run_dir("model_test") / "image-model-reviews"
    directory.mkdir()
    (directory / "legacy.json").write_text(
        json.dumps({"review_id": "legacy", "usage": {"total_tokens": 300}}), "utf-8"
    )
    status = budget_status(Workspace(workspace.root), "model_test")
    assert status["used"] == 2 and status["known_tokens"] == 300
    assert status["unresolved_requests"] == 1 and status["legacy_requests"] == 1


def test_corrupt_budget_blocks_calls_but_not_local_detection(candidate, monkeypatch):
    workspace, result, request = candidate
    directory = workspace.run_dir("model_test") / "model-requests"
    directory.mkdir()
    (directory / "broken.json").write_text("broken", "utf-8")
    fresh = detect_duplicate_images(workspace, workspace.load("model_test"))
    assert fresh["matches"] and fresh["model_budget"]["remaining"] == 0
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: pytest.fail("no network"))
    with pytest.raises(WorkspaceError, match="记录无法读取"):
        review_candidate(workspace, fresh, request)


def test_budget_reservations_are_atomic(candidate):
    from concurrent.futures import ThreadPoolExecutor

    workspace, _, _ = candidate

    def reserve(index):
        try:
            with RequestAttempt(workspace, "model_test", model="test", revision=2, match_id=str(index)):
                return True
        except WorkspaceError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(reserve, range(16))) == 8
    assert budget_status(workspace, "model_test")["remaining"] == 0
