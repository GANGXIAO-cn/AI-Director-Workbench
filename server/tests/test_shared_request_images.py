from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
import json
from dataclasses import replace

from helpers import Env, png_bytes
from test_plan_review_images import detailed_png
from workbench import imageassess
from workbench.apiimages import OpenAIImageAPIProvider
from workbench.db import transaction
from workbench.executors.base import ExecRequest
from workbench.requestimages import RequestImage, detail_image, executor_images, record, dispatches
from workbench.storage import Store, receive_image


def test_concurrent_review_reuses_one_conversion_and_retains_filenames_and_order(tmp_path, monkeypatch):
    store = Store(tmp_path)
    source = store.put_blob(detailed_png())
    entry = dict(role="catalog_image", name="商品.png", sha256=source)
    calls = []
    convert = imageassess.assess_attachment
    def counted(*args, **kwargs):
        calls.append(1)
        return convert(*args, **kwargs)
    monkeypatch.setattr(imageassess, "assess_attachment", counted)
    with ThreadPoolExecutor(4) as pool:
        images = list(pool.map(lambda i: detail_image(store, entry, f"review-{i}"), range(10)))
    assert len(calls) == 1 and len({x.sha256 for x in images}) == 1
    assert images[0].sha256 != source
    req = ExecRequest('run', 'review', 'review', '', {}, 'ephemeral', tmp_path/'runs'/'run'/'work', images=images)
    reader = SimpleNamespace(shared_image_reader=True)
    paths = executor_images(store, reader, req).images
    assert [p.name for p in paths] == [f"review-{i}.jpg" for i in range(10)]
    assert all(p.is_symlink() and p.resolve()==store.blob_path(images[0].sha256) for p in paths)
    assert not req.workdir.exists()
    assert len([p for p in (tmp_path/'blobs').rglob('*') if p.is_file()]) == 2
    api = executor_images(store, SimpleNamespace(reads_blob_bytes=True), req)
    assert api.images == [store.blob_path(images[0].sha256)]*10
    isolated = executor_images(store, SimpleNamespace(), replace(req, images=images[:1]))
    isolated.images[0].write_bytes(b'edited by a writable executor')
    assert store.read_blob(images[0].sha256) == paths[0].read_bytes()


def test_actual_batch_refs_survive_replacement_export_backup_and_empty_retry(tmp_path):
    env = Env(tmp_path/'original')
    wb = env.wb
    pid, _ = env.new_episode()
    store = wb.store
    old = store.put_blob(detailed_png())
    new = store.put_blob(png_bytes(3,3))
    entry = dict(role='catalog_image', name='商品.png', sha256=old)
    image = detail_image(store, entry, '实投')
    work = store.run_dir('sample')/'review-batch-01'/'work'
    req = ExecRequest('sample','review','review','',{},'new',work,images=[image, RequestImage.original(dict(entry,sha256=new),'新版.png')])
    with transaction(wb.db_path) as db:
        record(db,store,pid,'sample',req)
        record(db,store,pid,'sample',replace(req,attempt=2,images=[]))
        expected=dispatches(db,'sample')
    assert expected[0]['images'][0]['sha256']==image.sha256
    assert expected[0]['images'][0]['sourceSha256']==old
    assert expected[0]['images'][1]['sha256']==new
    assert expected[1]['images']==[]
    exported=tmp_path/'project'
    wb.export_project_folder(pid,str(exported))
    backup=wb.backup()
    restored=tmp_path/'restored'
    wb.restore(backup['backupId'],str(restored))
    from workbench.db import connect
    for location in [exported,restored]:
        replica=Store(location)
        with connect(replica.db_path) as db:
            assert dispatches(db,'sample')==expected
        for digest in [old,new,image.sha256]:
            assert replica.read_blob(digest)==store.read_blob(digest)


def test_received_direct_image_survives_interruption_without_another_submission(tmp_path):
    store=Store(tmp_path)
    provider=OpenAIImageAPIProvider(tmp_path/'image-api')
    job=provider.root/'sample'
    raw=png_bytes(16,16)
    digest=receive_image(store,job,dict(providerRequestId="original"),raw)
    assert provider.inspect('sample').data==raw and not provider.cannot_retrieve('sample')
    assert not provider.mark_stalled('sample','timeout')
    assert store.read_blob(digest)==raw and not (job/'result.png').exists()


def test_registered_provider_can_recover_after_moving_project_or_restoring_backup(tmp_path):
    import httpx
    from test_image_api import image_response
    env = Env(tmp_path/'original')
    wb = env.wb
    pid, eid = env.new_episode()
    credential = tmp_path/'fixture.env'
    credential.write_text('OPENAI_API_KEY=offline-fixture')
    calls = []
    def reply(request):
        calls.append(request)
        return image_response()
    provider = OpenAIImageAPIProvider(wb.store.root/'image-api', credential, httpx.MockTransport(reply))
    provider.capabilities = dict(provider.capabilities, sizes=['64x64'])
    official = wb.save_provider("OpenAI", "https://api.openai.com/v1", "bearer")["id"]
    binding = next(p["binding"] for p in wb.api_providers() if p["id"] == official)
    wb.set_role_model_enabled("api:" + official, "gpt-image-2.5-flare", True, binding)
    wb.image_providers_map[provider.name] = provider
    batch = wb.create_batch(eid, provider.name, 'generate', [dict(prompt='离线样图')], '64x64',model='gpt-image-2.5-flare')
    wb.authorize_batch(batch['batchId'],batch['summaryHash'],'fixture')
    assert wb.execute_batch(batch['batchId'])['state'] == 'completed'
    with env.db() as db:
        req, digest = db.execute('SELECT local_request_id,sha256 FROM image_request WHERE batch_id=?',(batch['batchId'],)).fetchone()
    original = wb.store.read_blob(digest)
    assert not (provider.root/req/'result.png').exists()
    wb.export_project_folder(pid,str(tmp_path/'export'))
    backup = wb.backup()
    wb.restore(backup['backupId'],str(tmp_path/'restore'))
    for root in [tmp_path/'export',tmp_path/'restore']:
        assert OpenAIImageAPIProvider(root/'image-api').inspect(req).data == original
    assert len(calls) == 1
