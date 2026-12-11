"""Candidate-bound note repairs. Record patches never rewrite segment prose."""
import json
import re
from .db import connect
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

    def _repair_prompt_notes(self, cid, vid):
        """Resume an old registration step without dispatching work or editing the candidate."""
        return self._set_prompt_candidate(cid, vid)
