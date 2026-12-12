"""Read archived replies in place without initializing a running workbench."""
import json
import re
from pathlib import Path
import sqlite3
import sys

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'server'))
from workbench import intake, publishintake
from workbench.storage import Store
from workbench.service import Workbench
from workbench.segmentwriting import validate_entry, repair_segment_document, segment_map
from workbench.segmentintake import document, sound_for

SAMPLES = [
 ('9338fc27-5596-499d-a287-9e2ec5ebfdd3',9,'SEG09',1),
 ('9338fc27-5596-499d-a287-9e2ec5ebfdd3',11,'SEG11',1),
 ('f085f35f-8619-45eb-941c-2bdfd62a725a',3,'S03-01',1),
 ('e66f1df8-ae99-4374-9f29-d2441d87a15c',7,'S05-01',1),
 ('655169fd-b29d-4fa8-a310-533538f3ba3d',4,'sc03-seg01',1),
 ('811031d3-7cbb-47bd-951b-894cc50e7f6f',4,'seg-04',1),
 ('811031d3-7cbb-47bd-951b-894cc50e7f6f',4,'seg-04',2),
 ('5f8db16f-b788-4d85-a65b-f1cf14730ced',7,'SS07',1),
 ('670dca22-864b-481d-88aa-d048ec6c3aea',4,'S04',1),
]


def replay_boundaries():
    def original(run_id, attempt=1):
        return (ROOT/'data'/'runs'/run_id/f'raw-response-{attempt}.txt').read_bytes().decode()

    observation = original('59736f79-fc4e-47ff-a301-9a5a838a3732')
    old = json.loads(observation, strict=False)
    assert len(old['reply']) == 691 and len(old['observation']) == 109
    assert intake.observation(observation) == old['reply'] + '\n\n' + old['observation']
    print('E53 detailed observation and summary OK')
    decision = original('7826ce4f-63f2-4761-8e50-6c4290340e4c')
    assert intake.business_value(intake.business_value(decision)['reply']) is None
    print('E30 no actionable decision OK')
    generic = original('2ee41769-d34f-4c3d-91cf-2df06c753f8f', 2)
    assert publishintake.read(generic)['platforms'] == {}
    print('E32 no inferred platforms OK')


def replay(db):
    wb=object.__new__(Workbench)
    wb.store=object.__new__(Store)
    wb.store.root=ROOT/'data'
    for rid,num,sid,attempt in SAMPLES:
        directory=wb.store.root/'runs'/rid
        meta=json.loads((directory/'input-manifest.json').read_bytes())
        eid=meta['episodeId']
        code=db.execute('SELECT display_code FROM episode WHERE id=?',(eid,)).fetchone()[0]
        basis={e['role']:json.loads(wb.store.read_blob(e['sha256'])) for e in meta['inputs']
               if e['role'] in ('prompt_scaffold','plan_layout')}
        scaffold=basis['prompt_scaffold'][sid]
        plan=basis['plan_layout']
        layout,=[s for s in plan['layout']['segments'] if s['id']==sid]
        shots=[s for s in plan['shots'] if s['segment']==sid]
        raw=(directory/f'segment-{num:02}'/f'raw-response-{attempt}.txt').read_bytes().decode()
        fields=document(raw,sid)
        assert fields==repair_segment_document(raw,sid)
        entry=fields['segments'][sid]
        # Read each original value independently of the bracket repair code.
        for key in ('txt', 'sound', 'notes'):
            match = re.search('"' + key + r'"\s*:\s*', raw)
            if not match:
                assert key == 'notes' and not fields.get('notes')
                continue
            original, _ = json.JSONDecoder().raw_decode(raw, match.end())
            assert original == (fields[key] if key == 'notes' else entry[key])
        assert entry['sound']==sound_for(entry['txt'],entry['sound'],scaffold.get('sound',{}))
        validate_entry(wb,db,eid,fields,scaffold,layout,shots)
        if code=='E15' and num==9:
            assert len(entry['txt']) == 5045 and len(entry['sound']['ambience']) == 4
            later = document((directory/'segment-09'/'raw-response-2.txt').read_bytes().decode(),sid)
            replacement = segment_map(later['segments'],sid)[sid]
            assert len(replacement['txt']) == 4665 and len(replacement['sound']['ambience']) == 5
            assert fields['notes'] != later['notes']
        if code=='E58':
            data=db.execute("SELECT v.content FROM artifact a JOIN version v ON v.id=a.adopted_version_id WHERE a.episode_id=? AND a.stage='prompts'",(eid,)).fetchone()
            adopted=json.loads(data[0])['segments'][sid]
            assert all(entry[k]==adopted[k] for k in ('txt','sound'))
        print(code,num,attempt,len(entry['txt']),len(entry['sound']['ambience']),'OK')


if __name__=='__main__':
    with sqlite3.connect((ROOT/'data/workbench.sqlite').as_uri()+'?mode=ro',uri=True) as db:
        db.row_factory=sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        replay(db)
        replay_boundaries()
