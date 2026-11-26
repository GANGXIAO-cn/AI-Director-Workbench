"""Transport compression preserves review resolution, sources and attachment names."""
from io import BytesIO

from PIL import Image, ImageDraw

from test_planwriting import make_shooting_episode
from workbench.executors.fake import review
from workbench.imageassess import assess_attachment


def detailed_png():
    image = Image.linear_gradient('L').resize((1600, 800)).convert('RGB')
    draw = ImageDraw.Draw(image)
    draw.text((40, 50), 'MILO / LEO - PROP 04', fill='black')
    for x in range(40, 200, 4):
        draw.line((x, 100, x, 170), fill='black', width=1)
    out = BytesIO()
    image.save(out, 'PNG', compress_level=0)
    return out.getvalue()


def test_full_resolution_fine_lines_and_no_recompression():
    original = detailed_png()
    sent = assess_attachment('review', original, preserve_detail=True)
    assert sent['name'].endswith('.jpg') and len(sent['data']) < len(original) / 4
    with Image.open(BytesIO(sent['data'])) as image:
        assert image.size == (1600, 800)  # No 1280px downsampling for storyboard detail.
        gray = image.convert('L')
        # One-pixel strokes remain distinct from their adjacent background.
        assert all(gray.getpixel((x, 130)) + 20 < gray.getpixel((x+2, 130)) for x in range(40, 200, 4))
    assert assess_attachment('again', sent['data'], preserve_detail=True)['data'] == sent['data']


def test_transparency_and_small_images_are_preserved():
    for mode, color in [('RGBA', (255, 0, 0, 100)), ('RGB', (50, 60, 70))]:
        out = BytesIO()
        Image.new(mode, (16, 16), color).save(out, 'PNG')
        raw = out.getvalue()
        assert assess_attachment('image', raw, preserve_detail=True)['data'] == raw


def test_single_batch_review_uses_compressed_copies_without_changing_frozen_sources(tmp_path):
    env, pid, eid = make_shooting_episode(tmp_path, [
        dict(id='SEG01', order=1, sceneId='S01', duration_ms=5000, action='第一段'),
    ])
    wb = env.wb
    wb.execute_run(wb.create_task(eid, 'plan', '起草')['runId'])
    vid = env.art(eid, 'plan')['versions'][-1]['id']
    original = detailed_png()
    image_id = wb.register_asset(pid, '细节参考', original, 'scene', episode_id=eid)['versionId']
    wb.mark_image(eid, image_id, 'required', enabled=True, requirement=dict(reason='细节参考'),
                  shot_ids=['SEG01_S01'], command_id='reference')
    def reviewer(req):
        target = next(p for p in req.images if image_id in p.name)
        assert target.suffix == '.jpg' and target.name in req.prompt
        with Image.open(target) as image:
            assert image.size == (1600, 800)
        return review(req)
    env.codex.script = [reviewer]
    job = wb.submit_review(vid, 'review')
    wb.execute_run(job['runId'])
    manifest = wb.run_manifest(job['runId'])['manifest']
    entry = next(e for e in manifest['inputs'] if image_id in e['name'] and e.get('binary'))
    assert entry['name'].endswith('.png')
    assert wb.store.read_blob(entry['sha256']) == original
    sent = wb.run_manifest(job['runId'])['imageDispatches'][0]['images']
    photo = next(i for i in sent if image_id in i['name'])
    assert photo['sourceSha256'] == entry['sha256']
    assert photo['sha256'] != entry['sha256'] and photo['format'] == 'jpg'
    assert not any(p.suffix in ('.jpg','.png') for p in wb.store.run_dir(job['runId']).rglob('*'))
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?', (job['runId'],)).fetchone()[0] == 'succeeded'
