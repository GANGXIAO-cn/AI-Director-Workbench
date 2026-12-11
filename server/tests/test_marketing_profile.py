import json
import shutil
import subprocess

import pytest

from helpers import Env
from workbench import bundledfinecut, publishing
from workbench.custommethods import selection
from workbench.errors import Rejected
from workbench.methodpack import load_config
from workbench.storage import canonical


def test_new_marketing_project_pins_methods_into_actual_writer_request(tmp_path):
    env = Env(tmp_path)
    pid, eid = env.new_episode('marketing_tiktok', name='营销视频专用项目', idea='50秒猫窝故事广告')
    cfg = env.wb.publish_settings(pid)
    assert cfg['platform'] == 'tiktok_shop'
    assert cfg['body_fixed_lines'] == cfg['fixed_tags'] == []
    assert cfg['title_prefix'] == '' and cfg['copy_format'] is None
    for stage in load_config('marketing_tiktok')['stageMethods']:
        with env.db() as db:
            assert len(selection(db, eid, stage)) == 1
    run = env.wb.create_task(eid, 'story', '按本集要求写商品故事')['runId']
    manifest = env.wb.run_manifest(run)['manifest']
    assert any(i['role'] == 'project_method' and 'marketing-methods/story.md' in i['name'] for i in manifest['inputs'])


def test_switch_applies_current_episode_and_preserves_other_project_and_work(tmp_path):
    env = Env(tmp_path)
    old_pid, old_eid = env.new_episode('puggy', name='原PUGGY ROOM')
    pid, eid = env.new_episode('puggy', name='新PUGGY ROOM', idea='50秒猫窝广告')
    env.wb.sync_project_methods(pid, 'old-series-methods')
    with env.db() as db:
        before = canonical([dict(r) for r in db.execute('SELECT * FROM project WHERE id=?', (old_pid,))])
        kickoff_before = dict(db.execute('SELECT * FROM kickoff WHERE episode_id=?', (eid,)).fetchone())
        versions_before = list(db.execute('SELECT id,content FROM version'))
    first = env.wb.apply_project_profile(pid, 'marketing_tiktok', eid, 'marketing-switch')
    assert first == env.wb.apply_project_profile(pid, 'marketing_tiktok', eid, 'marketing-switch')
    with env.db() as db:
        assert before == canonical([dict(r) for r in db.execute('SELECT * FROM project WHERE id=?', (old_pid,))])
        kickoff = dict(db.execute('SELECT * FROM kickoff WHERE episode_id=?', (eid,)).fetchone())
        assert kickoff['idea_text'] == kickoff_before['idea_text']
        assert kickoff['executor_plan'] == kickoff_before['executor_plan']
        assert kickoff['spec'] == kickoff_before['spec']
        assert any(s['key'] == 'marketing-no-outro' for s in json.loads(kickoff['settings_snapshot']))
        assert list(db.execute('SELECT id,content FROM version')) == versions_before
        assert db.execute('SELECT count(*) FROM run').fetchone()[0] == 0
        assert db.execute('SELECT minimum FROM episode_product_rule WHERE episode_id=?', (eid,)).fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM director_decision WHERE episode_id=?', (eid,)).fetchone()[0] == 1
        assert len(selection(db, eid, 'story')) == 1
        assert all('marketing-methods/' in env.wb.custom_method_text(pid, vid)['title'] for vid in selection(db, eid, 'story'))
    assert env.wb.publish_settings(old_pid)['copy_format'] == 'instrumental_v1'
    assert env.wb.publish_settings(pid)['platform'] == 'tiktok_shop'


def test_tiktok_publish_output_has_independent_caption_and_internal_posting_notes(tmp_path):
    env = Env(tmp_path)
    pid = env.wb.create_project('marketing_tiktok')['projectId']
    cfg = env.wb.publish_settings(pid)
    content = dict(title='MILO claimed the cozy cave. LEO had other plans.',
                   body='One cozy cat cave. Two very different plans.', tags=['catcave', 'catsoftiktok'],
                   suno_title='Cozy Cave', suno_style='Instrumental; licensing status to be checked', suno_exclude='vocals',
                   extraFields=dict(posting_notes='开启商业内容及AI披露；核对同款挂载和音乐授权。'))
    pack = env.wb._compose_publish_content(content, cfg, dict(segments=[]), False)
    assert set(pack['platforms']) == {'youtube', 'facebook', 'instagram', 'tiktok'}
    assert '发布操作' not in pack['platforms']['tiktok']['description']
    assert '开启商业内容' not in pack['platforms']['tiktok']['description']
    assert pack['fields']['posting_notes'] == content['extraFields']['posting_notes']
    with pytest.raises(Rejected, match='合计最多 5'):
        env.wb._compose_publish_content({**content, 'body': '#bed #cats #comfort #pets'}, cfg, dict(segments=[]), False)
    for text in ['Shop at https://example.com', 'link in bio', 'puggyroom.com']:
        with pytest.raises(Rejected, match='站外'):
            env.wb._compose_publish_content({**content, 'body': text}, cfg, dict(segments=[]), False)


def test_project_rendering_policy_is_scoped_to_delivery_owner(tmp_path):
    env = Env(tmp_path)
    pid, eid = env.new_episode('marketing_tiktok')
    _, old = env.new_episode('puggy')
    with env.db() as db:
        for did, ep in [('ad', eid), ('series', old)]:
            db.execute('INSERT INTO delivery VALUES(?,?,?,?,?,?,?,?,?,?)', (did, ep, 'full', '[]', '', 'test', 'deliverable', '{}', did, 1))
        db.commit()
    marketing = bundledfinecut.episode_editing_policy(env.wb.store.root, 'ad')
    assert marketing['includeBrandOutro'] is False
    assert '不带品牌片尾' in marketing['instructions']
    assert bundledfinecut.episode_editing_policy(env.wb.store.root, 'series')['includeBrandOutro'] is True


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires FFmpeg')
def test_legacy_candidate_assembly_keeps_canvas_and_fractional_last_frame(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(bundledfinecut.SKILL / 'finecut'))
    from assemble import assemble

    source = tmp_path/'source.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=104x180:rate=24',
                    '-frames:v', '7', '-c:v', 'libx264', str(source)], check=True)
    output = tmp_path/'rough.mp4'
    meta = assemble([str(source)], str(output), preserve_source_frame=True)
    streams = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
        '-show_entries', 'stream=width,height,nb_frames', '-of', 'json', str(output)]))
    assert streams['streams'][0] == dict(width=104, height=180, nb_frames='9')
    assert meta['segments'][0]['rough_t1'] == .3


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires FFmpeg')
def test_actual_renderer_can_finish_without_reading_or_appending_outro(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(bundledfinecut.SKILL / 'finecut'))
    import workbench_run as runner
    from source_versions import fingerprint
    source, bgm = tmp_path/'source.mp4', tmp_path/'music.wav'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'smptebars=size=96x160:rate=30:duration=1',
                    '-f', 'lavfi', '-i', 'sine=frequency=400:duration=1', '-c:v', 'libx264', '-c:a', 'aac', '-shortest', str(source)], check=True)
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=300:duration=1', str(bgm)], check=True)
    runner.write(tmp_path/'segments.json', dict(segments=[dict(file=str(source), rough_t0=0, rough_t1=1)]))
    (tmp_path/'体检').mkdir()
    runner.write(tmp_path/'体检/analysis.json', dict(source=str(source), source_fingerprint=fingerprint(source)))
    runner.write(tmp_path/'bgm_beats.json', dict(beats=[], duration=1))
    runner.write(tmp_path/'outro-duration.json', 0)
    def forbidden(*_):
        pytest.fail('marketing render must never load a brand outro')
    monkeypatch.setattr(runner, 'outro_clip', forbidden)
    request = dict(clips=[dict(segment='SEG01', file=str(source), sha256=runner.sha256(source))],
                   bgm=str(bgm), bgmSha256=runner.sha256(bgm), includeBrandOutro=False)
    runner.write(tmp_path/'prepared.json', [[request['clips'][0]['sha256']], request['bgmSha256']])
    runner.prepare(tmp_path, request)
    assert runner.read(tmp_path/'outro-duration.json') == 0
    plan = dict(clips=[dict(segment='SEG01', start=0, end=1, speed=1, source_db=0, note='完整保留')],
                timingEdits=['SEG01'], gain=-7, minFinalSeconds=0, summary='商品故事', events=[], musicBreaks=[])
    runner.finish(tmp_path, request, plan)
    timeline = runner.read(tmp_path/'timeline.json')
    assert timeline['outro'] is None
    assert runner.probe(timeline['outputs'][0])['duration'] == pytest.approx(1, abs=.05)
    assert '无品牌片尾' in (tmp_path/'剪辑说明.md').read_text()
