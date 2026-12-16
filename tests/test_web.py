from __future__ import annotations

from fastapi.testclient import TestClient

from paperlens.web import create_app


def test_upload_edit_confirm_export_and_reopen(sample_pdf, tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        token = client.get("/api/config").json()["token"]
        headers = {"X-Workspace-Token": token}
        response = client.post(
            "/api/parse",
            params={"filename": "完整论文 样例.pdf"},
            content=sample_pdf.read_bytes(),
            headers={**headers, "Content-Type": "application/pdf"},
        )
        assert response.status_code == 200, response.text
        bundle = response.json()["bundle"]
        run_id = bundle["run_id"]
        assert bundle["source_filename"] == "完整论文 样例.pdf"
        assert client.get("/api/runs").json()[0]["run_id"] == run_id
        path = bundle["pages"][0]["preview_path"]
        image = client.get(f"/api/runs/{run_id}/asset", params={"path": path})
        assert image.status_code == 200 and image.headers["content-type"] == "image/png"
        image_edit = {
            "image_id": bundle["images"][0]["image_id"],
            "page": 1,
            "bbox": [0.2, 0.2, 0.6, 0.5],
            "caption": "修订图注",
        }
        saved = client.post(
            f"/api/runs/{run_id}/revisions",
            headers=headers,
            json={
                "base_revision": 1,
                "actor": "组员二",
                "confirmed": True,
                "acknowledged": True,
                "images": [image_edit],
            },
        )
        assert saved.status_code == 200, saved.text
        after = saved.json()["bundle"]
        assert after["confirmed"] and after["bundle_revision"] == 2
        assert after["images"][0]["caption"] == "修订图注"
        conflict = client.post(
            f"/api/runs/{run_id}/revisions",
            headers=headers,
            json={"base_revision": 1, "actor": "组员三"},
        )
        assert conflict.status_code == 409
        exported = client.get(f"/api/runs/{run_id}/export")
        assert exported.json() == after
        assert "attachment" in exported.headers["content-disposition"]
        refreshed = client.post(
            f"/api/runs/{run_id}/refresh-text",
            headers=headers,
            json={
                "base_revision": 2,
                "actor": "正文核对",
            },
        )
        assert refreshed.status_code == 200, refreshed.text
        after = refreshed.json()["bundle"]
        assert after["bundle_revision"] == 3 and not after["confirmed"]
        assert after["images"][0]["caption"] == "修订图注"
        target = next(t for t in after["texts"] if t["needs_review"])
        checked = client.post(
            f"/api/runs/{run_id}/revisions",
            headers=headers,
            json={
                "base_revision": 3,
                "actor": "逐项核对",
                "reviews": [
                    {
                        "target_id": target["block_id"],
                        "needs_review": False,
                    }
                ],
            },
        )
        assert checked.status_code == 200, checked.text
        after = checked.json()["bundle"]
        item = next(t for t in after["texts"] if t["block_id"] == target["block_id"])
        assert not item["needs_review"] and item["reviewed_by"] == "逐项核对"
        updated_images = client.post(
            f"/api/runs/{run_id}/refresh-images",
            headers=headers,
            json={
                "base_revision": after["bundle_revision"],
                "actor": "整图核对",
            },
        )
        assert updated_images.status_code == 200, updated_images.text
        after = updated_images.json()["bundle"]
        assert after["image_parser_version"] == "0.2.0"
        assert after["images"][0]["caption"] == "修订图注"
    # Simulates stopping and reopening the application, not only a browser rerender.
    with TestClient(create_app(tmp_path)) as reopened:
        restored = reopened.get(f"/api/runs/{run_id}").json()
        assert restored["bundle"] == after
        assert restored["history"][1]["actor"] == "组员二"


def test_local_request_boundaries_and_bad_uploads(tmp_path, monkeypatch):
    with TestClient(create_app(tmp_path)) as client:
        token = client.get("/api/config").json()["token"]
        headers = {"X-Workspace-Token": token, "Content-Type": "application/pdf"}
        assert client.post("/api/parse", content=b"bad").status_code == 403
        assert client.get("/api/runs", headers={"Origin": "https://other.example"}).status_code == 403
        assert client.get("/", headers={"Host": "attacker.example"}).status_code == 403
        assert client.get("/api/runs/missing").status_code == 404
        assert client.post("/api/parse", headers=headers, content=b"").status_code == 400
        assert client.post("/api/parse", headers=headers, content=b"bad").status_code == 400
        assert (
            client.post("/api/parse?filename=a.txt", headers=headers, content=b"bad").status_code == 400
        )
        monkeypatch.setattr("paperlens.web.MAX_UPLOAD", 2)
        assert client.post("/api/parse", headers=headers, content=b"bad").status_code == 413
        assert not list((tmp_path / "tmp/uploads").iterdir())


def test_asset_endpoint_only_serves_registered_files(sample_pdf, tmp_path):
    from paperlens.pdf import parse_paper

    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="asset_test")
    secret = tmp_path / "runs/asset_test/secret.txt"
    secret.write_text("local-only")
    with TestClient(create_app(tmp_path)) as client:
        for path in ["../secret.txt", "runs/asset_test/secret.txt", "C:/Windows/win.ini"]:
            assert client.get("/api/runs/asset_test/asset", params={"path": path}).status_code == 404
        assert (
            client.get("/api/runs/asset_test/asset", params={"path": bundle.source_path}).status_code
            == 200
        )


def test_text_render_asset_is_served_when_registered(sample_pdf, tmp_path):
    from paperlens.pdf import parse_paper
    from paperlens.pdf.models import save_bundle

    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="text_asset")
    target = tmp_path / "runs/text_asset/texts/region.png"
    target.parent.mkdir(exist_ok=True)
    target.write_bytes((tmp_path / bundle.images[0].asset_path).read_bytes())
    bundle.texts[0].render_path = target.relative_to(tmp_path).as_posix()
    save_bundle(bundle, tmp_path / "runs/text_asset/bundle.json")
    with TestClient(create_app(tmp_path)) as client:
        response = client.get("/api/runs/text_asset/asset", params={"path": bundle.texts[0].render_path})
        assert response.status_code == 200 and response.content == target.read_bytes()
