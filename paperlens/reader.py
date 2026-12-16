"""Read-only presentation of saved paper checks. No model or detector calls."""

import re
from collections import Counter
from urllib.parse import quote

from paperlens.dispatch.batches import merge_candidates

STATES = {
    "analyzing": "检测中",
    "running": "执行中",
    "pending": "排队中",
    "completed": "已完成",
    "partially_completed": "部分完成",
    "failed": "技术未完成",
    "skipped": "未选择",
    "not_requested": "未申请",
}
METHODS = {
    "exact_rgb_pixels": "整图像素一致",
    "exact_crop_pixels": "裁剪区域像素一致",
    "normalized_whole_image": "整图高度相似",
    "rotated_whole_image": "旋转后整图高度相似",
    "transformed_region": "变换后的局部区域相似",
    "internal_copy": "同图内区域重复",
    "reference_difference": "对齐后的局部差异",
}
HUMAN = {"reasonable_reuse": "确认合理复用", "retain_concern": "保留疑点", "uncertain": "人工暂无法确定"}
VISION = {
    "explained_reuse": "复用有说明",
    "review_required": "建议进一步复核",
    "insufficient": "证据不足",
}
TOOL = {
    "verify_value": "报告值核对",
    "verify_difference": "有向差值",
    "verify_extreme": "列内极值",
    "compare_cells": "数值比较",
    "compare_expressions": "组合计算",
}
LABEL = {
    "supported": "支持",
    "refuted": "异常",
    "undetermined": "待核",
    "technical": "检测未完成",
    "image": "图像候选",
}


def prose(value):
    """Only show narrative strings. Never stringify logs, objects or exception traces."""
    if (
        not isinstance(value, str)
        or value.lstrip().startswith(("{", "["))
        or "Traceback (most recent call" in value
    ):
        return ""
    return value.strip()


def description(value):
    # Keep exact quotations intact elsewhere; hide storage handles in generated explanations.
    return re.sub(
        r"\b(?:[Nn]-s21-[0-9a-f]{16,}|s21-[0-9a-f]{16,}|E\d{6,}|P\d{4}-(?:TB|IM|T)\d{3,})(?:::[rc0-9]+)?\b",
        "所引原文",
        prose(value),
    )


def formula_text(text):
    # Coordinates in saved arithmetic are presentation labels, never new operands.
    return re.sub(r"(?<![\w])r(\d+)c(\d+)(?![\w])", r"数据行 \1、列 \2", prose(text))


def place(source):
    if isinstance(source, dict) and isinstance(source.get("page"), int):
        return {"page": source["page"], "bbox": source.get("bbox")}


def numeric(f, review_state):
    initial = f.get("original") or {}
    review = f.get("review") or {}
    reviewed = review.get("execution_status") == "completed" and review.get("reviewed_verdict") in (
        "supported",
        "refuted",
    )
    failed = initial.get("execution_status") != "ok" or bool(f.get("mapping_error"))
    status = "technical" if failed else review["reviewed_verdict"] if reviewed else f["status"]
    if status not in LABEL:
        status = "technical"
    positions = f.get("provenance", {}).get("locations") or {}
    task = f.get("task") or {}
    tables = {t["table_id"]: t for t in task.get("tables", [])}
    records = {v.get("check_id"): v for v in f.get("tool_results") or []}
    facts = []
    for fact in positions.get("facts", []):
        record = records.get(fact["check_id"], {})
        operands = []
        for op in fact.get("operands", []):
            if op.get("kind") == "python_table_cell":
                t = tables.get(op.get("table_id"), {})
                m = re.fullmatch(r"r(\d+)c(\d+)", op.get("ref", ""))
                cells, cols = t.get("table_content_values", []), t.get("table_column_names", [])
                row, col = (int(v) - 1 for v in m.groups()) if m else (-1, -1)
                caption = t.get("table_caption") or "论文表格"
                rowname = str(cells[row][0]) if 0 <= row < len(cells) and cells[row] else ""
                header = str(cols[col]) if 0 <= col < len(cols) else ""
                origins = op.get("origins") or [op]
                for origin in origins:
                    label = " · ".join(
                        str(v)
                        for v in (
                            rowname,
                            header,
                            f"原表第 {origin['row']} 行、第 {origin['col']} 列"
                            if origin.get("row") and origin.get("col")
                            else "",
                        )
                        if v
                    )
                    operands.append(
                        dict(text=f"{caption} ｜ {label}　{op.get('display', '')}", loc=place(origin))
                    )
            else:
                b = op.get("reported_block") or {}
                operands.append(
                    dict(
                        text=f"正文提取值 {op.get('value', '')}（数值位置未经独立核对）　{b.get('text', '')}",
                        loc=place(b),
                    )
                )
        facts.append(
            dict(
                name=TOOL.get(record.get("tool"), "数值计算"),
                used=bool(fact.get("adopted")),
                valid=fact.get("status") == "ok",
                formula=formula_text(fact.get("computation")),
                operands=operands,
            )
        )
    issues = [
        prose(x)
        for x in (review.get("remaining_issues") if reviewed else initial.get("unresolved_parts")) or []
        if prose(x)
    ]
    reason_type = review.get("reason_type") if reviewed else None
    explanation = {
        "insufficient_evidence": "二次审核检索后仍缺少必要佐证，按项目规则记为证据不足异常。",
        "numerical_contradiction": "二次审核发现原文与实际数值计算矛盾。",
        "evidence_contradiction": "二次审核发现论文不同位置的证据相互矛盾。",
        "supported": "二次审核在论文材料中找到了支持这条陈述的佐证。",
    }.get(reason_type)
    if not explanation:
        if status == "technical":
            explanation = "检测或证据定位未完成，当前记录无法提供可靠的整句结论。"
        elif status == "undetermined":
            explanation = "现有材料尚不足以确定这条陈述。" + (
                "具体疑问见下方保留的原始说明。" if issues else "记录中的具体原因可能不完整。"
            )
        elif initial.get("decision_method") == "fallback":
            explanation = "结论来自独立模型多数判断，数值依据未由工具完整复算。"
        elif any(x["used"] and x["valid"] for x in facts):
            fact = next(x for x in facts if x["used"] and x["valid"])
            explanation = (
                "检测采用了"
                + fact["name"]
                + ("，计算记录为 " + fact["formula"] if fact["formula"] else "")
                + "。"
            )
        else:
            explanation = "当前记录包含判定，具体中文说明不完整。"
    excerpts = []
    seen = set()
    for s in [*positions.get("claims", []), *task.get("text_evidence", []), *review.get("evidence", [])]:
        txt = prose(s.get("text") or s.get("quote"))
        if txt and (txt, s.get("page")) not in seen:
            excerpts.append(dict(text=txt, loc=place(s)))
            seen.add((txt, s.get("page")))
    cited = []
    for source in initial.get("evidence_sources", []):
        location = source.get("location") or {}
        if source.get("kind") == "cell":
            t = tables.get(location.get("table_id"), {})
            for origin in location.get("origins") or [location]:
                label = " · ".join(
                    str(x)
                    for x in (
                        t.get("table_caption") or "论文表格",
                        f"原表第 {origin['row']} 行、第 {origin['col']} 列"
                        if origin.get("row") and origin.get("col")
                        else "",
                        source.get("raw"),
                    )
                    if x is not None and x != ""
                )
                cited.append(dict(text=label, loc=place(origin)))
        elif source.get("kind") in ("text", "block", "text_block"):
            value = prose(source.get("text") or source.get("raw") or location.get("text"))
            if value:
                cited.append(dict(text=value, loc=place(location)))
    return dict(
        id=f["finding_id"],
        kind="numeric",
        cited=cited,
        status=status,
        title=f.get("summary") or task.get("claim"),
        explanation=explanation,
        reason=description(review.get("reason") if reviewed else f.get("reason")),
        issues=issues,
        review_note=prose(review.get("reason")) if review and not reviewed else "",
        initial=LABEL.get(f.get("status"), "检测未完成"),
        review=STATES.get(review_state) if review_state else None,
        eligible=status == "undetermined"
        and f.get("status") == "undetermined"
        and not failed
        and review_state not in {"completed", "pending", "running"},
        tables=[t.get("table_caption") for t in tables.values() if t.get("table_caption")],
        facts=facts,
        excerpts=excerpts,
        locations=[place(s) for s in positions.get("claims", []) if place(s)],
    )


def picture(f, aid):
    m = f["original"]
    human = m.get("human_review") or {}
    reviews = []
    for key, title in [("model_review", "视觉初审"), ("model_context_review", "正文补查")]:
        advice = (m.get(key) or {}).get("advice") or {}
        if advice:
            reviews.append(
                title
                + " · "
                + VISION.get(advice.get("status"), "已返回意见")
                + "　"
                + prose(advice.get("reason"))
            )
    pics = []
    for i, im in enumerate(m.get("images", [])):
        region = m.get("regions") or []
        pics.append(
            dict(
                url="/api/analyses/"
                + quote(aid, safe="")
                + "/picture/"
                + quote(im["image_id"], safe=""),
                caption=prose(im.get("caption")),
                loc=place(im),
                box=region[i] if i < len(region) else None,
            )
        )
    return dict(
        id=f["finding_id"],
        kind="image",
        status="image",
        title=METHODS.get(m["method"], "图像相似线索"),
        explanation=prose((m.get("review") or {}).get("reason"))
        or "本地算法发现图像对应关系，需要结合图注与原文核对用途。",
        score=m.get("score"),
        measurements={
            label: m["measurements"][k]
            for k, label in (
                ("mean_pixel_error", "平均像素差（0–255）"),
                ("inliers", "几何一致匹配点"),
                ("right_rotation_clockwise", "对齐旋转角度"),
                ("right_scale_to_left", "对齐缩放系数"),
            )
            if (m.get("measurements") or {}).get(k) is not None
        },
        pics=pics,
        vision=reviews,
        human=HUMAN.get(human.get("decision"), "待人工复核"),
        human_reason=prose(human.get("reason")),
        match=m.get("match_id"),
        eligible=False,
    )


def reader(data, bundle):
    branches = data["branches"]
    items = [
        numeric(f, (data["reviews"].get(f["finding_id"]) or {}).get("state"))
        if f["modality"] == "numeric"
        else picture(f, data["analysis_id"])
        for f in data["findings"]
    ]
    counts = Counter(i["status"] for i in items)
    scan = data["scans"]
    rows = merge_candidates([r for batch in scan.values() for r in batch["rows"]])
    built = [r for r in rows if r["status"] == "built"]
    done_ids = {f.get("source_task_id") for f in data["findings"] if f["modality"] == "numeric"}
    unfinished = []
    for r in rows:
        if r["status"] in ("built", "duplicate") and (
            r["status"] == "duplicate" or r["task"]["task_id"] in done_ids
        ):
            continue
        unfinished.append(
            dict(
                title=prose(r.get("claim")) or "候选陈述未能定位",
                reason=prose(r.get("reason")) or "任务已构建，尚未取得检测结果。",
            )
        )
    raw = data.get("image_run")
    image_items = [i for i in items if i["kind"] == "image"]
    measured = bool(scan or done_ids or branches["numeric"]["state"] == "completed")
    num = {
        k: counts[k] if measured else None for k in ("supported", "refuted", "undetermined", "technical")
    }
    numeric_stats = {
        "调度已构建": len(built) if measured else None,
        "已完成初检": sum(counts[k] for k in ("supported", "refuted", "undetermined"))
        if measured
        else None,
        "支持": num["supported"],
        "异常": num["refuted"],
        "待核": num["undetermined"],
        "初检技术未完成": num["technical"],
        "二审技术未完成": sum(r.get("state") == "failed" for r in data["reviews"].values())
        if data["reviews"]
        else None,
        "已构建尚未执行": sum(r["task"]["task_id"] not in done_ids for r in built) if measured else None,
        "暂缓或无法构建": sum(r["status"] in ("deferred", "rejected") for r in rows)
        if measured
        else None,
    }
    image_stats = {}
    if raw is not None:
        image_stats = {
            "已检查图像": raw.get("checked_images"),
            "疑似候选": len(image_items),
            "已获视觉意见": sum(bool(i["vision"]) for i in image_items),
            "已人工复核": sum(i["human"] != "待人工复核" for i in image_items),
            "待人工复核": sum(i["human"] == "待人工复核" for i in image_items),
            "未完成检查记录": len(raw["skipped"]) if "skipped" in raw else None,
        }
        for item in raw.get("skipped", []):
            unfinished.append(dict(title="图像检查未完成", reason=prose(item.get("reason"))))
    for k, b in branches.items():
        if b["state"] in ("partially_completed", "failed"):
            unfinished.append(
                dict(
                    title=("数值" if k == "numeric" else "图像") + "分支" + STATES[b["state"]],
                    reason="已保留返回的结果。可在工作台查看已完成项并继续未完成分支。",
                )
            )
    active = [b["state"] for b in branches.values() if b["state"] != "skipped"]
    return dict(
        aid=data["analysis_id"],
        revision=data["snapshot"]["revision"],
        created=data["created"],
        filename=bundle.get("source_filename"),
        title=next(
            (
                t["text"]
                for t in bundle.get("texts", [])
                if t.get("content_kind") == "title" and t.get("text")
            ),
            None,
        ),
        state=STATES.get(data["state"], "状态待确认"),
        branches={k: STATES.get(b["state"], "状态待确认") for k, b in branches.items()},
        done=active.count("completed"),
        total=len(active),
        counts=num,
        images=len(image_items) if raw is not None else None,
        numeric_stats=numeric_stats,
        image_stats=image_stats,
        advanced=raw.get("advanced") if raw else None,
        mode=("基础及扩展检查" if raw.get("advanced") else "基础检查") if raw else None,
        items=items,
        unfinished=unfinished,
        review_state=STATES.get(data["review_state"], "未申请"),
        image_warning="当前只能显示已保存的图像复核记录。" if data.get("image_refresh_error") else "",
    )
