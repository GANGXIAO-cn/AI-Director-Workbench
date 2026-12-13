"""Project browsing and archive operations, using isolated metadata and no model dispatch."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workbench import finecutmedia, remake, remake_catalog
from workbench.errors import Rejected
from workbench.remakeapi import router

URL = "/api/remake/sessions"


def seed(store, number, **values):
    sid = f"test_{number:03d}"
    state = dict(id=sid, projectId="p", code=f"R{number:02d}", title=f"Title {number}",
                 createdAt=number, step=5, segments=[], video={"duration": 12})
    state.update(values)
    path = store._state_path(sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))
    return sid


def client_for(root):
    app = FastAPI()
    app.include_router(router(root))
    return TestClient(app)


def test_remake_page_and_archive_roundtrip(tmp_path, monkeypatch):
    store = remake.RemakeStore(tmp_path)
    for i in range(1, 501):
        seed(store, i)
    final = store._dir("test_001") / "final.mp4"
    final.write_bytes(b"fixture")
    seed(store, 1, title="Milo Saves a Bell", finecut=dict(outputVideo=str(final)))
    seed(store, 2, finecut=dict(outputVideo=str(tmp_path / "missing.mp4")))
    seed(store, 501, projectId="other")
    before = {p: p.read_bytes() for p in store.root.glob("*/state.json")}
    monkeypatch.setattr(remake.RemakeStore, "load", lambda *_: pytest.fail("card fetched full workspace"))
    with client_for(tmp_path) as client:
        def get(**kwargs):
            response = client.get(URL, params=dict({"projectId": "p", "page": 1}, **kwargs))
            assert response.status_code == 200
            return response.json()

        first = get()
        assert first["counts"] == dict(all=500, producing=499, finished=1, archived=0)
        assert first["total"] == 500 and len(first["sessions"]) == 20
        assert first["sessions"][0]["code"] == "R500"
        assert get(sort="oldest")["sessions"][0]["code"] == "R01"
        assert get(status="finished")["sessions"][0]["id"] == "test_001"
        assert get(status="producing")["total"] == 499
        assert get(page=100, pageSize=50)["page"] == 10
        assert [r["code"] for r in get(page=1, pageSize=100, sort="code_asc")["sessions"]][-2:] == ["R99", "R100"]
        assert get(sort="code_desc")["sessions"][0]["code"] == "R500"
        assert get(search="mILO")["total"] == 1
        assert get(search="r8")["sessions"][-1]["code"] == "R08"
        assert get(search="500")["sessions"][0]["code"] == "R500"
        assert client.get(URL, params={"projectId": "p", "page": 1, "pageSize": 200}).status_code == 400

        selected = ["test_001", "test_500"]
        action = dict(projectId="p", ids=selected, archived=True)
        assert client.post(URL + "/archive", json=action).json() == dict(count=2, archived=True)
        assert get()["counts"] == dict(all=498, producing=498, finished=0, archived=2)
        assert get(status="archived", search="bell")["sessions"][0]["finished"]
        assert get(status="archived")["total"] == 2
        assert not set(selected).intersection(s["id"] for s in client.get(URL).json()["sessions"])
        assert len(remake.RemakeStore(tmp_path).list_sessions("p")) == 498
        assert client.post(URL + "/archive", json=dict(action, archived=False)).status_code == 200
        assert get()["counts"] == first["counts"]
    assert {p: p.read_bytes() for p in store.root.glob("*/state.json")} == before
    assert final.read_bytes() == b"fixture"


def test_archive_batch_blocks_live_and_foreign_sessions_atomically(tmp_path):
    store = remake.RemakeStore(tmp_path)
    first = seed(store, 1)
    foreign = seed(store, 2, projectId="other")
    active = seed(store, 3, videos={"S01": {"status": "generating", "taskId": "keep"}})
    sound = seed(store, 4, bgm={"status": "queued"})
    comparison = seed(store, 5)
    report = store._dir(comparison) / "generated_videos/S01_R01_run/comparison.json"
    report.parent.mkdir(parents=True)
    report.write_text('{"manual":true,"status":"running"}')
    with client_for(tmp_path) as client:
        for bad in (foreign, active, sound, comparison, "missing", "../outside"):
            response = client.post(URL + "/archive", json=dict(projectId="p", ids=[first, bad], archived=True))
            assert response.status_code == 400
            assert not (store.root / "archived.json").exists()
        assert store.load(active)["videos"]["S01"]["taskId"] == "keep"
        cut = store._dir(first) / "finecut"
        cut.mkdir()
        with finecutmedia.exclusive(cut):
            assert client.post(URL + "/archive", json=dict(projectId="p", ids=[first], archived=True)).status_code == 400
            card = next(s for s in store.list_sessions("p") if s["id"] == first)
            assert card["running"] and card["runningLabel"] == "精剪中"
        assert not (store.root / "archived.json").exists()


def test_remake_image_jobs_and_concurrent_archive_updates(tmp_path):
    path = tmp_path / "jobs.sqlite"
    store = remake.RemakeStore(tmp_path, SimpleNamespace(db_path=path))
    first, second, third = [seed(store, n) for n in (1, 2, 3)]
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE remake_image_job (session TEXT, state TEXT)")
        db.execute("INSERT INTO remake_image_job VALUES (?, 'active')", (first,))
    with pytest.raises(Rejected, match="正在运行"):
        remake_catalog.set_archived(store, "p", [first], True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda sid: remake_catalog.set_archived(store, "p", [sid], True), [second, third]))
    assert [item["id"] for item in store.list_sessions("p")] == [first]


def test_remake_next_number_keeps_archived_and_gaps(tmp_path, monkeypatch):
    store = remake.RemakeStore(tmp_path)
    seed(store, 1)
    sid = seed(store, 100)
    seed(store, 101, projectId="other")
    remake_catalog.set_archived(store, "p", [sid], True)
    source = tmp_path / "input.mp4"
    source.write_bytes(b"fixture")
    monkeypatch.setattr(remake, "probe_video", lambda *_: dict(duration=5, hasAudio=False, aspect="9:16"))
    monkeypatch.setattr(remake, "detect_cuts_and_waveform", lambda *a, **kw:
                        dict(threshold=0.12, sceneCuts=[], silencePoints=[], waveform=[], segments=[]))
    created = store.create_session(video_bytes_path=source, original_filename="input.mp4", project_id="p",
                                   project_name="Fixture")
    assert created["code"] == "R101" and created["title"].startswith("R101 · ")
    assert store.load(sid)["code"] == "R100"
