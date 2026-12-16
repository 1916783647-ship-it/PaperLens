import json
import runpy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from paperlens.images.image_checks import detect_duplicate_images
from paperlens.images.image_context import related_text
from paperlens.images.image_context_review import ContextReviewRequest, review_with_context
from paperlens.images.image_model_review import CandidateRequest, review_candidate
from paperlens.images.item_review import ImageWorkspace as Workspace
from paperlens.images.model_budget import budget_status
from paperlens.images.model_gateway import ModelError, VisionGateway
from paperlens.pdf.parser import parse_paper
from paperlens.pdf.workspace import RevisionConflict, RevisionRequest, WorkspaceError
from paperlens.web import create_app


@pytest.fixture
def context_case(tmp_path, monkeypatch):
    generate = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "fixtures/generate_context_sample.py")
    )["generate_context_sample"]
    source = generate(tmp_path / "source.pdf")
    parse_paper(source, output_root=tmp_path, run_id="context")
    workspace = Workspace(tmp_path)
    bundle = workspace.save(
        "context", RevisionRequest(base_revision=1, actor="测试", confirmed=True, acknowledged=True)
    )
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    result = detect_duplicate_images(workspace, bundle)
    assert result["matches"]
    match = result["matches"][0]
    initial = {
        "status": "insufficient",
        "geometry_relation": "other",
        "reason": "用途不明确",
        "observations": ["两图对应"],
        "caption_quotes": [],
        "limitations": ["需结合正文"],
        "needs_context": True,
        "context_reason": "正文是否说明复用？",
    }
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: response(initial))
    saved = review_candidate(
        workspace, result, CandidateRequest(base_revision=2, match_id=match["match_id"], consent=True)
    )["review"]
    context = related_text(bundle, match)
    assert any("reuses" in p["text"] for p in context["paragraphs"])
    request = ContextReviewRequest(
        base_revision=2,
        match_id=match["match_id"],
        consent=True,
        parent_review_id=saved["review_id"],
        context_key=context["context_key"],
    )
    paragraph = next(p for p in context["paragraphs"] if "reuses" in p["text"])
    advice = {
        **initial,
        "status": "explained_reuse",
        "reason": "正文说明参考复用。",
        "needs_context": False,
        "context_reason": "",
        "text_quotes": [{"block_id": paragraph["block_id"], "quote": paragraph["text"]}],
    }
    return workspace, result, request, advice


def response(advice):
    return {
        "text": json.dumps(advice),
        "usage": {"total_tokens": 300},
        "finish_reason": "stop",
        "warning": "需人工复核",
    }


def test_followup_single_call_cache_provenance_and_initial_retained(context_case, monkeypatch):
    workspace, result, request, advice = context_case
    calls = []

    def describe(self, prompt, images, **kwargs):
        calls.append(prompt)
        assert "reuses Figure 1" in prompt
        assert len(images) == 2
        return response(advice)

    monkeypatch.setattr(VisionGateway, "describe", describe)
    first = review_with_context(workspace, result, request)
    assert not first["cached"] and first["budget"]["used"] == 2
    assert first["review"]["text_citations"][0]["page"] == 1
    assert review_with_context(workspace, result, request)["cached"]
    assert len(calls) == 1
    restored = detect_duplicate_images(workspace, workspace.load("context"))["matches"][0]
    assert restored["model_review"]["advice"]["status"] == "insufficient"
    assert restored["model_context_review"]["advice"]["status"] == "explained_reuse"
    assert restored["human_review"] is None and restored["context_followup_attempted"]
    with TestClient(create_app(workspace.root)) as client:
        headers = {"X-Workspace-Token": client.get("/api/config").json()["token"]}
        html = client.post(
            "/api/runs/context/image-report", headers=headers, json={"base_revision": 2}
        ).json()["html"]
        assert "正文补查意见" in html and "reuses Figure 1" in html
        assert "用途不明确" in html and "正文说明参考复用" in html


@pytest.mark.parametrize("mode", ["wrong_quote", "wrong_id", "no_citation", "loop", "provider"])
def test_bad_followup_retains_initial_and_never_repeats(context_case, monkeypatch, mode):
    workspace, result, request, advice = context_case
    if mode == "wrong_quote":
        advice["text_quotes"][0]["quote"] = "invented quote"
    elif mode == "wrong_id":
        advice["text_quotes"][0]["block_id"] = "missing"
    elif mode == "no_citation":
        advice["text_quotes"] = []
    elif mode == "loop":
        advice["needs_context"] = True

    def describe(*args, **kwargs):
        if mode == "provider":
            raise ModelError("模拟超时")
        return response(advice)

    monkeypatch.setattr(VisionGateway, "describe", describe)
    with pytest.raises(ModelError):
        review_with_context(workspace, result, request)
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: pytest.fail("must not retry"))
    with pytest.raises(WorkspaceError, match="进行过一次"):
        review_with_context(workspace, result, request)
    assert budget_status(workspace, "context")["used"] == 2
    restored = detect_duplicate_images(workspace, workspace.load("context"))["matches"][0]
    assert restored["model_review"] and not restored["model_context_review"]


def test_local_context_and_http_consent_stale_key(context_case, monkeypatch):
    workspace, result, request, advice = context_case
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: pytest.fail("no call"))
    with TestClient(create_app(workspace.root)) as client:
        headers = {"X-Workspace-Token": client.get("/api/config").json()["token"]}
        selection = {"base_revision": 2, "match_id": request.match_id}
        url = "/api/runs/context/image-context"
        assert client.post(url, json=selection).status_code == 403
        assert client.post(url, headers=headers, json=selection).json()["paragraphs"]
        assert (
            client.post(url, headers=headers, json={**selection, "base_revision": 1}).status_code == 409
        )
        followup = "/api/runs/context/image-context-reviews"
        assert (
            client.post(
                followup, headers=headers, json={**request.model_dump(), "consent": False}
            ).status_code
            == 422
        )
    with pytest.raises(RevisionConflict):
        review_with_context(workspace, result, request.model_copy(update={"context_key": "0" * 64}))
    assert budget_status(workspace, "context")["used"] == 1


def test_unreviewed_context_never_transmitted(context_case, monkeypatch):
    workspace, result, request, advice = context_case
    bundle = workspace.load("context")
    modified = bundle.model_copy(
        update={"texts": [t.model_copy(update={"needs_review": True}) for t in bundle.texts]}
    )
    monkeypatch.setattr(workspace, "load", lambda *a, **k: modified)
    request = request.model_copy(
        update={"context_key": related_text(modified, result["matches"][0])["context_key"]}
    )
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: pytest.fail("no call"))
    with pytest.raises(WorkspaceError, match="没有可发送"):
        review_with_context(workspace, result, request)
    assert budget_status(workspace, "context")["used"] == 1


def test_followup_budget_exhaustion_never_sends(context_case, monkeypatch):
    from paperlens.images.model_budget import RequestAttempt

    workspace, result, request, _ = context_case
    for _ in range(7):
        with RequestAttempt(workspace, "context", model="test", revision=2, match_id="other"):
            pass
    monkeypatch.setattr(VisionGateway, "describe", lambda *a, **k: pytest.fail("no call"))
    with pytest.raises(WorkspaceError, match="预算已用尽"):
        review_with_context(workspace, result, request)
    assert budget_status(workspace, "context")["used"] == 8


def test_explicit_paragraph_selection_does_not_send_unselected_text(context_case, monkeypatch):
    workspace, result, request, advice = context_case
    identifier = advice["text_quotes"][0]["block_id"]
    request = request.model_copy(update={"block_ids": [identifier]})

    def describe(self, prompt, images, **kwargs):
        assert "reuses Figure 1" in prompt
        assert "Self-authored context retrieval fixture" not in prompt
        return response(advice)

    monkeypatch.setattr(VisionGateway, "describe", describe)
    result = review_with_context(workspace, result, request)
    assert len(result["review"]["sources"]["related_paragraphs"]) == 1
