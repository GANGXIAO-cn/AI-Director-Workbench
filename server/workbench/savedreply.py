"""Revalidate a retained response without creating another model request."""
import json

from . import formatrepair, workflow, corrections, intake
from .errors import Conflict, Rejected
from .executors.base import ExecOutcome
from .executors.chat_api import unresolved_dispatch
from .replyformat import bind_writing_reply, document_to_internal, bind_review_reply
from .stages import WRITABLE
from .storage import canonical, sha256_bytes, write_atomic

MARK = '本地复核留存回包：'
UNITS = {'分段分镜校验失败', '分段提示词校验失败', '分段独审校验失败'}
# A local fault never authorizes a second model request. The original run
# remains the owner of both the retained response and the correction count.
LOCAL = {intake.PAUSED_CORRECTION,'运行未完成','回包无法入库','输入清单指纹不符','已收到回包，恢复时无法核验',
         '已收到回包，入库完成前服务中断'}
WHOLE = LOCAL | {corrections.EXHAUSTED, '回包两次不符合契约','已收到回包，未通过入库校验','schema'}


def local_only(reason):
    return reason in LOCAL or (reason or '').startswith(MARK)


def current_inputs(db, task, run, manifest):
    for entry in manifest['inputs']:
        stage = entry['role'].removeprefix('adopted_')
        if entry['role'].startswith('adopted_') and stage in workflow.ORDER:
            name = entry['name']
            if name.startswith(stage+':'):
                adopted = db.execute('SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage=?',
                                     (task['episode_id'],stage)).fetchone()
                if not adopted or not adopted[0]:
                    return False
                previous = name.partition(':')[2]
                if adopted[0] != previous:
                    if task['stage'] != 'prompts':
                        return False
                    rows = db.execute("""SELECT v.content FROM version v JOIN artifact a ON a.id=v.artifact_id
                        WHERE a.episode_id=? AND a.stage=? AND v.id IN (?,?)""",
                        (task['episode_id'], stage, previous, adopted[0])).fetchall()
                    if len(rows) != 2:
                        return False
                    old, current = [{k:v for k,v in json.loads(r[0]).items()
                                     if k not in ('productionNoteResponses','decisionNotes')} for r in rows]
                    if old != current:
                        return False
    if db.execute('SELECT 1 FROM version WHERE source_run_id=?',(run['id'],)).fetchone():
        return False
    return not db.execute('SELECT 1 FROM version WHERE artifact_id=? AND created_at>?',
                          (task['artifact_id'],run['created_at'])).fetchone()


def whole(wb, run, task, manifest):
    from .service import REVIEW_PASSES, review_pass_name
    from .intake import whole_receipt
    directory = wb.store.run_dir(run['id'])
    if "format_attempts" not in run.keys():
        # Historic review receipts without a counter can only prove the original reply.
        run = dict(run, format_attempts=0)
    third = run['format_attempts'] == 2
    if third and (corrections.limit(manifest) != 2 or not whole_receipt(directory, run)):
        return None
    stage = task['stage']
    review = run['purpose'] in REVIEW_PASSES
    if (stage == 'asset_design' and (manifest.get("assetChecklist") or
            (run['purpose'] == 'create' and not run['base_version_id']
             and (run['format_attempts'] or manifest.get("assetCorrection"))))):
        from . import assetintake
        try:
            merged = assetintake.recovered(wb.store, run, task, manifest)
            if merged is not None:
                result, errors = merged
                if not errors and not wb._precheck(run, task, 'draft', result):
                    return dict(kind='draft', result=result)
                return None  # Never treat either partial reply as an independent manuscript.
        except (OSError, ValueError, TypeError, KeyError, IndexError, Rejected, Conflict):
            return None
    if (stage == 'publish' and run['purpose'] == 'create' and not run['base_version_id']
            and not manifest.get('stageDialogue') and not manifest.get('allowClarify')
            and {'publish_settings', 'publish_basis'} <= {e['role'] for e in manifest['inputs']}
            and any((directory / f'raw-response-{i}.txt').is_file() for i in corrections.numbers(run))):
        # A normalized failed result may already have overwritten the correction.
        # Rebuild in request order, using the same guarded fields as live intake.
        from . import publishing, publishintake
        from .db import connect
        try:
            with connect(wb.db_path) as db:
                art = db.execute('SELECT * FROM artifact WHERE id=?',(task['artifact_id'],)).fetchone()
                cfg, basis = wb._publish_run_basis(db, art, run['id'])
            cfg = publishintake.draft_config(cfg, basis)
            schema = publishing.unified_draft_schema(cfg)
            previous, _ = formatrepair.extract_repair_source(wb.store.manifest_texts(manifest))
            raw = publishintake.response(directory, run, int(run['format_attempts']) + 1)
            kept = publishintake.before_attempt(directory, run, schema, cfg, previous)
            fields = publishintake.draft_fields(raw, kept, schema, cfg)
            result = document_to_internal(run, task, dict(fields=fields))
            if not wb._precheck(run, task, 'draft', result):
                return dict(kind='draft', result=result)
        except (OSError, ValueError, TypeError, KeyError, IndexError, Rejected, Conflict):
            return None
        return None
    replies = [f'raw-response-{i}.txt' for i in corrections.numbers(run)]
    for name in (replies[:1] if third else ('result.json', 'failed-result.json', *replies)):
        path = directory/name
        if not path.is_file():
            continue
        try:
            if stage == 'publish' and not review:
                from .intake import business_value
                raw = business_value(path.read_text())
            else:
                raw = formatrepair.extract_complete_json(path.read_text())
            if not raw:
                continue
            dialogue = manifest.get('stageDialogue')
            creative = None
            if manifest.get('creativeScript') and isinstance(raw, dict):
                from . import spcreative
                creative = spcreative.clean(raw.pop('creative', None))
                if name == 'result.json' and not creative:
                    # The normalized manuscript deliberately excludes the private fields.
                    for attempt in corrections.numbers(run):
                        source = directory / f'raw-response-{attempt}.txt'
                        if source.is_file():
                            try:
                                original = formatrepair.extract_complete_json(source.read_text())
                                if isinstance(original, dict):
                                    creative = spcreative.clean(original.get('creative'))
                            except (OSError, ValueError, TypeError):
                                pass
                            break
            if dialogue:
                if 'fields' in raw:
                    result = document_to_internal(run,task,raw,dialogue,WRITABLE[stage])
                else:
                    result = bind_writing_reply(run,task,raw,selectable_kind=True)
                kind, problems = wb._check_stage_dialogue(run,task,dialogue,result)
                if problems:
                    continue
                if manifest.get('judgmentKind') == 'image_prompt_revision':
                    from .imageassess import image_prompt_body
                    image_prompt_body(result.get('reply'))
                return dict(kind=kind,result=result,dialogue=dialogue)
            if review:
                if stage=='prompts' or not formatrepair.has_complete_content(raw,kind='review'):
                    continue
                raw.pop('pass_',None)
                result = bind_review_reply(run,raw,review_pass_name(run['purpose'],stage),manifest.get('scope'))
            elif 'changes' in raw:
                result = bind_writing_reply(run,task,raw)
            else:
                if stage == 'publish' and 'platforms' in raw and not run['base_version_id']:
                    from . import publishing
                    from .db import connect
                    with connect(wb.db_path) as db:
                        art = db.execute('SELECT * FROM artifact WHERE id=?',(task['artifact_id'],)).fetchone()
                        cfg,basis = wb._publish_run_basis(db,art,run['id'])
                    fields = publishing.unified_draft_fields(raw,publishing.unified_draft_schema(cfg),
                        dict(cfg,_segmentWindows=basis.get('segments')),aspect_ratio=basis.get('aspectRatio') or '9:16',
                        chapters=publishing.chapters_from_basis(basis))
                    raw = dict(fields=fields)
                result = document_to_internal(run,task,raw,None,WRITABLE[stage])
            kind = 'review' if review else 'draft'
            if stage == 'stress' and run['purpose'] in ('create', 'revise'):
                from .stressrouting import bind_read, frozen_read
                text = frozen_read(wb, run, manifest)
                if not text:
                    continue
                bind_read(result, task['artifact_id'], text)
            if manifest.get("retainedDraftRows") and not review:
                source, _ = formatrepair.extract_repair_source(wb.store.manifest_texts(manifest))
                if not source:
                    return None
                corrections.retain_rows(directory, run, task, result,
                    dict(evidence=dict(retained=manifest["retainedDraftRows"])), source=source)
            elif manifest.get("correctionLimit") == 2 and run["format_attempts"] and not review:
                corrections.retain_rows(directory, run, task, result, corrections.read_record(directory, run["format_attempts"]))
            if result.get('kind') == kind and not wb._precheck(run,task,kind,result):
                return dict(kind=kind,result=result,**({'creative':creative} if creative else {}))
        except (OSError,ValueError,TypeError,KeyError,IndexError,Rejected,Conflict):
            continue


def unit(db, wb, run, reason, *, repair_prompt_body):
    from .planscenes import scene_cache_key
    progress = db.execute('SELECT basis,current_segment FROM prompt_segment_progress WHERE run_id=?',
                          (run['id'],)).fetchone()
    path = wb.store.run_dir(run['id'])/'segment-repair.json'
    if not progress or not path.is_file():
        return
    receipt = json.loads(path.read_bytes())
    label = receipt['segment']
    expected = scene_cache_key(label) if reason=='分段独审校验失败' else label
    previous = receipt.get('previousResponse')
    if repair_prompt_body and isinstance(previous,str):
        # Use the same unique-key decoder as a newly submitted 09 document.
        from .intake import business_value
        raw = business_value(previous)
    else:
        raw = formatrepair.extract_complete_json(previous)
    if raw is None and repair_prompt_body and expected == progress['current_segment']:
        from .segmentwriting import repair_segment_document
        raw = repair_segment_document(receipt.get('previousResponse'), label)
        text = receipt.get('previousResponse')
        if raw is None and isinstance(text,str) and ('subject_definitions:' in text or 'Reference media:' in text):
            from .segmentintake import document
            raw = document(text,label)
        if raw is None and isinstance(text,str) and text.strip():
            # The original direct submission may be a note or a before/after pair.
            # The frozen scope, not its mere presence, determines whether this is valid.
            raw = text
    if reason=='分段独审校验失败' and not formatrepair.has_complete_content(raw,kind='review'):
        return
    if expected==progress['current_segment'] and raw:
        return dict(kind='unit',basis=progress['basis'],segment=label,result=raw)


def candidate(wb, db, run, task, manifest, reason):
    dialogue = manifest.get('stageDialogue')
    if run['purpose']=='image_assess' and reason in WHOLE:
        from .intake import observation
        spec=manifest.get('imageAssessment',{})
        if (not spec.get('observationOnly') or spec.get('coarse') or not spec.get('needId')
                or len(spec.get('versionIds',[]))!=1 or not dialogue or not dialogue.get('readOnly')
                or manifest.get('episodeId')!=task['episode_id'] or manifest.get('runId')!=run['id']
                or unresolved_dispatch(wb.store.run_dir(run['id'])) or not current_inputs(db,task,run,manifest)):
            return
        wb._verified_observation(db,manifest)
        for number in (1,2):
            path=wb.store.run_dir(run['id'])/f"raw-response-{number}.txt"
            if not path.is_file():
                continue
            raw=path.read_bytes().decode()
            body=observation(raw)
            if body!=raw and body.strip() and not body.lstrip().startswith(('{','[','```')):
                result=bind_writing_reply(run,task,dict(kind="discussion",directorRequest="",changes=[],reply=body),selectable_kind=True)
                kind,problems=wb._check_stage_dialogue(run,task,dialogue,result)
                if not problems:
                    return dict(kind=kind,result=result,dialogue=dialogue)
        return
    prompt_unit = (task['stage']=='prompts' and reason=='分段提示词校验失败'
                   and run['purpose']=='revise' and run['base_version_id']
                   and not (dialogue or {}).get('readOnly') and not manifest.get('contextProfile'))
    if (run['purpose'] not in ('create','revise','parallel','review','cold_read','comparison')
            or manifest.get('storyComparisonSource')
            or (dialogue and not prompt_unit and (run['purpose'] not in ('create','revise','parallel') or reason not in LOCAL))
            or (not dialogue and any(manifest.get(k) for k in ('contextProfile','judgmentKind','discussionOnly')))
            or manifest.get('runId') != run['id'] or manifest.get('taskId') != task['id']
            or manifest.get('episodeId') != task['episode_id'] or manifest.get('stage') != task['stage']
            or manifest.get('reviewedVersionId') != run['target_version_id']
            or manifest.get('artifactId') != task['artifact_id'] or manifest.get('baseVersionId') != run['base_version_id']
            or unresolved_dispatch(wb.store.run_dir(run['id']))
            or not current_inputs(db,task,run,manifest)):
        return
    if reason in UNITS:
        prompt_body = reason == '分段提示词校验失败' and task['stage'] == 'prompts'
        saved = unit(db,wb,run,reason,repair_prompt_body=prompt_body)
        if saved and reason == '分段提示词校验失败':
            from .segmentwriting import reusable_reply
            if task['stage'] != 'prompts' or not reusable_reply(wb, db, run, task, manifest, saved, same_snapshot=True):
                return
        return saved
    if reason in WHOLE:
        return whole(wb,run,task,manifest)


def queue(wb, db, rid, *, segmented=False):
    run = db.execute('SELECT * FROM run WHERE id=?',(rid,)).fetchone()
    if not run or run['status']!='failed':
        return False
    from .intake import queue_received
    if queue_received(wb, db, run):
        return True
    reason = run['reason'] or ''
    pinned = reason.startswith(MARK)
    if pinned:
        reason = reason[len(MARK):].partition(':')[2]
    manual_segment = not segmented and not pinned and reason == '分段提示词校验失败'
    if not (reason in WHOLE or (segmented or pinned or manual_segment) and reason in UNITS):
        return False
    task = db.execute('SELECT * FROM task WHERE id=?',(run['task_id'],)).fetchone()
    if db.execute('SELECT 1 FROM run WHERE task_id=? AND rowid>(SELECT rowid FROM run WHERE id=?)',
                  (task['id'],rid)).fetchone():
        return False
    try:
        manifest,digest = wb.store.load_manifest(run['manifest_relpath'])
        if digest != run['input_hash'] or wb._superseded_first_draft(db,run,manifest):
            return False
        saved = candidate(wb,db,run,task,manifest,reason)
        if not saved:
            return False
    except (ValueError,TypeError,KeyError,OSError,AttributeError,Rejected,Conflict):
        return False
    # The run itself is the durable queue item. Bind the exact checked payload to
    # the claim, without replacing the original raw responses or resetting counters.
    marker = MARK+sha256_bytes(canonical(saved))+':'+reason
    if pinned and marker != run['reason']:
        return False
    db.execute("UPDATE run SET status='queued',reason=?,ended_at=NULL WHERE id=?",(marker,rid))
    db.execute("UPDATE task SET state='queued' WHERE id=?",(task['id'],))
    return True


def load(wb, db, run, task, manifest):
    fingerprint,reason = run['reason'][len(MARK):].split(':',1)
    saved = candidate(wb,db,run,task,manifest,reason)
    if not saved or sha256_bytes(canonical(saved)) != fingerprint:
        raise Conflict('留存回包或上游依据已变化，不能继续使用旧回复')
    return saved


def ingest(wb, run, saved):
    result = saved['result']
    outcome = ExecOutcome(ok=True, structured=result, version=run['executor_version'],
                          session_id=run['session_id'], reported_model=run['reported_model'],
                          reported_effort=run['reported_effort'], executable=run['executable'])
    write_atomic(wb.store.run_dir(run['id'])/'result.json',canonical(result))
    if saved.get("creative") is None:
        return wb._ingest(run['id'],saved['kind'],outcome,run['format_attempts'],saved.get('dialogue'))
    return wb._ingest(run['id'],saved['kind'],outcome,run['format_attempts'],saved.get('dialogue'),
                      creative=saved.get('creative'))


def take_unit(manifest,basis,label):
    saved = manifest.pop('_savedUnit',None)
    if saved is None:
        return None
    if (saved['basis'],saved['segment']) != (basis,label):
        raise Conflict('留存回包不属于当前未完成的段或分场')
    return ExecOutcome(ok=True,structured=saved['result'])
