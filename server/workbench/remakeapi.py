"""FastAPI routes for the independent 5-step Film Breakdown Remake mode ('拉片模式 · 对标改造')."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, StrictBool

from . import remake_catalog, remake_compare
from .errors import Rejected
from .remake import PUGGY_FIXED_ROLES, RemakeStore


class SegmentsBody(BaseModel):
    segments: list[dict[str, Any]]


class ArchiveBody(BaseModel):
    projectId: str
    ids: list[str]
    archived: StrictBool


class RedetectBody(BaseModel):
    threshold: float = 0.12


class AssetPatchBody(BaseModel):
    patch: dict[str, Any]


class AddRoleBody(BaseModel):
    name: str
    segments: list[str]
    actionNote: str = ""
    promptDesc: str = ""
    imagePath: str = ""


class ModelsPatchBody(BaseModel):
    models: dict[str, str]


class PromptUpdateBody(BaseModel):
    promptText: str


class FineCutBody(BaseModel):
    captionStyle: str = "brand"
    captions: list[dict[str, Any]] | None = None
    includeBrandOutro: bool | None = None
    autoCaptions: bool = False


class GenerateAssetBody(BaseModel):
    customPrompt: str = ""


class GenerateBatchBody(BaseModel):
    assetIds: list[str] | None = None


class H3PackageBody(BaseModel):
    segmentIds: list[str] | None = None


class BgmGenerateBody(BaseModel):
    channel: str = "default"
    prompt: str = ""
    exclude: str = ""
    resume: bool = False


class BgmPatchBody(BaseModel):
    patch: dict[str, Any]


class AssistantChatBody(BaseModel):
    message: str
    turnId: str = ""
    viewSource: bool = False
    imageId: str | None = None
    currentSegmentId: str | None = None


class SelectVersionBody(BaseModel):
    version: int


class ComparisonBody(SelectVersionBody):
    action: str
    promptText: str | None = None


class ReconcileAdaptationBody(BaseModel):
    apply: bool = False
    initialInstructions: str | None = None


def router(data_root: Path, wb: Any = None) -> APIRouter:
    store = RemakeStore(data_root, wb=wb)
    api = APIRouter(prefix="/api/remake", tags=["remake"])

    if wb is not None:
        remake_compare.recover(store)
        store.recover_inflight_media()

    def _guard(fn):
        try:
            return fn()
        except Rejected as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/sessions/{session_id}/assets/{asset_id}/caption")
    def caption_asset(session_id: str, asset_id: str):
        return _guard(lambda: store.caption_asset(session_id, asset_id))

    @api.get("/sessions")
    def list_sessions(projectId: str | None = None, page: int | None = None, pageSize: int = 20,
                      search: str = "", status: str = "all", sort: str = "newest"):
        if page is not None:
            return _guard(lambda: remake_catalog.page(store, projectId, page, pageSize, search, status, sort))
        return {"sessions": store.list_sessions(project_id=projectId), "fixedRoles": PUGGY_FIXED_ROLES}

    @api.post("/sessions/archive")
    def archive_sessions(body: ArchiveBody):
        return _guard(lambda: remake_catalog.set_archived(store, body.projectId, body.ids, body.archived))

    @api.post("/sessions")
    async def create_session(
        file: UploadFile = File(...),
        projectId: str = Form("puggy"),
        projectName: str = Form("PUGGY ROOM"),
        title: str = Form(""),
        initialInstructions: str = Form(""),
        modelsJson: str = Form("{}"),
    ):
        models = {}
        try:
            models = json.loads(modelsJson) if modelsJson else {}
        except Exception:
            models = {}
        # Stream upload in 1MB chunks (never buffer large videos fully in RAM)
        with tempfile.NamedTemporaryFile(delete=False, suffix=Path(file.filename or "source.mp4").suffix or ".mp4") as tmp:
            tmp_path = Path(tmp.name)
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                tmp.write(chunk)
        try:
            state = _guard(lambda: store.create_session(
                video_bytes_path=tmp_path,
                original_filename=file.filename or "source.mp4",
                project_id=projectId,
                project_name=projectName,
                title=title,
                initial_instructions=initialInstructions,
                models=models,
            ))
            return state
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    @api.get("/sessions/{session_id}")
    def get_session(session_id: str):
        return _guard(lambda: store.details(session_id))

    @api.get("/sessions/{session_id}/model-receipts")
    def model_receipts(session_id: str):
        from .remake_dispatch import receipts
        return _guard(lambda: receipts(store,session_id))

    @api.put("/sessions/{session_id}/models")
    def update_models(session_id: str, body: ModelsPatchBody):
        return _guard(lambda: store.update_models(session_id, body.models))

    @api.put("/sessions/{session_id}/segments")
    def update_segments(session_id: str, body: SegmentsBody):
        return _guard(lambda: store.update_segments(session_id, body.segments))

    @api.post("/sessions/{session_id}/segments/redetect")
    def redetect_segments(session_id: str, body: RedetectBody):
        return _guard(lambda: store.redetect_segments(session_id, body.threshold))

    @api.post("/sessions/{session_id}/segments/confirm")
    def confirm_segments(session_id: str, cancel_pending: bool = False):
        return _guard(lambda: store.confirm_segments_and_prepare_assets(session_id, cancel_pending=cancel_pending))

    @api.post("/sessions/{session_id}/adaptation/reconcile")
    def reconcile_adaptation(session_id: str, body: ReconcileAdaptationBody):
        return _guard(lambda: store.reconcile_adaptation_plan(
            session_id, apply=body.apply, initial_instructions=body.initialInstructions
        ))

    @api.patch("/sessions/{session_id}/assets/{asset_id}")
    def patch_asset(session_id: str, asset_id: str, body: AssetPatchBody):
        return _guard(lambda: store.update_asset(session_id, asset_id, body.patch))

    @api.get("/sessions/{session_id}/project-library")
    def project_library(session_id: str):
        state = _guard(lambda: store.load(session_id))
        return {"items": store.list_project_library(state.get("projectId", ""))}

    @api.post("/sessions/{session_id}/assets/generate-batch")
    def generate_batch_assets(session_id: str, body: GenerateBatchBody):
        return _guard(lambda: store.generate_batch_assets(session_id, asset_ids=body.assetIds))

    @api.post("/sessions/{session_id}/assets/{asset_id}/generate")
    def generate_asset(session_id: str, asset_id: str, body: GenerateAssetBody):
        return _guard(lambda: store.generate_asset_image(session_id, asset_id, custom_prompt=body.customPrompt))

    @api.post("/sessions/{session_id}/assets/add-role")
    def add_role(session_id: str, body: AddRoleBody):
        return _guard(lambda: store.add_extra_role(
            session_id,
            name=body.name,
            segments=body.segments,
            action_note=body.actionNote,
            prompt_desc=body.promptDesc,
            image_path=body.imagePath,
        ))

    @api.post("/sessions/{session_id}/prompts/build")
    def build_prompts(session_id: str):
        return _guard(lambda: store.build_prompts(session_id))

    @api.post("/sessions/{session_id}/prompts/strip-bgm")
    def strip_prompts_bgm(session_id: str):
        return _guard(lambda: store.strip_all_prompts_bgm(session_id))

    @api.post("/sessions/{session_id}/prompts/{segment_id}/regenerate")
    def regenerate_prompt(session_id: str, segment_id: str):
        return _guard(lambda: store.regenerate_segment_prompt(session_id, segment_id))

    @api.post("/sessions/{session_id}/bgm/generate")
    def generate_bgm(session_id: str, body: BgmGenerateBody | None = None):
        b = body or BgmGenerateBody()
        return _guard(lambda: store.generate_bgm(session_id, prompt=b.prompt, exclude=b.exclude, resume=b.resume, channel=b.channel))

    @api.patch("/sessions/{session_id}/bgm")
    def patch_bgm(session_id: str, body: BgmPatchBody):
        return _guard(lambda: store.update_bgm(session_id, body.patch))

    @api.put("/sessions/{session_id}/prompts/{segment_id}")
    def update_prompt(session_id: str, segment_id: str, body: PromptUpdateBody):
        return _guard(lambda: store.update_prompt(session_id, segment_id, body.promptText))

    @api.post("/sessions/{session_id}/assistant/chat")
    def assistant_chat(session_id: str, body: AssistantChatBody):
        return _guard(lambda: store.chat_with_assistant(
            session_id, body.message, current_segment_id=body.currentSegmentId,
            image_id=body.imageId, turn_id=body.turnId))

    @api.post("/sessions/{session_id}/assistant/image")
    def upload_comparison_image(session_id: str, file: UploadFile):
        return {"imageId": _guard(lambda: remake_compare.save_image(store, session_id, file.file))}

    @api.get("/sessions/{session_id}/assistant/image/{image_id}")
    def comparison_image(session_id: str, image_id: str):
        import re
        if not re.fullmatch(r"upload-[0-9a-f]{64}",image_id):
            raise HTTPException(404)
        path = _guard(lambda: store._dir(session_id))/"assistant_media"/(image_id+".png")
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(path,media_type="image/png")

    @api.get("/sessions/{session_id}/videos/{segment_id}/versions/{version}/prompt")
    def video_version_prompt(session_id: str, segment_id: str, version: int):
        state = _guard(lambda: store.load(session_id))
        if not any(seg["id"] == segment_id for seg in state["segments"]):
            raise HTTPException(404, detail="找不到该分段")
        snapshot = remake_compare.run_dir(store, session_id, segment_id, version) / "input.json"
        if not snapshot.is_file():
            raise HTTPException(404, detail="这一版没有保存生成用词")
        return {"promptText": remake_compare.read(snapshot)["prompt"]["promptText"]}

    @api.post("/sessions/{session_id}/videos/{segment_id}/comparison")
    def comparison_action(session_id: str, segment_id: str, body: ComparisonBody):
        return _guard(lambda: remake_compare.decide(store,session_id,segment_id,body.version,body.action,body.promptText))

    @api.post("/sessions/{session_id}/h3-package")
    def build_h3_package(session_id: str, body: H3PackageBody | None = None):
        seg_ids = body.segmentIds if body else None
        return _guard(lambda: store.export_h3_canvas_package(session_id, segment_ids=seg_ids))

    @api.get("/sessions/{session_id}/h3-package/download")
    def download_h3_package(session_id: str):
        state = _guard(lambda: store.load(session_id))
        pkg = state.get("h3Package") or {}
        p = Path(pkg.get("path") or "")
        if not p.is_file():
            state = _guard(lambda: store.export_h3_canvas_package(session_id))
            pkg = state.get("h3Package") or {}
            p = Path(pkg.get("path") or "")
        if not p.is_file():
            raise HTTPException(status_code=404, detail="H3 画布项目包不存在")
        return FileResponse(str(p), media_type="application/zip", filename=pkg.get("filename") or p.name)

    @api.post("/sessions/{session_id}/videos/generate-all")
    def generate_all_videos(session_id: str):
        return _guard(lambda: store.generate_all_videos(session_id))

    @api.post("/sessions/{session_id}/videos/{segment_id}/generate")
    def generate_video(session_id: str, segment_id: str):
        return _guard(lambda: store.generate_segment_video(session_id, segment_id))

    @api.post("/sessions/{session_id}/videos/{segment_id}/retry")
    def retry_video(session_id: str, segment_id: str, expected: str | None = None):
        return _guard(lambda: store.retry_segment_video(session_id, segment_id, expected=expected))

    @api.put("/sessions/{session_id}/videos/{segment_id}/select")
    def select_video_version(session_id: str, segment_id: str, body: SelectVersionBody):
        return _guard(lambda: store.select_segment_video_version(session_id, segment_id, body.version))

    @api.post("/sessions/{session_id}/finecut/auto-captions")
    def auto_captions(session_id: str):
        return _guard(lambda: store.generate_auto_captions(session_id))

    @api.post("/sessions/{session_id}/finecut/render")
    def render_finecut(session_id: str, body: FineCutBody):
        return _guard(lambda: store.render_final_cut(
            session_id,
            caption_style=body.captionStyle,
            captions=body.captions,
            include_brand_outro=body.includeBrandOutro,
            auto_captions=body.autoCaptions,
        ))

    @api.post("/sessions/{session_id}/publish-copy/regenerate")
    def regenerate_publish_copy(session_id: str):
        return _guard(lambda: store.regenerate_publish_copy(session_id))

    @api.get("/sessions/{session_id}/media/{kind}")
    def serve_media(session_id: str, kind: str, segmentId: str | None = None, assetId: str | None = None, version: int | None = None):
        state = _guard(lambda: store.load(session_id))
        media_type = "video/mp4"
        if kind == "source":
            p = Path(state["video"]["path"])
        elif kind == "final":
            p = Path(state.get("finecut", {}).get("outputVideo") or "")
        elif kind == "source-clip" and segmentId:
            p = Path(next((seg.get("clipPath", "") for seg in state["segments"] if seg["id"] == segmentId), ""))
        elif kind == "asset" and assetId:
            p = store._dir(session_id) / "assets" / f"{assetId}.png"
            media_type = "image/png"
        elif kind == "bgm":
            bgm = state.get("bgm") or {}
            p = Path(bgm.get("audioPath") or "")
            media_type = "audio/wav" if p.suffix.lower()==".wav" else "audio/mpeg"
        elif kind == "segment" and segmentId:
            if version is not None:
                p = store._dir(session_id) / "generated_videos" / f"{segmentId}_R{int(version):02d}.mp4"
            else:
                v = state.get("videos", {}).get(segmentId)
                p = Path(v["videoPath"]) if (v and v.get("videoPath")) else Path(
                    next((s.get("clipPath", "") for s in state["segments"] if s["id"] == segmentId), "")
                )
        else:
            raise HTTPException(status_code=404, detail="未找到媒体文件")
        if not p.is_file():
            raise HTTPException(status_code=404, detail="媒体文件不存在")
        return FileResponse(str(p), media_type=media_type)

    return api
