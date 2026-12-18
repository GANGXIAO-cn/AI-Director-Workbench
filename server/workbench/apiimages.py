"""Direct OpenAI Images API; shared concurrency limit and recoverable local receipts."""
import base64
from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import re
import threading

import httpx
from PIL import Image, ImageDraw

from .errors import Rejected
from .images import ImageOutcome, TRANSPORT_FAILURE, grid_cell_box, image_size
from .storage import Store, canonical, receive_image, write_atomic
from .local_credentials import LocalCredentials
from .providers import OPENAI_BASE, provider_key
from .db import connect


def markup_png(original, regions):
    """Draw only the annotations. The first uploaded image stays byte-for-byte intact."""
    with Image.open(BytesIO(original)) as source:
        width, height = source.size
        if source.getexif().get(274) in (5, 6, 7, 8):
            width, height = height, width
    if width * height > 16_777_216:
        raise ValueError("标注底图超出像素上限")
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    stroke = max(2, round(min(width, height) / 300))
    for region in regions:
        bounds = (grid_cell_box(region["cell"], overlay.size)
                  if "cell" in region else (0, 0, width, height))
        x, y, right, bottom = bounds
        left, top, r, b = region["box"]
        box = (x + (right-x)*left//1000, y + (bottom-y)*top//1000,
               x + ((right-x)*r-1)//1000, y + ((bottom-y)*b-1)//1000)
        line = min(stroke, (box[2]-box[0])//2+1, (box[3]-box[1])//2+1)
        draw.rectangle(box, outline=(255, 0, 0, 255), width=line)
    output = BytesIO()
    overlay.save(output, format="PNG")
    return output.getvalue()



def response_error(response, credentials):
    summary = f"OpenAI 图片 API 返回 HTTP {response.status_code}"
    try:
        body = response.json()
    except ValueError:
        body = response.text if response.headers.get("content-type", "").startswith("text/plain") else None
    error = body.get("error", body) if isinstance(body, dict) else body
    fields = [error.get(key) for key in ("code", "type", "param", "message")] if isinstance(error, dict) else [error]
    detail = " · ".join(dict.fromkeys(value.strip() for value in fields if isinstance(value, str) and value.strip()))
    for secret in credentials.values():
        if secret:
            detail = detail.replace(secret, "[已隐藏]")
    detail = re.sub(r"sk-[A-Za-z0-9_-]+", "[已隐藏]", detail)
    return f"{summary} · {detail[:2000]}" if detail else summary


class SlotTimeout(TimeoutError):
    pass


class ImageAPIConcurrency:
    """One configured limit. Each direct channel tracks its own active requests."""
    def __init__(self, root):
        self.condition = threading.Condition()
        self.path = root / "image-api-concurrency.json"
        self.limit = 1
        for path in (self.path, root / "image-api/settings.json", root / "gemini-images/settings.json"):
            if path.is_file():
                self.limit = json.loads(path.read_bytes())["maxConcurrency"]
                break

    def save(self, limit):
        if type(limit) is not int or not 1 <= limit <= 64:
            raise Rejected("API并发限额须为 1–64 的整数")
        with self.condition:
            write_atomic(self.path, canonical(dict(maxConcurrency=limit)))
            self.limit = limit
            self.condition.notify_all()


class OpenAIImageAPIProvider:
    remote_status = False
    name = "openai-image-api"
    currency = "USD"
    price_cents = None
    verified = "pending_verification"
    capabilities = dict(label="OpenAI 图片 API（直连）", operations=["generate", "edit"],
                        sizes=["1024x1024", "1024x1536", "1536x1024", "864x1536", "1536x864"],
                        quality=["low", "medium", "high", "auto"],
                        models=["gpt-image-2.5-sunburst", "gpt-image-2.5-flare",
                                "gpt-image-2.6-sunburst", "gpt-image-2.6-flare"])

    def __init__(self, root, credential_path=None, transport=None, *, concurrency=None):
        self.root = Path(root)
        self.credential_path = Path(credential_path) if credential_path else None
        self.credentials = LocalCredentials(self.root.parent)
        self.transport = transport
        self.concurrency = concurrency or ImageAPIConcurrency(self.root.parent)
        self.condition = self.concurrency.condition
        self.active = 0
        self._in_flight = set()

    @property
    def max_concurrency(self):
        return self.concurrency.limit

    def _credentials(self):
        names = ("OPENAI_API_KEY", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID")
        config = {key: (self.credentials.get(key) or os.environ.get(key, "")).strip() for key in names}
        # A single official chat connection may also supply the image key.
        db_path = self.root.parent / "workbench.sqlite"
        if not config["OPENAI_API_KEY"] and db_path.is_file():
            with connect(db_path) as db:
                official = db.execute("SELECT * FROM api_provider WHERE base_url=? AND auth='bearer' AND protocol='openai' LIMIT 2",
                                      (OPENAI_BASE,)).fetchall()
            if len(official) == 1:
                config["OPENAI_API_KEY"] = provider_key(official[0], self.credentials) or ""
        # Explicit legacy configuration is a fallback for existing callers.
        if self.credential_path and self.credential_path.is_file():
            for line in self.credential_path.read_text().splitlines():
                key, sep, value = line.strip().partition("=")
                if sep and key.strip() in names and not config[key.strip()]:
                    config[key.strip()] = value.strip().strip("\"'")
        return config

    def settings(self):
        with self.condition:
            return dict(maxConcurrency=self.max_concurrency, activeRequests=self.active,
                        keyConfigured=bool(self._credentials()["OPENAI_API_KEY"]))

    def save_settings(self, max_concurrency):
        self.concurrency.save(max_concurrency)
        return self.settings()

    @contextmanager
    def slot(self):
        with self.condition:
            if not self.condition.wait_for(lambda: self.active < self.max_concurrency,timeout=600):
                raise SlotTimeout('生图通道在十分钟内没有可用并发位置，请求未发送')
            self.active += 1
        try:
            yield
        finally:
            with self.condition:
                self.active -= 1
                self.condition.notify_all()

    def _job(self, request_id):
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", request_id):
            raise ValueError("无效的图片请求编号")
        return self.root / request_id

    def inspect(self, request_id):
        job = self._job(request_id)
        if not (job / "receipt.json").is_file():
            return None
        receipt = json.loads((job / "receipt.json").read_text())
        if (job / "result.png").is_file():
            return ImageOutcome("succeeded", (job / "result.png").read_bytes(), receipt.get("providerRequestId"))
        stored = job / "stored-result.json"
        if (receipt["state"] == "succeeded" and (receipt.get("blobSha256") or stored.is_file())
                or self._received_blob(receipt)):
            digest = receipt.get("blobSha256") or json.loads(stored.read_text())["sha256"]
            try:
                data = Store(self.root.parent).read_blob(digest)
            except FileNotFoundError:
                return ImageOutcome("succeeded", provider_request_id=receipt.get("providerRequestId"),
                                    error="中间图片已按保留规则清理，原请求已完成")
            return ImageOutcome("succeeded", data, receipt.get("providerRequestId"))
        return ImageOutcome(receipt["state"], provider_request_id=receipt.get("providerRequestId"),
                            error=receipt.get("error", "请求结果待核对"))

    def submit(self, req):
        rid = req["local_request_id"]
        with self.condition:
            if rid in self._in_flight:
                return ImageOutcome("unknown", error="原请求正在执行")
            self._in_flight.add(rid)
        try:
            with self.slot():
                # The queue may have taken minutes. Recheck before opening a new job.
                if req.get("before_send") and not req["before_send"]():
                    return ImageOutcome("deferred", error="原单需复查，未发送补单")
                return self._submit(req)
        except SlotTimeout as exc:
            return ImageOutcome('failed',error=str(exc))
        finally:
            with self.condition:
                self._in_flight.discard(rid)

    def in_flight(self, request_id):
        with self.condition:
            return request_id in self._in_flight

    def _received_blob(self, receipt):
        return bool(receipt.get("receiving") and Store(self.root.parent).blob_path(receipt["blobSha256"]).is_file())

    def cannot_retrieve(self, request_id):
        """Require affirmative evidence of completion without an image."""
        if self.in_flight(request_id):
            return False
        job = self._job(request_id)
        try:
            receipt = json.loads((job / 'receipt.json').read_text())
        except (OSError, ValueError):
            return False
        return (isinstance(receipt, dict) and receipt.get('state') == 'unknown'
                and receipt.get('finishedWithoutImage') is True and bool(receipt.get('error'))
                and not receipt.get('responseId') and not receipt.get('background')
                and not receipt.get('receiving') and not receipt.get('blobSha256')
                and not (job / 'result.png').is_file()
                and not (job / 'original-image').is_file()
                and not (job / 'stored-result.json').is_file())

    def mark_stalled(self, request_id, error):
        """Local diagnostics alone never authorise a replacement."""
        if self.in_flight(request_id):
            return False
        job = self._job(request_id)
        if (job / 'result.png').is_file() or (job / 'stored-result.json').is_file():
            return False
        path = job / 'receipt.json'
        try:
            receipt = json.loads(path.read_text()) if path.is_file() else {}
        except (OSError, ValueError):
            receipt = {}
        if self._received_blob(receipt) or receipt.get('state') not in (None, 'unknown') or receipt.get('responseId') or receipt.get('background'):
            return False
        if not receipt.get('error'):
            job.mkdir(parents=True, exist_ok=True)
            receipt.update(state='unknown', error=error)
            write_atomic(path, canonical(receipt))
        return True

    def _submit(self, req):
        config = self._credentials()
        if not config["OPENAI_API_KEY"]:
            return ImageOutcome("failed", error="未配置 OpenAI API Key")
        job = self._job(req["local_request_id"])
        try:
            job.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            return self.inspect(req["local_request_id"]) or ImageOutcome("unknown", error="原请求正在执行")
        receipt = dict(state="unknown")
        write_atomic(job / "receipt.json", canonical(receipt))
        headers = {"Authorization": "Bearer " + config["OPENAI_API_KEY"]}
        for key, header in (("OPENAI_ORG_ID", "OpenAI-Organization"), ("OPENAI_PROJECT_ID", "OpenAI-Project")):
            if config[key]:
                headers[header] = config[key]
        payload = {key: req[key] for key in ("model", "prompt", "size", "quality") if req.get(key)}
        payload.update(n=1, output_format="png")
        request_id = None
        sent = False
        try:
            inputs = []
            for path in req.get("inputs", []):
                data = Path(path).read_bytes()
                png = data.startswith(b"\x89PNG")
                inputs.append(("image[]", ("reference.png" if png else "reference.jpg", data,
                                           "image/png" if png else "image/jpeg")))
            if req["operation"] == "edit" and not inputs:
                raise ValueError("编辑图片需要参考图")
            if inputs and req.get("markupRegions") and req.get("model") in self.capabilities["models"]:
                _, (_, original, _) = inputs[0]
                overlay = markup_png(original, req["markupRegions"])
                inputs.append(("markup", ("markup.png", overlay, "image/png")))
                receipt["markupRegions"] = req["markupRegions"]
            timeout = req.get("timeout")
            if not isinstance(timeout, (int, float)) or timeout <= 0:
                timeout = 600
            with httpx.Client(timeout=timeout, transport=self.transport) as client:
                url = "https://api.openai.com/v1/images/" + ("edits" if inputs else "generations")
                sent = True
                response = client.post(url, headers=headers, data=payload, files=inputs) if inputs else client.post(url, headers=headers, json=payload)
            request_id = response.headers.get("x-request-id")
            if response.is_error:
                state = "unknown" if response.status_code >= 500 or response.status_code in (408, 409) else "failed"
                outcome = ImageOutcome(state, provider_request_id=request_id,
                                       error=response_error(response, config))
            else:
                body = response.json()
                if (response.status_code == 200 and isinstance(body, dict) and body.get("data") == []
                        and isinstance(body.get("created"), int) and not body.get("error")
                        and not body.get("id") and not body.get("background")
                        and body.get("status", "completed") == "completed"):
                    receipt.update(state="unknown", finishedWithoutImage=True, providerRequestId=request_id,
                                   error="出图请求已结束，返回的图片列表为空")
                    write_atomic(job / "receipt.json", canonical(receipt))
                    return ImageOutcome("unknown", provider_request_id=request_id, error=receipt["error"])
                data = base64.b64decode(body["data"][0]["b64_json"], validate=True)
                size = image_size(data)
                if not size:
                    raise ValueError("返回图片无法解码")
                if f"{size[0]}x{size[1]}" == req["size"]:
                    receipt["blobSha256"] = receive_image(Store(self.root.parent), job,
                                                         dict(receipt, providerRequestId=request_id), data)
                else:
                    write_atomic(job / "result.png", data)
                outcome = ImageOutcome("succeeded", data, request_id)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            outcome = ImageOutcome("failed", provider_request_id=request_id, error=TRANSPORT_FAILURE)
        except httpx.TransportError:
            outcome = ImageOutcome("unknown", provider_request_id=request_id, error="API 连接中断或超时，请核对原请求")
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            outcome = ImageOutcome("unknown" if sent else "failed", provider_request_id=request_id,
                                   error="API 返回结果无法读取" if sent else "图片输入无法读取，未发送请求")
        receipt.update(state=outcome.state, providerRequestId=outcome.provider_request_id, error=outcome.error)
        write_atomic(job / "receipt.json", canonical(receipt))
        return outcome
