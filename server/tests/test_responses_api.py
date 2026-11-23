"""No paid calls: emulate background acceptance, query failures, and GET-only recovery."""
import json
from dataclasses import replace

import httpx
import pytest

from test_chat_api_receipts import api, mock_transport, load_receipt
from workbench.db import transaction
from workbench.executors.base import ExecRequest
from workbench.executors import responses_api
from workbench.activity import api_receipts


@pytest.fixture
def official(api):
    wb, executor = api
    with transaction(wb.db_path) as db:
        db.execute("UPDATE api_provider SET base_url='https://api.openai.com/v1' WHERE id=?", (executor.provider_id,))
    wb.set_provider_key(executor.provider_id, executor.config()['revision'], "fixture-secret")
    return executor


def request(tmp_path):
    work = tmp_path/'work'
    work.mkdir(exist_ok=True)
    return ExecRequest('test', 'topic_research', 'topic_research', 'offline prompt', {'type':'object'}, 'new',
                       work, model='gpt-6.2-sol', effort='high', timeout=5)


def response(status='completed', text='{"candidates":[]}'):
    return dict(id='resp_test', status=status, model='gpt-6.2-sol', service_tier='default',
                output=[dict(type='message',role='assistant',content=[dict(type='output_text',text=text)])],
                usage=dict(input_tokens=100,output_tokens=40,total_tokens=140,
                           input_tokens_details=dict(cached_tokens=0),
                           output_tokens_details=dict(reasoning_tokens=30)))


def test_background_nonstream_and_usage(tmp_path, monkeypatch, official):
    req=request(tmp_path);sent=[];clock=[0.0]
    monkeypatch.setattr(responses_api,'monotonic',lambda:clock[0])
    def handle(r):
        sent.append(r.method)
        if r.method=='POST':
            assert r.url.path=='/v1/responses'
            p=json.loads(r.content)
            assert p['background'] and p['stream'] is False
            assert p['reasoning']=={'effort':'high'} and p['model']=='gpt-6.2-sol'
            assert 'offline prompt' in p['input'][0]['content'] and 'schema' in p['input'][0]['content']
            clock[0]=1
            return httpx.Response(200,json=dict(id='resp_test',status='queued'))
        saved=load_receipt(req.workdir/'api-dispatch-1.json')
        assert saved['responseId']=='resp_test' and saved['acceptedMs']==1000
        assert not (req.workdir.parent/'raw-response-1.txt').exists()
        clock[0]=4
        return httpx.Response(200,json=response())
    mock_transport(monkeypatch,handle)
    out=official.start(req)
    assert out.ok and sent==['POST','GET']
    saved=load_receipt(req.workdir/'api-dispatch-1.json')
    assert saved['totalMs']==4000 and saved['resultWaitMs']==3000
    assert 'firstTextMs' not in saved and 'textDurationMs' not in saved
    assert saved['streaming'] is False and not saved['recovered']
    assert saved['usage']['completion_tokens_details']['reasoning_tokens']==30
    assert saved['usage']['prompt_tokens_details']['cached_tokens']==0
    assert saved['state']=='returned'
    public=api_receipts(req.workdir)[0]
    assert public['background'] and public['acceptedMs']==1000 and public['resultWaitMs']==3000


@pytest.mark.parametrize('failure',['disconnect','malformed','server_error','wrong_id'])
def test_recovers_same_id_without_duplicate_post(tmp_path,monkeypatch,official,failure):
    req=request(tmp_path);sent=[]
    def handle(r):
        sent.append((r.method,r.url.path))
        if r.method=='POST':return httpx.Response(200,json=dict(id='resp_test',status='queued'))
        assert r.url.path=='/v1/responses/resp_test'
        if len(sent)==2:
            if failure=='disconnect':raise httpx.ReadError('GET connection lost')
            if failure=='malformed':return httpx.Response(200,content=b'invalid')
            if failure=='wrong_id':return httpx.Response(200,json=dict(response(),id='resp_other'))
            return httpx.Response(503)
        return httpx.Response(200,json=response())
    monkeypatch.setattr(responses_api,'sleep',lambda _:None)
    mock_transport(monkeypatch,handle)
    assert official.start(req).ok
    assert [m for m,p in sent]==['POST','GET','GET']
    saved=load_receipt(req.workdir/'api-dispatch-1.json')
    assert saved['retrieved'] and saved['retrievalCount']==2
    assert saved['recovered'] == (failure=='disconnect')
    assert (req.workdir.parent/'raw-response-1.txt').read_text()=='{"candidates":[]}'


def test_no_id_disconnect_never_reposts(tmp_path,monkeypatch,official):
    sent=[];req=request(tmp_path)
    def handle(r):
        sent.append(r.method)
        raise httpx.RemoteProtocolError('before headers')
    mock_transport(monkeypatch,handle)
    assert official.start(req).error_class=='submission_unknown'
    assert official.start(req).error_class=='submission_unknown'
    assert sent==['POST']


@pytest.mark.parametrize('status',['failed','incomplete','cancelled'])
def test_terminal_failure_does_not_restart_generation(tmp_path,monkeypatch,official,status):
    sent=[]
    def handle(r):
        sent.append(r.method)
        return httpx.Response(200,json=response(status))
    mock_transport(monkeypatch,handle)
    req=request(tmp_path)
    assert not official.start(req).ok and sent==['POST']
    assert load_receipt(req.workdir/'api-dispatch-1.json')['state']=='returned'


def test_pending_poll_timeout_preserves_id_and_does_not_repost(tmp_path,monkeypatch,official):
    sent=[];clock=[0.0];req=request(tmp_path)
    monkeypatch.setattr(responses_api,'monotonic',lambda:clock[0])
    monkeypatch.setattr(responses_api,'sleep',lambda n:clock.__setitem__(0,clock[0]+n))
    def handle(r):
        sent.append(r.method)
        return httpx.Response(200,json=response('in_progress'))
    mock_transport(monkeypatch,handle)
    assert official.start(req).error_class=='submission_unknown'
    assert official.start(req).error_class=='submission_unknown'
    assert sent.count('POST')==1 and sent.count('GET')==3
    saved=load_receipt(req.workdir/'api-dispatch-1.json')
    assert saved['responseId']=='resp_test' and saved['state']=='submitted'


@pytest.mark.parametrize('purpose',['free_chat','create','review','revise','expert','topic_summary'])
def test_other_text_stages_use_background_nonstream(tmp_path,monkeypatch,official,purpose):
    def handle(r):
        assert r.url.path=='/v1/responses'
        payload=json.loads(r.content)
        assert payload['stream'] is False and payload['background'] is True
        return httpx.Response(200,json=response(text='{}'))
    mock_transport(monkeypatch,handle)
    assert official.start(replace(request(tmp_path),purpose=purpose)).ok


def test_image_input_and_model_selection_are_preserved(tmp_path,monkeypatch,official):
    image=tmp_path/'frame.png';image.write_bytes(b'fixture image bytes')
    def handle(r):
        payload=json.loads(r.content)
        assert payload['model']=='gpt-6.2-sol' and payload['reasoning']=={'effort':'high'}
        parts=payload['input'][0]['content']
        assert parts[0]['type']=='input_text'
        assert parts[1]['type']=='input_image' and parts[1]['image_url'].startswith('data:image/png;base64,')
        return httpx.Response(200,json=response(text='{}'))
    mock_transport(monkeypatch,handle)
    assert official.start(replace(request(tmp_path),purpose='review',images=[image])).ok


def test_old_unknown_chat_receipt_is_never_migrated_or_resent(tmp_path,monkeypatch,official):
    req=request(tmp_path)
    (req.workdir/'api-dispatch-1.json').write_text(json.dumps({'state':'submitted','clientRequestId':'old'}))
    mock_transport(monkeypatch,lambda r:pytest.fail('Must not make any network request'))
    assert official.start(req).error_class=='submission_unknown'


def test_workbench_accepts_recovered_topics_without_second_generation(tmp_path, monkeypatch, api, official):
    wb, _ = api
    project=wb.create_project('_template','断线恢复离线验证')['projectId']
    task=wb.start_topic_research(project,'三个新选题',official.name,'offline-background',
                                 candidate_count=3,model='gpt-6.2-sol',effort='high')
    cards=[dict(title=f'选题 {i}',premise=f'不同故事 {i}',mechanism='事件发展',motivation='角色动机',
                difference='核心不同',reference_id='R1',summary=f'故事摘要 {i}',
                runtime={'form':'短篇','minSeconds':60,'maxSeconds':80}) for i in range(3)]
    calls=[]
    monkeypatch.setattr(responses_api,'sleep',lambda _:None)
    def handle(r):
        calls.append(r.method)
        if r.method=='POST':return httpx.Response(200,json=dict(id='resp_test',status='queued'))
        if len(calls)==2:raise httpx.ReadError('GET disconnected')
        return httpx.Response(200,json=response(text=json.dumps({'candidates':cards})))
    mock_transport(monkeypatch,handle)
    wb.execute_free_chat(task['turnId'],task['attemptId'])
    assert calls==['POST','GET','GET']
    runs=wb.topic_researches(project)['runs']
    assert len(runs[0]['candidates'])==3
    saved=load_receipt(wb.store.run_dir(task['attemptId'])/'work/api-dispatch-1.json')
    assert saved['state']=='returned' and saved['recovered']
