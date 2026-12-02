"""Publication review inherits adopted production and only revises its own fields."""
import json

import pytest

from test_continuous_finishing import finishing_fixture
from test_image_assess import reply
from workbench.continuous import UserChange
from workbench.executors.fake import sections
from workbench import publishreview


def candidate(env, eid):
    art = env.art(eid, 'publish')
    return art, art['versions'][-1]


@pytest.mark.parametrize('fix', [
    dict(field='publishBasis', quote='前爪撑地', instruction='修改分镜'),
    dict(field='segments', quote='前爪撑地', instruction='修改分镜'),
    dict(field='body', quote='前爪撑地', instruction='修改分镜'),
    dict(field='title', quote='', instruction='修改标题'),
])
def test_publication_rejects_upstream_or_unanchored_fixes(fix):
    assert publishreview.validate_fixes(dict(action='revise', fixes=[fix]),
                                       dict(title='Current title', body='Current copy'))


@pytest.mark.parametrize('field,value,quote', [
    ('title', 'Wrong title', 'Wrong'), ('tags', ['cat', 'wrong'], 'wrong'),
    ('cues', [dict(segment='seg-01', action='Too loud')], 'Too loud'),
    ('suno_style', '', ''), ('extraFields', dict(credit='Wrong credit'), 'Wrong credit'),
])
def test_publication_accepts_local_fixes_including_missing_fields(field,value,quote):
    assert publishreview.validate_fixes(dict(action='revise', fixes=[
        dict(field=field, quote=quote, instruction='修正这个发布字段')]), {field:value}) == []


def test_old_upstream_verdict_is_corrected_without_manuscript_revision(tmp_path):
    env, case, cid, _ = finishing_fixture(tmp_path)
    wb, eid = env.wb, case['eid']
    wb.save_episode_expert(eid, 'codex')
    art, version = candidate(env, eid)
    with env.db() as db:
        before = list(db.execute('SELECT id,adopted_version_id FROM artifact WHERE episode_id=?', (eid,)))
        count = db.execute('SELECT count(*) FROM version').fetchone()[0]
    old = dict(action='revise', reason='publishBasis 的 seg-02_S05 前爪撑地，改分镜')
    wb._continuous_cursor(cid, repairHistory={'publish:采用决定':[dict(reason=old['reason'])]},
        judgmentReceipts={'采用决定:'+version['id']:dict(basisHash='legacy-scope',result=old,attempts=[],round=0)})
    env.codex.calls.clear()
    env.codex.script = [reply(old), reply(dict(action='adopt', reason='发布稿准确，沿用已采用分镜'))]
    result = wb._stage_ruling(cid, 'publish', version, wb.adoption_gate(version['id']))
    assert result == '发布稿准确，沿用已采用分镜'
    rulings=[r for r in env.codex.calls if r.purpose!="expert_rule"]
    assert len(rulings) == 2
    material = json.loads(sections(rulings[0].prompt)['judgment_materials'])
    assert 'publishBasis' not in material and 'upstream' not in material
    assert material['content'] == version['content']
    assert material['revisionHistory'] == dict(completedRounds=0, recentReasons=[])
    assert material['publishSettings']
    assert material['adoptedContext']['segments']
    assert all('actions' not in s and 'shots' not in s for s in material['adoptedContext']['segments'])
    assert '不得要求修改' in rulings[0].prompt
    assert 'fixes' in rulings[1].prompt
    assert not wb._continuous_record(cid)['cursor'].get('nextRepair')
    with env.db() as db:
        assert list(db.execute('SELECT id,adopted_version_id FROM artifact WHERE episode_id=?', (eid,))) == before
        assert db.execute('SELECT count(*) FROM version').fetchone()[0] == count


def test_local_revision_uses_only_validated_field_instructions(tmp_path):
    env, case, cid, _ = finishing_fixture(tmp_path)
    wb, eid = env.wb, case['eid']
    wb.save_episode_expert(eid, 'codex')
    _, version = candidate(env, eid)
    fix = dict(field='title', quote=version['content']['title'], instruction='修正发布标题的措辞')
    env.codex.script = [reply(dict(action='revise', reason='不应把这段自由说明直接派给写稿人', fixes=[fix]))]
    with pytest.raises(UserChange):
        wb._stage_ruling(cid, 'publish', version, wb.adoption_gate(version['id']))
    order = wb._continuous_record(cid)['cursor']['nextRepair']
    assert order['stage'] == 'publish' and order['baseVersionId'] == version['id']
    assert '修正发布标题的措辞' in order['reason']
    assert '自由说明' not in order['reason']
    with env.db() as db:
        detail = json.loads(db.execute('SELECT detail FROM ai_decision WHERE id=?',(order['repairDecision'],)).fetchone()[0])
    assert detail['publishReviewProtocol'] == publishreview.PROTOCOL and detail['fixes'] == [fix]


def test_legacy_pending_order_rejudges_latest_draft_without_rewriting(tmp_path, monkeypatch):
    env, case, cid, _ = finishing_fixture(tmp_path)
    wb, eid = env.wb, case['eid']
    wb.save_episode_expert(eid, 'codex')
    art, old = candidate(env, eid)
    latest = wb.save_manual(art['id'],old['id'],dict(title='Latest completed title'),'completed-copy')['versionId']
    wb._continuous_internal_version(cid, latest)
    oid = wb._continuous_log(cid,'publish','expert_judgment',old['id'],'修改分镜前爪动作',
                             dict(versionId=old['id'],decision='revise'))
    wb._continuous_cursor(cid,nextRepair=dict(stage='publish',method='expert',reason='修改分镜前爪动作',
                                            repairDecision=oid,baseVersionId=old['id']))
    def no_rewrite(*args, **kwargs):
        pytest.fail('Legacy publication order must not dispatch a writer')
    monkeypatch.setattr(wb,'_continuous_create',no_rewrite)
    env.codex.script = [reply(dict(action='adopt',reason='发布文案可采用，上游结论沿用'))]
    before = len(env.art(eid,'publish')['versions'])
    wb._expert_repair_step(cid)
    assert env.art(eid,'publish')['adopted_version_id'] == latest
    assert len(env.art(eid,'publish')['versions']) == before
    assert not wb._continuous_record(cid)['cursor'].get('nextRepair')
