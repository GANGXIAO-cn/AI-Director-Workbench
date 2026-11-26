"""Exercise self-supplied clips with real tiny MP4s, without model/cloud calls."""
from io import BytesIO
import json
import subprocess
from threading import Event
from types import SimpleNamespace

import pytest

from workbench import productionmusic, videoimports, videoplan
from workbench.storage import canonical, file_sha256, write_atomic
from workbench.videoqueue import VideoQueue


@pytest.fixture
def clips(tmp_path):
    result = []
    for color in ('red', 'blue'):
        path = tmp_path / (color + '.mp4')
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        f'color=c={color}:s=32x48:r=10:d=0.4', '-c:v', 'libx264',
                        '-pix_fmt', 'yuv420p', str(path)], check=True)
        result.append(path.read_bytes())
    return result


@pytest.fixture
def queue(tmp_path, monkeypatch, clips):
    q = VideoQueue(tmp_path / 'data')
    monkeypatch.setattr(q, 'segments', lambda _: ['A', 'B', 'C'])
    monkeypatch.setattr(videoplan, 'material', lambda *_: (
        {s: [dict(name='state', protected=False)] for s in 'ABC'}, None))
    q.enqueue_batch('d', [dict(segment='A', dependencies=[]),
        dict(segment='B', dependencies=[dict(source='A', slot=1, note='state')]),
        dict(segment='C', dependencies=[dict(source='B', slot=1, note='state')])])
    for sid in 'AB':
        folder = q.directory('d', sid, 0)
        folder.mkdir(parents=True)
        (folder / 'result.mp4').write_bytes(clips[0])
        write_atomic(folder / 'expert/visual-review.json', canonical(dict(
            evidence=dict(sha256=file_sha256(folder/'result.mp4')),
            visualReview=dict(decision='采用', reason='original', usableStart=0, usableEnd=0.4))))
        with q.db() as db:
            db.execute("UPDATE job SET state='已采用',adopted=? WHERE delivery='d' AND segment=?",
                       (str(folder.relative_to(q.data)), sid))
    return q


def test_import_retains_original_and_budget_and_tracks_only_existing_direct_join(queue, clips):
    q = queue
    original = q.directory('d', 'A', 0) / 'result.mp4'
    old_hash = file_sha256(original)
    before = q.view('d')['budget']
    imported = videoimports.import_clip(q, 'd', 'A', BytesIO(clips[1]), 'my-shot.mp4')
    assert imported['affectedSegments'] == ['B']
    view = q.view('d')
    assert view['paused'] and view['budget'] == before
    a, b, c = view['jobs']
    assert a['state'] == '已采用' and a['imports'][0]['selected']
    assert b['sourceChanges'] == ['A'] and not c['sourceChanges']
    assert file_sha256(original) == old_hash
    assert q.media_folder('d', 'A', '0') == original.parent
    folder = q.media_folder('d', 'A', 'adopted')
    assert folder == q.media_folder('d', 'A', imported['id'])
    assert (folder/'result.mp4').read_bytes() == clips[1]
    report = json.loads((folder/'expert/visual-review.json').read_bytes())
    assert report['reviewer'] == 'director' and report['audio'] == '未试听'
    assert report['visualReview']['usableEnd'] == pytest.approx(0.4)
    assert report['frameTimes'] and list((folder/'expert/work').glob('frames-*.jpg'))
    from workbench.videoreview import state_frame
    second = report['frameTimes'][0]
    assert state_frame(folder/'result.mp4', folder, second, 0, 0.4)['sourceHash'] == report['evidence']['sha256']
    again = videoimports.import_clip(q, 'd', 'A', BytesIO(clips[1]), 'same.mp4')
    assert again['alreadyAdopted'] and len(q.view('d')['jobs'][0]['imports']) == 1


def test_pending_join_blocks_downstream_until_director_keeps_clip(queue, clips, monkeypatch):
    q = queue
    videoimports.import_clip(q, 'd', 'A', BytesIO(clips[1]), 'replacement.mp4')
    q.account('test', 'https://www.runninghub.ai', 'plus', 1, 'test-key')
    q.pause('d', False)
    seen = []
    done = Event()
    def execute(job, account, deps, sources):
        seen.append(job['segment'])
        done.set()
    monkeypatch.setattr(q, 'execute', execute)
    q.dispatch()
    assert not seen
    videoimports.keep_join(q, 'd', 'B')
    q.dispatch()
    assert done.wait(2) and seen == ['C']


def test_import_ended_delivery_does_not_restart_and_replacement_clears_own_join(queue, clips):
    q = queue
    q.end('d')
    videoimports.import_clip(q, 'd', 'A', BytesIO(clips[1]), 'replacement.mp4')
    assert q.view('d')['ended']
    videoimports.import_clip(q, 'd', 'B', BytesIO(clips[1]), 'next-shot.mp4')
    assert not q.view('d')['jobs'][1]['sourceChanges']
    assert q.view('d')['ended'] and q.view('d')['paused']


def test_active_or_invalid_clip_cannot_replace_adoption(queue, clips):
    q = queue
    old = q.media_folder('d', 'A', 'adopted')
    with q.db() as db:
        db.execute("UPDATE job SET state='审片中' WHERE segment='A'")
    q.running[('d', 'A')] = SimpleNamespace(is_alive=lambda: True)
    with pytest.raises(ValueError, match='本轮结束'):
        videoimports.import_clip(q, 'd', 'A', BytesIO(clips[1]), 'replacement.mp4')
    q.running = {}
    with q.db() as db:
        db.execute("UPDATE job SET state='已采用' WHERE segment='A'")
    with pytest.raises(ValueError, match='有效时长'):
        videoimports.import_clip(q, 'd', 'A', BytesIO(b'not a video'), 'broken.mp4')
    assert q.media_folder('d', 'A', 'adopted') == old
    assert not q.view('d')['paused']


def test_paused_waiting_review_can_be_replaced_without_sending_review(queue, clips):
    q = queue
    q.pause('d', True)
    with q.db() as db:
        db.execute("UPDATE job SET state='审片中',adopted=NULL WHERE segment='A'")
    assert q.view('d')['jobs'][0]['canImport']
    videoimports.import_clip(q, 'd', 'A', BytesIO(clips[1]), 'my-video.mp4')
    assert q.view('d')['jobs'][0]['state'] == '已采用'


def test_old_finecut_is_archived_and_pending_join_prevents_new_handoff(queue, clips):
    q = queue
    finecut = q.root/'d/finecut'
    finecut.mkdir()
    (finecut/'final.mp4').write_bytes(clips[0])
    (finecut/'inputs.json').write_text('{"old":true}')
    with q.db() as db:
        db.execute("INSERT INTO soundtrack(delivery,brief,state,audio,handoff) VALUES(?,?, '已就绪',?,?)",
                   ('d', json.dumps(dict(publish='pub', segments=['A', 'B'])), 'audio.mp3',
                    str((finecut/'inputs.json').relative_to(q.data))))
    videoimports.import_clip(q, 'd', 'A', BytesIO(clips[1]), 'replacement.mp4')
    archive, = (q.root/'d').glob('finecut-before-*')
    assert (archive/'final.mp4').read_bytes() == clips[0]
    with q.db() as db:
        row = db.execute('SELECT * FROM soundtrack').fetchone()
        assert row['handoff'] is None
        productionmusic.prepare_handoff(q, db, row)
        assert db.execute('SELECT handoff FROM soundtrack').fetchone()[0] is None
    (q.data/'audio.mp3').write_bytes(b'kept soundtrack')
    videoimports.keep_join(q, 'd', 'B')
    with q.db() as db:
        productionmusic.prepare_handoff(q, db, db.execute('SELECT * FROM soundtrack').fetchone())
        handoff = db.execute('SELECT handoff FROM soundtrack').fetchone()[0]
    current = json.loads((q.data/handoff).read_bytes())
    assert current['clips'][0]['sha256'] == file_sha256(q.media_folder('d', 'A', 'adopted')/'result.mp4')
    assert current['clips'][0]['video'].startswith(str(q.media_folder('d', 'A', 'adopted').relative_to(q.data)))


def test_multipart_import_and_preview_route(queue, clips):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from workbench.videoapi import router
    app = FastAPI()
    app.include_router(router(queue, False))
    with TestClient(app) as client:
        response = client.post('/api/video/d/A/import', files={'file': ('custom.mp4', clips[1], 'video/mp4')})
        assert response.status_code == 200
        assert response.json()['jobs'][0]['imports'][0]['selected']
        assert client.get('/api/video/d/A/video/adopted').content == clips[1]
        assert client.post('/api/video/d/B/keep-join').status_code == 200
