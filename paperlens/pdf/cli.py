"""Command-line interface; stage-two UI will call the same parse_paper function."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path

from .models import export_schema, load_bundle
from .parser import ParseConfig, ParseError, parse_paper


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="论文 PDF 解析与证据提取（阶段一）")
    commands = parser.add_subparsers(dest="command", required=True)
    extract = commands.add_parser("parse", help="提取完整 PDF 并生成核对预览")
    extract.add_argument("pdf", type=Path)
    extract.add_argument("--output-root", type=Path, default=Path.cwd())
    extract.add_argument("--paper-id")
    extract.add_argument("--document-id")
    extract.add_argument("--run-id")
    extract.add_argument("--dpi", type=int, default=120)
    extract.add_argument("--table-strategy", choices=["auto", "lines", "text"], default="auto")
    extract.add_argument("--regions", type=Path, help="人工指定的表格或图片区域 JSON")
    extract.add_argument("--source-url")
    inspect = commands.add_parser("inspect", help="校验并显示已保存数据的摘要")
    inspect.add_argument("bundle", type=Path)
    schema = commands.add_parser("schema", help="导出供其他模块使用的 JSON Schema")
    schema.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "schema":
            export_schema(args.output)
            print(json.dumps({"schema": str(args.output)}, ensure_ascii=False))
            return 0
        if args.command == "inspect":
            bundle = load_bundle(args.bundle)
            bundle_path = args.bundle
        else:
            # Vendor notices must not corrupt the machine-readable JSON on stdout.
            with contextlib.redirect_stdout(sys.stderr):
                bundle = parse_paper(
                    args.pdf,
                    output_root=args.output_root,
                    paper_id=args.paper_id,
                    document_id=args.document_id,
                    run_id=args.run_id,
                    config=ParseConfig(dpi=args.dpi, table_strategy=args.table_strategy),
                    regions_path=args.regions,
                    source_url=args.source_url,
                )
            bundle_path = args.output_root.resolve() / "runs" / bundle.run_id / "bundle.json"
        print(
            json.dumps(
                {
                    "run_id": bundle.run_id,
                    "status": bundle.extraction_status,
                    "pages": bundle.page_count,
                    "text_blocks": len(bundle.texts),
                    "tables": len(bundle.tables),
                    "images": len(bundle.images),
                    "evidence": len(bundle.evidence),
                    "issues": len(bundle.issues),
                    "confirmed": bundle.confirmed,
                    "bundle": str(bundle_path),
                    "preview": str(bundle_path.with_name("preview.html")),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        # Partial extraction is persisted, but not indistinguishable from a complete run.
        return 0 if bundle.extraction_status == "ok" else 1
    except (ParseError, ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc), "status": "failed"}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
