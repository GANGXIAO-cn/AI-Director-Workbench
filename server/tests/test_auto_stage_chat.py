import json

from helpers import Env
from workbench.executors.fake import draft


def test_convert_discussion_pins_conversation_and_records_confirmed_wording(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    _,eid=env.new_episode()
    vid=env.adopt_story(eid)
    art=env.art(eid,"story")
    options=dict(auto_dialogue=True,workspace_revision=art["revision"],base_version_id=vid)
    talk=wb.create_task(eid,"story","结尾怎样更清楚？",**options)
    env.drain(talk["runId"])
    msg=env.art(eid,"story")["tasks"][-1]["messages"][-1]
    assert json.loads(msg["payload"])["stageDiscussion"]
    later=wb.post_message(talk["taskId"],"另一个思路先搁置","later",**options)
    env.drain(later["runId"])
    wording="结尾保留交接。"
    result=wb.create_task(eid,"story",wording,discussion_id=msg["id"],keep_instruction=True,**options)
    env.drain(result["runId"])
    after=env.art(eid,"story")
    assert after["adopted_version_id"]==vid and len(after["versions"])==2,after["tasks"][-1]["runs"]
    assert wb.director_decisions(eid)[-1]["text"]==wording
    prompt=env.codex.calls[-1].prompt
    assert msg["text"] in prompt and "另一个思路先搁置" not in prompt


def test_missing_scene_requires_explicit_removal(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    _,eid=env.new_episode()
    env.adopt_story(eid)
    scenes=[dict(id="场01",action="看钟"),dict(id="场02",action="推门")]
    vid,_=env.save_adopt(eid,"script",dict(scenes=scenes))
    art=env.art(eid,"script")
    goal="只保留第一场"
    env.codex.scope_verdict=lambda _:dict(scope=json.dumps({'scenes':['场02']}))
    opts=dict(auto_dialogue=True,workspace_revision=art["revision"],base_version_id=vid)
    def response(removed):
        return lambda r:dict(draft(r,scenes=json.dumps(scenes[:1])),directorRequest=goal,reply="",removedIds=removed)
    env.codex.script.extend([response([]),response([])])
    first=wb.create_task(eid,"script",goal,**opts)
    env.drain(first["runId"])
    assert len(env.art(eid,"script")["versions"])==1
    env.codex.script.append(response([dict(field="scenes",id="场02")]))
    second=wb.create_task(eid,"script",goal,**opts)
    env.drain(second["runId"])
    assert len(env.art(eid,"script")["versions"])==2


def test_strict_dialogue_binds_saved_request_without_model_echo(tmp_path):
    from workbench.contracts import Draft202012Validator

    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode()
    art = env.art(eid, "story")
    goal = "把故事写完整"

    def answer(req):
        result = dict(draft(req), kind="draft", reply="", removedIds=[])
        model_reply = {key: value for key, value in result.items() if key in req.schema["properties"]}
        model_reply["changes"] = [{key: value for key, value in change.items() if key != "targetId"}
                                  for change in model_reply["changes"]]
        Draft202012Validator(req.schema).validate(model_reply)
        assert "directorRequest" not in req.prompt
        return model_reply

    env.codex.script = [answer]
    task = wb.create_task(eid, "story", goal, auto_dialogue=True,
                          workspace_revision=art["revision"], base_version_id=None)
    env.drain(task["runId"])
    after = env.art(eid, "story")
    assert len(after["versions"]) == 1
    assert after["adopted_version_id"] is None
    assert after["tasks"][-1]["runs"][-1]["status"] == "succeeded"
    assert len(env.codex.calls) == 1


def test_prompt_question_and_followup_keep_intent(tmp_path, monkeypatch):
    from test_video_groups import grouped_prompt_case
    from workbench.executors.base import ExecOutcome
    c = grouped_prompt_case(tmp_path,monkeypatch)
    env,wb,eid=c.env,c.wb,c.eid
    original=env.art(eid,"prompts")
    calls=[]
    def answer(req):
        calls.append(req)
        return dict(draft(req),kind="discussion",directorRequest="",changes=[],removedIds=[],reply="为了看清帽子。")
    def options():
        return dict(auto_dialogue=True,workspace_revision=env.art(eid,"prompts")["revision"],base_version_id=c.base)
    env.codex.script=[answer]*4
    talk=wb.create_task(eid,"prompts","第二段为什么这么拍？",**options())
    env.drain(talk["runId"])
    assert len(calls)==1 and "交 edits 数组" not in calls[0].prompt and "draft is an OBJECT" not in calls[0].prompt
    assert json.loads(env.art(eid,"prompts")["tasks"][-1]["messages"][-1]["payload"])["stageDiscussion"]
    more=wb.post_message(talk["taskId"],"第二段的草帽要不要换一下？只讨论，不改。","follow",
                         selection={"shot":"S10"},**options())
    env.drain(more["runId"])
    assert len(calls)==2 and all("draft is an OBJECT" not in req.prompt for req in calls)
    assert env.art(eid,"prompts")["versions"]==original["versions"]
    assert not wb.director_decisions(eid)
    def note(req):
        calls.append(req)
        return ExecOutcome(True,text="保留草帽。")
    env.codex.script=[note]*2
    edit=wb.post_message(talk["taskId"],"只改第二段的备注","note",**options())
    env.drain(edit["runId"])
    assert len(calls)==3 and "只交本段修改后的完整备注正文" in calls[-1].prompt
    assert env.art(eid,"prompts")["versions"][-1]["content"]==dict(c.initial["content"],notes="保留草帽。")


def test_question_cannot_be_turned_into_a_writer_by_a_bad_locator(tmp_path,monkeypatch):
    from test_video_groups import grouped_prompt_case
    c=grouped_prompt_case(tmp_path,monkeypatch)
    art=c.env.art(c.eid,"prompts")
    calls=[]
    def wrong(req):
        calls.append(req)
        return dict(draft(req,segments=json.dumps([c.sid])),reply="",directorRequest="",removedIds=[])
    def answer(req):
        calls.append(req)
        return dict(draft(req),kind="discussion",reply="只看当前动作。",directorRequest="",removedIds=[],changes=[])
    for i,question in enumerate(("第二段要不要换草帽？只讨论，不改。","我想知道第二段该怎么改","只登记第二段帽子方向，先不改稿")):
        c.env.codex.script=[wrong,answer]
        task=c.wb.create_task(c.eid,"prompts",question,base_version_id=c.base,
            auto_dialogue=True,workspace_revision=c.env.art(c.eid,"prompts")["revision"],
            selection={"shot":"S10"},prompt_segments=[c.sid])
        c.env.drain(task["runId"])
        current=c.env.art(c.eid,"prompts")
        assert current["versions"]==art["versions"] and not c.wb.director_decisions(c.eid)
        assert all("交 edits 数组" not in req.prompt and "draft is an OBJECT" not in req.prompt for req in calls)
        assert json.loads(current["tasks"][-1]["messages"][-1]["payload"])["stageDiscussion"]
    # Only the explicit registration action records the instruction. It creates no manuscript.
    msg=next(m["id"] for m in current["tasks"][-1]["messages"] if m["role"]=="user")
    count=len(c.env.codex.calls)
    record=c.wb.record_message_decision(c.eid,msg,"register-message")
    assert c.wb.record_message_decision(c.eid,msg,"register-message")==record
    assert len(c.env.codex.calls)==count and c.env.art(c.eid,"prompts")["versions"]==art["versions"]


def test_selection_alone_is_not_permission_to_rewrite_ungrouped_shot(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    case=env.full_episode(segments={"G01":[4000],"G02":[3000]},deliver=False)
    eid=case["eid"]
    old=env.art(eid,"prompts")
    calls=[]
    def discuss(req):
        calls.append(req)
        return dict(draft(req),kind="discussion",reply="机位略高，能看清草帽。",directorRequest="",removedIds=[],changes=[])
    env.codex.script=[discuss]*2
    job=wb.create_task(eid,"prompts","这段机位有点高",base_version_id=case["prompts"],
        prompt_segments=["G02"],selection={"shot":case["plan"]["shots"][-1]["id"]},
        auto_dialogue=True,workspace_revision=old["revision"],prompt_images=False)
    env.drain(job["runId"])
    new=env.art(eid,"prompts")
    assert len(calls)==1 and "交 edits 数组" not in calls[0].prompt
    assert new["versions"]==old["versions"]
    assert json.loads(new["tasks"][-1]["messages"][-1]["payload"])["stageDiscussion"]


def test_followup_only_changes_the_shot_after_explicit_direction(tmp_path,monkeypatch):
    from test_video_groups import grouped_prompt_case,edit_response
    c=grouped_prompt_case(tmp_path,monkeypatch)
    def options():
        return dict(auto_dialogue=True,workspace_revision=c.env.art(c.eid,"prompts")["revision"])
    def discuss(req):
        return dict(draft(req),kind="discussion",reply="先看清帽檐。",directorRequest="",removedIds=[],changes=[])
    calls=[]
    c.env.codex.script=[discuss,edit_response(calls,"He yanks the hat.","He lifts the hat."),discuss]
    first=c.wb.create_task(c.eid,"prompts","第二段为什么这么拍？",base_version_id=c.base,**options())
    c.env.drain(first["runId"])
    shot=c.wb.post_message(first["taskId"],"请只改第二段第2镜的动作","change",
                           base_version_id=c.base,selection={"shot":"S10"},**options())
    c.env.drain(shot["runId"])
    changed=c.env.art(c.eid,"prompts")
    assert len(calls)==1 and len(changed["versions"])==2
    last=changed["versions"][-1]
    new=last["content"]["segments"]
    prior=c.initial["content"]["segments"]
    assert new[c.sid]["txt"]==prior[c.sid]["txt"].replace("He yanks the hat.","He lifts the hat.")
    assert new[c.ids[0]]==prior[c.ids[0]]
    later=c.wb.post_message(first["taskId"],"第二段为什么这样拍？","question-after",
                            selection={"shot":"S10"},base_version_id=last["id"],**options())
    c.env.drain(later["runId"])
    after=c.env.art(c.eid,"prompts")
    assert after["versions"]==changed["versions"] and not c.env.codex.script
    assert json.loads(after["tasks"][-1]["messages"][-1]["payload"])["stageDiscussion"]
