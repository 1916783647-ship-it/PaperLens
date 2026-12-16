from paperlens.images.image_findings import image_findings


def test_contract_identity_provenance_and_human_precedence():
    image = {"image_id": "i1", "evidence_id": "e1", "page": 2, "bbox": [0.1, 0.2, 0.8, 0.9]}
    match = {
        "match_id": "i1--i1",
        "method": "internal_copy",
        "score": 0.8,
        "regions": [[0, 0, 0.2, 0.2], [0.6, 0.6, 0.8, 0.8]],
        "images": [image, image],
        "model_review": {"advice": {"status": "review_required", "reason": "模型建议"}},
        "human_review": {"decision": "reasonable_reuse", "reason": "原文说明合理重复"},
    }
    result = {
        "run_id": "run",
        "bundle_revision": 2,
        "config": {"a": 1},
        "matches": [match],
        "skipped": [],
    }
    exported = image_findings(result)
    decision = exported["review_result"]["decisions"][0]
    assert decision["decision"] == "exclude" and decision["source"] == "human"
    assert not decision["requires_human_review"]
    finding = exported["findings"][0]
    assert finding["evidence_ids"] == ["e1"]
    assert finding["provenance"][0]["pdf_bbox"] == image["bbox"]
    assert finding["provenance"][0]["local_image_region"] == match["regions"][0]
    result["bundle_revision"] = 3
    assert image_findings(result)["findings"][0]["finding_id"] == finding["finding_id"]
    match["human_review"] = None
    assert image_findings(result)["review_result"]["decisions"][0]["requires_human_review"]
