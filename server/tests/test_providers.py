import json

import pytest

from helpers import Env
from workbench import providers
from workbench.db import connect
from workbench.errors import Conflict, Rejected


@pytest.mark.parametrize("address,auth", [
    ("https://user:password@api.example/v1", "bearer"), ("http://example.com/v1", "bearer"),
    ("https://example.com/v1", "local"), ("http://127.0.0.1/?key=bad", "local"),
    ("file:///v1", "local"), ("http://localhost:bad", "local"), ("http://evil.test\\@localhost/v1", "local"),
])
def test_invalid_provider_address(address, auth):
    with pytest.raises(Rejected):
        providers.validate_address(address, auth)


def test_catalog_keys_status_and_config_binding(tmp_path, monkeypatch):
    wb = Env(tmp_path).wb
    addr = "https://api.example/v1"
    cfg = dict(name="样本", address=addr, auth="bearer", command_id="first")
    pid = wb.save_provider(**cfg)["id"]
    assert wb.save_provider(**cfg)["id"] == pid
    [p] = wb.api_providers()
    assert not p["keyConfigured"] and p["checkedAt"] is None
    assert wb.read_provider_models(pid, 1)["diagnostic"] == "密钥未配置"
    key = "opaque-fixture-credential"
    monkeypatch.setenv(p["envName"], key)
    assert wb.api_providers()[0]["keyConfigured"]
    calls = []
    def directory(url, token, all_pages):
        calls.append((url, token, all_pages))
        return ["media", "other"]
    monkeypatch.setattr(providers, "catalog_ids", directory)
    wb.read_provider_models(pid, 1)
    assert not wb.api_providers()[0]["models"]
    wb.read_provider_models(pid, 1, sync=True)
    assert calls == [(addr, key, False), (addr, key, True)]
    wb.label_provider_model(pid, 1, "media", ["vision","image"], [])
    with pytest.raises(Conflict):
        wb.label_provider_model(pid, 1, "media", [], [])
    def down(*args):
        raise Rejected("模型目录返回 HTTP 429")
    monkeypatch.setattr(providers, "catalog_ids", down)
    assert not wb.read_provider_models(pid, 1, sync=True)["ok"]
    assert wb.api_providers()[0]["models"][0]["categories"] == ["image","vision"]
    wb.set_provider_key(pid, 1, "session-only-fixture")
    wb.save_provider("改名", addr+"/new", "bearer", pid, 2)
    [new] = wb.api_providers()
    assert new["envName"] != p["envName"] and not new["keyConfigured"] and new["models"] == []
    with pytest.raises(Conflict):
        wb.set_provider_key(pid, 2, key)
    with connect(wb.db_path) as db:
        db_text = "\n".join(db.iterdump())
    for secret in (key, "session-only-fixture"):
        assert secret not in json.dumps(new) and secret not in db_text
    assert wb.credentials.get(p["envName"]) is None


def test_inflight_sync_does_not_replace_reconfigured_catalog(tmp_path, monkeypatch):
    wb = Env(tmp_path).wb
    pid = wb.save_provider("样本", "http://localhost/v1", "local")["id"]
    def change(*args):
        wb.save_provider("样本", "http://localhost/v2", "local", pid, 1)
        return ["stale"]
    monkeypatch.setattr(providers, "catalog_ids", change)
    with pytest.raises(Conflict):
        wb.read_provider_models(pid, 1, True)
    assert wb.api_providers()[0]["models"] == []


def test_model_range_upgrades_existing_choices_and_survives_restart(tmp_path):
    import sqlite3
    from workbench.db import initialize

    path = tmp_path / "data" / "workbench.sqlite"
    initialize(path)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO api_provider(id,name,base_url,auth,binding,models,labels) VALUES(?,?,?,?,?,?,?)",
                   ("local","测试目录","http://localhost/v1","local","v1",'["chat","other"]','{"chat":["language"]}'))
        db.execute("INSERT INTO app_setting VALUES('executor-defaults',?)",
                   (json.dumps({"create":{"provider":"codex","model":"old-native"}}),))
    wb = Env(tmp_path).wb
    api = "api:local"
    def choices(wb, provider):
        return {m["id"] for m in wb.model_catalog()["text"].get(provider,{}).get("models",[])}
    assert choices(wb, api) == {"chat"}
    assert "old-native" in choices(wb,"codex")
    wb.set_role_model_enabled(api, "chat", False, "v1")
    assert not choices(wb, api)
    wb.set_role_model_enabled(api, "other", True, "v1")
    wb.set_role_model_enabled(api, "custom-api", True, "v1")
    wb.label_provider_model("local",1,"custom-api",["effort:medium"],[])
    wb.set_role_model_enabled("codex", "custom-local", True)
    wb = Env(tmp_path).wb
    assert choices(wb, api) == {"other","custom-api"}
    assert {m['id']:m['efforts'] for m in wb.model_catalog()['text'][api]['models']}['custom-api'] == [None,'medium']
    assert "custom-api" not in [m["id"] for m in wb.api_providers()[0]["models"]]
    assert "custom-local" in choices(wb, "codex")
    wb.check_role_models([dict(provider=api,model="other")])
    with pytest.raises(Rejected, match="未在"):
        wb.check_role_models([dict(provider=api,model="chat")])
    wb.save_provider("新地址", "http://localhost:8001/v1", "local", "local", 1)
    assert not choices(wb, api)
    with pytest.raises(Conflict):
        wb.set_role_model_enabled(api,"other",True,"v1")


def test_model_types_control_catalog_and_media_routing(tmp_path, monkeypatch):
    wb = Env(tmp_path).wb
    pid = wb.save_provider("gateway", "http://localhost/v1", "local")["id"]
    api = "api:" + pid
    names = ["deepseek-flash", "whisper-1", "gemini-3.1-flash-image", "music", "reader", "gpt-4.1", "other-embed"]
    data = providers.CatalogIds(names, {"music":{"outputs":["audio"]}, "other-embed":{"methods":["embedContent"]}})
    monkeypatch.setattr(providers, "catalog_ids", lambda *a, **kw: data)
    wb.read_provider_models(pid, 1, True)
    binding = wb.api_providers()[0]["binding"]
    for m in names:
        wb.set_role_model_enabled(api,m,True,binding)
    wb.label_provider_model(pid,1,"reader",["vision","video","effort:high"],[])
    # Old generic annotations cannot turn an ASR into a writer or enable reasoning on GPT-4.1.
    wb.label_provider_model(pid,1,"whisper-1",["language","video","effort:high"],[])
    wb.label_provider_model(pid,1,"gpt-4.1",["effort:high"],[])
    catalog = {m["id"]:m for m in wb.model_catalog()["text"][api]["models"]}
    assert set(catalog) == {"reader","deepseek-flash","gpt-4.1"}
    assert catalog["gpt-4.1"]["efforts"] == [None]
    assert catalog["reader"]["efforts"] == [None,"high"]
    assert wb.executors[api].supports_video("reader")
    assert not wb.executors[api].supports_video("whisper-1")
    profiles = {m["id"]:m["profile"] for m in wb.api_providers()[0]["models"]}
    assert profiles["music"]["kind"] == "音频生成"
    assert profiles["other-embed"]["kind"] == "向量化"
    assert profiles["gemini-3.1-flash-image"]["uses"] == ["image"]
    assert profiles["deepseek-flash"]["levels"] == ["low","high","max"]
