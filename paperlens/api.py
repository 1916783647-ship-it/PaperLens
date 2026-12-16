"""Routes on the existing loopback-only application. Existing write-token checks apply."""

import json
import os
from pathlib import Path
from typing import Annotated

from fastapi import HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from paperlens.gateway.models import sensitive_data

from .branches import FrozenImages
from .image_routes import install as install_images
from .reader import reader
from .service import Service
from .transport import bind, settings


class Start(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    base_revision: Annotated[int, Field(ge=1)]
    numeric: bool = True
    image: bool = True
    advanced: bool = True


class Select(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    finding_ids: list[str]


def install(app, workspace, binder=None):
    install_images(app, workspace.root)
    price_path = os.environ.get("PAPERLENS_TARIFFS")
    prices = json.loads(Path(price_path).read_bytes()) if price_path else {}
    if not isinstance(prices, dict) or sensitive_data(prices):
        raise ValueError("Invalid local tariff configuration")
    for models in prices.values():
        if not isinstance(models, dict) or any(
            not isinstance(v, dict) or set(v) - {"input", "output", "cached_input", "currency"}
            for v in models.values()
        ):
            raise ValueError("Invalid per-model tariff")
    s = Service(workspace, settings(os.environ.get("PAPERLENS_TEXT_CONFIG")), binder or bind, prices)
    app.state.analysis_service = s

    def checked(func, *args):
        try:
            return func(*args)
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.post("/api/runs/{run_id}/analysis", status_code=202)
    def start(run_id: str, params: Start):
        return checked(
            s.start, run_id, params.base_revision, params.numeric, params.image, params.advanced
        )

    @app.get("/api/preparations")
    def preparations():
        return list(s.store.rows("papers", "preparations").values())

    @app.get("/api/runs/{run_id}/analyses")
    def list_analyses(run_id: str):
        checked(workspace.load, run_id)
        return [
            s.status(k)
            for k, v in s.store.rows("papers", "analyses").items()
            if v["snapshot"]["run_id"] == run_id
        ]

    @app.get("/api/analyses/{aid}")
    def status(aid: str):
        return checked(s.status, aid)

    @app.post("/api/analyses/{aid}/resume", status_code=202)
    def resume(aid: str):
        checked(s.resume, aid)
        return s.status(aid)

    @app.get("/api/analyses/{aid}/findings")
    def findings(aid: str):
        return checked(s.report, aid)["findings"]

    @app.post("/api/analyses/{aid}/review", status_code=202)
    def select(aid: str, params: Select):
        checked(s.request_reviews, aid, params.finding_ids)
        return s.reviews(aid)

    @app.get("/api/analyses/{aid}/review")
    def reviews(aid: str):
        return checked(s.reviews, aid)

    @app.get("/api/analyses/{aid}/report")
    def report(aid: str):
        return checked(s.report, aid)

    @app.get("/api/analyses/{aid}/evidence/{key}")
    def evidence(aid: str, key: str):
        return checked(s.evidence, aid, key)

    @app.get("/api/analyses/{aid}/reader")
    def readable(aid: str):
        return checked(reader, checked(s.report, aid), checked(s.snap, aid).bundle)

    @app.get("/api/analyses/{aid}/picture/{image_id}")
    def picture(aid: str, image_id: str):
        snap = checked(s.snap, aid)
        image = next((i for i in snap.bundle.get("images", []) if i["image_id"] == image_id), None)
        if not image:
            raise HTTPException(404, "未找到此修订的图片")
        path = image.get("source_asset_path") or image.get("asset_path")
        if not path:
            raise HTTPException(404, "没有已保存的图片预览")
        return FileResponse(checked(FrozenImages(workspace, snap).asset, snap.run_id, path))

    @app.get("/api/analyses/{aid}/original")
    def original(aid: str):
        return FileResponse(checked(s.snap, aid).pdf_path, media_type="application/pdf")

    @app.get("/api/analyses/{aid}/image-details")
    def image_details(aid: str):
        report = checked(s.report, aid)
        if report.get("image_refresh_error") or not report.get("image_run"):
            raise HTTPException(409, "此修订的图像复核材料暂不可用")
        return dict(
            report["image_run"],
            matches=[f["original"] for f in report["findings"] if f["modality"] == "image"],
        )
