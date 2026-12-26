"""Report dispatch, legacy recovery and report-only decisions for continuous 06."""
import json

from . import workflow
from .db import dumps
from .errors import Conflict, ReportLimitReached, row
from .topicruntime import read_runtime


REPORT_LIMIT = 3
REPORT_FIELDS = set(workflow.FIELDS['stress'])
ITEM_KEYS = {'issues': 'id', 'options': 'issueId', 'productionNotes': 'id'}
ITEM_SUBFIELDS = {
    'issues': frozenset(('stage', 'sceneIds', 'evidence', 'problem', 'severity')),
    'options': frozenset(('repairScope', 'proposal', 'changesCore')),
    'productionNotes': frozenset(('sceneIds', 'note')),
}


def frozen_read(wb, run, manifest):
    """The diagnosis is never evidence of the earlier, script-only read."""
    if run['base_version_id']:
        return wb._continuous_version(run['base_version_id']).get('retelling')
    text = manifest.get("coldRetelling")
    path = wb.store.run_dir(run["id"]) / "cold-read.json"
    if not text and path.is_file():
        text = json.loads(path.read_bytes())["retelling"]
    if text is not None and (not isinstance(text, str) or not text.strip()):
        raise ValueError("首次冷读复述为空")
    return text


def bind_read(result, artifact_id, text):
    """Use the same frozen value on live intake and replay. Errata have their own expert path."""
    if not text or not isinstance(result, dict) or result.get("kind") != "draft":
        return
    changes = result.get("changes")
    if isinstance(changes, list):
        result["changes"] = [c for c in changes if not isinstance(c, dict) or c.get("field") != "retelling"]
        result["changes"].append(dict(targetId=artifact_id, field="retelling", value=text))


def parse_report_fields(fields, report):
    """Parse top-level report fields and optional item/subfield paths (e.g. issues.I02.problem)."""
    if not isinstance(fields, list) or not fields or not isinstance(report, dict):
        return None
    top_fields = []
    whole_fields = set()
    explicit_items = {}
    whole_items = set()
    explicit_subfields = {}
    for entry in fields:
        if not isinstance(entry, str) or not entry:
            return None
        if entry in REPORT_FIELDS:
            if entry not in top_fields:
                top_fields.append(entry)
            whole_fields.add(entry)
            continue
        parts = entry.split('.')
        if len(parts) not in (2, 3) or any(not p for p in parts):
            return None
        field, item_id = parts[0], parts[1]
        sub = parts[2] if len(parts) == 3 else None
        key = ITEM_KEYS.get(field)
        rows = report.get(field) if key else None
        if not key or not isinstance(rows, list):
            return None
        matched = [r for r in rows if isinstance(r, dict) and r.get(key) == item_id]
        if not matched:
            return None
        if sub is not None and (sub == key or (sub not in ITEM_SUBFIELDS[field] and not any(sub in r for r in matched))):
            return None
        if field not in top_fields:
            top_fields.append(field)
        bucket = explicit_items.setdefault(field, [])
        if item_id not in bucket:
            bucket.append(item_id)
        if sub is None:
            whole_items.add((field, item_id))
            explicit_subfields.get(field, {}).pop(item_id, None)
        elif (field, item_id) not in whole_items:
            subs = explicit_subfields.setdefault(field, {}).setdefault(item_id, [])
            if sub not in subs:
                subs.append(sub)
    for field in whole_fields:
        explicit_items.pop(field, None)
        explicit_subfields.pop(field, None)
    explicit_subfields = {f: m for f, m in explicit_subfields.items() if m}
    return top_fields, explicit_items, explicit_subfields


def pending_spec_notice(db, kickoff):
    spec = kickoff['spec']
    topic = read_runtime(db, kickoff['topic_id']) if kickoff.get('topic_id') else None
    pending = []
    if spec.get('targetDuration', 'story_driven') == 'story_driven':
        pending.append('开工时全片时长随故事决定，未指定硬性目标秒数。可按选题建议与已采用分场预算核对文字节奏，实际片长留待粗剪核对。')
    if not (spec.get('filmFormat') or '').strip() and not (topic and topic.get('form')):
        pending.append('开工规格未单列作品形态。采用稿已明确形态时据此核对节奏，材料仍缺时保留形态适配判断。')
    return '待导演确认：' + ''.join(pending) if pending else ''


def complete_diagnosis(db, kickoff, diagnosis):
    if '待导演确认' in diagnosis:
        return diagnosis
    notice = pending_spec_notice(db, kickoff)
    return diagnosis + '\n\n' + notice if notice else diagnosis


def prepare_dispatch(db, cid, eid):
    """Check a whole report before creating its files, under create_task's write transaction."""
    record = row(db, 'SELECT * FROM continuous_run WHERE id=? AND episode_id=?', cid, eid)
    cursor = json.loads(record['cursor'])
    if record['state'] != 'running' or record['pause_requested'] or cursor.get('pendingUserChange'):
        raise Conflict('连续制作状态已变化，请从当前进度接续')
    # A second caller can arrive before the first one consumes a queued or returned report.
    # Only reuse this run's own whole report, never an expert judgment or a local erratum.
    if cursor.get('queue'):
        pending = db.execute("""SELECT r.id AS runId,t.id AS taskId,t.artifact_id AS artifactId,h.id AS threadId
            FROM json_each(?) q JOIN run r ON r.id=q.value JOIN task t ON t.id=r.task_id
            JOIN thread h ON h.task_id=t.id WHERE t.episode_id=? AND t.stage='stress'
            AND r.purpose='create' AND r.base_version_id IS NULL
            AND json_extract(t.executor_plan,'$.creationRole')='review' ORDER BY q.key LIMIT 1""",
            (dumps(cursor['queue']), eid)).fetchone()
        if pending:
            return cursor, dict(pending)
    if cursor.get('stressReports', 0) >= REPORT_LIMIT:
        raise ReportLimitReached('06 本轮整份报告发起次数已到上限，请核对原任务回稿，已有完整报告交专家裁决')
    return cursor, None


def register_dispatch(db, cid, cursor, rid):
    """Commit the reservation, run and command receipt together."""
    cursor['stressRouting'] = 1
    cursor['stressReports'] = cursor.get('stressReports', 0) + 1
    cursor['nextRepair'] = None
    cursor['queue'].append(rid)
    cursor['ownedRuns'].append(rid)
    db.execute('UPDATE continuous_run SET cursor=? WHERE id=?', (dumps(cursor), cid))


def recover_legacy(wb, db, record, cursor):
    """Count original report commands once, excluding judgments and technical retries."""
    if cursor.get('stressRouting') or cursor.get('stage') != 'stress':
        return False
    cid = record['id']
    boundary = db.execute("""SELECT max(created_at) FROM version
        WHERE id IN (SELECT value FROM json_each(?))""", (dumps(cursor.get('userStamp', [])),)).fetchone()[0]
    last_adoption = db.execute("""SELECT max(a.created_at) FROM adoption a
        JOIN artifact art ON art.id=a.artifact_id WHERE art.episode_id=? AND a.created_at>=?
        AND NOT EXISTS (SELECT 1 FROM ai_decision d WHERE d.kind='adopt' AND d.ref=a.id)""",
        (record['episode_id'], record['created_at'])).fetchone()[0]
    reports = db.execute("""SELECT c.command_id,r.task_id FROM command c
        JOIN run r ON r.id=json_extract(c.result,'$.runId') JOIN task t ON t.id=r.task_id
        WHERE c.kind='create_task' AND c.command_id GLOB ? AND t.episode_id=? AND t.stage='stress'
        AND c.created_at>=? AND json_extract(t.executor_plan,'$.creationRole')='review'""",
        (cid + ':*', record['episode_id'], max(record['created_at'], boundary or 0, last_adoption or 0))).fetchall()
    cursor['stressReports'] = max(cursor.get('stressReports', 0), len(reports))
    cursor['stressRouting'] = 1
    # Rejudge a legacy expert rejection on its existing report. Never resend an
    # interrupted writer automatically, or discard a running/unknown receipt.
    obsolete = {r['task_id'] for r in reports if r['command_id'].startswith(cid + ':ordered-repair:')}
    for rid in list(cursor.get('queue', [])):
        run = row(db, 'SELECT task_id,status,reason FROM run WHERE id=?', rid)
        if run['task_id'] not in obsolete or run['status'] not in ('queued','stopped','failed') or run['reason']=='submission_unknown':
            continue
        if run['status'] == 'queued':
            wb._finish(rid, 'stopped', reason='旧版报告返修已交回专家核对', db=db)
        cursor['queue'].remove(rid)
        if cursor.get('waitingRun') == rid:
            cursor.pop('waitingRun')
    pending = cursor.get('nextRepair') or {}
    if pending.get('stage') == 'stress' and pending.get('repairDecision'):
        cursor['nextRepair'] = None
    return True


INSTRUCTION = (
    '06 报告采用决定：你只决定这份诊断报告是否准确可用。报告准确、所列正文有错，应 adopt 报告，'
    '开工未定的规格只影响相应判断，已采用的文字预算及作品形态可作为审查依据。规格缺项本身不派返修。'
    '保留问题交给后续专家按问题编号选择方案、放行或在本次剧本审查中局部修改，采用诊断不代表正文过关。'
    '已能逐项裁决全部必改问题时，可随 adopt 提交 issueDecisions 数组，每项 issueId、waive、reason、'
    'optionIndex 或 newProposal，写清本剧本指定场次和具体改法。'
    '只有报告自己的复述、引文、诊断或登记确实写错，才选 revise_report，'
    '在 reportFields 给出报告自身需要改的字段名，reason 写明报告原文哪里错和应怎样改；'
    '禁止以重写报告代替修改已采用的正文。'
)


def ruling_errors(answer, report, *, script_scenes=None):
    choices = answer.get('issueDecisions', [])
    ids = {i.get('id') for i in report.get('issues',[]) if isinstance(i,dict)}
    if not isinstance(choices,list) or any(not isinstance(c,dict) or not isinstance(c.get('issueId'),str)
                                           or c['issueId'] not in ids for c in choices):
        return ['issueDecisions 须逐条引用本报告的问题编号']
    if answer.get('action') == 'revise_report':
        fields = answer.get('reportFields')
        parsed = parse_report_fields(fields, report)
        if parsed is None:
            return ['请在 reportFields 点名本报告确需修订的实际字段（顶层字段：retelling、scope、diagnosis、issues、options、productionNotes、notes，或已有条目路径如 issues.I02、issues.I02.problem）']
        top_fields, explicit_items, _ = parsed
        for field in top_fields:
            key = ITEM_KEYS.get(field)
            if not key:
                continue
            rows = report.get(field)
            if not isinstance(rows, list):
                continue
            unique_ids = list(dict.fromkeys(r.get(key) for r in rows if isinstance(r, dict) and isinstance(r.get(key), str)))
            if len(unique_ids) > 1 and field not in explicit_items:
                return [f'本报告 {field} 有多项记录，请在 reportFields 点名具体条目（如 {field}.{unique_ids[0]}）']
        if 'retelling' in top_fields and script_scenes and len(script_scenes) > 1:
            valid_scenes = {s['id'] for s in script_scenes if isinstance(s, dict) and isinstance(s.get('id'), str)}
            chosen_scenes = answer.get('retellingScenes')
            if (not isinstance(chosen_scenes, list) or not chosen_scenes
                    or any(not isinstance(s, str) or s not in valid_scenes for s in chosen_scenes)):
                return ['订正多场剧本的冷读复述时，请在 retellingScenes 点名对照的实际场号']
    return []


def correct_report_fields(wb, cid, report, order, fields, *, retelling_scenes=None):
    """Apply corrections to the existing report and retain the original cold reading."""
    from .db import connect, transaction
    from .stressrepairs import upstream_basis

    value = wb._continuous_checkpoint(cid)
    eid = value['episode_id']
    with connect(wb.db_path) as db:
        basis = upstream_basis(db, eid)
        script = wb._adopted_content(db, eid, 'script') or {}
    parsed = parse_report_fields(fields, report['content'])
    if parsed is not None:
        top_fields, explicit_items, explicit_subfields = parsed
    else:
        top_fields, explicit_items, explicit_subfields = list(fields), {}, {}
    changes = {}
    if 'retelling' in top_fields:
        original=report['content'].get('retelling','')
        scenes=script.get('scenes',[])
        if retelling_scenes:
            named=[r for r in scenes if r['id'] in retelling_scenes]
        else:
            named=[r for r in scenes if r['id'] in order['reason']]
        if not named and len(scenes)>1:
            ids={r['id']:r.get('heading','') for r in scenes}
            answer,_=wb._continuous_bounded_json(cid,'06勘误定位',report['id'],
                '只指出复述错误涉及的实际场号。reply 返回 {"sceneIds":["场号"]}。',
                dict(reason=order['reason'],scenes=ids),lambda a:[] if isinstance(a,dict) and isinstance(a.get('sceneIds'),list)
                and a['sceneIds'] and all(isinstance(i,str) and i in ids for i in a['sceneIds']) else ['请点名具体场次'],stage='stress')
            named=[r for r in scenes if r['id'] in answer['sceneIds']]
        def valid(a):
            return [] if isinstance(a,dict) and isinstance(a.get('before'),str) and a['before'] and original.count(a['before'])==1 and isinstance(a.get('after'),str) and a['after'].strip() else ['点名复述中唯一的原句及订正句']
        patch,_=wb._continuous_bounded_json(cid,'06复述勘误',report['id'],
            '对照点名场次订正复述的一处错误。reply 返回 {"before":"准确原句","after":"订正句"}。',
            dict(original=original,reason=order['reason'],scenes=named or scenes[:1]),valid,stage='stress')
        changes['retelling']=original.replace(patch['before'],patch['after'],1)
    other = sorted(set(top_fields) - {'retelling'})
    if other:
        with connect(wb.db_path) as db:
            settings = wb._kickoff(db,eid)['settings_snapshot']
        import re
        keys=ITEM_KEYS
        scope={}
        for field in other:
            if field not in keys or not report['content'].get(field):continue
            if field in explicit_items:
                scope[field]=set(explicit_items[field])
                continue
            key=keys[field]
            rows=report['content'][field]
            ids=list(dict.fromkeys(r[key] for r in rows))
            selected=[i for i in ids if re.search(r'(?<![\w-])'+re.escape(i)+r'(?![A-Za-z0-9_-])',order['reason'],re.ASCII)]
            if not selected and len(ids)==1:selected=ids
            if not selected:
                selected,_=wb._continuous_bounded_json(cid,'06条目定位',report['id']+':'+field,
                    '只返回本次报告勘误涉及的条目编号数组。',
                    dict(field=field,reason=order['reason'],items=[{k:v for k,v in r.items() if k in (key,'problem','note','proposal')} for r in rows]),
                    lambda a:[] if isinstance(a,list) and a and all(isinstance(v,str) and v in ids for v in a) else ['请点名实际条目'],stage='stress')
            scope[field]=set(selected)
        def scoped_changes(answer):
            result=dict(answer)
            for field,ids in scope.items():
                key=keys[field]
                patches=answer[field]
                old=report['content'][field]
                if (not isinstance(patches,list) or any(not isinstance(r,dict) for r in patches)
                        or [r.get(key) for r in patches]!=[r[key] for r in old if r[key] in ids]):
                    raise ValueError('按原顺序仅提交点名记录：'+field)
                it=iter(patches)
                merged_rows=[]
                for r in old:
                    if r[key] not in ids:
                        merged_rows.append(r)
                        continue
                    patch=next(it)
                    allowed_subs=explicit_subfields.get(field,{}).get(r[key])
                    if allowed_subs:
                        missing=[k for k in allowed_subs if k not in patch]
                        if missing:
                            raise ValueError(f'{field}.{r[key]} 缺少点名子字段：' + '、'.join(missing))
                        extra=[k for k,v in patch.items() if k!=key and k not in allowed_subs and v!=r.get(k)]
                        if extra:
                            raise ValueError(f'{field}.{r[key]} 只允许修改子字段：' + '、'.join(allowed_subs))
                        merged_rows.append({**r, **{k: patch[k] for k in allowed_subs}})
                    else:
                        merged_rows.append(dict(r,**patch))
                result[field]=merged_rows
            return result
        def validate(answer):
            if not isinstance(answer,dict) or set(answer)!=set(other):
                return ['只返回专家点名的字段：'+dumps(other)]
            try:merged = {**report['content'], **changes, **scoped_changes(answer)}
            except ValueError as exc:return [str(exc)]
            with connect(wb.db_path) as db:
                art = row(db,'SELECT * FROM artifact WHERE id=?', report['artifact_id'])
                errors = wb._content_gate(db,art,merged,check_supplement_conflicts=False)['formatErrors']
            return errors + workflow.report_item_errors(merged, merged.get('issues'))
        diag_instruction = '按专家指出的报告错误局部订正。reply 只返回 fields 中的字段及其完整值，保留其他已确认问题和编号。'
        diag_material = dict(fields=other,report={k:([r for r in report['content'][k] if r[keys[k]] in scope[k]] if k in scope else report['content'].get(k)) for k in other},reason=order['reason'],settings=settings)
        if explicit_subfields:
            diag_instruction += '若提供了 allowedSubfields，对应条目只允许改动列出的子字段，其余子字段必须保持原值。'
            diag_material['allowedSubfields'] = explicit_subfields
        answer, _ = wb._continuous_bounded_json(cid, '06诊断勘误', report['id'],
            diag_instruction, diag_material, validate, stage='stress')
        changes.update(scoped_changes(answer))
    state = wb._continuous_checkpoint(cid)
    kind = '06诊断勘误' if other else '06复述勘误'
    rid = state['cursor']['judgmentReceipts'][kind+':'+report['id']]['runId']
    with transaction(wb.db_path) as db:
        def save():
            if upstream_basis(db,eid)!=basis:
                raise Conflict('正文已更新，须按当前采用稿核对报告')
            content = {**report['content'], **changes}
            if 'diagnosis' in changes:
                content['diagnosis'] = complete_diagnosis(db, wb._kickoff(db, eid), changes['diagnosis'])
            status=row(db,'SELECT state,pause_requested FROM continuous_run WHERE id=?',cid)
            if status['state']!='running' or status['pause_requested']:
                raise Conflict('连续制作已暂停，勘误从已有回执继续')
            return wb._new_version(db, report['artifact_id'], report['id'], 'ai', content, rid, '按专家决定局部勘误')
        return wb._command(db, f'{cid}:report-fields:{order["repairDecision"]}', 'correct_report_fields',
                           [report['id'],basis,changes], save)
