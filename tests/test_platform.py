import time

import pytest
from fastapi.testclient import TestClient

from examples.offline_platform import Mock, fixture
from paperlens import branches
from paperlens.gateway import GatewayError
from paperlens.pdf.workspace import Workspace, parse_uploaded, save_revision
from paperlens.service import Service
from paperlens.transport import Journal, settings
from paperlens.web import create_app


def wait_for(fn, predicate):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        row = fn()
        if predicate(row):
            return row
        time.sleep(0.05)
    pytest.fail(str(row)[:800])


def done(row):
    return all(x["state"] not in ("running", "pending") for x in row["branches"].values())


def confirmation(b):
    return dict(
        base_revision=b["bundle_revision"], actor="offline tester", acknowledged=True, confirmed=True
    )


def seeded(root):
    ws = Workspace(root)
    pdf = fixture(root / "input.pdf")
    b = parse_uploaded(root, str(pdf), "input.pdf")
    save_revision(root, b["run_id"], confirmation(b))
    return ws, b["run_id"]


def test_partial_and_restart(tmp_path, monkeypatch):
    ws, run = seeded(tmp_path)
    original = branches.images

    def interrupted(*args):
        raise OSError("test interruption")

    monkeypatch.setattr(branches, "images", interrupted)
    s = Service(ws, settings(), Mock)
    aid = s.start(run, 2, True, True, False)["analysis_id"]
    st = wait_for(lambda: s.status(aid), done)
    assert st["branches"]["image"]["state"] == "failed"
    assert st["branches"]["numeric"]["state"] == "completed", st
    keys = s.store.rows(aid, "calls")
    s.pool.shutdown()
    s = Service(ws, settings(), Mock)
    monkeypatch.setattr(branches, "images", original)
    s.resume(aid)
    assert wait_for(lambda: s.status(aid), done)["state"] == "completed"
    assert keys == s.store.rows(aid, "calls")
    assert len(s.report(aid)["findings"]) >= 4
    # Editing the paper does not change the revision used for numerical facts.
    save_revision(tmp_path, run, dict(base_revision=2, actor="later edit", confirmed=False))
    assert s.snap(aid).revision == 2
    assert s.report(aid)["snapshot"]["revision"] == 2
    with pytest.raises(ValueError):
        s.start(run, 2, True, True, False)
    s.pool.shutdown()


def test_request_journal_resumes_only_returned_replies(tmp_path):
    ws, run = seeded(tmp_path)
    s = Service(ws, settings(), Mock)
    aid = s.start(run, 2, False, True, False)["analysis_id"]
    tr = Journal(s, aid, "dispatch", "batch")
    packet = [dict(role="system", content="fixture"), dict(role="user", content='{"primary":[]}')]
    assert tr.ask("dispatch", packet) == tr.ask("dispatch", packet)
    records = s.store.rows(aid, "calls")
    assert len(records) == 1
    key, event = next(iter(records.items()))
    event["state"] = "pending"
    s.store.put(aid, "calls", key, event)
    with pytest.raises(GatewayError, match="Interrupted"):
        tr.ask("dispatch", packet)
    wait_for(lambda: s.status(aid), done)
    s.pool.shutdown()


def test_uploaded_paper_to_unified_report(tmp_path):
    pdf = fixture(tmp_path / "input.pdf")
    with TestClient(create_app(tmp_path, binder=Mock)) as c:
        h = {"X-Workspace-Token": c.get("/api/config").json()["token"]}

        def post(path, payload):
            r = c.post(path, headers=h, json=payload)
            assert r.is_success, r.text
            return r.json()

        page = c.get("/").text
        assert "open-analysis" in page and "image-checks-panel" in page
        resp = c.post(
            "/api/parse?filename=fixture.pdf",
            content=pdf.read_bytes(),
            headers={**h, "Content-Type": "application/pdf"},
        )
        assert resp.is_success, resp.text
        b = resp.json()["bundle"]
        run = b["run_id"]
        url = "/api/runs/" + run
        assert c.post(url + "/analysis", headers=h, json={"base_revision": 1}).status_code == 409
        post(url + "/revisions", confirmation(b))
        start = post(url + "/analysis", {"base_revision": 2, "advanced": False})
        aid = start["analysis_id"]
        a = "/api/analyses/" + aid
        st = wait_for(lambda: c.get(a).json(), done)
        assert st["state"] == "completed", st
        report = c.get(a + "/report").json()
        nums = [f for f in report["findings"] if f["modality"] == "numeric"]
        assert sorted(f["status"] for f in nums) == ["supported", "undetermined", "undetermined"], [
            (f["status"], f["reason"]) for f in nums
        ]
        supported = next(f for f in nums if f["status"] == "supported")
        assert supported["tool_results"][0]["arithmetic_passed"] is True
        unknown = [f for f in nums if f["status"] == "undetermined"]
        selected = next(f for f in unknown if "Model A" in f["summary"])
        assert (
            c.post(a + "/review", json={"finding_ids": [supported["finding_id"]]}, headers=h).status_code
            == 409
        )
        post(a + "/review", {"finding_ids": [selected["finding_id"]]})
        review = wait_for(lambda: c.get(a + "/review").json(), lambda r: r["results"])
        r = review["results"][selected["finding_id"]]
        assert r["reviewed_verdict"] == "supported", r["reason"]
        img = next(f for f in report["findings"] if f["modality"] == "image")
        post(
            url + "/image-reviews",
            dict(
                match_id=img["source_task_id"],
                base_revision=2,
                decision="uncertain",
                actor="fixture",
                reason="Same chart at two placements.",
            ),
        )
        final = c.get(a + "/report").json()
        assert sum(bool(f.get("review")) for f in final["findings"]) == 1
        assert any(f.get("image_decision", {}).get("source") == "human" for f in final["findings"])
        for f in final["findings"]:
            for ref in f["evidence_refs"]:
                response = c.get(a + "/evidence/" + ref)
                assert response.is_success, (ref, response.text)
                assert response.json()["page"] >= 1
        assert "html" in post(url + "/image-report", dict(base_revision=2))
        assert not final["vision_requests"]
    with TestClient(create_app(tmp_path, binder=Mock)) as c:
        assert c.get(a + "/report").json()["request_records"] == final["request_records"]


def test_restart_inside_numeric_task(tmp_path):
    from paperlens.numeric.messages import PROMPTS

    ws, run = seeded(tmp_path)

    class Once(Mock):
        def request(self, packet):
            if self.role == "numeric" and packet[0]["content"] == PROMPTS["plan"]:
                raise GatewayError("payment_error", "offline simulated error", True)
            return super().request(packet)

    s = Service(ws, settings(), Once)
    aid = s.start(run, 2, True, False, False)["analysis_id"]
    assert wait_for(lambda: s.status(aid), done)["state"] == "partially_completed"
    first = s.store.rows(aid, "calls")
    assert any(r["stage"] == "analysis" and r["state"] == "completed" for r in first.values())
    s.pool.shutdown()
    s = Service(ws, settings(), Mock)
    s.resume(aid)
    final = wait_for(lambda: s.status(aid), done)
    assert final["state"] == "completed", final
    last = s.store.rows(aid, "calls")
    for key, record in first.items():
        if record["state"] == "completed":
            assert last[key] == record
        else:
            assert len(last[key]["previous_attempts"]) == 1
    s.pool.shutdown()


def test_optional_costs_count_cached_tokens_once():
    from paperlens.costs import estimate

    rates = {
        "test": {"example": {"input": "2", "cached_input": "1", "output": "3", "currency": "units"}}
    }
    result = estimate(
        rates,
        "test",
        "example",
        dict(prompt_tokens=100, completion_tokens=10, prompt_cache_hit_tokens=30),
    )
    assert result["amount"] == "0.0002"
    assert estimate(rates, "test", None, {}) is None
    assert estimate(rates, "test", "example", dict(prompt_tokens=100, completion_tokens=10)) is None
