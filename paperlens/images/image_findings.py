"""Read-only adapter to the team's Finding/ReviewResult contract."""

import hashlib
import json


def image_findings(result):
    config_id = hashlib.sha256(json.dumps(result["config"], sort_keys=True).encode()).hexdigest()
    findings, decisions = [], []
    names = {
        "exact_rgb_pixels": "完整像素重复",
        "exact_crop_pixels": "无损裁剪重复",
        "normalized_whole_image": "整图相似",
        "rotated_whole_image": "旋转后整图相似",
        "transformed_region": "变换后的局部对应",
        "internal_copy": "图内重复区域",
        "reference_difference": "参考图局部差异",
    }
    for match in result["matches"]:
        finding_id = (
            "IF-"
            + hashlib.sha256((result["run_id"] + "/" + match["match_id"]).encode()).hexdigest()[:20]
        )
        evidence_ids = list(dict.fromkeys(i["evidence_id"] for i in match["images"]))
        findings.append(
            {
                "finding_id": finding_id,
                "type": "image_" + match["method"],
                "summary": names[match["method"]] + "候选，需核对复用用途",
                "evidence_ids": evidence_ids,
                "context": {},
                "context_status": "unknown",
                "run_id": result["run_id"],
                "bundle_revision": result["bundle_revision"],
                "match_id": match["match_id"],
                "provenance": [
                    {
                        "evidence_id": image["evidence_id"],
                        "image_id": image["image_id"],
                        "page": image["page"],
                        "pdf_bbox": image["bbox"],
                        "local_image_region": match["regions"][index],
                    }
                    for index, image in enumerate(match["images"])
                ],
                "tool_result": {
                    "tool_name": "detect_duplicate_images",
                    "tool_version": "image_tools_v2",
                    "config_id": config_id,
                    "measurements": {
                        "score": match["score"],
                        "method": match["method"],
                        "regions": match["regions"],
                        **match.get("measurements", {}),
                    },
                },
            }
        )
        human = match.get("human_review")
        model = match.get("model_context_review") or match.get("model_review")
        if human:
            decision = {
                "reasonable_reuse": "exclude",
                "retain_concern": "retain",
                "uncertain": "insufficient",
            }[human["decision"]]
            reason, source = human["reason"], "human"
        elif model:
            decision = {
                "explained_reuse": "exclude",
                "review_required": "retain",
                "insufficient": "insufficient",
            }[model["advice"]["status"]]
            reason, source = model["advice"]["reason"], "model_advice"
        else:
            decision, reason, source = "insufficient", "尚未完成人工或模型审核。", "pending"
        decisions.append(
            {
                "finding_id": finding_id,
                "decision": decision,
                "reason": reason,
                "evidence_ids": list(
                    dict.fromkeys(
                        evidence_ids
                        + [q["evidence_id"] for q in (model or {}).get("text_citations", [])]
                    )
                ),
                "round": 1 if match.get("model_context_review") else 0,
                "source": source,
                "requires_human_review": source != "human",
            }
        )
    return {
        "schema_version": "image-findings-1",
        "run_id": result["run_id"],
        "bundle_revision": result["bundle_revision"],
        "findings": findings,
        "review_result": {"decisions": decisions},
        "skipped": result["skipped"],
        "model_budget": result.get("model_budget"),
        "warning": "图像关系不是造假结论；model_advice 仅供参考，人工结论有单独来源。",
    }
