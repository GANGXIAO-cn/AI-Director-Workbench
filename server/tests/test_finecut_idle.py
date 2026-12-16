"""Regression checks for background scanning of finished deliveries."""
import json
import sqlite3
from types import SimpleNamespace

from workbench import filmedit
from workbench.db import connect
from workbench.videoqueue import VideoQueue


def deliveries(root, count):
    wb = SimpleNamespace(db_path=root / "workbench.sqlite")
    queue = VideoQueue(root)
    with connect(wb.db_path) as db, queue.db() as jobs:
        db.executescript("""
            CREATE TABLE delivery(id TEXT PRIMARY KEY, episode_id TEXT);
            CREATE TABLE expert_rule_item(id, episode_id, action, released, number, reason, label);
            CREATE TABLE finecut_edit(delivery, turn, edits);
            CREATE TABLE free_turn(id, text);
        """)
        for i in range(count):
            key = str(i)
            db.execute("INSERT INTO delivery VALUES(?,?)", (key, key))
            folder = root / key
            folder.mkdir()
            source = folder / "inputs.json"
            source.write_text("{}")
            saved = dict(state="已出片", published=filmedit.revision_for(source, []))
            (folder / "render.json").write_text(json.dumps(saved))
            (folder / "final.mp4").touch()
            jobs.execute("INSERT INTO soundtrack(delivery,brief,state,handoff) VALUES(?,'','已就绪',?)",
                         (key, str(source.relative_to(root))))
    return wb, queue


def test_idle_scan_cost_and_fresh_edits(tmp_path, monkeypatch):
    wb, queue = deliveries(tmp_path, 47)
    calls, opens, scans = [], [], []
    monkeypatch.setattr(filmedit, "_advance_delivery", lambda wb, q, key, path: calls.append(key))
    original = sqlite3.connect

    def observe(path, *args, **kwargs):
        if path == wb.db_path:
            opens.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", observe)
    with connect(wb.db_path) as reader:
        reader.execute("PRAGMA query_only=ON")
        reader.set_trace_callback(scans.append)
        for _ in range(3):
            filmedit.advance(wb, queue, scan_db=reader)
            assert not reader.in_transaction
        assert not calls
        assert len(opens) <= 4
        assert sum("finecut_edit" in sql for sql in scans) == 3
        # A different connection can publish new instructions between polls.
        with connect(wb.db_path) as writer:
            for key in ("z", "a"):
                writer.execute("INSERT INTO free_turn VALUES(?,?)", (key, key))
                writer.execute("INSERT INTO finecut_edit VALUES('15',?,'[]')", (key,))
            expected = filmedit.notes(writer, "15")
        assert [n["text"] for n in expected] == ["z", "a"]
        filmedit.advance(wb, queue, scan_db=reader)
        assert calls == ["15"]
        folder = tmp_path / "15"
        revised = filmedit.revision_for(folder / "inputs.json", expected)
        (folder / "render.json").write_text(json.dumps(dict(state="已出片", published=revised)))
        filmedit.advance(wb, queue, scan_db=reader)
        assert calls == ["15"]
        (folder / "inputs.json").write_text('{"clips":[]}')
        filmedit.advance(wb, queue, scan_db=reader)
        assert calls == ["15", "15"]


def test_hold_added_during_render_blocks_following_delivery(tmp_path, monkeypatch):
    wb, queue = deliveries(tmp_path, 3)
    for i in range(3):
        (tmp_path / str(i) / "inputs.json").write_text('{"clips":[]}')
    calls = []

    def render(wb, queue, key, source):
        calls.append(key)
        if len(calls) == 1:
            with connect(wb.db_path) as db:
                db.execute("INSERT INTO expert_rule_item SELECT id,id,'pause',0,3,'暂停','精剪' "
                           "FROM delivery WHERE id<>?", (key,))
        (source.parent / "render.json").write_text(json.dumps(
            dict(state="已出片", published=filmedit.revision_for(source, []))))

    monkeypatch.setattr(filmedit, "_advance_delivery", render)
    filmedit.advance(wb, queue)
    filmedit.advance(wb, queue)
    assert len(calls) == 1
    with connect(wb.db_path) as db:
        db.execute("UPDATE expert_rule_item SET released=1")
    filmedit.advance(wb, queue)
    filmedit.advance(wb, queue)
    assert sorted(calls) == ["0", "1", "2"]
