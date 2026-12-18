"""Apply structural corrections to this package's segment, preserving adopted manuscripts."""
import json

from . import stages, timeline
from .db import connect, transaction, dumps
from .errors import Conflict, Rejected
from .executors.base import ExecRequest
from .mediarequests import request_lock, run_call
from .storage import canonical, sha256_bytes, write_atomic

PATCH = dict(type='object',additionalProperties=False,required=['txt','durations','reason'],properties=dict(
    txt=dict(type='string'),reason=dict(type='string'),
    durations=dict(type='array',items=dict(type='object',additionalProperties=False,required=['shot','ms'],
                                          properties=dict(shot=dict(type='string'),ms=dict(type='integer')))),
    replacements=dict(type='array',items=dict(type='object',additionalProperties=False,required=['before','after'],
                                              properties=dict(before=dict(type='string',minLength=1),after=dict(type='string'))))))


def apply_scoped_replacements(original_txt: str, replacements: list[dict]) -> str:
    """Apply exact, unique substring replacements so untouched text stays verbatim."""
    updated = original_txt
    for item in replacements:
        before = item['before']
        after = item['after']
        count = updated.count(before)
        if count != 1:
            raise ValueError(f'定点替换原文必须唯一匹配（当前匹配 {count} 次）：{before[:40]}')
        updated = updated.replace(before, after, 1)
    return updated


def non_timing_edit_errors(original_txt: str, revised_txt: str, problem: str, shots: list[dict]) -> list[str]:
    """Guard non-timing package patches against rewriting dialogue, timing, or unrelated plot lines."""
    from difflib import SequenceMatcher
    errors = []
    if stages.TIME_RE.findall(original_txt) != stages.TIME_RE.findall(revised_txt):
        errors.append('非时长包内补正不得修改时间窗')
    for shot in shots or []:
        dialogue = shot.get('dialogue')
        if isinstance(dialogue, str) and dialogue.strip() and dialogue.strip() in original_txt and dialogue.strip() not in revised_txt:
            errors.append('非时长包内补正不得删改原对白')
        for cue in shot.get('dialogueCues') or []:
            line = cue.get('text') or cue.get('line') if isinstance(cue, dict) else None
            if isinstance(line, str) and line.strip() and line.strip() in original_txt and line.strip() not in revised_txt:
                errors.append('非时长包内补正不得删改原对白')
    # Reference-label-only problems must keep non-label body text intact.
    if problem and any(tok in problem for tok in ('参考标签', '不存在的参考', '缺少参考', '引用标签')):
        orig_no_label = stages.LABEL_RE.sub('', original_txt)
        rev_no_label = stages.LABEL_RE.sub('', revised_txt)
        if orig_no_label != rev_no_label:
            errors.append('参考标签补正不得改写正文动作与剧情')
            return errors
    orig_lines = [line for line in original_txt.splitlines() if line.strip()]
    rev_lines = [line for line in revised_txt.splitlines() if line.strip()]
    if len(orig_lines) != len(rev_lines):
        errors.append('非时长包内补正不得增删原时间句结构')
        return errors
    for old_line, new_line in zip(orig_lines, rev_lines):
        if old_line == new_line:
            continue
        old_body = stages.TIME_RE.sub('', old_line).strip()
        new_body = stages.TIME_RE.sub('', new_line).strip()
        ratio = SequenceMatcher(None, old_body, new_body).ratio()
        if ratio < 0.6:
            errors.append('非时长包内补正超出局部结构范围，禁止改写原动作或剧情')
            break
    return errors


def key(versions, spec):
    return sha256_bytes(canonical([versions.get('plan'),versions.get('prompts'),spec]))


def snapshot(db,eid,versions,spec):
    patches=db.execute('SELECT segment,content FROM delivery_segment_patch WHERE episode_id=? AND basis=? ORDER BY segment',
                       (eid,key(versions,spec)))
    refs=db.execute('SELECT segment,asset_version,requirement FROM delivery_reference WHERE episode_id=? AND plan_version=? AND prompt_version=? ORDER BY segment,asset_version',
                    (eid,versions.get('plan'),versions.get('prompts')))
    return [list(map(tuple,patches)),list(map(tuple,refs))]


def apply_saved(db, eid, versions, spec, plan, prompts):
    rows=db.execute('SELECT segment,content FROM delivery_segment_patch WHERE episode_id=? AND basis=?',
                    (eid,key(versions,spec)))
    for sid, raw in rows:
        patch=json.loads(raw)
        for shot in plan['shots']:
            if shot['segment']==sid and shot['id'] in patch['durations']:
                shot['duration_ms']=patch['durations'][shot['id']]
        prompts['segments'][sid]=dict(prompts['segments'][sid],txt=patch['txt'])


def assess(wb,cid,eid,material):
    """Resolve a concrete change against the package; the expert can name one segment to patch."""
    from .decisions import _text_fields
    from .productionnotes import contains_quote
    from .videoreview import MediaCallError, MediaSubmissionUnknown
    schema=dict(type='object',additionalProperties=False,required=['action','segment','quote','reason'],properties=dict(
        action=dict(type='string',enum=['keep','repair']),segment=dict(type='string'),
        quote=dict(type='string'),reason=dict(type='string')))
    def valid(answer):
        return (isinstance(answer,dict) and answer.get('action') in ('keep','repair')
                and isinstance(answer.get('reason'),str) and answer['reason'].strip()
                and isinstance(answer.get('quote'),str) and answer['quote'].strip()
                and any(contains_quote(t,answer['quote']) for t in _text_fields(material['current']))
                and (answer['action']=='keep' or answer.get('segment') in material['segments']))
    return judgment(wb,cid,eid,material,'只核对这项交付变动与当前包是否一致。引用当前条目的逐字证据。'
                    '成立用 keep；确须补正用 repair 并点名单个包内段号、具体改法。',schema,valid)[0]


def judgment(wb,cid,eid,material,instruction,schema,valid):
    from .videoreview import MediaCallError, MediaSubmissionUnknown
    from .executors.base import supports_images
    stamp=sha256_bytes(canonical([material,instruction,schema]))
    work=wb.store.root/'runs'/'delivery-repairs'/cid/stamp
    work.mkdir(parents=True,exist_ok=True)
    with request_lock(work,'delivery_check'):
        saved=work/'result.json'
        if saved.is_file():
            return json.loads(saved.read_bytes()),stamp
        slot=wb.episode_expert(eid)
        conn=wb.run_connection(slot['provider'],slot.get('model'),slot.get('effort'))
        images=[]
        if supports_images(wb.executors[slot['provider']],slot.get('model')):
            for vid in material.get('imageIds',[]):
                asset=wb.asset_version(vid)
                images.append(wb.store.blob_path(asset['sha256']))
        from . import intake
        wrapped = schema.get('required')==['reply']
        # The executor places raw replies one level above its working directory.
        # Older pending submissions keep their original path.
        folder = work if any(work.glob('api-dispatch-*.json')) else work/'work'
        folder.mkdir(exist_ok=True)
        for attempt in range(2):
            req=ExecRequest('delivery-check-'+stamp[:20],'delivery_check','draft',instruction+'\n'+dumps(material),
                            schema,'ephemeral',folder,slot.get('model'),slot.get('effort'),connection=conn,images=images)
            if wrapped:
                req.schema=None
                req.reply_format='fields-v2'
                req.prompt=intake.business_instruction(instruction.replace(' 将上述 JSON 放入 reply 字符串。',''))+' 直接提交业务 JSON。\n'+dumps(material)
            receipt=work/f"judgment-{attempt+1}.json"
            try:
                if receipt.is_file():
                    answer=json.loads(receipt.read_bytes())
                else:
                    from .mediarequests import attempt as authorized_attempt
                    req.attempt = max(attempt+1, authorized_attempt(folder, req.purpose))
                    outcome = intake.recover(wb, req)
                    if outcome is None:
                        wb._continuous_checkpoint(cid)
                        outcome,req.attempt=run_call(wb.executors[slot['provider']],req,base_attempt=req.attempt)
                        intake.save(req, outcome)
                    elif outcome.error_class == 'submission_unknown':
                        raise MediaSubmissionUnknown(outcome.diagnostic)
                    elif not outcome.ok:
                        raise MediaCallError(outcome.diagnostic)
                    answer=outcome.structured
                    if wrapped:
                        try:
                            answer=intake.business_reply(outcome)
                        except ValueError:
                            answer={}
                    write_atomic(receipt,canonical(answer))
            except MediaSubmissionUnknown:
                wb._continuous_cursor(cid,unknownExpertRequest=dict(path=str(folder.relative_to(wb.store.root)),purpose=req.purpose))
                raise
            except MediaCallError as exc:
                wb._continuous_problem(cid,str(exc),blocks=[wb._recovery_block('delivery-check:'+stamp,'transient',role='expert')])
            if valid(answer):
                wb._continuous_checkpoint(cid)
                write_atomic(saved,canonical(answer))
                return answer,stamp
            instruction+=' 请核对当前项的引文和有效段号。'
    wb._continuous_problem(cid,'交付核对缺少能对应本项的证据',blocks=[
        wb._recovery_block('delivery-check:'+stamp,'transient',role='expert')],stage='delivery')


def recheck(wb,cid,problem):
    eid=wb._continuous_checkpoint(cid)['episode_id']
    impact_id=problem.get('impactId') or problem['localImpact']
    _,ctx=wb.delivery_problems(eid,'full')
    if ctx is None:
        wb._continuous_problem(cid,'交付缺少分段依据，无法核对本项',stage='delivery')
    with connect(wb.db_path) as db:
        impact=db.execute("SELECT * FROM impact WHERE id=? AND episode_id=? AND state='pending'",(impact_id,eid)).fetchone()
        if not impact:return True
        target=impact['target_ref'].split(':')
        source=None
        if impact['kind']=='decision_change':
            source=db.execute('SELECT text,scope_value AS scenes FROM director_decision WHERE id=?',(impact['source_ref'],)).fetchone()
        elif impact['kind']=='supplement_change':
            source=db.execute('SELECT subject,statement,scenes FROM production_supplement WHERE id=?',(impact['source_ref'],)).fetchone()
            if source:
                from .supplements import subject_name
                source = dict(source, subject=subject_name(source['subject']))
        locations=set(problem.get('affectedSegments') or [])
        current={}
        if len(target)==3:
            owner,kind,k=target
            doc=ctx['workflowDocuments'].get(owner,{})
            if kind=='segment':
                locations.add(k)
            else:
                field='assets' if kind=='asset' else 'productionNoteResponses'
                current[k]=next((r for r in doc.get(field,[]) if r.get('id')==k),{})
        ids={s['id'] for s in ctx['segs']}
        if source and source['scenes']:
            scenes=set(json.loads(source['scenes']))
            locations.update(sh['segment'] for sh in ctx['plan']['shots'] if sh.get('origin',{}).get('scene') in scenes)
        for sid in locations & ids:
            current[sid]=ctx['prompts']['segments'].get(sid,{})
        if not current:
            current={s['id']:s.get('purpose') or next((sh['action'][:120] for sh in ctx['plan']['shots'] if sh['segment']==s['id']), '')
                     for s in ctx['plan']['segments']}
        material=dict(finding=problem['problem'],source=dict(source) if source else impact['reason'],
                      current=current,segments=sorted((locations & ids) or ids))
    answer=assess(wb,cid,eid,material)
    if answer['action']=='repair':
        return repair(wb,cid,dict(stage='prompts',segment=answer['segment'],problem=answer['reason']))
    wb.resolve_impact(impact_id,f'{cid}:delivery-verified:{impact_id}')
    wb._continuous_log(cid,'delivery','choose_option',impact_id,answer['reason'],dict(quote=answer['quote']))
    return True


def repair(wb,cid,problem):
    eid=wb._continuous_checkpoint(cid)['episode_id']
    _,ctx=wb.delivery_problems(eid,'full')
    sid=problem.get('segment')
    minimum=timeline.MIN_SEGMENT_MS
    if ctx and problem.get('kind')=='total_duration':
        gap=61000-ctx['lay']['total_ms']
        if gap<=0:return True
        maximum=int(ctx['spec'].get('videoProfile',{}).get('maxSeconds',ctx['spec']['segmentMaxSeconds']))*1000
        for candidate in reversed(ctx['segs']):
            needed=candidate['duration_ms']+gap
            if needed<=maximum and any(s['segment']==candidate['id'] and not s.get('dialogueCues') and not s.get('dialogue') for s in ctx['plan']['shots']):
                sid,minimum=candidate['id'],needed
                break
    seg=next((s for s in ctx['segs'] if s['id']==sid),None) if ctx else None
    if not seg or sid not in ctx['prompts']['segments']:
        return False
    entry=ctx['prompts']['segments'][sid]
    shots=[s for s in ctx['plan']['shots'] if s['segment']==sid]
    maximum=int(ctx['spec'].get('videoProfile',{}).get('maxSeconds',ctx['spec']['segmentMaxSeconds']))*1000
    timing=problem.get('kind') in ('segment_duration','total_duration')
    if timing and ctx['plan'].get('generationMap'):
        # Re-timing a merged unit would change the frozen source windows and music cues.
        return False
    material=dict(segment=sid,problem=problem['problem'],shots=shots,current=entry,minimumMs=minimum,maximumMs=maximum,fixTiming=timing)
    stamp=sha256_bytes(canonical([key(ctx['adopted'],ctx['spec']),material]))
    work=wb.store.root/'runs'/'delivery-repairs'/cid/stamp
    work.mkdir(parents=True,exist_ok=True)
    with request_lock(work,'delivery_repair'):
        saved=work/'result.json'
        answer=json.loads(saved.read_bytes()) if saved.is_file() else None
        diagnostic=''
        for attempt in range(2):
            if answer is None:
                slot=wb.episode_expert(eid)
                conn=wb.run_connection(slot['provider'],slot.get('model'),slot.get('effort'))
                instruction=('只修当前包中这一段的交付结构。保留镜头编号、动作顺序、对白、参考和未涉及时窗。'
                             'txt 交修正后的本段投递文本。只在 fixTiming 时用 durations 指明需要调整的镜头毫秒数，'
                             '保留对白实长，优先调整停顿。reason 写依据。'+diagnostic)
                executor=wb.executors[slot['provider']]
                if getattr(executor,'strict_schema',False):
                    instruction+=('不调整时长时 durations 填 []。非时长的定点替换在 replacements 中逐项提供'
                                  '唯一匹配的原文 before 和替换文字 after，仅改时窗或无需替换时填 []。')
                req=ExecRequest('delivery-'+stamp[:22],'delivery_repair','draft',instruction+'\n'+dumps(material),
                                PATCH,'ephemeral',work,slot.get('model'),slot.get('effort'),connection=conn)
                from .videoreview import MediaCallError, MediaSubmissionUnknown
                try:
                    result,_=run_call(executor,req,base_attempt=attempt+1)
                except MediaSubmissionUnknown:
                    wb._continuous_cursor(cid,unknownExpertRequest=dict(path=str(work.relative_to(wb.store.root)),purpose='delivery_repair'))
                    raise
                except MediaCallError as exc:
                    wb._continuous_problem(cid,str(exc),blocks=[wb._recovery_block('delivery:'+sid,'transient',role='expert')])
                answer=result.structured
            try:
                from jsonschema import validate, ValidationError
                validate(answer,PATCH)
                durations={r['shot']:r['ms'] for r in answer['durations']}
                allowed={s['id'] for s in shots if not s.get('dialogueCues') and not s.get('dialogue')}
                if len(durations)!=len(answer['durations']) or durations.keys()-allowed or any(v<=0 for v in durations.values()):
                    raise ValueError('仅可调整点名段内没有对白的镜头时窗')
                if durations and not timing:
                    raise ValueError('本项不涉及调整镜头时长')
                ms=sum(durations.get(s['id'],s['duration_ms']) for s in shots)
                if timing and (ms>maximum or ms<minimum or ms%timeline.SEGMENT_STEP_MS):
                    raise ValueError('交付时长仍超出本集规格或不符合整数秒')
                revised_txt = answer['txt']
                if not timing and answer.get('replacements'):
                    revised_txt = apply_scoped_replacements(entry['txt'], answer['replacements'])
                revised=dict(entry,txt=revised_txt)
                from .roleassembly import check
                check(revised,entry)
                if timing:
                    if stages.TIME_RE.sub('',entry['txt'])!=stages.TIME_RE.sub('',revised_txt):
                        raise ValueError('时窗补正须保留原段文字与对白')
                    if any(stages.to_ms(*m.groups()[3:])>ms for m in stages.TIME_RE.finditer(revised_txt)):
                        raise ValueError('投递文本的时窗超过本段长度')
                else:
                    boundary_errors = non_timing_edit_errors(entry['txt'], revised_txt, problem.get('problem', ''), shots)
                    if boundary_errors:
                        raise ValueError('；'.join(boundary_errors))
                errors=stages.check_segment_prompt(sid,revised,ms,seg['strategy'],seg['shots'],profile=ctx['spec'].get('videoProfile'))
                if errors or not answer['reason'].strip():
                    raise ValueError(str(errors) or '缺少修正依据')
                answer = dict(answer, txt=revised_txt)
                break
            except (ValueError,ValidationError,TypeError,KeyError) as exc:
                if attempt:
                    raise Rejected('当前交付段仍有结构错误：'+str(exc)) from exc
                diagnostic='上次结构错误：'+str(exc)
                answer=None
        wb._continuous_checkpoint(cid)
        with transaction(wb.db_path) as db:
            from .stressrepairs import adopted
            basis=key(ctx['adopted'],ctx['spec'])
            if basis!=key(adopted(db,eid),wb._kickoff(db,eid)['spec']):
                raise Conflict('当前采用依据已变化，请重新读取交付包')
            # Keep corrections made by earlier receipt(s) to the same segment.
            prior=db.execute('SELECT content FROM delivery_segment_patch WHERE episode_id=? AND basis=? AND segment=?',(eid,basis,sid)).fetchone()
            previous=json.loads(prior[0])['durations'] if prior else {}
            patch=dict(durations={**previous,**durations},txt=answer['txt'],reason=answer['reason'])
            db.execute('INSERT OR REPLACE INTO delivery_segment_patch VALUES(?,?,?,?)',(eid,basis,sid,dumps(patch)))
        write_atomic(saved,canonical(answer))
    return True
