"""Offline, read-only replay of affected local replies. Never boot workers or submit jobs."""
from pathlib import Path
import json
import sqlite3
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "server"))
from workbench import localrevision, segmentwriting, workflow
from workbench.replyformat import document_to_internal, bind_writing_reply
from workbench.service import Workbench
from workbench.storage import Store
from workbench.stages import check_segment_prompt, WRITABLE
from workbench.promptassembly import assemble


def replay():
    data = ROOT / 'data'
    db = sqlite3.connect((data/'workbench.sqlite').as_uri()+'?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    wb = object.__new__(Workbench)
    wb.store = object.__new__(Store)
    wb.store.root = data
    cases = db.execute("""SELECT e.display_code ep,r.*,t.stage FROM run r JOIN task t ON t.id=r.task_id
        JOIN episode e ON t.episode_id=e.id JOIN project p ON e.project_id=p.id
        WHERE p.name='PUGGY ROOM' AND r.status='failed'
        AND e.display_code IN ('E35','E42','E43','E44','E49','E56')
        AND (r.diagnostic LIKE '%段号作键%' OR r.diagnostic LIKE '%同一角色的状态编号%'
        OR r.diagnostic LIKE '%越界编号%') ORDER BY r.rowid""").fetchall()
    seen, failures = set(), []
    for run in cases:
        ep, stage = run['ep'],run['stage']
        task = db.execute('SELECT * FROM task WHERE id=?',(run['task_id'],)).fetchone()
        w = data/'runs'/run['id']
        manifest = json.loads((w/'input-manifest.json').read_bytes())
        def payload(role):
            return json.loads(wb.store.read_blob(next(i['sha256'] for i in manifest['inputs'] if i['role']==role)))
        if stage == 'prompts':
            w = w/'segment-06'
        for attempt in (1,2):
            raw = json.loads((w/f'raw-response-{attempt}.txt').read_bytes())
            label = f"{ep} {stage} {attempt}"
            try:
                if stage == 'asset_design':
                    result = (bind_writing_reply(run,task,raw) if 'changes' in raw else document_to_internal(run,task,raw,writable=WRITABLE[stage]))
                    frozen = payload('production_supplements') if any(i['role']=='production_supplements' for i in manifest['inputs']) else []
                    with patch('workbench.supplements.active',return_value=frozen):
                        doc = wb._draft_content(db,task,run,result['changes'])
                    art = db.execute("SELECT * FROM artifact WHERE id=?", (task['artifact_id'],)).fetchone()
                    errors = wb._content_gate(db,art,doc,check_supplement_conflicts=False)['formatErrors']
                    sources, source_errors = wb._asset_library_sources(db,task['episode_id'],doc['assets'])
                    assert not errors and not source_errors, (errors,source_errors)
                    if ep=='E56':
                        expected, = [row for row in payload('asset_inventory')['library'] if row['usage'].partition(' · ')[0]=='milo-home-hallway@v1']
                        assert sources['hallway-scene']['id']==expected['libraryEntryId']
                        assert doc['supplements'][3]['subject']=='LEO小窝垫.湿度状态'
                    else:
                        key,code={'E35':('AD14','15'),'E42':('A14','13'),'E43':('A22','15'),'E44':('A15','03')}[ep]
                        assert key not in sources and next(x for x in doc['assets'] if x['id']==key)['productCode']==code
                elif stage=='plan':
                    base=json.loads(db.execute('SELECT content FROM version WHERE id=?',(manifest['baseVersionId'],)).fetchone()[0])
                    scope=manifest['localEdit']
                    allowed=set(scope['whereIds'])
                    material={'shots':[s for s in base['shots'] if s['id'] in allowed]}
                    merged=localrevision.merge(base,raw,scope,material,None,'plan')
                    for field in ('shots','segments'):
                        for before,after in zip(base[field],merged[field],strict=True):
                            if before['id'] not in allowed:
                                assert before==after
                            assert before['id']==after['id']
                    assert merged!=base
                else:
                    sid='seg-06'
                    entry=segmentwriting.segment_map(raw['segments'],sid)[sid]
                    assert entry['txt']==raw['segments'][sid][0]['txt']
                    vid=next(i['name'] for i in manifest['inputs'] if i['role']=='adopted_plan').split(':')[-1]
                    board=json.loads(db.execute('SELECT content FROM version WHERE id=?',(vid,)).fetchone()[0])
                    shots=[s for s in board['shots'] if s['segment']==sid]
                    scaffold=payload('prompt_scaffold')[sid]
                    entry=assemble(entry,scaffold)
                    seg=next(s for s in board['segments'] if s['id']==sid)
                    problems=check_segment_prompt(sid,entry,sum(s['duration_ms'] for s in shots),seg['strategy'],[s['id'] for s in shots],windows=shots)
                    assert not problems,problems
                seen.add((ep,stage))
                print(label,'OK')
            except (AssertionError, ValueError, KeyError, StopIteration, TypeError) as error:
                print(label,type(error).__name__,str(error)[:250])
                failures.append(label)
    db.close()
    assert not failures and len(seen)==7 and len(cases)>=9,(failures,seen)
    print(f'{2*len(cases)} historical replies passed, six episodes, no dispatch')


if __name__=='__main__':
    replay()
