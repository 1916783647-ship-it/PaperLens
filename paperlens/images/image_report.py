"""Self-contained HTML report of measured matches and saved human decisions."""

import base64
from collections import Counter
from datetime import datetime, timedelta, timezone
from html import escape

import pymupdf

from paperlens.pdf.workspace import WorkspaceError

DECISIONS = {"reasonable_reuse": "确认合理复用", "retain_concern": "保留疑点", "uncertain": "暂无法判断"}
RULE_STATUSES = {
    "explained_reuse": "已说明复用",
    "review_required": "建议复核",
    "insufficient": "证据不足",
}


def image_report(workspace, bundle, result):
    embedded_count = 0
    counts = Counter(
        match["human_review"]["decision"] if match["human_review"] else "pending"
        for match in result["matches"]
    )
    parts = [
        "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width, initial-scale=1'>",
        "<title>PaperLens 图像复核报告</title><style>"
        "body{font:16px/1.7 system-ui,sans-serif;color:#233b34;background:#fafbf8;"
        "max-width:1100px;margin:32px auto;padding:0 24px}"
        "section{border:1px solid #ccd8ce;border-radius:12px;padding:24px;margin:24px 0}"
        ".pair{display:flex;gap:24px;flex-wrap:wrap}.side{flex:1;min-width:240px}"
        ".visual{position:relative;width:fit-content;max-width:100%}"
        "img{display:block;max-width:100%;max-height:400px}"
        ".box{position:absolute;border:3px solid #b35225;box-sizing:border-box}"
        "p,blockquote{white-space:pre-wrap;overflow-wrap:anywhere}"
        "blockquote{margin:10px 0;border-left:3px solid #769c82;padding-left:14px}"
        "small{color:#53695f}@media print{section{break-inside:avoid}}"
        "</style><h1>PaperLens 图像复核报告</h1>",
        f"<p>论文文件 {escape(bundle.source_filename or bundle.run_id)}<br>"
        f"任务 {escape(bundle.run_id)} · 已保存版本 {bundle.bundle_revision}</p>",
        f"<p>匹配共 {len(result['matches'])} 对 · 确认合理复用 {counts['reasonable_reuse']} 对 · "
        f"保留疑点 {counts['retain_concern']} 对 · 暂无法判断 {counts['uncertain']} 对 · "
        f"待人工复核 {counts['pending']} 对</p>",
        f"<p>检测模式：{'扩展检查（含基础检查）' if result.get('advanced') else '基础检查'}。"
        f"已检查 {result['checked_images']} 处图像（读取 {result.get('checked_image_records', result['checked_images'])} 条图片记录）。"
        f"未完成检查记录 {len(result['skipped'])} 条（包括未核对、读取失败或扩展限制，详见下方原因）。</p>",
        "<p>基础范围为完整像素一致、无损裁剪和等比例缩放、压缩或直角旋转后的整图近似匹配。"
        + (
            "扩展范围还包括变换后的局部对应、单张图内部复制及有参考图的对齐差异；纹理不足或数量限制可能导致部分项目未完成。"
            if result.get("advanced")
            else "本报告未启用扩展检查。"
        )
        + "未发现候选不代表论文无异常；未完成项目不计为检查通过。"
        "文字提示依据有限图注规则生成，人工意见以保存记录为准。</p>",
    ]
    dedup = result.get("deduplication", {})
    if dedup.get("merged_records"):
        parts.append(
            f"<p>同位置图片记录合并：{result['checked_image_records']} 条记录对应 "
            f"{result['checked_images']} 处图像；不同位置的重复使用仍保留。</p>"
        )
    budget = result.get("model_budget")
    if budget:
        if budget.get("error"):
            parts.append(f"<p>{escape(budget['error'])}</p>")
        else:
            parts.append(
                f"<p>本论文任务模型调用：{budget['used']} / {budget['limit']} 次，"
                f"剩余 {budget['remaining']} 次；已知 Token {budget['known_tokens']}，"
                f"{budget['unknown_usage_requests']} 次用量未知。失败和超时计入，"
                "缓存不计入；此处不是账单。</p>"
            )
    for index, match in enumerate(result["matches"], 1):
        title = {
            "exact_crop_pixels": "裁剪区域像素一致",
            "exact_rgb_pixels": "完整像素一致",
            "normalized_whole_image": "整图高度相似",
            "rotated_whole_image": "旋转后整图高度相似",
            "transformed_region": "变换后的区域对应",
            "internal_copy": "单张图内部重复区域",
            "reference_difference": "参考图对齐后的局部差异",
        }[match["method"]]
        parts.append(f"<section><h2>匹配 {index} · {title}</h2>")
        if "mean_pixel_error" in match.get("measurements", {}):
            parts.append(
                f"<p>归一化像素相似度 {match['score'] * 100:.2f}% · "
                f"平均像素差 {match['measurements']['mean_pixel_error']}（0–255）</p>"
            )
            rotation = match["measurements"].get("right_rotation_clockwise")
            if rotation:
                parts.append(f"<p>将右图顺时针旋转 {rotation}° 后与左图对齐。图片按原始方向展示。</p>")
        if match.get("measurements", {}).get("inliers"):
            parts.append(f"<p>几何一致匹配点 {match['measurements']['inliers']} 个。</p>")
            metrics = match["measurements"]
            if "right_scale_to_left" in metrics:
                mirrored = "先水平翻转，" if metrics["right_mirrored_horizontally"] else ""
                parts.append(
                    f"<p>右图映射到左图：{mirrored}顺时针旋转约 "
                    f"{metrics['right_rotation_clockwise_degrees']}°，"
                    f"缩放系数 {metrics['right_scale_to_left']}。</p>"
                )
        if match["method"] == "reference_difference":
            parts.append("<p>左图红框标出与右图对齐后的差异线索，需结合原始数据核对修改原因。</p>")
        parts.append("<div class='pair'>")
        for side_index, (image, region) in enumerate(zip(match["images"], match["regions"])):
            parts.append("<div class='side'>")
            try:
                path = workspace.asset(bundle.run_id, image["source_asset_path"] or image["asset_path"])
                pixmap = pymupdf.Pixmap(str(path))
                if pixmap.colorspace and pixmap.colorspace.n > 3:
                    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
                png = base64.b64encode(pixmap.tobytes("png")).decode("ascii")
                embedded_count += 1
                x, y, right, bottom = region
                parts.append(
                    f"<div class='visual'><img alt='匹配图片' src='data:image/png;base64,{png}'>"
                    f"<div class='box' style='left:{x * 100}%;top:{y * 100}%;"
                    f"width:{(right - x) * 100}%;height:{(bottom - y) * 100}%'></div>"
                )
                if side_index == 0:
                    for a, b, c, d in match.get("measurements", {}).get(
                        "aligned_difference_regions_left", []
                    ):
                        parts.append(
                            f"<div class='box' style='border-color:red;left:{a * 100}%;"
                            f"top:{b * 100}%;width:{(c - a) * 100}%;height:{(d - b) * 100}%'></div>"
                        )
                parts.append("</div>")
            except (WorkspaceError, RuntimeError, ValueError, OSError):
                parts.append("<p>图片文件无法读取，请回到工作台核对。</p>")
            parts.append(
                f"<p>第 {image['page']} 页 · {escape(image['image_id'])}<br>"
                f"原文范围 {escape(str(image['bbox']))}</p>"
                f"<blockquote>{escape(image['caption'] or '暂无图注')}</blockquote></div>"
            )
        review = match["review"]
        parts.append(
            f"</div><h3>图注规则提示 · {RULE_STATUSES[review['status']]}</h3>"
            f"<p>{escape(review['reason'])}</p><h3>人工复核意见</h3>"
        )
        model = match.get("model_review")
        if model:
            from .image_model_review import LABELS

            advice = model["advice"]
            parts.append(
                "<h3>模型辅助意见（需人工复核）</h3>"
                f"<p>{escape(model['model'])} · {escape(model['saved_at'])}</p>"
                f"<p>{LABELS[advice['status']]} · {escape(advice['reason'])}</p>"
            )
            for text in advice["observations"]:
                parts.append(f"<p>观察：{escape(text)}</p>")
            for quote in advice["caption_quotes"]:
                parts.append(f"<p>图 {quote['side']} 图注引用：{escape(quote['quote'])}</p>")
            for text in advice["limitations"]:
                parts.append(f"<p>局限与建议：{escape(text)}</p>")
            parts.append(f"<p>{escape(model['warning'])}</p>")
            if isinstance(model.get("sources", {}).get("sheet_layout"), list):
                parts.append("<p>本次模型输入为整图与局部放大的证据对照图；放大不能增加原始细节。</p>")
                for sheet in model["sources"]["sheet_layout"]:
                    if sheet["omitted_details"]:
                        parts.append(
                            f"<p>图 {sheet['side']} 另有 {sheet['omitted_details']} "
                            "处局部未放大，不代表已检查。</p>"
                        )
        followup = match.get("model_context_review")
        if followup:
            advice = followup["advice"]
            parts.append(
                "<h3>正文补查意见（与初次意见分别保存）</h3>"
                f"<p>{escape(followup['model'])} · {escape(followup['saved_at'])}</p>"
                f"<p>{LABELS[advice['status']]} · {escape(advice['reason'])}</p>"
            )
            for citation in followup.get("text_citations", []):
                parts.append(
                    f"<blockquote>{escape(citation['quote'])}</blockquote>"
                    f"<p>正文第 {citation['page']} 页 · {escape(citation['block_id'])} · "
                    f"原文范围 {escape(str(citation['bbox']))}</p>"
                )
            for limitation in advice["limitations"]:
                parts.append(f"<p>局限与建议：{escape(limitation)}</p>")
            parts.append(f"<p>{escape(followup['warning'])}</p>")
        elif match.get("context_followup_attempted"):
            parts.append("<p>已使用一次正文补查机会，未保存当前有效补查意见；初次意见保留。</p>")
        if match.get("previous_model_reviews"):
            parts.append("<details><summary>旧证据或合并前的模型意见，仅供参考</summary>")
            for old in match["previous_model_reviews"]:
                parts.append(
                    f"<p>{escape(old['model'])} · {escape(old['saved_at'])} · "
                    f"{escape(old['advice']['reason'])}（不作为当前证据结论）</p>"
                )
            parts.append("</details>")
        human = match["human_review"]
        if human:
            saved_at = (
                datetime.fromisoformat(human["saved_at"])
                .astimezone(timezone(timedelta(hours=8)))
                .strftime("%Y-%m-%d %H:%M:%S（北京时间）")
            )
            parts.append(
                f"<p>{DECISIONS[human['decision']]} · {escape(human['actor'])}<br>"
                f"保存时间 {saved_at}</p><blockquote>"
                f"{escape(human['reason'])}</blockquote>"
            )
        else:
            parts.append("<p>当前版本尚未保存人工复核意见。</p>")
        if match["previous_reviews"]:
            parts.append("<p>此前版本有复核意见，请在工作台或 JSON 导出中查看历史证据。</p>")
        parts.append("</section>")
    if result["skipped"]:
        parts.append("<h2>未完成检查的图片</h2>")
        for item in result["skipped"]:
            parts.append(f"<p>{escape(item['image_id'])} · {escape(item['reason'])}</p>")
    parts.append(
        f"<small>本报告嵌入 {embedded_count} 张候选证据图片，可离线打开。"
        "未完成检查记录仅列出编号和原因，不包含其图片。页码和范围用于对照原 PDF。</small></html>"
    )
    return "".join(parts)
