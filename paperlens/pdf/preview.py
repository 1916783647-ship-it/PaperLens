"""Static, offline inspection output for stage one (not the stage-two upload UI)."""

from __future__ import annotations

import html
import os
from pathlib import Path
from urllib.parse import quote

from .models import PaperBundle


def build_preview(bundle: PaperBundle, root: Path, output: Path) -> None:
    def escape(text):
        return html.escape(str(text), quote=True)

    def asset_link(asset):
        return quote(Path(os.path.relpath(root / asset, output.parent)).as_posix(), safe="/")

    cards = []
    for page in bundle.pages:
        figures = [i for i in bundle.images if i.page == page.page]
        tables = [t for t in bundle.tables if t.page == page.page]
        overlays = []
        for item in [*tables, *figures]:
            if item.bbox is None:
                continue
            a, b, c, d = item.bbox
            color = "#117265" if hasattr(item, "table_id") else "#995513"
            overlays.append(
                f'<rect x="{a * 1000}" y="{b * 1000}" width="{(c - a) * 1000}" '
                f'height="{(d - b) * 1000}" fill="none" stroke="{color}" stroke-width="2"/>'
            )
        preview = (
            f'<div class="paper"><img src="{asset_link(page.preview_path)}" alt="第{page.page}页">'
            f'<svg viewBox="0 0 1000 1000" preserveAspectRatio="none" aria-hidden="true">'
            f"{''.join(overlays)}</svg></div>"
            if page.preview_path
            else '<p class="warning">本页预览生成失败，请查看问题记录。</p>'
        )
        text_html = []
        for text in bundle.texts:
            if text.page != page.page:
                continue
            content = (
                f'<img class="text-region" src="{asset_link(text.render_path)}" '
                f'alt="公式及段落原文"><p class="muted">按原文显示，公式纯文本需核对。</p>'
                if text.render_path
                else f"<pre>{escape(text.text)}</pre>"
            )
            text_html.append(
                f'<div class="block"><strong>{escape(text.block_id)}</strong> '
                f"<small>{escape(text.bbox)}</small>{content}</div>"
            )
        table_html = []
        for table in tables:
            rows = []
            for row in range(1, table.row_count + 1):
                cells = sorted((c for c in table.cells if c.row == row), key=lambda c: c.col)
                tag = "th" if row == 1 else "td"
                rows.append(
                    "<tr>"
                    + "".join(
                        f'<{tag} title="{escape(c.evidence_id)}">{escape(c.text)}</{tag}>' for c in cells
                    )
                    + "</tr>"
                )
            table_html.append(
                f"<h4>{escape(table.table_id)}</h4><p>{escape(table.caption or '图注待补充')}</p>"
                f'<p class="muted">{escape(table.extraction_method)} · 行列和标题需人工确认</p>'
                f'<div class="table-scroll"><table>{"".join(rows)}</table></div>'
            )
        images_html = "".join(
            f'<figure><a href="{asset_link(i.asset_path)}"><img src="{asset_link(i.asset_path)}" '
            f'alt="{escape(i.image_id)}" loading="lazy"></a><figcaption>'
            f"{escape(i.image_id)} · {escape(i.image_kind)}<br>"
            f"{escape(i.caption or '图注待补充')}</figcaption></figure>"
            for i in figures
        )
        cards.append(
            f'<section id="page-{page.page}"><h2>第 {page.page} 页 '
            f'<small>原文页码 {escape(page.page_label)}</small></h2><div class="columns">'
            f'{preview}<div class="extracted"><details><summary>正文（'
            f"{sum(t.page == page.page for t in bundle.texts)} 块）</summary>{''.join(text_html)}</details>"
            f"<h3>表格</h3>{''.join(table_html) or '<p>本页没有提取到表格。</p>'}"
            f"<h3>图片与候选区域</h3>{images_html or '<p>本页没有提取到图片。</p>'}"
            "</div></div></section>"
        )
    issues = "".join(
        f"<li>{escape(i.code)} · 页 {i.page or '—'} · {escape(i.message)}</li>" for i in bundle.issues
    )
    navigation = " ".join(f'<a href="#page-{p.page}">{p.page}</a>' for p in bundle.pages)
    document = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PDF 提取核对 · {escape(bundle.source_filename)}</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f4f6f8;color:#1f2933;font:15px/1.6 system-ui,"Microsoft YaHei",sans-serif}}
header,main{{max-width:1500px;margin:auto;padding:24px}}h1{{margin:0 0 8px;font-size:26px}}h2{{font-size:22px}}h3{{margin-top:22px}}h4{{margin-bottom:4px}}small,.muted{{color:#52616b;font-size:12px}}
.notice{{background:#fff6dd;padding:12px 16px;border-radius:6px}}section{{background:white;padding:20px;margin-bottom:24px;border:1px solid #dce2e7;border-radius:8px;scroll-margin-top:12px}}
.columns{{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:24px;align-items:start}}.paper{{position:relative}}.paper img{{display:block;width:100%}}.paper svg{{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}}
.extracted{{min-width:0}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.65 system-ui}}.block{{border-bottom:1px solid #ddd;padding:10px 0}}summary{{cursor:pointer;font-weight:600}}table{{border-collapse:collapse;width:100%;font-size:13px}}td,th{{border:1px solid #d3dbe1;padding:6px;white-space:pre-wrap}}th{{background:#edf2f6}}.table-scroll{{overflow:auto}}figure{{margin:16px 0}}figure img{{max-width:100%;max-height:420px;border:1px solid #ddd}}figcaption{{font-size:12px;color:#52616b}}nav a{{display:inline-block;padding:3px 10px;margin:2px;border:1px solid #cad5df;text-decoration:none;border-radius:4px;color:#145c73}}a{{color:#145c73}}.warning{{color:#9b3227}}@media(max-width:900px){{.columns{{grid-template-columns:1fr}}}}@media print{{section{{break-before:page}}}}
.text-region{{display:block;width:100%;height:auto;margin-top:8px}}
</style></head><body><header><h1>PDF 提取核对</h1>
<p>{escape(bundle.source_filename)} · {bundle.page_count} 页 · 正文 {len(bundle.texts)} 块 ·
表格 {len(bundle.tables)} 个 · 图片／区域 {len(bundle.images)} 个</p>
<p class="notice">此页面仅用于核对解析结果，尚未进行异常检测。自动提取的行列、图注及图片边界均需复核；绿色框为表格，棕色框为图片区域。</p>
<p>状态：{escape(bundle.extraction_status)} · 人工确认：未完成 · <a href="bundle.json">查看结构化数据</a></p>
<details><summary>问题与待确认记录（{len(bundle.issues)} 项）</summary><ul>{issues or "<li>未记录运行问题；仍需人工核对提取质量。</li>"}</ul></details>
<nav>{navigation}</nav></header><main>{"".join(cards)}</main></body></html>"""
    output.write_text(document, encoding="utf-8")
