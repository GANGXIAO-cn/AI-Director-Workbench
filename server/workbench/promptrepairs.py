"""Candidate-bound note repairs. Record patches never rewrite segment prose."""
import json
import re
from .db import connect, transaction, dumps
from .errors import row, Conflict
from . import productionnotes as pn
from .continuous_judgments import fingerprint


def note_proof(content,basis):
    # Evidence concerns prose and assignments, not observation IDs, management
    # notes, or the adopted copy of this same prompt.
    return fingerprint(dict(segments={k:v.get('txt','') for k,v in content.get('segments',{}).items()},
        responses=content.get('productionNoteResponses',[]),report=basis['reportVersionId'],notes=basis['notes'],
        upstream={s:basis['stages'].get(s,{}) for s in pn.STAGES if s!='prompts'}))


def retained_writer_notes(db, cursor):
    """Recognize the retired merge that put old notes back over a writer's correction."""
    vid = cursor.get('promptCandidate')
    if vid not in cursor.get('ownedVersions',[]):
        return None
    row = db.execute("""SELECT v.content,p.id,p.content AS written,p.source_run_id,g.content AS original
        FROM version v JOIN version p ON p.id=v.base_id JOIN version g ON g.id=p.base_id
        JOIN artifact a ON a.id=v.artifact_id WHERE v.id=? AND v.origin='manual' AND a.stage='prompts'
        AND v.artifact_id=p.artifact_id AND p.artifact_id=g.artifact_id""",(vid,)).fetchone()
    if not row or row['source_run_id'] not in cursor.get('ownedRuns',[]):
        return None
    merged, written, original = (json.loads(row[key]) for key in ('content','written','original'))
    before, after = merged.pop('notes',None), written.pop('notes',None)
    if merged!=written or before!=original.get('notes') or not before or not after or before==after:
        return None
    issues = db.execute("""SELECT i.loc FROM issue i JOIN review r ON r.id=i.review_id
        WHERE r.id=(SELECT id FROM review WHERE version_id=? AND pass='prompts' AND scope=''
        ORDER BY rowid DESC LIMIT 1) AND i.blocking=1""",(vid,)).fetchall()
    locations = [json.loads(i[0]) for i in issues]
    if not locations or not all(re.search(r'(?<![A-Za-z_])notes(?![A-Za-z_])',loc.get('anchor',''),re.I) for loc in locations):
        return None
    affected = {loc.get('objectId') for loc in locations}
    from .segmentwriting import saved_note_blocks
    blocks = saved_note_blocks(db,vid,before)
    if set(blocks)!=set(merged.get('segments',{})) or not affected<=blocks.keys():
        return None
    if any(after.count(block)!=1 for sid,block in blocks.items() if sid not in affected):
        return None
    return row['id']


class PromptRepairs:
    def _set_prompt_candidate(self,cid,vid):
        # Cursor movement does not change version ownership or user-edit flags.
        self._continuous_cursor(cid,promptCandidate=vid)
        return vid

    def _resume_prompt_candidate(self,cid,vid):
        if not vid:return vid
        cursor=self._continuous_record(cid)['cursor']
        with connect(self.db_path) as db:
            versions=db.execute('SELECT id,base_id,source_run_id FROM version WHERE artifact_id=(SELECT artifact_id FROM version WHERE id=?) ORDER BY display_no',(vid,)).fetchall()
        for v in versions:
            if v['base_id']==vid and v['id'] not in cursor.get('ignoredVersions',[]) and (
                    v['source_run_id'] in cursor['ownedRuns'] or v['id'] in cursor.get('ownedVersions',[])):
                vid=v['id']
        return self._set_prompt_candidate(cid,vid)

    def _patch_prompt_notes(self,cid,vid,patches,basis):
        self._continuous_checkpoint(cid)
        eid=self._continuous_record(cid)['episode_id']
        with transaction(self.db_path) as db:
            if pn.context(db,eid)!=basis:raise Conflict('制作提醒依据已变化，请按当前版本继续')
            cursor=json.loads(row(db,'SELECT cursor FROM continuous_run WHERE id=?',cid)['cursor'])
            if cursor.get('promptCandidate')!=vid:raise Conflict('提示词候选已变化')
            version=row(db,'SELECT * FROM version WHERE id=?',vid)
            content=json.loads(version['content']);ids={p['id'] for p in patches}
            content['productionNoteResponses']=[p for p in content.get('productionNoteResponses',[]) if p.get('id') not in ids]+patches
            result=self._new_version(db,version['artifact_id'],vid,'manual',content,note='局部修正制作提醒落实记录',baseline_from=vid)
            cursor['ownedVersions']=list(dict.fromkeys([*cursor.get('ownedVersions',[]),result]))
            cursor['promptCandidate']=result
            db.execute('UPDATE continuous_run SET cursor=? WHERE id=?',(dumps(cursor),cid))
        self._continuous_internal_version(cid,result)
        return result

    def _repair_prompt_notes(self,cid,vid):
        eid=self._continuous_record(cid)['episode_id']
        self._set_prompt_candidate(cid,vid)
        content=self._continuous_version(vid)
        responses=content.get('productionNoteResponses', [])
        if not isinstance(responses,list) or any(not isinstance(row,dict) or not isinstance(row.get('id'),str)
                or not isinstance(row.get('reportVersionId',''),str) for row in responses):
            return vid
        with connect(self.db_path) as db:
            basis=pn.context(db,eid)
        merged=pn.merge_segment_responses(responses)
        if merged!=responses:
            vid=self._patch_prompt_notes(cid,vid,merged,basis)
            content=self._continuous_version(vid)
        state=pn.coverage_status('prompts',content,basis)
        keys={p['id'] for p in state['problems'] if p['code']=='missing_response'}
        if not keys:
            return vid
        notes=[n for n in basis['notes'] if n['id'] in keys]
        segments=content['segments']
        scenes={scene for n in notes for scene in n.get('sceneIds',[])}
        plan=basis['stages'].get('plan',{})
        selected={s['segment'] for s in plan.get('shots',[]) if (s.get('origin') or {}).get('scene') in scenes}
        selected.intersection_update(segments)
        if not selected and len(segments)==1:
            selected=set(segments)
        if not selected:
            catalog={sid:entry.get('purpose','') for sid,entry in segments.items()}
            located,_=self._continuous_bounded_json(cid,'提醒定位提示词段',vid,
                '从现有提示词定位提醒对应段。无法确定时返回 {"segments":[]}。',
                dict(notes=notes,segments=catalog),
                lambda r: [] if isinstance(r,dict) and isinstance(r.get('segments'),list)
                and all(isinstance(s,str) and s in segments for s in r['segments']) else ['段号无效'],
                stage='prompts',fallback=lambda:dict(segments=[]))
            selected=set(located['segments'])
        if not selected:
            return vid
        material=dict(notes=notes,segments={sid:segments[sid].get('txt','') for sid in sorted(selected)})
        instruction=('只整理登记。能逐字引用现有正文时，返回 resolutions 数组，每项含 id、mode=record_only、'
                     'whereIds、reason、evidence（每段的 segmentId 和 quote）。找不到证据就省略该项。')
        answer,_=self._continuous_bounded_json(cid,'制作提醒核对',vid,instruction,material,
            lambda r: [] if isinstance(r,dict) and isinstance(r.get('resolutions'),list) else ['须返回 resolutions 数组'],
            stage='prompts',fallback=lambda:dict(resolutions=[]))
        patches={}
        for item in answer['resolutions']:
            if not isinstance(item,dict) or item.get('mode')!='record_only':
                continue
            key=item.get('id')
            if not isinstance(key,str) or key not in keys or not isinstance(item.get('reason'),str) or not item['reason'].strip():
                continue
            try:
                ids=pn.normalize_where_ids(item)
            except ValueError:
                continue
            evidence=item.get('evidence')
            if not ids or not set(ids)<=selected or not isinstance(evidence,list):
                continue
            if not all(isinstance(e,dict) and isinstance(e.get('segmentId'),str) and e['segmentId'] in ids
                       and isinstance(e.get('quote'),str) and e['quote'].strip()
                       and pn.contains_quote(material['segments'][e['segmentId']],e['quote']) for e in evidence):
                continue
            if {e['segmentId'] for e in evidence}==set(ids):
                patches[key]=dict(id=key,reportVersionId=basis['reportVersionId'],owner='prompts',status='applied',
                                  whereIds=ids,reason=item['reason'],evidence=evidence)
        return self._patch_prompt_notes(cid,vid,list(patches.values()),basis) if patches else vid
