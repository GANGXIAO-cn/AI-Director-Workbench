"""Isolated production handoffs. No network, production episode or model."""
import json
from types import SimpleNamespace

import pytest

from workbench import videoreview, videosegment
from workbench.storage import canonical, file_sha256
from test_video_audio_evidence import review_fixture
from test_h3rework import ORIGINAL, EDIT, OLD, NEW, frozen_board, prior_submission
from test_videoformats import TEXT
from test_image_assess import fixture as image_fixture


def rework(quote):
    return dict(action="局部返工", reason="画面里门从未打开，无法剪出进门", reworkBasis="visual",
                affectedShots=[1], localChange="先开门再进屋", promptQuote=quote,
                likelyCause="起点和终点挤在一起", strategy="拆开动作让观众先看到门洞")


@pytest.mark.parametrize("fal", [True, False])
def test_segment_uses_exact_receipt_not_board_and_reuses_decision(tmp_path, monkeypatch, fal):
    out, calls = review_fixture(tmp_path, monkeypatch, [dict(action="采用", reason="能看清门打开")])
    state = json.loads((out/"trial.json").read_bytes())
    picture = tmp_path/"door.png"
    picture.write_bytes(b"mock reference")
    digest = file_sha256(picture)
    (tmp_path/"00_图文对照.html").write_text("")
    episode = dict(schema_version=2, segments=[dict(id="A", references=[dict(asset_id="door",upload_order=1)])],
                   assets=[dict(id="door",type="image",sha256=digest,path=picture.name)])
    (tmp_path/"episode.json").write_bytes(canonical(episode))
    manifest = json.loads((tmp_path/"manifest.json").read_bytes())
    manifest["files"]["episode.json"] = file_sha256(tmp_path/"episode.json")
    (tmp_path/"manifest.json").write_bytes(canonical(manifest))
    if fal:
        state.update(binding=dict(protocol="fal-queue"), prompt=TEXT, references=dict(image=[digest]),
                     params=dict(image_urls=["private-address"]))
    else:
        state.update(files=dict(door="private-address"), nodeInfoList=[
            dict(nodeId="263",fieldName="text",fieldValue=ORIGINAL),
            dict(nodeId="1",fieldName="image",fieldValue="private-address")])
    (out/"trial.json").write_bytes(canonical(state))
    for _ in range(2):
        videosegment.review(tmp_path, "d", "A", out)
    assert [c.purpose for c in calls] == ["video_review","video_decision"]
    key = "courier stops" if fal else "The door opens."
    assert key not in calls[0].prompt and key in calls[1].prompt
    assert '"action": "关门"' not in calls[1].prompt and "private-address" not in calls[1].prompt
    assert picture in calls[1].images and picture not in calls[0].images


def test_no_unverified_prompt_quote_and_diagnosis_kept(tmp_path, monkeypatch):
    out, calls = review_fixture(tmp_path, monkeypatch, [rework("Imaginary line."),rework("The door opens.")])
    state = json.loads((out/"trial.json").read_bytes())
    state.update(nodeInfoList=[dict(nodeId="263",fieldName="text",fieldValue=ORIGINAL)])
    (out/"trial.json").write_bytes(canonical(state))
    for _ in range(2):
        result = videosegment.review(tmp_path,"d","A",out)
        assert result["visualReview"]["diagnosis"]["promptQuote"] == "The door opens."
    assert [c.purpose for c in calls] == ["video_review","video_decision","video_decision"]


def test_rework_handoff_includes_prior_attempt_and_diagnosis(tmp_path, monkeypatch):
    calls = []
    def start(req):
        calls.append(req)
        result = dict(edits=[EDIT]) if req.purpose=="revise" else dict(action="确认提交",reason="已落实")
        return SimpleNamespace(ok=True, structured=result)
    monkeypatch.setattr(videosegment,"episode_expert",lambda *_:(SimpleNamespace(start=start),{},{},None))
    monkeypatch.setattr(videosegment,"load_segment",lambda *_:(dict(prompt=ORIGINAL,refs=[]),{},{}))
    frozen_board(tmp_path,monkeypatch,[dict(id=str(i),segment="A",order=i) for i in [1,2]])
    for n,text in enumerate([ORIGINAL.replace(OLD, "The scooter vanishes."),ORIGINAL]):
        path = tmp_path/f"round-{n}"
        prior_submission(path,text)
        (path/"expert").mkdir()
        decision = dict(reason="滑板未经过" if n==0 else "缺少位置", affectedShots=[2],
                        localChange="[Shot 2] 指明经过位置", diagnosis=dict(promptQuote=OLD,likelyCause="方位不明确",strategy="固定参照物") if n else {})
        (path/"expert/visual-review.json").write_bytes(canonical(dict(visualReview=decision)))
    for _ in range(2):
        prepared,_=videosegment.prepare(tmp_path,"d","A",[],{},tmp_path/"round-2",["[Shot 2] 指明经过位置"])
        assert prepared[0]["prompt"] == ORIGINAL.replace(OLD,NEW)
    assert [r.purpose for r in calls] == ["revise","prompt_confirmation"]
    for req in calls:
        assert "方位不明确" in req.prompt and "The scooter vanishes." in req.prompt and "滑板未经过" in req.prompt


def test_image_review_uses_edit_order_and_reference(tmp_path):
    env,eid,vid = image_fixture(tmp_path)
    job=env.wb.create_batch(eid,'fake-image','edit',[dict(prompt='门铃贴在门板右侧',inputs=[vid],
        target=dict(name='门铃修订',category='prop'),segments=[])],'64x64',command_id='edit-order')
    env.wb.authorize_batch(job['batchId'],job['summaryHash'],'authorize')
    env.wb.execute_batch(job['batchId'])
    candidate=env.wb.batch_view(job['batchId'])['requests'][0]['asset_version_id']
    run=env.wb.prepare_image_assess(eid,[candidate],'check-order',need_key='bell',expert07=True)
    entries=env.wb.run_manifest(run['runId'])['manifest']['inputs']
    assert any(e.get('role')=='reference_image' and e['sourceSha256']==env.wb.asset_version(vid)['sha256'] for e in entries)
    assert any('门铃贴在门板右侧' in env.wb.store.read_blob(e['sha256']).decode() for e in entries if not e.get('binary'))


def test_movie_expert_gets_executed_edit_without_script_redraft(tmp_path,monkeypatch):
    out,calls=review_fixture(tmp_path,monkeypatch,[dict(action="pass",reason="流畅"),dict(action="adopt",reason="清楚")])
    def verdict(data,delivery,role,purpose,folder,prompt,schema,images):
        calls.append(SimpleNamespace(prompt=prompt))
        return dict(result=dict(action="adopt" if role=="expert" else "pass",reason="清楚"))
    monkeypatch.setattr(videoreview,"media_verdict",verdict)
    context=dict(script=dict(action="仅早期脚本"),cuts=[dict(segment="A")],
                 execution=dict(clips=[dict(segment="A",out0=0,out1=4)],bgmSha256="music-version"))
    videoreview.verify_movie(tmp_path,"d",out/"result.mp4",tmp_path/"movie",context)
    assert "仅早期脚本" in calls[0].prompt and "仅早期脚本" not in calls[1].prompt
    assert "music-version" in calls[1].prompt and "未试听" in calls[1].prompt


def test_changed_take_only_repeats_expert_comparison(tmp_path,monkeypatch):
    out,calls=review_fixture(tmp_path,monkeypatch,[dict(action="采用",reason="清楚") for _ in range(2)])
    state=json.loads((out/"trial.json").read_bytes())
    for text in (ORIGINAL, ORIGINAL, ORIGINAL.replace(OLD,NEW)):
        state.update(nodeInfoList=[dict(nodeId="263",fieldName="text",fieldValue=text)])
        (out/"trial.json").write_bytes(canonical(state))
        videosegment.review(tmp_path,"d","A",out)
    assert [r.purpose for r in calls]==["video_review","video_decision","video_decision"]
    assert OLD in calls[1].prompt and NEW in calls[2].prompt


def test_executed_edit_only_lists_selected_output_and_music():
    inputs=dict(clips=[dict(segment=s,sha256="version-"+s) for s in ("a","b")],bgmSha256="song")
    timeline=dict(clips=[dict(out0=0,out1=3),dict(out0=3,out1=6)],
                  music=[dict(out0=0,out1=3,bgm0=4),dict(out0=3,out1=6,bgm0=9)])
    result=videoreview.executed_edit(inputs,[dict(segment="a"),dict(segment="b")],timeline,[1])
    assert result["clips"]==[dict(segment="b",sha256="version-b",out0=3,out1=6)]
    assert result["music"]==[timeline["music"][1]] and result["bgmSha256"]=="song"


def test_bound_frame_replaces_old_image_and_preserves_label(tmp_path):
    from workbench import reviewinputs
    sheets=tmp_path/"expert/work"
    sheets.mkdir(parents=True)
    image=tmp_path/"state-frame-1.png"
    image.write_bytes(b"selected frame")
    digest=file_sha256(image)
    binding=dict(source="A",slot=1,imageHash=digest,seconds=1.4,note="开门位置")
    refs,paths=reviewinputs.references(tmp_path,{},dict(assets=[]),dict(references=dict(image=[digest])),
                                      TEXT,[binding],[sheets/"frames-1.jpg"],True)
    assert paths==[image] and refs[0]["label"]=="Image 1" and refs[0]["source"]=="A"


def test_director_cut_and_only_its_shot_are_in_expert_evidence(tmp_path):
    from workbench.bundledfinecut import reviewed_execution
    plan=dict(cuts=[dict(segment=s,start=0,end=5) for s in "AB"])
    edit=dict(clips=[plan["cuts"][0],dict(segment="B",start=1,end=4,source_db=-6)],gain=-8,
              reframes=[dict(segment=s,start=2,end=3,zoom=1.1) for s in "AB"])
    (tmp_path/"edit.json").write_bytes(canonical(edit))
    (tmp_path/"request.json").write_bytes(canonical(dict(
        clips=[dict(segment=s,sha256="version-"+s,file="private") for s in "AB"],bgmSha256="score")))
    timeline=dict(clips=[dict(out0=0,out1=5),dict(out0=5,out1=8)])
    actual=reviewed_execution(tmp_path,plan,timeline,[1])
    assert actual["clips"]==[dict(segment="B",start=1,end=4,source_db=-6,sha256="version-B",out0=5,out1=8)]
    assert actual["reframes"]==edit["reframes"][1:] and actual["gain"]==-8 and actual["bgmSha256"]=="score"
