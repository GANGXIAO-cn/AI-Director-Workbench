"""Selected roles survive schema retries, image input and recovery from an old failed rebuild."""
import json

import httpx
import pytest

from helpers import Env
from test_continuous_wake import run_record
from test_image_assess import fixture, assessment, reply
from workbench.db import transaction
from workbench.executors.fake import official_segment_text, draft, STORY


def test_production_page_and_worker_use_same_saved_roles(tmp_path):
    from workbench.videosegment import episode_expert

    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(segments={"G01": [6000]})
    eid = case["eid"]
    delivery = case["delivery"]["deliveryId"]
    wb.save_stage_executor(env.art(eid, "prompts")["id"], "create", "codex", "original-writer")
    assert wb.film_executors(eid, "package")["create"]["model"] == "original-writer"
    wb.save_episode_expert(eid, "codex", "episode-expert")
    for stage in ("package", "finecut"):
        for role in ("create", "review"):
            wb.save_film_executor(eid, stage, role, "antigravity", stage + role)
    for stage in ("package", "finecut"):
        shown = wb.film_executors(eid, stage)
        for role, model in (("create", "finecutcreate"), ("review", "finecutreview"), ("expert", "episode-expert")):
            executor, selection, _, _ = episode_expert(wb.store.root, delivery, role, stage)
            assert executor is wb.executors[shown[role]["provider"]]
            assert selection["model"] == shown[role]["model"] == model
    with env.db() as db:
        assert wb._stage_executors(db, eid, "prompts")["create"]["model"] == "finecutcreate"


@pytest.mark.parametrize("at_cap", [False, True])
def test_legacy_recovery_submits_complete_draft_to_selected_reviewer(tmp_path, at_cap):
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode(plan=dict(create=dict(provider='codex'), review=dict(provider='antigravity',model='review-model')))
    cid = run_record(env, eid, stage='story')
    owned = []
    versions = []
    # Four independent legacy requests were queued before any draft existed.
    variants=[dict(title='A',synopsis='A'),dict(title='B',synopsis='B'),STORY,dict(synopsis='尚未起标题的恢复草稿')]
    if not at_cap:
        variants[1] = dict(synopsis="另一个缺标题草稿")
    jobs=[wb.create_task(eid,'story','历史草稿 '+str(i+1)) for i in range(len(variants))]
    for fields,job in zip(variants,jobs):
        env.codex.script = [lambda req, fields=fields: draft(req, **fields)]
        owned.append(job['runId'])
        wb._continuous_cursor(cid,ownedRuns=owned)
        wb.execute_run(job['runId'])
        versions.append(env.art(eid,'story')['versions'][-1]['id'])
    wb._continuous_cursor(cid,ownedRuns=owned,runId=owned[-1],repairHistory={'story:story':[dict(method='rebuild',reason='会话隔离未验证')]})
    wb._continuous_update(cid,state='failed')
    with transaction(wb.db_path) as db:
        wb._claim_resume(db,cid)
    wb._continuous_stage(cid,'story')
    art=env.art(eid,'story')
    assert art['adopted_version_id']==versions[2] and len(art['versions'])==4
    if at_cap:
        assert not env.ag.calls and len(env.codex.calls) == 4
        return
    assert env.ag.calls[-1].model=='review-model' and env.ag.calls[-1].session_mode=='ephemeral'
    creative=[req for req in env.codex.calls if req.purpose!='expert_rule']
    assert len(creative)==5
    assert '退回写稿人' in creative[-1].prompt


def test_image_assessment_uses_episode_expert_and_actual_image(tmp_path):
    env,eid,vid=fixture(tmp_path)
    env.ag.reads_images=True
    env.wb.save_episode_expert(eid,'antigravity','vision-expert')
    env.ag.script=[reply([assessment(vid)])]
    result=env.wb.assess_images(eid,[vid],'chosen-expert',need_key='bell')
    assert result[0]['versionId']==vid
    assert env.ag.calls[-1].model=='vision-expert' and env.ag.calls[-1].images


def test_configured_api_draft_through_normal_dispatch(tmp_path,monkeypatch):
    wb=Env(tmp_path).wb
    pid=wb.save_provider('测试服务','http://localhost:8022/v1','local')['id']
    provider='api:'+pid
    sent=[]
    real_client=httpx.Client

    def handle(request):
        sent.append(json.loads(request.content))
        assert request.url.path=='/v1/chat/completions'
        body=json.dumps({'changes':[{'field':key,'value':value} for key,value in STORY.items()]},ensure_ascii=False)
        return httpx.Response(200,json={'model':'reported-test-model','choices':[{'message':{'content':body}}]})

    monkeypatch.setattr(httpx,'Client',lambda **kw:real_client(transport=httpx.MockTransport(handle),**kw))
    project=wb.create_project('_template','测试')['projectId']
    eid=wb.create_episode(project,'E01')['episodeId']
    slot={'provider':provider,'model':'my/chosen-model','effort':'high'}
    wb.start_episode(eid,'idea',{'create':slot,'review':slot,'expert':slot},idea_text='雨伞')
    job=wb.create_task(eid,'story','写故事')
    wb.execute_run(job['runId'])
    with transaction(wb.db_path) as db:
        run=db.execute('select status,provider,requested_model,reported_model from run where id=?',(job['runId'],)).fetchone()
    assert tuple(run)==('succeeded',provider,'my/chosen-model','reported-test-model')
    assert len(sent)==1 and sent[0]['model']==slot['model'] and sent[0]['reasoning_effort']=='high'


def test_saved_keys_survive_a_fresh_process(tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys
    from workbench.videoqueue import VideoQueue

    env = Env(tmp_path)
    wb = env.wb
    queue = VideoQueue(wb.store.root)
    queue.account("studio", "https://www.runninghub.cn", "plus", 1, "running-test-key")
    ident = wb.save_provider("云模型", "https://api.example/v1", "bearer")["id"]
    wb.set_provider_key(ident, 1, "model-test-key")
    assert wb.credentials.path.stat().st_mode & 0o777 == 0o600
    verify = """
import sys
from pathlib import Path
from workbench.service import Workbench
from workbench.videoqueue import VideoQueue
from workbench.executors.chat_api import ChatAPIExecutor
data = Path(sys.argv[1])
wb = Workbench(data, {})
api = wb.api_providers()[0]
assert api['keyConfigured']
executor = wb.executors['api:' + api['id']]
assert executor.key(executor.config()) == 'model-test-key'
queue = VideoQueue(data)
assert queue.accounts()[0]['connected']
with queue.db() as db:
    assert queue.key(db.execute('select * from account').fetchone()) == 'running-test-key'
"""
    subprocess.run([sys.executable, "-c", verify, str(wb.store.root)], check=True,
                   env={**os.environ, "PYTHONPATH":str(Path(__file__).resolve().parents[1])})


def test_queued_and_mid_batch_writes_follow_episode_selection(tmp_path, monkeypatch):
    from threading import Event
    from workbench import requestimages
    from test_continuous_finishing import finishing_fixture
    from workbench.executors.fake import sections
    env,case,_,_=finishing_fixture(tmp_path,through_plan=True)
    wb,eid=env.wb,case['eid']
    job=wb.create_task(eid,'prompts','逐段起草',rebuild=True,prompt_images=False)
    wb.save_film_executor(eid,'finecut','create','antigravity','first')
    # Force the save between preparation and dispatch. Neither a scheduler race nor
    # a serial implementation can make this pass by accident.
    prepared, saved = Event(), Event()
    original = requestimages.executor_images
    def before_dispatch(store, executor, req):
        result = original(store, executor, req)
        if req.run_id == job['runId'] and 'G02' in json.loads(sections(req.prompt)['prompt_scaffold']):
            prepared.set()
            assert saved.wait(5)
        return result
    monkeypatch.setattr(requestimages, 'executor_images', before_dispatch)
    seen=[]
    def write(req):
        sid,=json.loads(sections(req.prompt)['prompt_scaffold'])
        seen.append((sid,req.model))
        if sid=='G01':
            assert prepared.wait(5)
            wb.save_stage_executor(env.art(eid,'plan')['id'],'create','codex','second')
            saved.set()
        return draft(req,segments=json.dumps({sid:dict(txt=official_segment_text(json.loads(sections(req.prompt)["plan_layout"])["shots"], "The dog turns around."), sound={})}))
    env.ag.script=[write];env.codex.script=[write]
    env.drain(job['runId'])
    assert seen==[('G01','first'),('G02','second')]
    with env.db() as db:
        assert db.execute('select status from run where id=?',(job['runId'],)).fetchone()[0]=='succeeded'
        records=[json.loads(r[0]) for r in db.execute('select payload from event where run_id=? order by seq',(job['runId'],))]
    assert [r['model'] for r in records if r.get('type')=='model_dispatch']==['first','second']


def test_legacy_page_choices_inherit_the_last_recorded_change(tmp_path):
    from workbench.filmroles import inherit_saved_roles, saved_roles
    from workbench.storage import canonical, sha256_bytes

    env = Env(tmp_path)
    pid, eid = env.new_episode()
    with transaction(env.wb.db_path) as db:
        for index, (stage, model) in enumerate((('script', 'old'), ('plan', 'new'))):
            db.execute('INSERT OR IGNORE INTO artifact(id,project_id,episode_id,stage) VALUES(?,?,?,?)',
                       (stage, pid, eid, stage))
            aid = db.execute('SELECT id FROM artifact WHERE episode_id=? AND stage=?', (eid,stage)).fetchone()[0]
            slot = dict(provider='codex', model=model, effort=None)
            db.execute('INSERT INTO stage_executor(episode_id,stage,role,selection) VALUES(?,?,?,?)',
                       (eid,stage,'create',json.dumps(slot)))
            payload = dict(artifact=aid,role='create',slot=slot)
            db.execute('INSERT INTO command VALUES(?,?,?,?,?)',
                       (stage,'save_stage_executor',sha256_bytes(canonical(payload)),'{}',index+1))
        inherit_saved_roles(db)
        assert saved_roles(db,eid)['create']['model'] == 'new'
        old_page = env.wb._stage_executors(db,eid,'script')
        assert old_page['create']['model'] == 'new'


def test_closure_uses_kickoff_expert_and_next_retry_uses_updated_expert(tmp_path):
    from workbench.executors.fake import quota_exhausted

    env = Env(tmp_path)
    plan = dict(create=dict(provider="codex", model="writer"),
                review=dict(provider="codex", model="reviewer"),
                expert=dict(provider="antigravity", model="expert-one", effort="low"))
    case = env.full_episode(segments={"G01": [6000]}, plan=plan)
    wb = env.wb
    env.ag.script = [quota_exhausted]
    closure = wb.start_closure(case["delivery"]["deliveryId"], "closure")
    rid = closure["runId"]
    before = wb.run_manifest(rid)["manifest"]
    assert (before["provider"], env.request(rid).model, env.request(rid).effort) == ("antigravity", "expert-one", "low")
    wb.save_episode_expert(case["eid"], "codex", "expert-two", "high")
    retry = wb.retry_run(rid)["runId"]
    env.drain(retry)
    assert (wb.run_manifest(retry)["manifest"]["provider"], env.request(retry).model, env.request(retry).effort) == ("codex", "expert-two", "high")
    assert wb.closure_view(closure["closureId"])["state"] == "open"
    assert wb.run_manifest(rid)["manifest"] == before


def test_retired_cli_uses_default_for_each_role_at_dispatch(tmp_path, monkeypatch):
    from workbench.db import dumps
    from workbench.executors.fake import FakeExecutor

    env = Env(tmp_path)
    wb = env.wb
    env.ag.reads_images = True
    project = env.full_episode(segments={"G01": [6000]})
    eid = project["eid"]
    api = "api:" + wb.save_provider("隔离专家", "http://localhost/v1", "local")["id"]
    wb.executors[api] = FakeExecutor(api)
    # Route to an API selection with no outbound request.
    wb.executors[api].config = lambda: {"binding": "local"}
    defaults = dict(create=dict(provider="antigravity", model="writer", effort="low"),
                    review=dict(provider="codex", model="reviewer", effort="medium"),
                    expert=dict(provider=api, model="expert", effort="high"))
    wb.save_executor_defaults(defaults)
    retired = {role: dict(provider="claude", model="old-model", effort="max") for role in defaults}
    with transaction(wb.db_path) as db:
        db.execute("UPDATE kickoff SET executor_plan=? WHERE episode_id=?", (dumps(retired), eid))
    draft = wb.create_task(eid, "story", "按本集要求修故事")
    env.drain(draft["runId"])
    version = env.art(eid, "story")["versions"][-1]["id"]
    review = wb.submit_review(version, "separate-review")
    with transaction(wb.db_path) as db:
        db.execute("UPDATE run SET provider='claude' WHERE id=?", (review["runId"],))
    child, = wb.execute_run(review["runId"])
    env.drain(child)
    closure = wb.start_closure(project["delivery"]["deliveryId"], "from-old-episode")
    for role, rid in (("create", draft["runId"]), ("review", child), ("expert", closure["runId"])):
        expected = defaults[role]
        req = env.request(rid)
        assert req in wb.executors[expected["provider"]].calls
        assert (req.model, req.effort) == (expected["model"], expected["effort"])
    assert wb.closure_view(closure["closureId"])["state"] == "open"
    assert not env.claude.calls
    from workbench import videosegment
    monkeypatch.delitem(videosegment._workbenches, wb.db_path.resolve(), raising=False)
    for role, expected in defaults.items():
        _, slot, _, _ = videosegment.episode_expert(wb.store.root, project["delivery"]["deliveryId"], role)
        assert slot == expected


@pytest.mark.parametrize("channel,profile", [("h3", "h3"), ("fal", "happywan")])
def test_two_inflight_writers_keep_receipts_next_pair_uses_new_selection(tmp_path, channel, profile):
    from threading import Event
    from workbench.executors.fake import directed, sections

    env = Env(tmp_path)
    wb = env.wb
    ids = ["G01", "G02", "G03", "G04"]
    groups = [[sid] for sid in ids]
    if profile == "happywan":
        # Four minimum groups with a real choice of cut, so the writer changes mid-draft.
        groups = [[sid,sid+"b",sid+"c"] for sid in ids[:3]] + [[ids[3]]]
        env.codex.prompt_groups = groups
    length = 15000 if profile=="happywan" else 8000
    case = env.full_episode(segments={sid:[length] for group in groups for sid in group}, through_plan=True,
                            spec_overrides=dict(videoChannel=channel, videoProfileId=profile))
    eid = case["eid"]
    wb.save_film_executor(eid, "package", "create", "codex", "first")
    job = wb.create_task(eid, "prompts", "逐段起草", prompt_images=False)
    second_started, saved = Event(), Event()
    seen = []

    def write(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        seen.append((sid, req.model))
        if sid == ids[0]:
            assert second_started.wait(5)
            wb.save_film_executor(eid, "finecut", "create", "antigravity", "second")
            saved.set()
        elif sid == ids[1]:
            second_started.set()
            assert saved.wait(5)
        return directed(req, "codex")

    env.codex.script = [write, write]
    env.ag.script = [write, write]
    env.drain(job["runId"])
    assert sorted(seen) == [(sid, "first" if i < 2 else "second") for i, sid in enumerate(ids)]
    with env.db() as db:
        assert db.execute("SELECT status FROM run WHERE id=?", (job["runId"],)).fetchone()[0] == "succeeded"
        records = [json.loads(r[0]) for r in db.execute("SELECT payload FROM event WHERE run_id=? ORDER BY seq", (job["runId"],))]
    sent = [e for e in records if e.get("type") == "model_dispatch"]
    assert [e["model"] for e in sent if e["purpose"] != "prompt_grouping"] == ["first","first","second","second"]
    assert sum(e["purpose"] == "prompt_grouping" for e in sent) == int(profile == "happywan")
    assert all(e["attempt"] == 1 for e in sent)
    versions = env.art(eid, "prompts")["versions"]
    assert len(versions) == 1 and list(versions[0]["content"]["segments"]) == ids
