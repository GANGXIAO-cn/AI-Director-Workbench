"""Offline director retry of one exhausted storyboard edit."""
import json

import pytest

from test_continuous_finishing import finishing_fixture
from test_revision_review import discussion
from workbench.continuous import Halt
from workbench.errors import Conflict
from workbench.executors.fake import directed, sections
from workbench.stressrepairs import adopted


@pytest.fixture
def exhausted(tmp_path, monkeypatch):
    env,case,cid,_ = finishing_fixture(tmp_path)
    wb,eid,plan=env.wb,case["eid"],case["plan"]
    plan["segments"][0]["strategy"]="grid"
    plan_id,_=env.save_adopt(eid,"plan",plan,"local-grid")
    with env.db() as db:
        base=adopted(db,eid)
        stamp=wb._continuous_user_stamp(db,eid,wb._continuous_record(cid)["cursor"]["ownedRuns"])
    wb._continuous_cursor(cid,stage="plan",progressStage="plan",base=base,userStamp=stamp,pendingUserChange=False)
    grids=wb._grid_artwork(cid,eid,plan_id)
    shots=[s["id"] for s in plan["shots"] if s["segment"]=="G01"]
    reviews=[]
    def dispatch(req):
        if "第一张是本段九宫格" in req.prompt:
            material=json.loads(sections(req.prompt)["judgment_materials"])
            reviews.append([s["id"] for s in material["shots"]])
            if len(reviews)==1:
                return discussion(req,I1=dict(action="repair",shotIds=shots[:1],reason="只修第一镜遮挡"))
            return discussion(req,I1=dict(action="use",reason="第一镜通过"))
        return directed(req,"codex")
    env.codex.script=[dispatch]*20
    env.images.cannot_retrieve=lambda _:True
    env.images.script=["timeout"]*3
    calls=[]
    submit=env.images.submit
    def tracked(req):
        calls.append((req["prompt"],req["inputs"],req["operation"]))
        return submit(req)
    monkeypatch.setattr(env.images,"submit",tracked)
    def advance(current):
        assert current==cid
        wb._review_board_grids(cid,eid,plan_id,wb._continuous_record(cid)["cursor"]["gridArtwork"])
        return wb._continuous_record(cid)
    monkeypatch.setattr(wb,"_advance_continuous",advance)
    for n in range(3):
        with pytest.raises(Halt):
            advance(cid)
        block,=wb._continuous_record(cid)["cursor"]["blocks"]
        bid,=block["batchIds"]
        latest=wb.batch_view(bid)["requests"][-1]
        assert wb.changed_continuous_runs(latest["ended_at"]+100*(n+1))==([cid] if n<2 else [])
    assert wb._continuous_record(cid)["state"]=="failed"
    assert len(calls)==3 and reviews==[shots]
    assert not any(r["asset_version_id"] for r in wb.batch_view(bid)["requests"])
    return env,eid,cid,bid,latest["id"],calls,reviews,shots,grids


def test_director_can_retry_only_the_exhausted_grid_once(exhausted):
    env,eid,cid,bid,request,calls,reviews,shots,grids=exhausted
    wb=env.wb
    assert wb.continuous_view(eid).get("gridRetry")==dict(segment="G01",requestId=request)
    wb.resume_continuous_precheck(cid,retry_image_request=request)
    with pytest.raises(Conflict):
        wb.resume_continuous(cid,"stale",retry_image_request=wb.batch_view(bid)["requests"][0]["id"])
    result=wb.resume_continuous(cid,"approved",retry_image_request=request)
    current=result["cursor"]["gridArtwork"]["G01"]
    assert current["versionId"]!=grids["G01"]["versionId"] and current["checkedShotUse"]
    assert reviews==[shots,shots[:1]] and len(calls)==4 and all(c==calls[0] for c in calls)
    assert calls[0][2]=="edit"
    rows=wb.batch_view(bid)["requests"]
    assert [r["state"] for r in rows]==["unknown"]*3+["succeeded"]
    assert rows[-1]["replaces_id"]==request
    assert rows[-1]["asset_version_id"]==current["versionId"]
    wb.resume_continuous(cid,"approved",retry_image_request=request)
    with pytest.raises(Conflict):
        wb.resume_continuous(cid,"other-click",retry_image_request=request)
    assert len(calls)==4 and wb.continuous_view(eid).get("gridRetry") is None


def test_late_image_prevents_manual_retry(exhausted):
    env,eid,cid,bid,request,calls,*_=exhausted
    env.images.cannot_retrieve=lambda _:False
    assert env.wb.continuous_view(eid).get("gridRetry") is None
    with pytest.raises(Conflict):
        env.wb.resume_continuous(cid,"late",retry_image_request=request)
    assert len(calls)==3 and len(env.wb.batch_view(bid)["requests"])==3


def test_manual_retry_does_not_reset_automatic_allowance(exhausted):
    env,eid,cid,bid,request,calls,*_=exhausted
    env.images.script=["timeout"]
    with pytest.raises(Halt):
        env.wb.resume_continuous(cid,"one",retry_image_request=request)
    latest=env.wb.batch_view(bid)["requests"][-1]
    assert env.wb.changed_continuous_runs(latest["ended_at"]+500)==[]
    assert env.wb._continuous_record(cid)["state"]=="failed"
    assert len(calls)==4 and len(env.wb.batch_view(bid)["requests"])==4
    assert env.wb.continuous_view(eid)["gridRetry"]["requestId"]==latest["id"]


def test_explicit_failure_stops_after_one_manual_send(exhausted):
    env,eid,cid,bid,request,calls,*_=exhausted
    env.images.script=["insufficient"]
    with pytest.raises(Halt):
        env.wb.resume_continuous(cid,"one",retry_image_request=request)
    assert env.wb._continuous_record(cid)["state"]=="failed"
    assert len(calls)==4 and env.wb.batch_view(bid)["requests"][-1]["state"]=="failed"
    assert not env.wb.continuous_view(eid).get("gridRetry")
