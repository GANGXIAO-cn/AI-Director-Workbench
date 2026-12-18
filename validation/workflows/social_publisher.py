"""Two repositories, simulated platforms only. Usage: python3 .../social_publisher.py SP_CHECKOUT."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
from zipfile import ZipFile

import jsonschema

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "server"), str(ROOT / "server/tests")]
from test_social_publisher import bound_env, package_fixture, fixture, status
from workbench import spexport, spfeedback, spanalysis
from workbench.images import png_bytes
from workbench.storage import file_sha256

CHECK = """
import json, sys, unittest
from pathlib import Path
from tests.test_integration import Integration, db, deliveries
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
class DirectorExport(Integration):
    def test_director(self):
        folder=Path(sys.argv[1])
        self.m=json.loads((folder/'manifest.json').read_bytes())
        self.video=(folder/'movie.mp4').read_bytes()
        first=self.ready()
        self.assertEqual(first['fields']['selected'],[])
        self.assertEqual(first['fields']['platforms']['youtube']['tags'],['funny cats','Milo'])
        self.assertEqual(first['fields']['platforms']['instagram']['caption'],'A caption.')
        self.assertEqual(self.receive()['draft']['id'],first['id'])
        self.assertEqual(len(db.list_posts()),0)
        draft=self.save(first,list(deliveries.PLATFORMS),(datetime.now(timezone.utc)+timedelta(days=2)).isoformat())
        self.assertEqual(len(db.list_posts()),0)
        first=self.submit(draft)
        self.assertEqual(first.status_code,202,first.json)
        self.assertEqual(len(set(first.json['target_ids'])),3)
        self.assertEqual(first.json['target_ids'],self.submit(draft,'another-tab').json['target_ids'])
        self.assertEqual(db.submission_status('once')['work_uid'],self.m['work_uid'])
        for target in first.json['target_ids']:
            db.update_target(target,status=db.T_SUCCESS,remote_id='isolated-'+str(target))
        self.assertEqual(self.submit(draft,'after-success').json['target_ids'],first.json['target_ids'])
        self.assertEqual(len(db.list_posts()),3)
        self.assertFalse(self.fake.calls)
    def test_v2_project(self):
        from tests.test_integration import BASE, NOW, store, feedback
        self.m['work_uid']=json.loads((Path(sys.argv[1])/'manifest.json').read_bytes())['work_uid']
        self.m.update(schema_version="1.1", creative=dict(form="短篇", mechanism="主动改造"))
        cid,start=self.linked()
        for metric,value in [('fb_reels_total_plays',10),('post_video_avg_time_watched',5000)]:
            store.add_content_snapshot(cid,metric,value,(start+timedelta(hours=26)).isoformat(),26)
        feedback.generate('puggy-room',NOW)
        grant=feedback.grant('puggy-room',1,'2.0')
        auth={'Authorization':'Bearer '+grant['token']}
        def read(path):
            resp=self.client.get(BASE+'/v2'+path,headers=auth if path=='/status' else dict(auth,Accept='application/vnd.socialpublisher.weights+json'))
            self.assertEqual(resp.status_code,200)
            return resp.json
        status=read('/status')
        body=read('/versions/'+str(status['version']))
        self.assertTrue(body['directions'])
        self.assertEqual([w['work_uid'] for w in body['works']],[self.m['work_uid']])
        Path(sys.argv[3]).write_text(json.dumps([status,body]))
        self.assertFalse(self.fake.calls)
    def test_remake(self):
        folder=Path(sys.argv[2])
        self.m=json.loads((folder/'manifest.json').read_bytes())
        self.video=(folder/'movie.mp4').read_bytes()
        cover=self.m['covers']['common']
        image=self.client.post('/api/assets?name=cover.png',data=(folder/cover).read_bytes())
        self.assertEqual(image.status_code,200,image.json)
        aid=image.json['asset']['id']
        d=self.receive()['draft']
        original=self.client.post
        def attach(path,**kw):
            if path=='/api/deliveries/'+d['id']+'/complete':
                kw['json']['covers']={'common':aid}
            return original(path,**kw)
        with patch.object(self.client,"post",side_effect=attach):
            finished=self.upload(d)
        self.assertEqual(finished.status_code,200,finished.json)
        draft=finished.json['draft']
        self.assertEqual(draft['fields']['covers']['common'],aid)
        self.assertEqual(draft['fields']['platforms']['facebook']['kind'],'video')
        self.assertFalse(draft['fields']['platforms']['facebook']['description'])
        self.assertEqual(self.receive()['draft']['id'],draft['id'])
        self.assertEqual(len(db.list_posts()),0)
        # Supply text in the simulated publisher only. The export stays unchanged.
        draft['fields']['platforms']['facebook'].update(title='Local',description='Local draft')
        scheduled=(datetime.now(timezone.utc)+timedelta(days=2)).isoformat()
        draft=self.save(draft,['facebook'],scheduled)
        self.assertEqual(len(db.list_posts()),0)
        result=self.submit(draft)
        self.assertEqual(result.status_code,202,result.json)
        self.assertEqual(result.json['target_ids'],self.submit(draft,'duplicate').json['target_ids'])
        self.assertEqual(db.submission_status('once')['work_uid'],self.m['work_uid'])
        self.assertFalse(self.fake.calls)

result=unittest.TextTestRunner().run(unittest.TestSuite(DirectorExport(name) for name in ('test_director','test_remake','test_v2_project')))
sys.exit(not result.wasSuccessful())
"""


def check(sp):
    examples = sp / "docs/integration/examples"
    with tempfile.TemporaryDirectory(prefix="adw-sp-contract-") as temp:
        root = Path(temp)
        env, pid = bound_env(root)
        video = base64.b64decode((examples / "video.mp4.b64").read_text())
        key, digest, _ = package_fixture(env, pid, video)
        package = spexport.export(env.wb, "episode", key, digest)
        jsonschema.validate(
            package["manifest"], json.loads((examples.parent / "manifest.schema.json").read_bytes())
        )
        child = dict(
            os.environ,
            DATA_DIR=str(root / "empty"),
            VIDEO_DIR=str(root / "empty-video"),
            DEPLOY_MODE="local",
            PYTHONDONTWRITEBYTECODE="1",
            PYTHON_DOTENV_DISABLED="1",
        )
        store = spexport.RemakeStore(env.wb.store.root, env.wb)
        sid = "rmk_cross"
        movie = store._dir(sid) / "finecut" / (sid + "_成片.mp4")
        movie.parent.mkdir(parents=True)
        movie.write_bytes(video)
        store.save(
            dict(
                id=sid,
                projectId=pid,
                step=5,
                title="测试",
                segments=[],
                videos={},
                finecut=dict(
                    outputVideo=str(movie), renderedAt=1, renderSha256=file_sha256(movie), renderClips=[]
                ),
            )
        )
        remake = spexport.export(env.wb, "remake", sid, "1", kind="video", cover=png_bytes(48, 44))
        jsonschema.validate(
            remake["manifest"], json.loads((examples.parent / "manifest.schema.json").read_bytes())
        )

        def unpack(result):
            target = root / result["filename"].removesuffix(".zip")
            with ZipFile(spexport.archive_path(env.wb, result["manifest"]["delivery_uid"])) as archive:
                assert set(archive.namelist()) == {
                    "manifest.json",
                    "movie.mp4",
                    *result["manifest"]["covers"].values(),
                }
                assert archive.testzip() is None
                assert json.loads(archive.read("manifest.json")) == result["manifest"]
                archive.extractall(target)
            return str(target)

        subprocess.run(
            [
                str(sp / ".venv/bin/python"),
                "-B",
                "-c",
                CHECK,
                unpack(package),
                unpack(remake),
                str(root / "responses.json"),
            ],
            cwd=sp,
            env=child,
            check=True,
        )
        # Read real responses generated by the other repository's isolated Flask client.
        remote, result = json.loads((root / "responses.json").read_text())
        replies = {"/status": remote, "/versions/" + str(remote["version"]): result}
        with patch.object(env.wb.credentials, "get", return_value="isolated"), patch.object(
            spfeedback, "fetch", side_effect=lambda token, path: (replies[path], None)
        ) as read:
            spfeedback.sync(env.wb, pid, lambda msg: None)
            assert read.call_count == 2
            assert json.loads(spfeedback.snapshot(env.wb, pid)["body"]) == result
        print("V2 isolated API: authenticated status and project body consumed unchanged")
        # Exercise the eight-work reference independently of the publisher database.
        version = remote["version"] + 1
        payload = fixture(version)
        uid = package["manifest"]["work_uid"]
        payload["works"][0]["work_uid"] = uid
        assert all("example_work_uids" not in d for d in payload["directions"])
        replies = {"/status": status(version), f"/versions/{version}": payload}
        with patch.object(env.wb.credentials, "get", return_value="isolated"), patch.object(
            spfeedback, "fetch", side_effect=lambda token, path: (replies[path], None)
        ) as fetch:
            spfeedback.sync(env.wb, pid, lambda msg: None)
            spfeedback.sync(env.wb, pid, lambda msg: None)
            assert [x.args[1] for x in fetch.call_args_list] == ["/status", f"/versions/{version}", "/status"]
        with env.db() as db:
            result = spanalysis.evidence(db, pid, root=env.wb.store.root)
            assert result["directions"] == payload["directions"]
            assert "references" not in result and "references" not in payload
            assert result["works"][0]["work_uid"] == uid
            assert {d["scope"] for d in result["directions"]} == {"all", "facebook", "instagram"}
        assert not env.codex.calls and not env.ag.calls
        print("V2 fixture only: same work across scopes, server weights retained, no repeat download")
        print("Remake: cover + explicitly selected video imported into isolated publisher")
        print("Director export → publisher draft → three simulated targets, duplicate confirmation reused")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve())
