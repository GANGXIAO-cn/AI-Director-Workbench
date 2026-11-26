"""Product appearance baselines keep the bytes of their real uploaded sources."""
import json

UPLOAD_ORIGINS = ('import', 'kickoff_reference')


def superseded_versions(db, episode_id):
    return {vid for r in db.execute('SELECT source FROM episode_product WHERE episode_id=?', (episode_id,))
            for vid in json.loads(r[0] or '{}').get('supersededVersionIds', [])}


def uploaded_originals(db, episode_id):
    return [dict(r) for r in db.execute(
        "SELECT v.id AS versionId,a.name,v.sha256,v.relpath FROM asset a JOIN asset_version v ON v.asset_id=a.id "
        "WHERE a.episode_id=? AND a.kind='image' AND a.origin IN ('import','kickoff_reference') "
        "AND a.category IN ('reference','product','product_reference','prop') "
        "AND v.source_version_id IS NULL AND v.grid=0 ORDER BY a.rowid,v.version_no", (episode_id,))]


def original_item(item):
    return bool(item.get('productCode') or item.get('sourceMode') == 'uploaded_original'
                or item.get('sourceVersionIds') or item.get('evidenceStatus') == 'provided')


def requires_original(db, episode_id, need):
    if need['kind'] not in ('prop', 'product'):
        return False
    registered = db.execute("SELECT source FROM episode_product WHERE episode_id=?", (episode_id,))
    if any(json.loads(r[0] or '{}').get('needKey') == need['need_key'] for r in registered):
        return True
    version = db.execute('SELECT content FROM version WHERE id=?', (need['source_version_id'],)).fetchone()
    items = json.loads(version[0]).get('assets', []) if version else []
    return any(a.get('id') == need['need_key'] and original_item(a) for a in items)


def check_generation(db, episode_id, need):
    if requires_original(db, episode_id, need):
        from .errors import Rejected
        raise Rejected(need['title'] + ' 是商品原图基准，请直接关联本集上传原图或商品库原图，不能重新生成')


def check_baseline(db, episode_id, need, version_id):
    if not requires_original(db, episode_id, need):
        return
    uploaded = {v['versionId'] for v in uploaded_originals(db, episode_id)}
    library = db.execute("SELECT 1 FROM episode_product p JOIN asset_version v ON v.id=p.version_id "
                         "JOIN asset a ON a.id=v.asset_id WHERE p.episode_id=? AND p.version_id=? "
                         "AND a.origin='project_library'", (episode_id, version_id)).fetchone()
    if version_id not in uploaded and not library:
        from .errors import Rejected
        raise Rejected(need['title'] + ' 必须采用上传或商品库原图，不能把生成图当作商品原图')
