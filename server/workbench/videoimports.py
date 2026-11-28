"""Director-supplied clips: retain every version and explicitly track changed joins."""
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import time

from . import filmedit, videoreview
from .storage import canonical, file_sha256, write_atomic

SCHEMA = """
CREATE TABLE IF NOT EXISTS video_import(
 delivery TEXT,segment TEXT,id TEXT,folder TEXT,filename TEXT,duration REAL,created_at REAL,
 PRIMARY KEY(delivery,segment,id));
CREATE TABLE IF NOT EXISTS video_source_change(
 delivery TEXT,segment TEXT,source TEXT,import_id TEXT,resolved INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(delivery,segment,source));
"""


def pending(db, delivery):
    return [dict(r) for r in db.execute(
        "SELECT segment,source,import_id FROM video_source_change WHERE delivery=? AND resolved=0",
        (delivery,))]


def busy(queue, row):
    if not row:
        return False
    worker = queue.running.get((row['delivery'], row['segment']))
    if worker and worker.is_alive():
        return True
    if row['state'] in ('生成中', '待核对'):
        return True
    if row['state'] == '审片中':
        from .executors.chat_api import unresolved_dispatch
        return bool(unresolved_dispatch(queue.directory(row['delivery'], row['segment'], row['round']) / 'expert'))
    return False


def _check_idle(queue, db, delivery, segment):
    row = db.execute("SELECT * FROM job WHERE delivery=? AND segment=?", (delivery, segment)).fetchone()
    if busy(queue, row):
        raise ValueError('本段还有生成或审片请求，请等本轮结束后再导入；原请求和视频会保留')
    if filmedit.status(queue.root / delivery / 'finecut').get('state') == '渲染中':
        raise ValueError('精剪正在处理素材，请等本轮结束后再替换视频')
    return row


def import_clip(queue, delivery, segment, stream, filename):
    from .videoqueue import safe_id
    safe_id(delivery)
    safe_id(segment)
    if segment not in queue.segments(delivery):
        raise ValueError('视频段不属于本次交付')
    if Path(filename or '').suffix.lower() != '.mp4':
        raise ValueError('请选择 MP4 视频文件')
    with queue.db() as db:
        _check_idle(queue, db, delivery, segment)
    digest = hashlib.sha256()
    stream.seek(0)
    for block in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(block)
    ident = 'import-' + digest.hexdigest()
    folder = queue.root / delivery / segment / ident
    folder.mkdir(parents=True, exist_ok=True)
    video = folder / 'result.mp4'
    if not video.is_file() or file_sha256(video) != digest.hexdigest():
        stream.seek(0)
        with video.open('wb') as target:
            shutil.copyfileobj(stream, target, length=1024 * 1024)
    try:
        media = filmedit.probe(video)
        duration = float(media['format']['duration'])
        if not math.isfinite(duration) or duration <= 0 or not any(
                s.get('codec_type') == 'video' for s in media['streams']):
            raise ValueError()
        # Actual decoded frames are also needed when a later segment inherits
        # this clip. Sampling is local and does not constitute an AI assessment.
        _, times, _ = videoreview.frame_sheets(video, folder / 'expert/work', whole_movie=True)
    except (subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise ValueError('文件没有可读取的视频画面或有效时长，请检查 MP4 文件') from exc
    affected = []
    with queue.db() as db:
        row = _check_idle(queue, db, delivery, segment)
        rel = str(folder.relative_to(queue.data))
        if row and row['adopted'] == rel:
            return dict(id=ident, affectedSegments=[], alreadyAdopted=True)
        now = time.time()
        receipt = dict(source='director_import', reviewer='director', filename=Path(filename).name,
                       createdAt=now, sha256=digest.hexdigest(), duration=duration,
                       previousAdopted=row['adopted'] if row else None, audio='未试听')
        write_atomic(folder / 'import.json', canonical(receipt))
        # The shared media readers need an interval and byte identity. This is a
        # director adoption receipt, not an independent/expert AI assessment.
        write_atomic(folder / 'expert/visual-review.json', canonical(dict(
            reviewer='director', evidence=dict(sha256=digest.hexdigest(), source='director_import'),
            media=media, frameTimes=times, audio='未试听', visualReview=dict(decision='采用', usableStart=0,
                usableEnd=duration, stateSecond=duration / 2, join='导演导入并采用',
                reason='导演选择自备视频替换本段；未经过 AI 审片', cutAdvice=''))))
        write_atomic(folder / 'bindings.json', canonical(dict(bindings=[], skipped=[])))
        for other in db.execute('SELECT * FROM job WHERE delivery=? AND segment<>?', (delivery, segment)):
            if not any(d['source'] == segment for d in json.loads(other['deps'])):
                continue
            work = queue.directory(delivery, other['segment'], other['round'])
            if (other['adopted'] or other['state'] in ('生成中', '审片中', '待核对')
                    or (work / 'trial.json').exists() or (work / 'result.mp4').exists()):
                db.execute('INSERT INTO video_source_change VALUES(?,?,?,?,0) '
                           'ON CONFLICT(delivery,segment,source) DO UPDATE SET import_id=excluded.import_id,resolved=0',
                           (delivery, other['segment'], segment, ident))
                affected.append(other['segment'])
        # Keep finished fine cuts with their original input files, rather than
        # silently continuing to serve a movie made from the replaced clip.
        finecut = queue.root / delivery / 'finecut'
        if finecut.exists():
            finecut.rename(finecut.with_name('finecut-before-' + str(time.time_ns())))
        db.execute('UPDATE soundtrack SET handoff=NULL WHERE delivery=?', (delivery,))
        db.execute('INSERT INTO video_import VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                   (delivery, segment, ident, rel, Path(filename).name, duration, now))
        db.execute("INSERT INTO job(delivery,segment,state,deps,adopted) VALUES(?,?,'已采用','[]',?) "
                   "ON CONFLICT(delivery,segment) DO UPDATE SET state='已采用',adopted=excluded.adopted,error=''",
                   (delivery, segment, rel))
        db.execute('UPDATE video_source_change SET resolved=1 WHERE delivery=? AND segment=?', (delivery, segment))
        db.execute('INSERT INTO episode_control(delivery,paused,ended) VALUES(?,1,0) '
                   'ON CONFLICT(delivery) DO UPDATE SET paused=1', (delivery,))
    from .expertrules import register_media
    register_media(queue.data, delivery, 'package', 'video:'+segment, digest.hexdigest(), '12 分段视频 '+segment)
    queue.wake.set()
    return dict(id=ident, affectedSegments=affected, alreadyAdopted=False)


def keep_join(queue, delivery, segment):
    """The director has inspected the existing dependent clip and elects to keep it."""
    with queue.db() as db:
        row = _check_idle(queue, db, delivery, segment)
        if not row or not row['adopted']:
            raise ValueError('本段尚无采用视频，请导入替换或等待本轮完成后核对')
        db.execute('UPDATE video_source_change SET resolved=1 WHERE delivery=? AND segment=?', (delivery, segment))
    queue.wake.set()
