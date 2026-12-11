"""T22. Renumbering must preserve meaning and never move evidence to a recycled number."""
import pytest

from test_asset_note_expert import _choose, _pending, _assignment
from test_continuous_wake import run_record
from test_image_assess import fixture
from test_note_responsibilities import damaged
from workbench import assetnoteexpert, productionnotes as pn
from workbench.storage import canonical, sha256_bytes


def report(env, eid, notes, command):
    return env.save_adopt(eid, 'stress', dict(
        retelling='门厅', scope='本集', diagnosis='可拍', issues=[], options=[], productionNotes=notes), command)[0]


def note(key, text, scenes=('场01', '场02')):
    return dict(id=key, note=text, sceneIds=list(scenes))


def test_same_handoff_retains_all_requirements_and_never_guesses_between_identical_sources():
    a, b = note('P01','门铃'), note('P02','门厅')
    only_a = dict(productionNotes=[a])
    before = dict(productionNotes=[a,b])
    after = dict(productionNotes=[b,dict(a,id='P08',sceneIds=['场02','场01'])])
    assert pn.same_handoff(before, after)
    assert not pn.same_handoff(before, only_a)
    assert not pn.same_handoff(before, dict(after, supplements=[dict(subject='门铃', fact='铜制')]))
    twin = dict(a, id='P02', sceneIds=['场02','场01'])
    assert pn.same_handoff(dict(productionNotes=[a,twin]),dict(productionNotes=[twin,a]))
    assert not pn.same_handoff(dict(productionNotes=[a,twin]),dict(productionNotes=[a,dict(twin,id='P03')]))
    assert not pn.same_handoff(only_a,dict(productionNotes=[dict(a,sceneIds=['场01'])]))


@pytest.mark.parametrize('old_hash', [False, True])
def test_legacy_evidence_follows_unique_text_across_swapped_numbers_and_order(tmp_path, old_hash):
    env, eid, image = fixture(tmp_path)
    wb = env.wb
    a, b = note('P01','铜铃及按铃动作'), note('P02','门厅后退一步')
    rid = report(env, eid, [a,b], 'original')
    rows = [dict(_pending(),reportVersionId=rid), dict(_assignment(),reportVersionId=rid),
            dict(_assignment(), reportVersionId=rid, id='P02', reason='后退一步')]
    vid, _ = env.save_adopt(eid,'asset_design',dict(productionNoteResponses=rows),'design-with-old-ids')
    cid = run_record(env, eid, stage='assets', progressStage='assets')
    _choose(env, eid, image, 'approved', cid)
    with env.db() as db:
        initial, = pn.context(db,eid)['imageChecks']
    signature = sha256_bytes(canonical(initial['material'])) if old_hash else initial['signature']
    wb._continuous_log(cid,'assets','fill_observation',signature,'铜铃底座可见',
                       dict(noteId='P01',images={'bell':image},recordKind='verified_image_note'))
    wb._continuous_update(cid,state='done')
    before = len(env.codex.calls)
    original = wb._continuous_version(vid)
    report(env, eid, [dict(b,id='P01'),dict(a,id='P02',sceneIds=['场02','场01'])], 'swapped')
    env.save_adopt(eid, 'asset_design', dict(assets=[dict(original['assets'][0], title='展示用铜铃')]), 'title-only')
    for _ in range(2):
        with env.db() as db:
            basis = pn.context(db,eid)
            check, = basis['imageChecks']
            assert check['verified'] == '铜铃底座可见' and check['id'] == 'P02'
            assert check['row']['sourceNoteId'] == 'P01' and check['row']['reportVersionId'] == rid
            assert rid in basis['reportVersionIds']
            assert not pn.check('asset_design',original,basis)
            assert not assetnoteexpert._missing(pn.effective_design(db,eid,vid,original),basis)
            projected = pn.model_context(db,eid)['assignments']
            assert [(r['id'],r['reason']) for r in projected if r['owner']=='plan'] == [
                ('P02','安排按铃动作'),('P01','后退一步')]
            assert pn.current_board_records(db,eid,original) == rows
            changed = dict(original, assets=[dict(original['assets'][0],description='新装置改为悬挂式')])
            changed = pn.effective_design(db,eid,vid,changed)
            other, = pn.image_checks(db,eid,changed,basis['notes'],basis['equivalentNoteReports'],
                                      source_notes={'P02':[a,basis['notes'][1]]})
            assert not other['resolved']
            assert db.total_changes == 0
        assetnoteexpert.prepare_current(wb,eid)
        assert not assetnoteexpert.verify_manual(wb,eid)
    assert len(env.codex.calls) == before and env.images.sent == 0
    assert wb._continuous_version(vid) == original
    # The old P01 must not masquerade as the still-active P02's new P01 number.
    report(env, eid, [dict(b,id='P01'),note('P02','改查按钮方向')], 'replaced')
    with env.db() as db:
        basis = pn.context(db,eid)
        assert rid not in basis['reportVersionIds'] and not basis['imageChecks']
        assert pn.current_board_records(db,eid,original) == [rows[2]]
        assert [r['reason'] for r in pn.model_context(db,eid)['assignments']] == ['后退一步']
        assert [n['id'] for n in assetnoteexpert._missing(basis['stages']['asset_design'],basis)] == ['P02']


def test_recovered_sibling_survives_unique_renumbering_but_not_a_new_requirement(tmp_path):
    env,eid,vid,cid,doc,rows,patch = damaged(tmp_path)
    with env.db() as db:
        old = pn.context(db,eid)['notes']
    report(env, eid,[dict(old[0],id='P18'),*old[1:]],'new-number')
    with env.db() as db:
        current = pn.effective_design(db,eid,vid,doc)['productionNoteResponses']
        assert [(r['id'],r['owner']) for r in current[:2]] == [('P18','asset_design'),('P18','plan')]
        assert len(current) == 8 and db.total_changes == 0
    report(env,eid,[dict(old[0],note='替换原工位要求'),*old[1:]],'new-content')
    with env.db() as db:
        assert len(pn.effective_design(db,eid,vid,doc)['productionNoteResponses']) == 7
        assert db.total_changes == 0
    assert env.wb._continuous_version(vid) == doc
