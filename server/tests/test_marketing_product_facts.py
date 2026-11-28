import json

import pytest

from helpers import Env
from workbench import productfacts as facts
from workbench.db import transaction

QUERY = dict(brand='Comfrt', product='Dreamer Blanket', sku='Large', market='US', field='size', officialUrl='')
URL = 'https://comfrt.com/products/the-dreamer-blanket'
SEARCH = dict(action=dict(type='search', query='Comfrt Dreamer Blanket Large size'), results=[
    dict(type='text_result', url=URL, ref_id='turn0search0')])
PAGE = dict(action=dict(type='other'), results=[dict(type='text_result', url=URL, ref_id='turn1view0', snippet='Total lines: 280')])
INPUTS = dict(brief='本集推广 Large', decisions=[])
SCRIPT = dict(scenes=[dict(action='女主人盖腿，猫同时裹毯')])
CONTENT = dict(assets=[dict(id='blanket')])
HOLD = dict(skuLocked=True, hasLocalAnswer=False, canReframe=False, hasIndependentWork=False, sku='Large', skuQuote='本集推广 Large', sceneQuote='女主人盖腿，猫同时裹毯', assetId='blanket',
            receiptId='lookup1', checkedInputs='原图与规格表', alternatives='只拍绒面无法证明共盖', needed='Large 展开尺寸')


def receipt(status='missing', items=(SEARCH, PAGE)):
    answer = dict(status=status, source=URL, quote='60 × 80 in' if status=='verified' else '', finding='检查了同款的尺码表')
    result = facts.attach_receipt(dict(reply=json.dumps(answer)), items)
    return dict(json.loads(result['reply']), query=QUERY, receiptId='lookup1')


def test_search_summary_cannot_prove_page_read_or_pause():
    with pytest.raises(ValueError):
        receipt(items=[SEARCH])
    with pytest.raises(ConnectionError):
        receipt(items=[])
    with pytest.raises(ConnectionError):
        receipt('unavailable')
    assert not facts.hold_errors(HOLD, [receipt()], INPUTS, CONTENT, SCRIPT)


@pytest.mark.parametrize('change', ['verified','unselected','invented_sku','unrelated_scene','no_local_check','can_reframe','no_receipt'])
def test_each_missing_condition_prevents_hold(change):
    answer, record = dict(HOLD), receipt()
    if change == 'verified': record = receipt('verified')
    if change == 'unselected': record['query'] = dict(QUERY, sku='')
    if change == 'invented_sku': answer['skuQuote'] = '本集推广 Mega'
    if change == 'unrelated_scene': answer['sceneQuote'] = '其他剧本'
    if change == 'no_local_check': answer['checkedInputs'] = ''
    if change == 'can_reframe': answer['canReframe'] = True
    if change == 'no_receipt': record['webReceipt'] = {}
    assert facts.hold_errors(answer, [record], INPUTS, CONTENT, SCRIPT)


def test_live_lookup_and_expert_hold_resume_from_existing_07_draft(tmp_path, monkeypatch):
    from test_continuous_wake import run_record
    from workbench.continuous import Halt
    from workbench.executors import cli

    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode(idea=INPUTS['brief'])
    env.adopt_story(eid)
    env.script(eid)
    art = env.art(eid, 'asset_design')
    version = art['versions'][-1]
    asset = version['content']['assets'][0]['id']
    with transaction(wb.db_path) as db:
        db.execute("UPDATE project SET config_id='marketing_tiktok' WHERE id=?", (pid,))
    wb.save_episode_expert(eid,'codex')
    cid = run_record(env, eid, stage='asset_design')
    def discussion(answer):
        return dict(kind='discussion', changes=[], reply=json.dumps(answer, ensure_ascii=False))

    def invoke(args, cwd, prompt, *rest, **kwargs):
        assert 'web_search="live"' in args and '判断材料.json' not in prompt and INPUTS['brief'] not in prompt
        answer = discussion(dict(status='missing', source=URL, quote='', finding='已查同款官方尺码表，未列 Large'))
        events = [dict(type='item.completed', item=dict(item,type='web_search')) for item in [SEARCH,PAGE]]
        events += [dict(type='item.completed', item=dict(type='agent_message',text=json.dumps(answer))), dict(type='turn.completed')]
        return 0, '\n'.join(json.dumps(e) for e in events), ''
    monkeypatch.setattr(cli, 'invoke', invoke)
    def search(req):
        assert req.purpose == 'product_lookup'
        adapter=cli.CodexExecutor()
        monkeypatch.setattr(adapter, 'binary', lambda: '/isolated/codex')
        return adapter.start(req)
    def wait(req):
        with env.db() as db:
            fact, = facts.records(db,eid)
        return discussion(dict(HOLD, action='wait_product', reason='指定销售款缺必需规格', assetId=asset,
                               sceneQuote='阿福巡店，推门确认上锁。', receiptId=fact['receiptId']))
    env.codex.script = [lambda req: discussion(dict(action='lookup_product',query=QUERY,reason='需准确比例')), search, wait]
    with pytest.raises(Halt):
        wb._stage_ruling(cid,'asset_design',version,wb.adoption_gate(version['id']))
    assert '等待补充商品规格' in wb._continuous_record(cid)['reason']
    assert not wb.changed_continuous_runs()
    wb.pause_continuous(cid)
    assert wb._continuous_record(cid)['state'] == 'paused'
    with transaction(wb.db_path) as db:
        wb._claim_resume(db,cid)
    assert wb._continuous_record(cid)['state'] == 'waiting_external'
    wb.add_decision(eid, 'Large 展开尺寸是 60 × 80 英寸', 'asset_design', 'episode', [], 'supplied')
    assert cid in wb.changed_continuous_runs()
    assert wb._continuous_record(cid)['cursor']['resumeProductDraft'] == version['id']
    env.codex.script = [lambda req: discussion(dict(action='adopt',reason='按最新 D01 核实尺寸'))]
    wb._stage_ruling(cid,'asset_design',version,wb.adoption_gate(version['id']))
    assert len([req for req in env.codex.calls if req.purpose=='product_lookup']) == 1
    assert '60 × 80' in env.codex.calls[-1].prompt
    job = wb.create_task(eid,'asset_design','核对该规格',base_version_id=version['id'])
    assert any(i['role']=='product_facts' for i in wb.run_manifest(job['runId'])['manifest']['inputs'])


def test_verified_sizes_keep_original_units_and_convert_only_explicit_inches():
    reply = dict(status='verified', source=URL, quote='Kids 30” x 40” / Large 60" x 80" / 包装 5 × 10', finding='Size 栏')
    saved = json.loads(facts.attach_receipt(dict(reply=json.dumps(reply)), [PAGE], dict(QUERY,officialUrl=URL))['reply'])
    assert saved['quote'] == reply['quote']
    assert [r['cm'] for r in saved['dimensionsCm']] == [['76.2','101.6'], ['152.4','203.2']]
    with pytest.raises(ConnectionError):
        facts.attach_receipt(dict(reply=json.dumps(reply)), [PAGE], dict(QUERY, officialUrl='https://other.example'))


@pytest.mark.parametrize('config,stage', [('_template','asset_design'), ('marketing_tiktok','plan')])
def test_other_project_or_stage_has_no_pause_action(tmp_path, monkeypatch, config, stage):
    from test_continuous_wake import run_record
    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()
    env.adopt_story(eid)
    env.script(eid)
    if stage == 'plan':
        version_id = wb.save_manual(env.art(eid, 'plan')['id'], None, env.plan86({'G01':[3000]}), 'plan')['versionId']
    else:
        version_id = env.art(eid, stage)['adopted_version_id']
    version = next(v for v in env.art(eid,stage)['versions'] if v['id']==version_id)
    with transaction(wb.db_path) as db:
        db.execute('UPDATE project SET config_id=? WHERE id=?', (config,pid))
        db.execute('INSERT INTO product_fact VALUES(?,?,?)', (eid,'fixture',json.dumps(receipt())))
    cid = run_record(env,eid,stage=stage)
    def inspect(cid,kind,vid,instruction,material,validate,**kwargs):
        assert validate(dict(HOLD,action='wait_product',reason='独审建议暂停'))
        assert 'projectPauseRule' not in material
        return dict(action='adopt',reason='正常接续'), 'basis'
    monkeypatch.setattr(wb,'_continuous_bounded_json',inspect)
    wb._stage_ruling(cid,stage,version,wb.adoption_gate(version_id))
    assert wb._continuous_record(cid)['state']=='running'


def test_multiple_sizes_handoff_survives_into_08_writer_input(tmp_path):
    from test_continuous_wake import run_record
    env = Env(tmp_path)
    wb = env.wb
    pid,eid = env.new_episode()
    env.adopt_story(eid)
    env.script(eid)
    art=env.art(eid,'asset_design')
    version=art['versions'][-1]
    asset=version['content']['assets'][0]['id']
    record=dict(receipt('verified'), query=dict(QUERY,sku=''), quote='Medium 50 × 60 in, Large 60 × 80 in',
                variants=['Medium','Large'])
    with transaction(wb.db_path) as db:
        db.execute("UPDATE project SET config_id='marketing_tiktok' WHERE id=?", (pid,))
        db.execute('INSERT INTO product_fact VALUES(?,?,?)',(eid,facts.query_key(record['query']),json.dumps(record)))
    cid=run_record(env,eid,stage='asset_design')
    wb.save_episode_expert(eid,'codex')
    note=dict(mode='common', sku='', assetIds=[asset], presentation='只拍爪子压绒面', recheck='补选后只核对沙发共盖的镜头')
    def reply(note):
        return dict(kind='discussion', changes=[], reply=json.dumps(dict(action='adopt',reason='按共通画面交接',skuHandoff=note)))
    env.codex.script=[lambda req:reply(dict(note,mode='authorized',sku='Large',basis='导演让我选')),
                      lambda req:reply(note)]
    wb._stage_ruling(cid,'asset_design',version,wb.adoption_gate(version['id']))
    assert '选择具体款式须引用' in env.codex.calls[-1].prompt
    job=wb.create_task(eid,'plan','按 07 的真实比例分镜')
    entries=wb.store.manifest_texts(wb.run_manifest(job['runId'])['manifest'])
    assert json.loads(next(e['text'] for e in entries if e['role']=='product_handoff'))==note
    assert all(req.purpose!='product_lookup' for req in env.codex.calls)
    authorized=dict(note,mode='authorized',sku='Large',basis='可自行选款')
    assert facts.handoff_errors(authorized,dict(brief='本集可自行选款'),{asset},[record])==[]
