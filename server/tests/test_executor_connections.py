import pytest

from helpers import Env
from workbench.errors import Conflict
from workbench.executors.fake import quota_exhausted


def test_queued_and_retried_request_retain_cli_and_options(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode()
    wb.save_executor_connection("codex", 0, model="gpt-6.1-sol", effort="medium", proxy="off")
    task = wb.create_task(eid, "story", "完善开场", executor={"create":{"provider":"codex","connectionRevision":1}})
    wb.save_executor_connection("codex", 1, model="gpt-6.1-sol", effort="low")
    env.codex.script = [quota_exhausted]
    env.drain(task["runId"])
    original, = env.codex.calls
    assert original.connection == dict(model="gpt-6.1-sol",effort="medium",proxy="off")
    assert original.effort == "medium" and original.connection["proxy"] == "off"
    assert not env.claude.calls
    retry = wb.retry_run(task["runId"], command_id="retry-original")
    env.drain(retry["runId"])
    assert env.codex.calls[-1].connection == original.connection
    with pytest.raises(Conflict):
        wb.post_message(task["taskId"], "加一句对白", "outdated", create_executor={"provider":"codex","connectionRevision":1})
    follow = wb.post_message(task["taskId"], "加一句对白", "follow", create_executor={"provider":"codex","connectionRevision":2})
    env.drain(follow["runId"])
    assert env.codex.calls[-1].effort == "low"


def test_cli_status_and_launch_share_native_login(tmp_path,monkeypatch):
    import json
    from pathlib import Path
    from workbench.executors import cli
    from workbench.executors.base import ExecRequest
    profiles = tmp_path/"native"
    profiles.mkdir()
    login = profiles/"auth.json"
    login.write_text('{"fixture":true}')
    monkeypatch.setenv("CODEX_HOME",str(profiles))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR",str(profiles))
    seen = []
    def respond(argv,cwd,stdin,timeout,run_id=None,*,extra_env=None):
        seen.append(argv[1:])
        if "status" in argv:
            if "auth" in argv:
                assert extra_env["CLAUDE_CONFIG_DIR"] == str(profiles)
                return 0,json.dumps(dict(loggedIn=True,email="test@example.invalid",token="never-return")),""
            assert extra_env["CODEX_HOME"] == str(profiles)
            return 0,"Logged in using ChatGPT",""
        assert extra_env["HTTPS_PROXY"] == "http://localhost:7890"
        if "exec" in argv:
            assert (Path(extra_env["CODEX_HOME"])/"auth.json").resolve() == login
        elif "--restricted" in argv:
            assert extra_env["CLAUDE_CONFIG_DIR"] == str(profiles)
        else:
            assert "HOME" not in extra_env
        return 1,"","fixture finished"
    monkeypatch.setattr(cli,"invoke",respond)
    for adapter in (cli.CodexExecutor(),cli.ClaudeExecutor(),cli.AntigravityExecutor()):
        monkeypatch.setattr(adapter,"binary",lambda:Path("/test/executable"))
        info = adapter.native_identity(adapter.binary(),cli.launch_env(adapter.name,{}))
        if adapter.name == "claude":
            assert info == dict(authenticated=True,accountLabel="test@example.invalid")
        if adapter.name == "codex":
            assert info == dict(authenticated=True,accountLabel="ChatGPT")
        req = ExecRequest("fixture","create","draft","test",{},"new",tmp_path,connection={"proxy":"http://localhost:7890"})
        req.workdir=tmp_path/"work"
        req.workdir.mkdir(exist_ok=True)
        adapter.start(req)
    assert all("logout" not in args and ("login" not in args or args==["login","status"]) for args in seen)


def test_codex_reconnect_notice_does_not_discard_completed_turn(tmp_path,monkeypatch):
    """实测 135：Codex 断线后自行重连并完成，结果有效；重连用尽才算失败。"""
    import json
    from pathlib import Path
    from workbench.executors import cli
    from workbench.executors.base import ExecRequest
    notice=json.dumps({"type":"error","message":"Reconnecting... 2/5 (stream disconnected before completion)"})
    def lines(*events):return "\n".join([json.dumps({"type":"thread.started","thread_id":"t"}),notice,*events])
    done=lines(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":json.dumps({"ok":1})}}),json.dumps({"type":"turn.completed"}))
    failed=lines(json.dumps({"type":"turn.failed","error":{"message":"stream disconnected"}}))
    adapter=cli.CodexExecutor();monkeypatch.setattr(adapter,"binary",lambda:Path("/test/executable"))
    for out,ok in ((done,True),(failed,False)):
        monkeypatch.setattr(cli,"invoke",lambda *a,**k:(0,out,"failed to refresh available models: request timed out"))
        work=tmp_path/str(ok)/"work";work.mkdir(parents=True)
        result=adapter.start(ExecRequest("fixture","create","draft","test",{},"ephemeral",work))
        assert result.ok is ok
        if ok:assert result.structured=={"ok":1}


def test_codex_schema_rejection_is_not_model_catalog_timeout(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from workbench.executors import cli
    from workbench.executors.base import ExecRequest

    adapter = cli.CodexExecutor()
    monkeypatch.setattr(adapter, "binary", lambda: Path("/test/executable"))
    error = "Invalid schema: invalid_json_schema, missing directorRequest"
    out = json.dumps(dict(type="turn.failed", error=dict(message=error)))
    monkeypatch.setattr(cli, "invoke", lambda *a, **k: (
        1, out, "failed to refresh available models: request timed out"))
    work = tmp_path / "work"
    work.mkdir()
    result = adapter.start(ExecRequest("fixture", "create", "draft", "test", {}, "ephemeral", work))
    assert not result.ok and result.error_class == "schema"
    assert error in result.diagnostic


def test_antigravity_text_reply_is_schema_error_and_json_text_is_accepted(tmp_path,monkeypatch):
    """实测 143：Antigravity 成功但只回文字时归为格式错误；文字本身是 JSON 对象则直接采用。"""
    import json
    from pathlib import Path
    from workbench.executors import cli
    from workbench.executors.base import ExecRequest
    adapter=cli.AntigravityExecutor();monkeypatch.setattr(adapter,"binary",lambda:Path("/test/executable"))
    for response,ok in (("这是普通文字回复",False),(json.dumps({"reply":"好"}),True)):
        out=json.dumps({"conversation_id":"c","status":"SUCCESS","response":response})
        monkeypatch.setattr(cli,"invoke",lambda *a,**k:(0,out,""))
        work=tmp_path/str(ok)/"work";work.mkdir(parents=True)
        result=adapter.start(ExecRequest("fixture","create","draft","test",{},"ephemeral",work))
        assert result.ok is ok
        if ok:assert result.structured=={"reply":"好"}
        else:assert result.error_class=="schema" and "这是普通文字回复" not in result.diagnostic


@pytest.mark.parametrize('response,ok,diagnostic', [
    ('```json\n{"kind":"draft","fields":{}}\n```', True, ''),
    ('```\n{"kind":"draft","fields":{}}\n```', True, ''),
    ('以下是稿件：\n\n```json\n{"kind":"draft","fields":{}}\n```\n以上为稿件。', True, ''),
    ('前言\n```json\n{"fields":{}}\n```\n```json\n{"fields":{}}\n```', False, '不是可解析的 JSON'),
    ('[]', False, '回复须为 JSON 对象'),
    ('{"fields":{"notes":"a "b""}}', False, '第 1 行第'),
])
def test_antigravity_document_response(tmp_path, monkeypatch, response, ok, diagnostic):
    import json
    from pathlib import Path
    from workbench.executors import cli
    from workbench.executors.base import ExecRequest
    adapter = cli.AntigravityExecutor()
    monkeypatch.setattr(adapter, 'binary', lambda: Path('/test/executable'))
    calls = []
    def invoke(args, *a, **kw):
        calls.append(args)
        return 0, json.dumps({'status':'SUCCESS','response':response}), ''
    monkeypatch.setattr(cli, 'invoke', invoke)
    work = tmp_path / 'work'
    work.mkdir()
    request = ExecRequest('fixture','create','draft','test',None,'new',work)
    outcome = adapter.start(request)
    assert outcome.ok is ok
    assert '--json-schema' not in calls[0]
    if not ok:
        assert outcome.error_class == 'schema' and diagnostic in outcome.diagnostic
    assert (tmp_path / 'raw-response-1.txt').read_text() == response
    request.attempt = 2
    adapter.start(request)
    assert (tmp_path / 'raw-response-2.txt').read_text() == response
    assert (tmp_path / 'raw-response-1.txt').read_text() == response


def test_antigravity_review_quota_notice_in_success_receipt(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from workbench.executors import cli
    from workbench.executors.base import ExecRequest
    adapter = cli.AntigravityExecutor()
    monkeypatch.setattr(adapter, 'binary', lambda: Path('/test/executable'))
    notice = '\n⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 1h46m9s.\n'
    monkeypatch.setattr(cli, 'invoke', lambda *a, **kw: (0, json.dumps(dict(status='SUCCESS', response=notice)), ''))
    work = tmp_path / 'work'
    work.mkdir()
    result = adapter.start(ExecRequest('fixture', 'review', 'review', 'test', {}, 'ephemeral', work))
    assert not result.ok and result.error_class == 'quota'
    assert result.quota_resets_at == 'in 1h46m9s'


def test_antigravity_structured_output_keeps_priority(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from workbench.executors import cli
    from workbench.executors.base import ExecRequest
    adapter = cli.AntigravityExecutor()
    monkeypatch.setattr(adapter, 'binary', lambda: Path('/test/executable'))
    def invoke(args, *a, **kw):
        assert '--json-schema' in args
        return 0, json.dumps({'status':'SUCCESS','structured_output':{'ok':1},'response':''}), ''
    monkeypatch.setattr(cli, 'invoke', invoke)
    work = tmp_path / 'work'
    work.mkdir()
    assert adapter.start(ExecRequest('fixture','create','draft','test',{},'new',work)).structured == {'ok':1}


@pytest.mark.parametrize("with_image,independent", [(False,True),(True,True),(False,False)])
def test_antigravity_acp_preserves_input_and_session_flags(tmp_path, with_image, independent):
    import json
    import sys
    from workbench.executors.base import ExecRequest
    from workbench.executors.cli import AntigravityExecutor

    # The real bridge starts a local stand-in; capture the child's actual
    # flags and ACP messages without contacting the provider.
    binary = tmp_path / "agy"
    binary.write_text(f"#!{sys.executable}\n" + """import json, sys
from pathlib import Path
Path("argv.json").write_text(json.dumps(sys.argv[1:]))
for line in sys.stdin:
    msg = json.loads(line)
    method = msg["method"]
    if method == "initialize":
        result = {"agentCapabilities":{"promptCapabilities":{"image":True}}}
    elif method == "session/new":
        assert msg["params"]["mcpServers"] == []
        result = {"sessionId":"isolated-test"}
    elif method == "session/prompt":
        blocks = msg["params"]["prompt"]
        Path("received.txt").write_text(blocks[0]["text"], encoding="utf-8")
        update = {"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":json.dumps({"blocks":[b["type"] for b in blocks]})}}
        print(json.dumps({"method":"session/update","params":{"update":update}}), flush=True)
        result = {"stopReason":"end_turn"}
    else:
        raise ValueError(method)
    print(json.dumps({"id":msg["id"],"result":result}), flush=True)
""")
    binary.chmod(0o700)
    work = tmp_path / "work"
    work.mkdir()
    images = []
    if with_image:
        from workbench.images import png_bytes
        face = work / "reference.png"
        face.write_bytes(png_bytes(2, 2, (0, 0, 0)))
        images.append(face)
    prompt = "复看接点" if independent else "首镜\n" + "中" * 68000 + "\n末镜"
    req = ExecRequest("test", "revise", "draft", prompt, {}, "ephemeral" if independent else "new", work,
                      independent_review=independent, images=images)
    outcome = AntigravityExecutor(str(binary)).start(req)
    assert outcome.ok and outcome.session_id == "isolated-test"
    assert outcome.structured["blocks"] == (["text", "image"] if with_image else ["text"])
    flags = json.loads((work / "argv.json").read_text())
    assert ("--process-per-session" in flags) == independent
    assert ("--include-default-customizations=false" in flags) == independent
    assert (work / "received.txt").read_text(encoding="utf-8") == prompt


def test_antigravity_video_rejected_before_launch(tmp_path, monkeypatch):
    from workbench.executors.cli import AntigravityExecutor
    from workbench.executors.base import ExecRequest
    adapter = AntigravityExecutor()
    monkeypatch.setattr(adapter, "binary", lambda: pytest.fail("MP4 must not launch the CLI"))
    model = "gemini-4-hydrogen-medium"
    assert not adapter.supports_video(model)
    result = adapter.start(ExecRequest("clip", "create", "draft", "分析 MP4", None,
                           "ephemeral", tmp_path, model=model, videos=["segment.mp4"]))
    assert not result.ok and "跳过 MP4" in result.diagnostic


def test_empty_video_acp_reply_records_transport_diagnostics(tmp_path,monkeypatch):
    import io,json
    from types import SimpleNamespace
    from workbench.executors import cli,agy_media
    from workbench.executors.base import ExecRequest
    events=[{'id':1,'result':{'agentCapabilities':{}}},{'id':2,'result':{'sessionId':'empty'}},
            {'method':'session/request_permission','id':33},{'method':'session/update','params':{'update':{'sessionUpdate':'tool_call'}}},
            {'id':3,'result':{'stopReason':'end_turn'}}]
    stream=SimpleNamespace(stdin=io.StringIO(),stdout=io.StringIO('\n'.join(map(json.dumps,events))))
    receipt=agy_media.media_turn(stream,{'images':[],'prompt':'审已有视频'})
    assert receipt['error_class']=='empty_response' and receipt['deniedPermissions']==1
    adapter=cli.AntigravityExecutor()
    monkeypatch.setattr(adapter,'binary',lambda:tmp_path/'agy')
    def invoke(args,cwd,stdin,*unused,**kwargs):
        assert json.loads(stdin)['independent']
        return 0,json.dumps(receipt),''
    monkeypatch.setattr(cli,'invoke',invoke)
    work=tmp_path/'work';work.mkdir()
    out=adapter.start(ExecRequest('seg06','video_review','review','审片',{},'ephemeral',work,independent_review=True))
    assert not out.ok and out.error_class=='empty_response' and 'end_turn' in out.diagnostic
    assert json.loads((tmp_path/'empty-responses.jsonl').read_text())['eventCounts']=={'tool_call':1}


def test_long_utf8_uses_acp_and_truncation_never_becomes_content(tmp_path, monkeypatch):
    import json
    from workbench.executors import cli
    from workbench.executors.base import ExecRequest

    prompt = "逐镜对照" * 7000 + "尾部标记"
    executor = cli.AntigravityExecutor()
    monkeypatch.setattr(executor, 'binary', lambda: tmp_path/'agy')

    def clipped(args, cwd, stdin, *unused, **kwargs):
        assert '-p' not in args and json.loads(stdin)['prompt'] == prompt
        body = json.dumps({'reply': '部分正文<truncated 73000 bytes>'})
        return 0, json.dumps({'status': 'SUCCESS', 'response': body}), ''

    monkeypatch.setattr(cli, 'invoke', clipped)
    req = ExecRequest('long', 'revise', 'draft', prompt, None, 'new', tmp_path)
    outcome = executor.start(req)
    assert not outcome.ok and outcome.error_class == 'truncated_response'
