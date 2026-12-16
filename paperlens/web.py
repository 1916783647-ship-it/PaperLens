"""Loopback-only HTTP adapter for the local paper preparation workspace."""

from __future__ import annotations

import argparse
import asyncio
import secrets
import tempfile
import uuid
from concurrent.futures import ProcessPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from paperlens.store import now

from .pdf.parser import IMAGE_PARSER_VERSION, TEXT_PARSER_VERSION, ParseError
from .pdf.workspace import (
    DeleteRequest,
    RevisionConflict,
    RevisionRequest,
    TextRefreshRequest,
    Workspace,
    WorkspaceError,
    delete_run,
    parse_uploaded,
    refresh_images_revision,
    refresh_text_revision,
    restore_run,
    save_revision,
)

STATIC = Path(__file__).with_name("static")
MAX_UPLOAD = 100 * 1024 * 1024


def create_app(root: Path | str = ".", *, binder=None):
    workspace = Workspace(root)
    token = secrets.token_urlsafe(32)

    @asynccontextmanager
    async def lifespan(app):
        # MuPDF is not thread-safe. All PDF operations use one dedicated process.
        app.state.worker = ProcessPoolExecutor(max_workers=1)
        yield
        app.state.analysis_service.pool.shutdown(wait=True)
        app.state.worker.shutdown(wait=True, cancel_futures=True)

    app = FastAPI(title="论文核对工作台", lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def local_only(request, call_next):
        if request.url.hostname not in {"127.0.0.1", "localhost", "::1", "testserver"}:
            return JSONResponse({"detail": "仅允许本机访问"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "不接受跨站请求"}, status_code=403)
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "不接受跨站请求"}, status_code=403)
        if request.method not in {"GET", "HEAD"} and not secrets.compare_digest(
            request.headers.get("x-workspace-token", ""), token
        ):
            return JSONResponse({"detail": "页面会话已失效，请刷新重试"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'"
        )
        return response

    @app.exception_handler(WorkspaceError)
    async def workspace_error(request, exc):
        return JSONResponse(
            {"detail": str(exc)}, status_code=409 if isinstance(exc, RevisionConflict) else 400
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        messages = [f"{'.'.join(str(x) for x in e['loc'][1:])}: {e['msg']}" for e in exc.errors()]
        return JSONResponse({"detail": "；".join(messages)}, status_code=422)

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/config")
    async def config():
        return {
            "token": token,
            "max_upload_mb": 100,
            "text_parser_version": TEXT_PARSER_VERSION,
            "image_parser_version": IMAGE_PARSER_VERSION,
        }

    @app.get("/api/runs")
    async def runs():
        return workspace.list_runs()

    @app.get("/api/deleted-runs")
    async def deleted_runs():
        return workspace.list_runs(deleted=True)

    @app.delete("/api/runs/{run_id}")
    async def remove_run(run_id: str, request: DeleteRequest):
        try:
            await asyncio.get_running_loop().run_in_executor(
                app.state.worker, delete_run, str(workspace.root), run_id, request.base_revision
            )
        except FileNotFoundError:
            raise HTTPException(404, "论文不存在或已删除") from None
        return {"deleted": True}

    @app.post("/api/runs/{run_id}/restore")
    async def restore(run_id: str):
        try:
            await asyncio.get_running_loop().run_in_executor(
                app.state.worker, restore_run, str(workspace.root), run_id
            )
        except FileNotFoundError:
            raise HTTPException(404, "论文不存在") from None
        return {"restored": True}

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: str):
        try:
            return {"bundle": workspace.load(run_id), "history": workspace.history(run_id)}
        except FileNotFoundError:
            raise HTTPException(404, "任务不存在") from None

    @app.post("/api/parse")
    async def parse(request: Request, filename: str = "paper.pdf"):
        if request.headers.get("content-type", "").split(";")[0] != "application/pdf":
            raise HTTPException(415, "请选择 PDF 文件")
        filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
        if not filename.lower().endswith(".pdf") or len(filename) > 240:
            raise HTTPException(400, "请选择有效的 PDF 文件名")
        temporary_root = workspace.root / "tmp" / "uploads"
        temporary_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temporary_root) as directory:
            source = Path(directory) / "upload.pdf"
            total = 0
            with source.open("wb") as stream:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > MAX_UPLOAD:
                        raise HTTPException(413, "文件超过 100 MB 限制")
                    stream.write(chunk)
            if not total:
                raise HTTPException(400, "文件为空")
            upload_id = uuid.uuid4().hex
            store = app.state.analysis_service.store
            record = dict(upload_id=upload_id, filename=filename, uploaded_at=now(), state="uploaded")
            store.put("papers", "preparations", upload_id, record)
            record.update(state="parsing", parsing_at=now())
            store.put("papers", "preparations", upload_id, record)
            try:
                result = await asyncio.get_running_loop().run_in_executor(
                    app.state.worker, parse_uploaded, str(workspace.root), str(source), filename
                )
            except Exception as exc:
                record.update(state="failed", error=type(exc).__name__, finished=now())
                store.put("papers", "preparations", upload_id, record)
                if isinstance(exc, ParseError):
                    raise HTTPException(400, f"无法解析 PDF：{exc}") from None
                raise
            record.update(
                state="ready",
                run_id=result["run_id"],
                revision=result["bundle_revision"],
                finished=now(),
            )
            store.put("papers", "preparations", upload_id, record)
        return {"bundle": result, "history": []}

    @app.post("/api/runs/{run_id}/revisions")
    async def revise(run_id: str, request: RevisionRequest):
        # Existence and identifiers are checked before sending work to the child.
        try:
            workspace.load(run_id)
        except FileNotFoundError:
            raise HTTPException(404, "任务不存在") from None
        bundle = await asyncio.get_running_loop().run_in_executor(
            app.state.worker, save_revision, str(workspace.root), run_id, request.model_dump()
        )
        return {"bundle": bundle, "history": workspace.history(run_id)}

    @app.get("/api/runs/{run_id}/export")
    async def export(run_id: str):
        try:
            bundle = workspace.load(run_id)
        except FileNotFoundError:
            raise HTTPException(404, "任务不存在") from None
        return JSONResponse(
            bundle.model_dump(mode="json"),
            headers={
                "Content-Disposition": f'attachment; filename="{run_id}-r{bundle.bundle_revision}.json"'
            },
        )

    @app.post("/api/runs/{run_id}/refresh-text")
    async def refresh_text(run_id: str, request: TextRefreshRequest):
        try:
            workspace.load(run_id)
        except FileNotFoundError:
            raise HTTPException(404, "任务不存在") from None
        bundle = await asyncio.get_running_loop().run_in_executor(
            app.state.worker, refresh_text_revision, str(workspace.root), run_id, request.model_dump()
        )
        return {"bundle": bundle, "history": workspace.history(run_id)}

    @app.get("/api/runs/{run_id}/asset")
    async def asset(run_id: str, path: str):
        try:
            bundle = workspace.load(run_id)
        except FileNotFoundError:
            raise HTTPException(404, "任务不存在") from None
        allowed = {bundle.source_path}
        allowed.update(p.preview_path for p in bundle.pages if p.preview_path)
        allowed.update(i.asset_path for i in bundle.images)
        allowed.update(i.source_asset_path for i in bundle.images if i.source_asset_path)
        allowed.update(t.render_path for t in bundle.texts if t.render_path)
        allowed.update(t.render_path for t in bundle.tables if t.render_path)
        if path not in allowed:
            raise HTTPException(404, "文件未登记在此任务中")
        try:
            file = workspace.asset(run_id, path)
        except WorkspaceError:
            raise HTTPException(404, "文件不存在") from None
        return FileResponse(file)

    @app.post("/api/runs/{run_id}/refresh-images")
    async def refresh_images(run_id: str, request: TextRefreshRequest):
        try:
            workspace.load(run_id)
        except FileNotFoundError:
            raise HTTPException(404, "任务不存在") from None
        bundle = await asyncio.get_running_loop().run_in_executor(
            app.state.worker, refresh_images_revision, str(workspace.root), run_id, request.model_dump()
        )
        return {"bundle": bundle, "history": workspace.history(run_id)}

    from paperlens.api import install

    install(app, workspace, binder)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def main():
    import os

    import uvicorn

    from paperlens.gateway import GatewayError
    from start_paperlens import prepare_env

    parser = argparse.ArgumentParser(description="启动本地论文核对工作台")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--agents-file", type=Path)
    args = parser.parse_args()
    try:
        os.environ.update(prepare_env(args.root.resolve(), args.env_file, args.agents_file))
    except (OSError, ValueError, GatewayError) as exc:
        parser.exit(2, f"无法加载 PaperLens 本机配置：{exc}\n")
    print(f"论文核对工作台：http://127.0.0.1:{args.port}", flush=True)
    uvicorn.run(create_app(args.root), host="127.0.0.1", port=args.port, workers=1)


if __name__ == "__main__":
    main()
