"""Gemini native image generation and same-aspect delivery."""
import base64
import io
import json
from pathlib import Path

from PIL import Image, ImageOps

from .apiimages import OpenAIImageAPIProvider
from .db import connect
from .errors import Rejected
from .gemini import GeminiError, generate
from .images import ImageOutcome
from .providers import GEMINI_BASE, provider_key
from .storage import canonical, write_atomic

# Native resolutions for the five delivery shapes supported by the workbench.
ASPECTS = {"1024x1024": "1:1", "1024x1536": "2:3", "1536x1024": "3:2",
           "864x1536": "9:16", "1536x864": "16:9"}
MODEL_LIMITS = {"gemini-2.5-flash-image": 3, "gemini-3-pro-image": 14, "gemini-3.1-flash-image": 14,
                "gemini-nano-banana-2.1": 14}
NATIVE_1K = {"1:1": (1024, 1024), "2:3": (848, 1264), "3:2": (1264, 848),
             "9:16": (768, 1376), "16:9": (1376, 768)}
FLASH_25 = {"1:1": (1024, 1024), "2:3": (832, 1248), "3:2": (1248, 832),
            "9:16": (768, 1344), "16:9": (1344, 768)}


def fit_image(data, size, model, tier):
    target = tuple(map(int, size.split("x")))
    native = (FLASH_25 if model.startswith("gemini-2.5-") else NATIVE_1K)[ASPECTS[size]]
    scale = {"1K": 1, "2K": 2}[tier]
    with Image.open(io.BytesIO(data)) as source:
        source.load()
        w, h = source.size
        exact = w * target[1] == h * target[0]
        if not exact and (w,h) != (native[0] * scale, native[1] * scale):
            raise ValueError(f"回图画幅与订单不符：{w}×{h}，订单 {size}")
        fitted = ImageOps.fit(source, target, method=Image.Resampling.LANCZOS)
        stream = io.BytesIO()
        fitted.save(stream, "PNG")
        factor = max(target[0]/w, target[1]/h)
        crop = [round(w*factor)-target[0], round(h*factor)-target[1]]
    return stream.getvalue(), dict(originalPixels=[w,h], targetPixels=target, centeredCropPixels=crop)


class GeminiImageProvider(OpenAIImageAPIProvider):
    name = "gemini-image-api"

    @property
    def db_path(self):
        return self.root.parent / "workbench.sqlite"

    def connections(self):
        with connect(self.db_path) as db:
            return [dict(r) for r in db.execute("SELECT * FROM api_provider WHERE protocol='gemini' ORDER BY name,id")]

    def selected(self):
        path = self.root / "connection.json"
        selected = json.loads(path.read_bytes()) if path.is_file() else None
        configs = self.connections()
        if selected:
            config = next((c for c in configs if c["id"] == selected), None)
            if not config:
                raise Rejected("已绑定的 Gemini 生图连接不可用")
        elif len(configs) == 1 and configs[0]["base_url"] == GEMINI_BASE:
            config = configs[0]
        elif configs:
            raise Rejected("请在生图通道设置中绑定 Gemini 连接")
        else:
            config = dict(id="gemini-official", binding="official", base_url=GEMINI_BASE, protocol="gemini",
                          auth="bearer", proxy="off", labels="{}")
        key = provider_key(config, self.credentials)
        return config, key

    @property
    def capabilities(self):
        models = list(MODEL_LIMITS)
        try:
            cfg, _ = self.selected()
            models = list(dict.fromkeys([m for m,c in json.loads(cfg["labels"]).items() if "image" in c] + models))
        except Rejected:
            pass
        return dict(label="Google Gemini 图片 API（直连）", operations=["generate","edit"], sizes=list(ASPECTS),
                    quality=["low","medium","high","auto"], models=models)

    def settings(self):
        path = self.root / "connection.json"
        try:
            cfg, key = self.selected()
            ready = bool(key or cfg["auth"] == "local")
        except Rejected:
            cfg, ready = {}, False
        return dict(maxConcurrency=self.max_concurrency, activeRequests=self.active, keyConfigured=ready, billingProvider=cfg.get("id"), billingModels=self.capabilities["models"],
                    connectionId=json.loads(path.read_bytes()) if path.is_file() else "",
                    connections=[dict(id=c["id"], name=c["name"]) for c in self.connections()])

    def save_settings(self, max_concurrency=None, connection_id=None):
        if connection_id is not None and connection_id and connection_id not in {c["id"] for c in self.connections()}:
            raise Rejected("生图连接无效")
        if max_concurrency is not None:
            self.concurrency.save(max_concurrency)
        if connection_id is not None:
            write_atomic(self.root / "connection.json", canonical(connection_id))
        return self.settings()

    def validate_inputs(self, model, inputs, categories=()):
        maximum = next((limit for name,limit in MODEL_LIMITS.items() if model == name or model == name+"-preview"), None)
        if inputs and maximum is None:
            raise Rejected("该型号的参考图能力尚未登记")
        if maximum == 14:
            people, objects = (5, 6) if model.startswith("gemini-3-pro-image") else (4, 10)
            if sum(c == "identity" for c in categories) > people or sum(c in ("prop", "product") for c in categories) > objects:
                raise Rejected(f"{model} 支持最多 {people} 张角色身份参考和 {objects} 张物品参考")
        if maximum is not None and len(inputs) > maximum:
            raise Rejected(f"{model} 最多支持 {maximum} 张参考图")

    def _submit(self, req):
        job = self._job(req["local_request_id"])
        try:
            job.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            return self.inspect(req["local_request_id"]) or ImageOutcome("unknown", error="原请求正在执行")
        receipt = {"state": "unknown"}
        marker = job / "receipt.json"
        write_atomic(marker, canonical(receipt))
        try:
            cfg, key = self.selected()
            if req.get("connectionBinding", cfg["binding"]) != cfg["binding"]:
                raise Rejected("生图连接已变更，请核对原请求")
            if not key and cfg["auth"] != "local":
                raise Rejected("所选 Gemini 连接缺少密钥")
            model, size = req["model"], req["size"]
            inputs = req.get("inputs", [])
            self.validate_inputs(model, inputs, req.get("referenceCategories", ()))
            tier = "2K" if req.get("quality") == "high" and not model.startswith("gemini-2.5-") else "1K"
            image_config = {"aspectRatio": ASPECTS[size]}
            if not model.startswith("gemini-2.5-"):
                image_config["imageSize"] = tier
            gen = {"responseModalities": ["TEXT","IMAGE"], "imageConfig": image_config}
            dispatch = dict(size=size, imageSize=tier, quality=req.get("quality"), referenceCount=len(inputs))
            parts = generate(self.db_path, cfg, key, model, req["prompt"], inputs, [], gen, job / "dispatch.json",
                             req.get("timeout") or 300, dispatch, self.transport)
            result = next((part["inlineData"]["data"] for part in parts if part.get("inlineData", {}).get("mimeType","").startswith("image/")), None)
            if not result:
                raise Rejected("Gemini 没有返回图片")
            raw = base64.b64decode(result, validate=True)
            try:
                data, dimensions = fit_image(raw, size, model, tier)
            except ValueError:
                write_atomic(job / "original-image", raw)
                raise
            receipt.update(dimensions, state="succeeded", providerRequestId=dispatch.get("responseId"))
            write_atomic(job / "result.png", data)
            outcome = ImageOutcome("succeeded", data, dispatch.get("responseId"))
        except (Rejected, GeminiError, ValueError, OSError, KeyError) as exc:
            receipt.update(state="unknown" if isinstance(exc,GeminiError) and exc.kind=="submission_unknown" else "failed",
                           error=str(exc))
            outcome = ImageOutcome(receipt["state"], error=str(exc))
        write_atomic(marker, canonical(receipt))
        return outcome
