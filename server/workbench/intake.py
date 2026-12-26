"""Receipt-bound text intake. A raw file alone is never a completed request."""
import json
from dataclasses import replace

from .executors.base import ExecOutcome
from .executors.chat_api import UNKNOWN_REPLY
from .storage import canonical, sha256_bytes, write_atomic

PAUSED_CORRECTION = '补正前已暂停，恢复时接续原稿'


def keep_first_reply(request, result):
    """An unsent correction must restart from the original receipt, including a format rejection."""
    marker = request.workdir / 'intake-1.json'
    if marker.is_file():
        return
    if result.ok:
        save(request, result, track_legacy=True)
    elif result.error_class == 'schema':
        raw = request.workdir.parent / 'raw-response-1.txt'
        write_atomic(marker, canonical(dict(
            runId=request.run_id, purpose=request.purpose, schemaError=True,
            digest=sha256_bytes(raw.read_bytes()) if raw.is_file() else None)))


def save(request, result, *, track_legacy=False):
    if not result.ok or (request.reply_format == 'legacy-v1' and not track_legacy):
        return
    folder = request.workdir
    raw = folder.parent / f'raw-response-{request.attempt}.txt'
    if result.text is not None and not raw.exists():
        write_atomic(raw, result.text.encode())
    structured = result.text is None and isinstance(result.structured, dict) and not raw.exists()
    if structured:
        # Some adapters return a parsed document even for a direct text request.
        # Preserve its actual format, so replay uses the same decoder as live intake.
        write_atomic(raw, canonical(result.structured))
    if raw.is_file():
        write_atomic(folder / f'intake-{request.attempt}.json', canonical(dict(
            runId=request.run_id, purpose=request.purpose, replyFormat="legacy-v1" if structured else request.reply_format,
            digest=sha256_bytes(raw.read_bytes()), model=result.reported_model)))


def recover(wb, request):
    """Reuse the returned original or GET its accepted ID. Never call start here."""
    folder = request.workdir
    marker = folder / f'intake-{request.attempt}.json'
    dispatch = folder / f'api-dispatch-{request.attempt}.json'
    raw = folder.parent / f'raw-response-{request.attempt}.txt'
    if not marker.is_file() and not dispatch.is_file():
        return None
    saved = json.loads((marker if marker.is_file() else dispatch).read_bytes())
    if saved.get('runId') != request.run_id or saved.get('purpose') != request.purpose:
        return ExecOutcome(False, error_class='submission_unknown', diagnostic=UNKNOWN_REPLY)
    if marker.is_file():
        if saved.get('schemaError') and request.attempt == 1:
            from .corrections import read_record
            proof = read_record(folder.parent, 1)
            if (proof.get('run') == request.run_id and proof.get('phase') == 'schema'
                    and proof.get('decision', {}).get('allowed')
                    and (sha256_bytes(raw.read_bytes()) if raw.is_file() else None) == saved['digest']):
                return ExecOutcome(False, error_class='schema', diagnostic=proof['problems'][0])
            return ExecOutcome(False, error_class='submission_unknown', diagnostic=UNKNOWN_REPLY)
        if not raw.is_file() or sha256_bytes(raw.read_bytes()) != saved['digest']:
            return ExecOutcome(False, error_class='submission_unknown', diagnostic='原回复不完整，已保留原请求')
    elif saved.get('api') == 'responses' and saved.get('responseId'):
        if saved.get('state') == 'submitted':
            from .executors.responses_api import retrieve_background
            executor = wb.executors.get(saved['provider'])
            cfg = executor.config() if executor else None
            if not cfg or cfg['binding'] != saved['binding']:
                return ExecOutcome(False, error_class='submission_unknown', diagnostic='须沿原连接取回原请求')
            key = executor.key(cfg) if cfg['auth'] == 'bearer' else None
            if cfg['auth'] == 'bearer' and not key:
                return ExecOutcome(False, error_class='submission_unknown', diagnostic='原连接缺少凭证')
            result = retrieve_background(request, saved, key)
            if result.error_class == 'pending':
                return replace(result, error_class='submission_unknown')
            save(replace(request, reply_format=saved.get('replyFormat','legacy-v1')), result)
            return result
        if saved.get('responseStatus') != 'completed' or not raw.is_file():
            return ExecOutcome(False, error_class='submission_unknown', diagnostic=UNKNOWN_REPLY)
    elif saved.get('state') == 'submitted':
        return ExecOutcome(False, error_class='submission_unknown', diagnostic=UNKNOWN_REPLY)
    else:
        return None
    from .executors.responses_api import decode_output
    try:
        return decode_output(raw.read_bytes().decode(), saved.get('model'), saved.get('replyFormat'))
    except ValueError:
        return ExecOutcome(False, error_class='schema', diagnostic='原任务已完成，回包格式待核对')


def whole_receipt(directory, run):
    """A claimed third send must be tied to this input and its own, intact receipt."""
    from .corrections import read_record
    try:
        proof = read_record(directory, 2)
        if ((proof.get("run"), proof.get("input"), proof.get("attempt")) != (run["id"], run["input_hash"], 2)
                or not proof["decision"]["allowed"] or not proof["decision"]["progress"]):
            return False
        marker = directory / "work" / "intake-3.json"
        record = json.loads((marker if marker.is_file() else directory / "work" / "api-dispatch-3.json").read_bytes())
        if (record.get("runId"), record.get("purpose")) != (run["id"], run["purpose"]):
            return False
        if marker.is_file():
            return record["digest"] == sha256_bytes((directory / "raw-response-3.txt").read_bytes())
        return bool(record.get("api") == "responses" and record.get("responseId") and (
            record.get("state") == "submitted" or record.get("responseStatus") == "completed"))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def queue_received(wb, db, run):
    """Only queue a receipt belonging to a current input snapshot."""
    try:
        return _queue_received(wb, db, run)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def pending_segment_failure(wb, rid, basis):
    """One 09 worker failed normally while its sibling had an accepted request."""
    path = wb.store.run_dir(rid) / 'segment-pending-failure.json'
    if path.is_file():
        saved = json.loads(path.read_bytes())
        if (saved['runId'], saved['basis']) != (rid, basis):
            raise ValueError('分段回执与本次输入不符')
        return saved


def _queue_received(wb, db, run):
    if run['status'] != 'failed' or run['reason'] not in (
            PAUSED_CORRECTION, 'submission_unknown', '服务重启时中断', '运行未完成', '回包无法入库', '已收到回包，入库完成前服务中断'):
        return False
    folder = wb.store.run_dir(run['id']) / 'work'
    number = 1 + int(run['format_attempts'])
    manifest, digest = wb.store.load_manifest(run['manifest_relpath'])
    if number == 3 and (manifest.get("correctionLimit") != 2 or not whole_receipt(folder.parent, run)):
        return False
    progress = db.execute("SELECT * FROM prompt_segment_progress WHERE run_id=?", (run['id'],)).fetchone()
    segment = progress and manifest.get("stage")=="prompts" and run['purpose'] in ('create','revise','parallel')
    storyboard = progress and manifest.get('stage') == 'plan'
    if storyboard:
        # A scene or a batch owns its own attempt numbers. Earlier units
        # are already checkpointed. Never restart their parent as a new job.
        receipts = []
        for prefix in ('plan-batch-', 'plan-patch-', 'review-scene-'):
            for path in folder.parent.glob(prefix + '*/work/api-dispatch-*.json'):
                record = json.loads(path.read_bytes())
                retrievable = (record.get('runId') == run['id'] and record.get('purpose') == run['purpose']
                               and record.get('api') == 'responses' and record.get('responseId'))
                if record.get('state') == 'submitted' and not retrievable:
                    # An earlier completed scene is not a receipt for a later, unknown request.
                    return False
                if retrievable:
                    receipts.append((record.get('state') == 'submitted', path))
            if manifest.get("correctionLimit") == 2:
                for path in folder.parent.glob(prefix + '*/work/intake-*.json'):
                    record = json.loads(path.read_bytes())
                    if (record.get("runId"), record.get("purpose")) == (run["id"], run["purpose"]):
                        receipts.append((False, path))
        pending = [path.parent for submitted, path in receipts if submitted]
        # Two interrupted 08 reviews may each have an accepted response.
        # The resumed parent retrieves them in their original scene directories.
        two_scenes = (run['purpose'] == 'review' and len(pending) == 2 and len(set(pending)) == 2
                      and all(work.parent.name.startswith('review-scene-') for work in pending))
        if not receipts or len(pending) > 1 and not two_scenes:
            return False
        _, path = max(receipts)
        folder, number = path.parent, int(path.stem.rsplit('-',1)[-1])
    if segment:
        from .segmentwriting import checkpoint_basis, segment_work
        from .videogroups import frozen_inputs
        entries=frozen_inputs(wb,run,wb.store.manifest_texts(manifest))
        if checkpoint_basis(entries)!=progress["basis"]:
            return False
        plan=json.loads(next(e['text'] for e in entries if e["role"]=='plan_layout'))
        scope_file=folder.parent/'prompt-scope.json'
        scope=json.loads(scope_file.read_bytes()) if scope_file.exists() else manifest.get('promptSegments')
        ids=[s["id"] for s in plan["layout"]["segments"] if not scope or s["id"] in scope]
        if progress["current_segment"] not in ids:
            return False
        # The last progress update may belong to the other worker. Examine the
        # latest attempt of each unfinished segment before resuming this run.
        completed = {row[0] for row in db.execute(
            "SELECT segment FROM prompt_segment_result WHERE task_id=? AND basis=?",
            (run['task_id'], progress['basis']))}
        deferred = pending_segment_failure(wb, run['id'], progress['basis'])
        candidates, finished = [], []
        for index, sid in enumerate(ids, 1):
            if deferred and sid != deferred['pending']:
                continue
            work = segment_work(folder.parent,plan,index,sid)
            for attempt in ((3, 2, 1) if manifest.get("correctionLimit") == 2 else (2, 1)):
                marker = work / f'intake-{attempt}.json'
                dispatch = work / f'api-dispatch-{attempt}.json'
                if not marker.is_file() and not dispatch.is_file():
                    continue
                if sid in completed:
                    # A crash after checkpointing but before the whole draft
                    # was assembled still has a local receipt to resume from.
                    finished.append((work, attempt))
                    break
                receipt = json.loads((marker if marker.is_file() else dispatch).read_bytes())
                if (receipt.get('runId'), receipt.get('purpose')) != (run['id'], run['purpose']):
                    return False
                if not marker.is_file() and not (
                        receipt.get('api') == 'responses' and receipt.get('responseId')
                        and (receipt.get('state') == 'submitted' or receipt.get('responseStatus') == 'completed')):
                    return False
                candidates.append((work, attempt))
                break
        if not (candidates or finished):
            return False
        folder, number = (candidates or finished)[0]
    marker = folder / f'intake-{number}.json'
    dispatch = folder / f'api-dispatch-{number}.json'
    cold = False
    if not marker.is_file() and not dispatch.is_file():
        folder = folder.parent / 'cold_read' / 'work'
        marker, dispatch = folder/'intake-1.json', folder/'api-dispatch-1.json'
        if (folder.parent.parent / 'cold-read.json').exists() or not (marker.exists() or dispatch.exists()):
            return False
        cold = True
    saved = json.loads((marker if marker.is_file() else dispatch).read_bytes())
    expected = (run['id']+':cold-read', 'stress_cold_read') if cold else (run['id'],run['purpose'])
    if (saved.get('runId'),saved.get('purpose')) != expected:
        return False
    if not marker.is_file() and not (saved.get('api') == 'responses' and saved.get('responseId')
                                     and (saved.get('state') == 'submitted' or saved.get('responseStatus') == 'completed')):
        return False
    from .savedreply import current_inputs
    task = db.execute('SELECT * FROM task WHERE id=?', (run['task_id'],)).fetchone()
    if digest != run['input_hash'] or not current_inputs(db, task, run, manifest):
        return False
    if db.execute('SELECT 1 FROM run WHERE task_id=? AND rowid>(SELECT rowid FROM run WHERE id=?)',
                  (task['id'], run['id'])).fetchone():
        return False
    db.execute("UPDATE run SET status='queued',reason=?,ended_at=NULL WHERE id=?", ('取回冷读' if cold else '取回分段' if segment or storyboard else '取回原请求',run['id']))
    db.execute("UPDATE task SET state='queued' WHERE id=?", (task['id'],))
    return True


def unique_pairs(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError('存在重复字段')
    return dict(pairs)


def legacy_value(text):
    try:
        return json.loads(text, strict=False, object_pairs_hook=unique_pairs)
    except ValueError:
        return None


def single_text(text, field):
    value = legacy_value(text)
    return value[field] if isinstance(value,dict) and set(value)=={field} and isinstance(value[field],str) else text


def observation(text):
    obj = legacy_value(text)
    if (isinstance(obj,dict) and obj.get('kind') == 'discussion' and obj.get('changes') == []
            and set(obj) <= {'kind','changes','reply','observation','directorRequest'}
            and isinstance(obj.get('reply'),str) and isinstance(obj.get('observation',''),str)):
        return '\n\n'.join(dict.fromkeys(t for t in (obj['reply'],obj.get('observation')) if t and t.strip()))
    return text


def business_value(text):
    """Read one complete object, allowing a short explanation outside the object."""
    from .formatrepair import _FENCE_RE
    text=text.strip()
    if '```' in text:
        blocks=list(_FENCE_RE.finditer(text))
        outside=_FENCE_RE.sub('',text)
        if len(blocks)!=1 or '```' in outside or any(c in outside for c in '{}[]'):
            return None
        text=blocks[0][1].strip()
    start=next((i for i,c in enumerate(text) if c in '{['),None)
    if start is None or any(c in text[:start] for c in '}]'):
        return None
    try:
        value,end=json.JSONDecoder(object_pairs_hook=unique_pairs,strict=False).raw_decode(text,start)
    except ValueError:
        return None
    if any(c in text[end:] for c in '{}[]') or text[end:].lstrip().startswith((',',':','"')):
        return None
    return value


def business_reply(result):
    """Adapt direct business decisions and the two historical discussion formats."""
    from .segmentintake import unbox
    raw=result.text
    obj=business_value(raw) if raw is not None else result.structured
    if isinstance(obj, dict) and set(obj) == {'reply'}:
        # The historical delivery checker had a one-field envelope.
        raw = obj['reply']
    elif isinstance(obj,dict) and obj.get('kind')=='discussion' and 'reply' in obj:
        if obj.get('changes') or obj.get('fields') or obj.get('removedIds') or obj.get('directorRequest'):
            raise ValueError('只读判断不能附带改稿')
        raw=obj['reply']
    elif isinstance(obj,(list,dict)):
        raw=json.dumps(obj,ensure_ascii=False)
    if not isinstance(raw,str) or not raw.strip():
        raise ValueError('专家尚未交付明确决定')
    return dict(kind='discussion',changes=[],directorRequest='',reply=unbox(raw))


def business_instruction(text):
    import re
    instruction,marker,evidence=text.partition('\n前次业务回复：')
    return re.sub(r'\breply\b(?:\s*内)?', '本次结果', instruction)+marker+evidence
