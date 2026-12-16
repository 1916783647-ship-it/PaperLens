import runpy
from pathlib import Path

from fastapi.testclient import TestClient

from paperlens.images.image_checks import detect_duplicate_images
from paperlens.images.item_review import ImageWorkspace as Workspace
from paperlens.pdf.parser import parse_paper
from paperlens.pdf.workspace import ImageEdit, RevisionRequest
from paperlens.web import create_app


def test_duplicate_placements_and_web_revision(sample_pdf, tmp_path):
    bundle = parse_paper(sample_pdf, output_root=tmp_path, run_id="images")
    workspace = Workspace(tmp_path)
    assert not detect_duplicate_images(workspace, bundle)["matches"]
    bundle = workspace.save(
        "images",
        RevisionRequest(
            base_revision=1,
            actor="测试",
            confirmed=True,
            acknowledged=True,
        ),
    )
    result = detect_duplicate_images(workspace, bundle)
    assert len(result["matches"]) == 1
    assert result["matches"][0]["review"]["status"] == "explained_reuse"
    left, right = result["matches"][0]["images"]
    assert left["source_asset_path"] == right["source_asset_path"]
    assert left["bbox"] != right["bbox"]
    assert left["parent_image_id"] == right["parent_image_id"]
    with TestClient(create_app(tmp_path)) as client:
        url = "/api/runs/images/image-checks"
        headers = {"X-Workspace-Token": client.get("/api/config").json()["token"]}
        assert client.post(url, json={"base_revision": 2}).status_code == 403
        assert client.post(url, headers=headers, json={"base_revision": 1}).status_code == 409
        response = client.post(url, headers=headers, json={"base_revision": 2})
        assert response.status_code == 200
        assert response.json() == result
        for image in result["matches"][0]["images"]:
            preview = client.get(
                "/api/runs/images/asset",
                params={
                    "path": image["source_asset_path"] or image["asset_path"],
                },
            )
            assert preview.status_code == 200
            assert preview.headers["content-type"].startswith("image/")
        review_request = {
            "base_revision": 2,
            "match_id": result["matches"][0]["match_id"],
            "actor": "复核成员",
            "reason": "图注明确说明展示两次",
            "decision": "reasonable_reuse",
        }
        saved = client.post("/api/runs/images/image-reviews", headers=headers, json=review_request)
        assert saved.status_code == 200
        restored = client.post(url, headers=headers, json={"base_revision": 2}).json()
        assert restored["matches"][0]["human_review"]["reason"] == review_request["reason"]
        report = client.post("/api/runs/images/image-report", headers=headers, json={"base_revision": 2})
        assert report.status_code == 200
        html = report.json()["html"]
        assert "data:image/png;base64," in html
        assert review_request["reason"] in html
        assert "确认合理复用" in html
        assert (
            client.post(
                "/api/runs/images/image-report", headers=headers, json={"base_revision": 1}
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/api/runs/images/image-reviews", headers=headers, json=review_request
            ).status_code
            == 409
        )
        workspace.save(
            "images",
            RevisionRequest(
                base_revision=2,
                actor="再次保存",
                confirmed=True,
                acknowledged=True,
                images=[
                    ImageEdit(
                        image_id=left["image_id"],
                        page=left["page"],
                        bbox=left["bbox"],
                        caption="修改后的图注",
                        reviewed=True,
                    )
                ],
            ),
        )
        changed = client.post(url, headers=headers, json={"base_revision": 3}).json()
        assert changed["matches"][0]["human_review"] is None
        assert len(changed["matches"][0]["previous_reviews"]) == 1
        assert changed["human_review_history"][0]["evidence"]["images"] == result["matches"][0]["images"]
    workspace.asset(bundle.run_id, left["source_asset_path"]).unlink()
    result = detect_duplicate_images(workspace, bundle)
    assert not result["matches"]
    assert len(result["skipped"]) == 2


def test_crop_region_and_shared_axes_negative(tmp_path):
    generator = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "fixtures/generate_image_sample.py")
    )
    source = generator["generate_image_sample"](tmp_path / "crop.pdf")
    bundle = parse_paper(source, output_root=tmp_path, run_id="crop")
    workspace = Workspace(tmp_path)
    bundle = workspace.save(
        "crop",
        RevisionRequest(
            base_revision=1,
            actor="测试",
            confirmed=True,
            acknowledged=True,
        ),
    )
    result = detect_duplicate_images(workspace, bundle)
    assert len(result["matches"]) == 1
    match = result["matches"][0]
    assert match["method"] == "exact_crop_pixels"
    assert match["regions"] == [[0.25, 0.25, 0.75, 0.75], [0, 0, 1, 1]]
    assert all(image["page"] == 1 for image in match["images"])
