"""Independent API providers. Catalog requests only send credentials scoped to this address."""
import hashlib
import ipaddress
import json
import os
import time
from urllib.parse import urlsplit

import httpx

from .connections import proxy_url
from .db import connect, dumps, new_id, transaction
from .errors import Conflict, Rejected, row

from .modeltypes import EFFORTS as EFFORT_LEVELS, USES, profile

CATEGORIES = (*USES, *("effort:" + e for e in EFFORT_LEVELS))
MAX_BYTES = 4 * 1024 * 1024


def validate_address(address, auth):
    if not isinstance(address, str) or len(address) > 2048 or any(c.isspace() or ord(c) < 32 or c in "\\?#" for c in address):
        raise Rejected("接口地址须为完整的 HTTP(S) 基址，不含查询、凭证或片段")
    try:
        parts = urlsplit(address)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        raise Rejected("接口地址或端口无效")
    if not host or parts.username is not None or parts.scheme not in ("http", "https"):
        raise Rejected("请输入完整的 HTTP(S) 基址，不含账号和密码")
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host.lower() == "localhost"
    if not local and (parts.scheme != "https" or auth == "local"):
        raise Rejected("远程服务须使用 HTTPS 与 Bearer 鉴权；本地免鉴权限回环地址")
    return address.rstrip("/")


def credential_var(p):
    # Changing the address or auth creates a fresh binding, including after a round trip.
    scope = dumps([p["id"], p["binding"], p["base_url"]]).encode()
    return "ADW_PROVIDER_KEY_" + hashlib.sha256(scope).hexdigest()[:32].upper()


GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
OPENAI_BASE = "https://api.openai.com/v1"


def provider_key(config, credentials):
    name = credential_var(config)
    scoped = credentials.get(name) or os.environ.get(name)
    if scoped or config["auth"] != "bearer":
        return scoped
    if dict(config).get("protocol") == "gemini":
        if config["base_url"].rstrip("/") == GEMINI_BASE:
            return credentials.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY")
        return None
    names = {
        OPENAI_BASE: ("OPENAI_API_KEY",),
        "https://api.deepseek.com": ("DEEPSEEK_API_KEY", "DeepSeek_KEY"),
        "https://api.deepseek.com/v1": ("DEEPSEEK_API_KEY", "DeepSeek_KEY"),
    }.get(config["base_url"].rstrip("/"), ())
    for name in names:
        value = credentials.get(name) or os.environ.get(name)
        if value:
            return value
    return None


def client_options(proxy):
    if proxy in ("system", "off"):
        return {"trust_env": proxy == "system", "follow_redirects": False}
    return {"proxy": proxy_url(proxy), "trust_env": False, "follow_redirects": False}


class CatalogIds(list):
    def __init__(self, ids, metadata):
        super().__init__(ids)
        self.metadata = metadata


def model_metadata(db, binding):
    saved = db.execute("SELECT value FROM app_setting WHERE key=?", ("model-capabilities:"+binding,)).fetchone()
    return json.loads(saved[0]) if saved else {}


def catalog_ids(base_url, key, all_pages, protocol="openai", proxy="off"):
    native = protocol == "gemini"
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if key:
        headers.update({"x-goog-api-key": key} if native else {"Authorization": "Bearer " + key})
    ids = {}
    metadata = {}
    cursors = set()
    remaining = MAX_BYTES
    deadline = time.monotonic() + 30
    params = {}
    try:
        with httpx.Client(**client_options(proxy), timeout=6) as client:
            for _ in range(100):
                with client.stream("GET", base_url + "/models", params=params, headers=headers) as response:
                    if response.status_code != 200:
                        raise Rejected(f"模型目录返回 HTTP {response.status_code}")
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        remaining -= len(chunk)
                        if remaining < 0 or time.monotonic() > deadline:
                            raise Rejected("模型目录超过大小或时间上限")
                        body.extend(chunk)
                page = json.loads(body)
                if native and isinstance(page, dict) and isinstance(page.get("models"), list):
                    page["data"] = [{**m, "id": str(m.get("name", "")).removeprefix("models/")} for m in page["models"] if isinstance(m, dict)]
                if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                    raise Rejected("模型目录应包含 data 列表")
                for item in page["data"]:
                    model = item.get("id") if isinstance(item, dict) else None
                    if not isinstance(model, str) or not model.strip() or len(model) > 512 or any(ord(c) < 32 for c in model) or (key and key in model):
                        raise Rejected("模型目录包含无效的型号 ID")
                    ids[model] = None
                    arch = item.get("architecture") or {}
                    fields = {"methods":item.get("supportedGenerationMethods"), "parameters":item.get("supported_parameters")}
                    if isinstance(arch, dict):
                        fields.update(inputs=arch.get("input_modalities"), outputs=arch.get("output_modalities"))
                    metadata[model] = {k:[v for v in values if isinstance(v,str) and len(v)<80] for k,values in fields.items() if isinstance(values,list)}
                if not all_pages or not (page.get("nextPageToken") if native else page.get("has_more")):
                    return CatalogIds(ids, metadata)
                cursor = page.get("last_id") or (page["data"][-1]["id"] if page["data"] else None)
                if native:
                    cursor = page.get("nextPageToken")
                if not isinstance(cursor, str) or (not native and cursor not in ids) or cursor in cursors:
                    raise Rejected("模型目录分页游标缺失或重复")
                cursors.add(cursor)
                params = {"pageToken" if native else "after": cursor}
    except (httpx.HTTPError, ValueError, UnicodeError, RecursionError):
        raise Rejected("无法读取有效模型目录，请核对基址、网络和返回格式") from None
    raise Rejected("模型目录超过分页上限")


class ProvidersMixin:
    def register_api_executors(self):
        from .executors.chat_api import ChatAPIExecutor
        owner = getattr(self, 'parent', self)
        with connect(owner.db_path) as db:
            ids = [r[0] for r in db.execute("SELECT id FROM api_provider")]
        for ident in ids:
            name = "api:" + ident
            if name not in self.executors:
                self.executors[name] = ChatAPIExecutor(owner.db_path, ident, owner.credentials)

    def api_providers(self):
        with connect(self.db_path) as db:
            providers = []
            for p in db.execute("SELECT * FROM api_provider ORDER BY name,id"):
                models, labels = json.loads(p["models"]), json.loads(p["labels"])
                _, enabled = self._role_model_ids(db, "api:"+p["id"], p["binding"])
                facts = model_metadata(db,p["binding"])
                def describe(m):
                    tags = labels.get(m, [])
                    return dict(id=m, categories=tags, profile=profile(m,tags,facts.get(m)))
                downloaded = set(models)
                env_name = credential_var(p)
                providers.append(dict(id=p["id"], name=p["name"], address=p["base_url"], auth=p["auth"], protocol=p["protocol"], proxy=p["proxy"],
                                      revision=p["revision"], binding=p["binding"], envName=env_name,
                                      keyConfigured=p["auth"] == "bearer" and bool(provider_key(p, self.credentials)),
                                      models=[describe(m) for m in models],
                                      customModels=[describe(m) for m in enabled if m not in downloaded],
                                      checkedAt=p["checked_at"], syncedAt=p["synced_at"], diagnostic=p["diagnostic"]))
        return providers

    def save_provider(self, name, address, auth, provider_id=None, revision=None, command_id=None, protocol=None, proxy=None):
        if protocol not in (None, "openai", "gemini"):
            raise Rejected("未知接口类型")
        if proxy is not None:
            proxy_url(proxy)
        if not isinstance(name, str) or not name.strip() or len(name) > 120 or auth not in ("local", "bearer"):
            raise Rejected("请填写服务商名称并选择鉴权方式")
        address = validate_address(address, auth)
        with transaction(self.db_path) as db:
            def save():
                if not provider_id:
                    pid = new_id()
                    db.execute("INSERT INTO api_provider(id,name,base_url,auth,binding,protocol,proxy) VALUES(?,?,?,?,?,?,?)",
                               (pid, name.strip(), address, auth, new_id(), protocol or "openai", proxy or "off"))
                    return {"id": pid}
                p = row(db, "SELECT * FROM api_provider WHERE id=?", provider_id)
                if p["revision"] != revision:
                    raise Conflict("服务商配置已更新，请刷新")
                if (p["base_url"], p["auth"], p["protocol"]) != (address, auth, protocol or p["protocol"]):
                    db.execute("UPDATE api_provider SET binding=?,models='[]',labels='{}',checked_at=NULL,synced_at=NULL,diagnostic=NULL WHERE id=?",
                               (new_id(), provider_id))
                    self.credentials.forget(credential_var(p))
                db.execute("UPDATE api_provider SET name=?,base_url=?,auth=?,protocol=?,proxy=?,revision=revision+1 WHERE id=?",
                           (name.strip(), address, auth, protocol or p["protocol"], proxy or p["proxy"], provider_id))
                return {"id": provider_id}
            command = [provider_id, revision, name, address, auth]
            if protocol is not None or proxy is not None:
                command.extend([protocol, proxy])
            result = self._command(db, command_id, "save_provider", command, save)
        self.register_api_executors()
        return result

    def set_provider_key(self, provider_id, revision, key):
        if not isinstance(key, str) or not 1 <= len(key) <= 8192 or not key.isascii() or not all(33 <= ord(c) <= 126 for c in key):
            raise Rejected("请填写有效的 Bearer 密钥")
        with transaction(self.db_path) as db:
            p = row(db, "SELECT * FROM api_provider WHERE id=?", provider_id)
            if p["revision"] != revision or p["auth"] != "bearer":
                raise Conflict("服务商配置已变更，请刷新")
            self.credentials.set(credential_var(p), key)
            db.execute("INSERT OR REPLACE INTO app_setting(key,value) VALUES(?,?)",
                       ("api-key-change:" + provider_id, dumps(p["revision"] + 1)))
            db.execute("UPDATE api_provider SET revision=revision+1,checked_at=NULL,diagnostic=NULL WHERE id=?", (provider_id,))
        return {"configured": True, "savedToConfig": True}

    def read_provider_models(self, provider_id, revision, sync=False):
        with transaction(self.db_path) as db:
            p = row(db, "SELECT * FROM api_provider WHERE id=?", provider_id)
            if p["revision"] != revision:
                raise Conflict("服务商配置已更新，请刷新")
            seq = p["probe_seq"] + 1
            db.execute("UPDATE api_provider SET probe_seq=? WHERE id=?", (seq, provider_id))
            key = None
            if p["auth"] == "bearer":
                key = provider_key(p, self.credentials)
        try:
            if p["auth"] == "bearer" and not key:
                raise Rejected("密钥未配置")
            options = {} if (p["protocol"], p["proxy"]) == ("openai", "off") else dict(protocol=p["protocol"], proxy=p["proxy"])
            models = catalog_ids(p["base_url"], key, sync, **options)
            diagnostic = None
        except Rejected as exc:
            models, diagnostic = [], str(exc)
        with transaction(self.db_path) as db:
            stamp = self.clock()
            updated = db.execute("UPDATE api_provider SET checked_at=?,diagnostic=? WHERE id=? AND revision=? AND probe_seq=?",
                                 (stamp, diagnostic, provider_id, revision, seq))
            if not updated.rowcount:
                raise Conflict("检测期间配置或请求已更新，请刷新")
            if sync and diagnostic is None:
                if hasattr(models, "metadata"):
                    db.execute("INSERT INTO app_setting VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               ("model-capabilities:"+p["binding"], dumps(models.metadata)))
                db.execute("UPDATE api_provider SET models=?,synced_at=? WHERE id=?", (dumps(models), stamp, provider_id))
        return {"ok": diagnostic is None, "diagnostic": diagnostic}

    def label_provider_model(self, provider_id, revision, model, categories, prior):
        if not isinstance(categories, list) or any(c not in CATEGORIES for c in categories):
            raise Rejected("未知模型分类")
        with transaction(self.db_path) as db:
            p = row(db, "SELECT * FROM api_provider WHERE id=?", provider_id)
            labels = json.loads(p["labels"])
            _, enabled = self._role_model_ids(db, "api:"+provider_id, p["binding"])
            if revision != p["revision"] or (model not in json.loads(p["models"]) and model not in enabled) or labels.get(model, []) != prior:
                raise Conflict("型号或分类已更新，请刷新")
            labels[model] = [category for category in CATEGORIES if category in categories]
            db.execute("UPDATE api_provider SET labels=? WHERE id=?", (dumps(labels), provider_id))
        return {"ok": True}

    def gemini_price(self, provider_id, model):
        from .gemini_billing import account
        owner = getattr(self, "parent", self)
        with connect(owner.db_path) as db:
            return account(db, provider_id, model)

    def settle_gemini_bill(self, provider_id, model, request_id, dollars):
        from .gemini_billing import review_amount
        owner = getattr(self, "parent", self)
        return review_amount(owner.db_path, provider_id, model, request_id, dollars)

    def save_gemini_price(self, provider_id, model, policy):
        from .gemini_billing import configure
        owner = getattr(self, "parent", self)
        return configure(owner.db_path, provider_id, model, policy)
