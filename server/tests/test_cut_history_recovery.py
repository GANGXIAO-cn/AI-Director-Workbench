"""Isolated regressions for stopped cuts and superseded expert gates."""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_expert_rules import make_expert, run_record
from workbench import expertrules, finecutmedia as media, videoapi
from workbench.continuous import Halt
from workbench.db import transaction
from workbench.storage import file_sha256


def test_ended_candidate_remains_playable(tmp_path):
    folder = tmp_path/"film/finecut"
    folder.mkdir(parents=True)
    work = folder/media.WORK
    media.start(work)
    movie = work/"待核验/本集_精剪_BGM.mp4"
    movie.parent.mkdir()
    with media.track(work), media.generating(movie):
        movie.write_bytes(b"complete candidate")
    digest = file_sha256(movie)
    (work/"待核验成片.json").write_text(json.dumps(dict(file=str(movie.relative_to(work)), sha256=digest)))
    (folder/"render.json").write_text(json.dumps(dict(state="已结束", error="第八段需返修")))
    media.finish_cleanup(folder)
    assert not movie.exists()
    assert any(p.read_bytes() == b"complete candidate" for p in folder.rglob("*.mp4"))
    queue = SimpleNamespace(root=tmp_path, data=tmp_path,
        view=lambda did: dict(music=dict(handoff=did+"/finecut/inputs.json"),cut={}, ended=True))
    app = FastAPI()
    app.include_router(videoapi.router(queue, False))
    client = TestClient(app)
    history = client.get("/api/video/film").json()["cut"]["history"]
    assert len(history)==1 and history[0]["available"] and history[0]["note"]=="第八段需返修"
    response = client.get("/api/video/film/history/"+digest, headers={"range":"bytes=0-7"})
    assert response.status_code == 206 and response.content == b"complete"
    assert not (folder/"final.mp4").exists()


@pytest.mark.parametrize("other", ["", "director", "product", "project"])
def test_legacy_missing_director_approval(tmp_path, other):
    env, eid = make_expert(tmp_path)
    wb = env.wb
    aid = env.art(eid,"story")["id"]
    with transaction(wb.db_path) as db:
        wb._new_version(db, aid, None, "manual", {"notes":"第一版","title":"第一次值夜班"})
    rid = wb.create_task(eid, "story", "故事", command_id="draft")["runId"]
    env.drain(rid)
    art = env.art(eid,"story")
    cid = run_record(env,eid,stage="story",phase="draft",runId=rid)
    with transaction(wb.db_path) as db:
        stamp = wb._continuous_user_stamp(db,eid,[rid])
        db.execute("UPDATE continuous_run SET cursor=json_set(cursor,'$.ownedRuns',json_array(?),'$.userStamp',json(?)) WHERE id=?", (rid,json.dumps(stamp),cid))
        vid = art["versions"][-1]["id"]
        db.execute("UPDATE expert_rule_item SET cid=? WHERE ref=?", (cid,vid))
        item = expertrules.manuscript(db,vid,cid)
        reason = ("项目授权暂停，需核对商品规格" if other=="project" else
                  "导演放行记录为空，releasedByDirector=false，releasedEditions=[]，directorDecisions=[]，"
                  "R02尚无导演放行/采用记录，不能作为已放行版号继续推进。")
        db.execute("UPDATE expert_rule_item SET action='pause',reason=? WHERE id=?", (reason,item["id"]))
    with pytest.raises(Halt):
        wb._expert_rule_stop(cid,item)
    with transaction(wb.db_path) as db:
        if other=="director":
            db.execute("UPDATE continuous_run SET reason='已暂停，可继续' WHERE id=?",(cid,))
        if other=="product":
            db.execute("UPDATE continuous_run SET cursor=json_set(cursor,'$.productHold',json('{}')) WHERE id=?",(cid,))
    before = len(env.codex.calls),len(env.claude.calls)
    assert wb.restart_continuous_runs()==([] if other else [cid])
    assert wb.restart_continuous_runs()==[]
    record=wb._continuous_record(cid)
    assert record["state"]==("paused" if other else "running")
    assert record["cursor"]["runId"]==rid
    assert (len(env.codex.calls),len(env.claude.calls))==before
    with env.db() as db:
        assert bool(expertrules.active_hold(db,eid))==bool(other)
        assert db.execute("SELECT count(*) FROM expert_rule_release").fetchone()[0]==0
        assert db.execute("SELECT count(*) FROM version WHERE artifact_id=?",(art["id"],)).fetchone()[0]==2
        last = db.execute("SELECT max(rowid) FROM run").fetchone()[0]
    if not other:
        wb._continuous_stage(cid,"story")
        result = env.art(eid,"story")
        assert result["adopted_version_id"] == vid and len(result["versions"]) == 2
        with env.db() as db:
            calls = [tuple(r) for r in db.execute("SELECT t.stage,r.purpose,t.goal FROM run r JOIN task t ON t.id=r.task_id WHERE r.rowid>? ORDER BY r.rowid",(last,))]
        assert [(stage,purpose) for stage,purpose,_ in calls] == [("story","review"),("story","revise")]
        assert "最终拍板专家" in calls[1][2]


def test_history_survives_same_path_rewrites_and_technical_retry(tmp_path):
    from workbench import cuthistory
    candidate=tmp_path/"rendering.mp4"
    candidate.write_bytes(b"first")
    first=file_sha256(candidate)
    cuthistory.save(tmp_path,candidate)
    cuthistory.save(tmp_path,candidate,"需返修","镜头断开")
    cuthistory.save(tmp_path,candidate)
    candidate.write_bytes(b"next")
    second=file_sha256(candidate)
    cuthistory.save(tmp_path,candidate)
    assert cuthistory.playback(tmp_path,first).read_bytes()==b"first"
    assert cuthistory.playback(tmp_path,second).read_bytes()==b"next"
    rows=cuthistory.listing(tmp_path,{})
    assert len(rows)==2
    assert next(r for r in rows if r["id"]==first)["note"]=="镜头断开"
    assert cuthistory.playback(tmp_path,"../rendering") is None
    assert cuthistory.playback(tmp_path/"other",first) is None


def test_missing_legacy_file_has_no_dead_link(tmp_path):
    from workbench import cuthistory
    work=tmp_path/media.WORK
    work.mkdir()
    (work/"待核验成片.json").write_text(json.dumps(dict(file="待核验/本集_精剪_BGM.mp4",sha256="a"*64)))
    rows=cuthistory.listing(tmp_path,{"error":"历史复核意见"})
    assert len(rows)==1 and not rows[0]["available"] and rows[0]["note"]=="历史复核意见"
    assert cuthistory.playback(tmp_path,"a"*64) is None
    assert not (tmp_path/cuthistory.ARCHIVE).exists()
