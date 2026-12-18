"""Director boundary, permanent reminders, file locks and legacy V2 migration."""
import csv
import io
import json
from pathlib import Path

import pytest

from test_social_publisher import bound_env, fixture, status, supply
from test_topic_summaries import card
from workbench import finecutmedia, remake_catalog, spanalysis, spexport, spfeedback, spremakes, spworks, topicresearch
from workbench.db import dumps, transaction
from workbench.errors import Conflict, Rejected
from workbench.service import Workbench
from workbench.storage import sha256_bytes


def remakes(env,pid):
    store = spexport.RemakeStore(env.wb.store.root,env.wb)
    f=io.StringIO()
    writer=csv.writer(f)
    writer.writerow(spremakes.COLUMNS)
    for n in range(8):
        code,sid = f"R{n+1:02d}",f"rmk_test{n}"
        file = store._dir(sid)/"finecut"/(sid+"_成片.mp4")
        file.parent.mkdir(parents=True)
        local = f"movie{n}".encode()
        file.write_bytes(local)
        published = local if n<4 else local+b"-published"
        st=dict(id=sid,code=code,projectId=pid,title=code,step=5,segments=[],videos={},
                finecut=dict(renderedAt=1,outputVideo=str(file),renderClips=[]))
        (file.parent.parent/"state.json").write_text(dumps(st))
        writer.writerow([spworks.PROJECT,code,sid,"同文件" if n<4 else ("转码" if n<7 else "不同剪辑"),
                         f"W{n+1:03d}","V"+str(n),sha256_bytes(published),len(published),sha256_bytes(local)])
    return store,f.getvalue()


@pytest.mark.parametrize("import_first",[True,False])
def test_whole_batch(tmp_path,monkeypatch,import_first):
    env,pid=bound_env(tmp_path)
    wb=env.wb
    store,text=remakes(env,pid)
    calls,body=supply(monkeypatch,env,pid)
    body.update(version=12)
    body["works"][0]["outcomes"][0].update(weight=0)
    body["works"][1]["outcomes"][0].update(weight=None,state="unavailable")
    for n in range(58):
        uid="N"+str(n)
        if n<28:
            eid=wb.create_episode(pid,f"E{n+1:02d}")["episodeId"]
            with transaction(wb.db_path) as db:
                spworks.identity(db,pid,"episode:"+eid,saved=uid)
                if not n:
                    db.execute("INSERT INTO episode_archive VALUES(?,1)",(eid,))
        body["works"].append(dict(work_uid=uid,outcomes=[dict(scope="all",window="latest",weight=20,state="scored")]))
    def sync():
        spfeedback.sync(wb,pid,lambda _:None)
    if not import_first:
        sync()
    def link(stamp=None):
        return spremakes.associate(wb,pid,text,stamp)
    preview=link()
    assert not preview["conflicts"] and preview["inserted"]==0 and not list(store.root.glob("*/finecut/*.lock"))
    assert preview["counts"]["sp_edition"]["new"]==12
    assert preview["counts"]["sp_work"]["new"]==8
    assert link(preview["fingerprint"])["inserted"]==20
    if import_first:
        sync()
    assert link(link()["fingerprint"])["inserted"]==0
    with env.db() as db:
        assert len(spfeedback.received_sources(db,pid))==36
        assert len(spanalysis.evidence(db,pid)["works"])==66
        assert db.execute("SELECT count(*) FROM topic_publication").fetchone()[0]==0
        assert db.execute("SELECT count(*) FROM topic").fetchone()[0]==0
    for status,expected in [("all",27),("archived",1)]:
        episodes=wb.project_episode_page(pid,status=status,page_size=50)["episodes"]
        assert sum(ep["receivedFeedback"] for ep in episodes)==expected
    assert sum(r["receivedFeedback"] for r in remake_catalog.cards(store,pid))==8
    monkeypatch.setattr(spexport,"probe_video",lambda _:dict(hasVideo=True,duration=60,width=720,height=1280))
    for sid,uid in (("rmk_test0","W001"),("rmk_test7","W008")):
        m=spexport.export(wb,"remake",sid,"1")["manifest"]
        assert m["work_uid"]==uid
        assert (m["version_uid"]=="V0")== (sid=="rmk_test0")
    with transaction(wb.db_path) as db:
        db.execute("UPDATE sp_feedback_v2 SET invalid_through=version")
    Workbench(wb.store.root,wb.executors)
    with env.db() as db:
        assert len(spfeedback.received_sources(db,pid))==36 and not spanalysis.evidence(db,pid)["works"]
        assert db.execute("SELECT COUNT(*) FROM sp_edition").fetchone()[0]==12
    assert calls==["/status","/versions/12"]


def test_previews_and_concurrency(tmp_path):
    env,pid=bound_env(tmp_path)
    wb=env.wb
    store,text=remakes(env,pid)
    with pytest.raises(Rejected):
        spremakes.associate(wb,pid,text.replace("work_uid","target,work_uid"))
    stamp=spremakes.associate(wb,pid,text)["fingerprint"]
    folder=store._dir("rmk_test0")/"finecut"
    with finecutmedia.exclusive(folder) as acquired:
        assert acquired
        with pytest.raises(Conflict):
            spremakes.associate(wb,pid,text,stamp)
        with pytest.raises(Conflict):
            spexport.export(wb,"remake","rmk_test0","1")
    with transaction(wb.db_path) as db:
        spworks.identity(db,pid,"remake:rmk_test7")
    with pytest.raises(Conflict):
        spremakes.associate(wb,pid,text,stamp)
    (folder/"rmk_test0_成片.mp4").write_bytes(b"changed")
    assert len(spremakes.associate(wb,pid,text)["conflicts"])==2
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM sp_work").fetchone()[0]==1
        assert not db.execute("SELECT * FROM sp_edition").fetchall()


def test_same_version_switch_and_legacy_copy(tmp_path,monkeypatch):
    env,pid=bound_env(tmp_path)
    wb=env.wb
    old=json.loads((spfeedback.CONTRACTS/"examples/feedback-v2.json").read_text())
    old["version"]=9
    old["works"][0].update(work_uid="legacy",outcomes=[dict(scope="all",window="D1",summary="private-27.89%")])
    with transaction(wb.db_path) as db:
        db.execute("INSERT INTO sp_feedback_v2 VALUES(?,?,?,?,?,?,?,?,?)",
                   (pid,spworks.PROJECT,0,dumps(status(9)),"2025-01-01T00:00:00+08:00",9,dumps(old),"[]","2025-01-01T00:00:00+08:00"))
        spworks.identity(db,pid,"history:legacy",saved="legacy")
    turn=wb.start_topic_research(pid,"故事","codex","legacy",candidate_count=1,online=False)
    rid=turn["turnId"]
    legacy=dict(old,platform="project")
    with transaction(wb.db_path) as db:
        db.execute("UPDATE sp_research SET evidence=? WHERE turn=?",(dumps(legacy),rid))
        reply=dumps([dict(card(),feedbackUse=dict(reason="private-27.89%",sources=[dict(group="works",index=0),dict(group="references",index=2)]))])
        db.execute("UPDATE free_turn SET reply=?,status='succeeded' WHERE id=?",(reply,rid))
        header,_=wb.store.load_manifest(f"runs/{rid}/input-manifest.json")
        header["operatingFeedback"]=legacy
        entries=wb.store.manifest_texts(header)+[dict(role="operating_feedback",name="旧依据",text="private-27.89%")]
        digest,_=wb.store.freeze(rid,header,entries)
        db.execute("UPDATE free_turn SET input_hash=? WHERE id=?",(digest,rid))
    assert "private-27.89%" not in dumps(wb.topic_researches(pid))
    out=tmp_path/"copy"
    wb.export_project_folder(pid,str(out))
    copy=Workbench(out,{})
    for view in (wb, copy):
        data = view.topic_researches(pid)
        assert "private-27.89%" not in dumps(data)
        assert data["runs"][0]["candidates"][0]["legacyCitations"]==[dict(work="legacy"),dict(external=3)]
    assert all(b"private-27.89%" not in f.read_bytes() for f in out.rglob("*") if f.is_file())
    assert "private-27.89%" in (wb.store.run_dir(rid)/"input-manifest.json").read_text()
    calls,body=supply(monkeypatch,env,pid)
    body.update(fixture(9))
    assert spfeedback.snapshot(wb,pid) is None
    for _ in range(2):
        spfeedback.sync(wb,pid,lambda _:None)
    assert calls==["/status","/versions/9","/status"]
    assert json.loads(spfeedback.snapshot(wb,pid)["body"])==body
    with env.db() as db:
        assert "history:legacy" in spfeedback.received_sources(db,pid)


def test_one_citation_one_result():
    data=fixture(12)
    data["works"][0]["outcomes"]=[dict(scope="all",window="D7",weight=0,state="scored"),
                                  dict(scope="youtube",window="latest",weight=88,state="scored"),
                                  dict(scope="instagram",window="D1",weight=None,state="unavailable")]
    spfeedback.validate(data,12)
    refs=topicresearch.feedback_sources(data)
    assert refs["F1"]["weight"]==0 and refs["F2"]["scope"]=="youtube"
    assert refs["F2"]["weight"]==88 and refs["F2"]["version"]==12
    assert refs["F3"]["work_uid"]=="W002"
    assert refs["D1"]["labels"]==data["directions"][0]["labels"]
    for extra in ("counts","references","reason","summary","url"):
        with pytest.raises(Rejected):
            spfeedback.validate(dict(data,**{extra:[]}),12)


def test_fresh_remake_takes_identity_before_export(tmp_path,monkeypatch):
    from workbench import remake
    env,pid=bound_env(tmp_path)
    wb=env.wb
    store=remake.RemakeStore(wb.store.root,wb)
    video=tmp_path/"fixture.mp4"
    video.write_bytes(b"source")
    monkeypatch.setattr(store,"_resolve_role",lambda *_:None)
    info=dict(hasVideo=True,width=720,height=1280,duration=60,hasAudio=False,aspect="9:16")
    monkeypatch.setattr(remake,"probe_video",lambda _:dict(info))
    monkeypatch.setattr(spexport,"probe_video",lambda _:dict(info))
    monkeypatch.setattr(remake,"detect_cuts_and_waveform",lambda *a,**kw:dict(
        threshold=1,sceneCuts=[],silencePoints=[],waveform=[],segments=[]))
    st=store.create_session(video_bytes_path=video,original_filename="fixture.mp4",project_id=pid,
                            project_name="PUGGY ROOM",models=dict(imageProvider="offline",imageModel="fixture"))
    uid=st["publishingWork"]
    sid=st["id"]
    movie=store._dir(sid)/"finecut"/(sid+"_成片.mp4")
    movie.parent.mkdir(exist_ok=True)
    movie.write_bytes(b"published")
    st.update(step=5,finecut=dict(renderedAt=1,outputVideo=str(movie),renderClips=[]))
    store.save(st)
    first=spexport.export(wb,"remake",sid,"1")["manifest"]
    assert first["work_uid"]==uid and not remake_catalog.cards(store,pid)[0]["receivedFeedback"]
    _,body=supply(monkeypatch,env,pid)
    body["works"]=[dict(work_uid=uid,outcomes=[])]
    spfeedback.sync(wb,pid,lambda _:None)
    assert not remake_catalog.cards(store,pid)[0]["receivedFeedback"]
    body.update(version=2)
    body["works"][0]["outcomes"].append(dict(scope="all",window="D1",weight=None,state="unavailable"))
    spfeedback.sync(wb,pid,lambda _:None)
    movie.write_bytes(b"new cut")
    second=spexport.export(wb,"remake",sid,"1")["manifest"]
    assert second["work_uid"]==uid and second["version_uid"]!=first["version_uid"]
    assert remake_catalog.cards(store,pid)[0]["receivedFeedback"]


def test_older_sync_response_cannot_replace_newer(tmp_path,monkeypatch):
    env,pid=bound_env(tmp_path)
    wb=env.wb
    calls,body=supply(monkeypatch,env,pid)
    body.update(version=12)
    fetch=spfeedback.fetch
    def delayed(token,path):
        monkeypatch.setattr(spfeedback,"fetch",fetch)
        spfeedback.sync(wb,pid,lambda _:None)
        return status(9),None
    monkeypatch.setattr(spfeedback,"fetch",delayed)
    spfeedback.sync(wb,pid,lambda _:None)
    assert calls==["/status","/versions/12"] and spfeedback.snapshot(wb,pid)["version"]==12
