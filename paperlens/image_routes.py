import base64

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from paperlens.images.image_annotations import ImageReviewRequest, save_image_review
from paperlens.images.image_batches import ResumeBatch, StartBatch, control_batch, get_batch, start_batch
from paperlens.images.image_checks import detect_duplicate_images
from paperlens.images.image_context import related_text
from paperlens.images.image_context_review import ContextReviewRequest, review_with_context
from paperlens.images.image_evidence import candidate_evidence
from paperlens.images.image_findings import image_findings
from paperlens.images.image_model_review import CandidateRequest, CandidateSelection, review_candidate
from paperlens.images.image_report import image_report
from paperlens.images.item_review import ImageWorkspace as Workspace
from paperlens.images.model_budget import budget_view
from paperlens.images.model_gateway import ModelError
from paperlens.pdf.workspace import DeleteRequest, RevisionConflict, WorkspaceError


class ImageCheckRequest(DeleteRequest):
    advanced: bool = False


def install(app, root):
    workspace = Workspace(root)

    @app.exception_handler(WorkspaceError)
    async def image_error(request, exc):
        return JSONResponse(
            {"detail": str(exc)}, status_code=409 if isinstance(exc, RevisionConflict) else 400
        )

    @app.exception_handler(ModelError)
    async def model_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.post("/api/runs/{run_id}/image-checks")
    def image_checks(run_id: str, request: ImageCheckRequest):
        try:
            bundle = workspace.load(run_id)
        except FileNotFoundError:
            raise HTTPException(404, "任务不存在") from None
        if bundle.bundle_revision != request.base_revision:
            raise RevisionConflict("数据版本已更新，请重新打开论文后检查")
        return detect_duplicate_images(workspace, bundle, advanced=request.advanced)

    @app.post("/api/runs/{run_id}/image-model-reviews")
    def model_review(run_id: str, request: CandidateRequest):
        result = image_checks(
            run_id, ImageCheckRequest(base_revision=request.base_revision, advanced=request.advanced)
        )
        return review_candidate(workspace, result, request)

    @app.post("/api/runs/{run_id}/image-findings")
    def export_image_findings(run_id: str, request: ImageCheckRequest):
        return image_findings(image_checks(run_id, request))

    @app.post("/api/runs/{run_id}/image-context")
    def image_context(run_id: str, request: CandidateSelection):
        result = image_checks(
            run_id, ImageCheckRequest(base_revision=request.base_revision, advanced=request.advanced)
        )
        match = next((m for m in result["matches"] if m["match_id"] == request.match_id), None)
        if match is None:
            raise WorkspaceError("候选不存在，请重新检查。")
        bundle = workspace.load(run_id)
        if bundle.bundle_revision != request.base_revision:
            raise RevisionConflict("正文版本已变化，请重新打开论文。")
        return related_text(bundle, match)

    @app.post("/api/runs/{run_id}/image-batches")
    def image_batch_start(run_id: str, request: StartBatch):
        return start_batch(workspace, run_id, request)

    @app.get("/api/runs/{run_id}/image-batches/latest")
    def image_batch_latest(run_id: str):
        return get_batch(workspace, run_id)

    @app.post("/api/runs/{run_id}/image-batches/{job_id}/pause")
    def image_batch_pause(run_id: str, job_id: str):
        return control_batch(workspace, run_id, job_id)

    @app.post("/api/runs/{run_id}/image-batches/{job_id}/resume")
    def image_batch_resume(run_id: str, job_id: str, request: ResumeBatch):
        return control_batch(workspace, run_id, job_id, resume=True, consent=request.consent)

    @app.post("/api/runs/{run_id}/image-context-reviews")
    def image_context_review(run_id: str, request: ContextReviewRequest):
        result = image_checks(
            run_id, ImageCheckRequest(base_revision=request.base_revision, advanced=request.advanced)
        )
        return review_with_context(workspace, result, request)

    @app.get("/api/runs/{run_id}/model-budget")
    def model_budget(run_id: str):
        try:
            workspace.load(run_id)
        except FileNotFoundError:
            raise HTTPException(404, "任务不存在") from None
        return budget_view(workspace, run_id)

    @app.post("/api/runs/{run_id}/image-model-preview")
    def model_preview(run_id: str, request: CandidateSelection):
        result = image_checks(
            run_id, ImageCheckRequest(base_revision=request.base_revision, advanced=request.advanced)
        )
        match = next((m for m in result["matches"] if m["match_id"] == request.match_id), None)
        if match is None:
            raise WorkspaceError("候选不存在，请重新检查。")
        sheets, layout = candidate_evidence(workspace, run_id, match)
        return {
            "sheets": [base64.b64encode(sheet).decode("ascii") for sheet in sheets],
            "layout": layout,
            "note": "仅在本机生成预览，未调用模型、不占调用预算。",
        }

    @app.post("/api/runs/{run_id}/image-reviews")
    def image_review(run_id: str, request: ImageReviewRequest):
        result = image_checks(
            run_id, ImageCheckRequest(base_revision=request.base_revision, advanced=request.advanced)
        )
        return save_image_review(workspace, request, result)

    @app.post("/api/runs/{run_id}/image-report")
    def export_image_report(run_id: str, request: ImageCheckRequest):
        result = image_checks(run_id, request)
        bundle = workspace.load(run_id)
        if bundle.bundle_revision != request.base_revision:
            raise RevisionConflict("论文版本已变化，请重新检查后导出")
        return {
            "html": image_report(workspace, bundle, result),
            "filename": f"{run_id}-r{bundle.bundle_revision}-image-report.html",
        }
