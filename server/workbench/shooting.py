"""Production intent shared by the writer and continuous expert, without a new review stage."""
from . import timeline


def segment_duration_ms(seg):
    """Read segment budget in milliseconds, normalizing common camelCase / seconds aliases."""
    if not isinstance(seg, dict):
        return None
    for key in ('duration_ms', 'durationMs'):
        val = seg.get(key)
        if type(val) is int:
            return val
    for key in ('durationSec', 'duration_sec'):
        val = seg.get(key)
        if type(val) is int:
            return val * 1000
    return None


def restore_plan_order(content, script):
    """Correct system-owned ordering only; never invent or rewrite a shot."""
    import copy
    specs=(script or {}).get('shootingSegments') or []
    ids=[s.get('id') for s in specs]
    segments=content.get('segments') or []
    if not ids or len(ids)!=len(set(ids)) or len(segments)!=len(ids) or {s.get('id') for s in segments}!=set(ids):
        return content
    if any(s.get('segment') not in ids for s in content.get('shots', [])):
        return content
    result=copy.deepcopy(content)
    byid={s['id']:s for s in result['segments']}
    result['segments']=[dict(byid[sid],order=i) for i,sid in enumerate(ids,1)]
    shots=[]
    for sid in ids:
        shots.extend(sorted((s for s in result['shots'] if s['segment']==sid),key=lambda s:s.get('order',0)))
    result['shots']=[dict(s,order=i) for i,s in enumerate(shots,1)]
    return result


def repair_plan_order(wb, episode_id, version_id, command_id):
    from .db import connect
    with connect(wb.db_path) as db:
        version=wb._version_of(db,version_id,db.execute("SELECT id FROM artifact WHERE episode_id=? AND stage='plan'",(episode_id,)).fetchone()[0])
        import json
        original=json.loads(version['content'])
        result=restore_plan_order(original,wb._adopted_content(db,episode_id,'script'))
    if result==original:
        return dict(versionId=version_id,changed=False)
    saved=wb._save_manual(version['artifact_id'],version_id,
        dict(segments=result['segments'],shots=result['shots']),command_id,
        origin='combined',same_edition=True,note='工作台纠正系统段序与镜序；所有镜头正文、时长、图号及已完成分批原样保留')
    return dict(saved,changed=True)


def writing_problems(stage, content, script=None):
    """Feedback for the existing writing retry, not a new adoption/approval gate.

    Historical manuscripts without shootingSegments remain readable and adoptable.
    """
    segments = content.get('shootingSegments') if stage == 'script' else (script or {}).get('shootingSegments')
    if segments is None:
        return []
    if not isinstance(segments, list) or not segments:
        return ['shootingSegments 应为实际拍摄段落数组']
    problems, ids, seen = [], [], {}
    for n, s in enumerate(segments, 1):
        if not isinstance(s, dict):
            problems.append(f'第 {n} 项不是拍摄段记录，shootingSegments 应为实际拍摄段落数组')
            continue
        sid = s.get('id')
        if not isinstance(sid, str) or not sid:
            problems.append(f'第 {n} 项缺少段号，拍摄段落须使用唯一段号')
        elif sid in seen:
            problems.append(f'第 {n} 项与第 {seen[sid]} 项重号 {sid}，拍摄段落须使用唯一段号')
        else:
            seen[sid] = n
            ids.append(sid)
        d = segment_duration_ms(s)
        if type(d) is not int or d % timeline.SEGMENT_STEP_MS or not timeline.MIN_SEGMENT_MS <= d <= timeline.MAX_SEGMENT_MS:
            label = sid if isinstance(sid, str) and sid else '未编号'
            problems.append(f"第 {n} 项 {label} 拍摄预算须为当前入口5–15秒整秒，调整自然段界，不填无效等待")
    if stage == 'plan' and len(ids) == len(segments):
        lay = timeline.layout(content)
        if [s['id'] for s in lay['segments']] != ids:
            problems.append('分镜须沿用剧本拍摄段号及顺序，不另按场次重新分段')
        expected = {s['id']: segment_duration_ms(s) for s in segments}
        declared = {s.get('id'): s.get('duration_ms') for s in content.get('segments', []) if isinstance(s, dict)}
        for s in lay['segments']:
            sid = s['id']
            decl = declared.get(sid)
            if not timeline.MIN_SEGMENT_MS <= s['duration_ms'] <= timeline.MAX_SEGMENT_MS or s['duration_ms'] % timeline.SEGMENT_STEP_MS:
                problems.append(f"{sid} 段内窗口合计 {s['duration_ms']}ms 超出 5–15 秒整秒硬上限")
            elif s['duration_ms'] != expected.get(sid) and not (
                isinstance(decl, int) and not isinstance(decl, bool)
                and decl == s['duration_ms']
                and decl % timeline.SEGMENT_STEP_MS == 0
                and timeline.MIN_SEGMENT_MS <= decl <= timeline.MAX_SEGMENT_MS
            ):
                problems.append(f"{sid} 段内窗口合计须对应剧本拍摄预算")
        for shot in content.get('shots', []):
            if type(shot.get('duration_ms')) is not int or shot['duration_ms'] not in (1000, 2000, 3000):
                problems.append(f"{shot['id']} 观看窗口须为1–3秒整秒；同镜可平铺延续，不强制切镜")
    return problems
