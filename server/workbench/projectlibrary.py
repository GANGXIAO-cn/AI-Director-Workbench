"""Pinned authoring references and product art specific to a project profile."""
from io import BytesIO
import json
from pathlib import Path
import re

from PIL import Image

from . import timeline
from .db import connect, dumps, transaction
from .errors import Rejected, row
from .methodpack import REPO
from .storage import canonical, sha256_bytes

LIBRARIES = REPO / "configs/project-libraries"
WRITING = {"story", "script", "plan", "prompts", "publish"}


def catalog(ref):
    if not ref:
        return None, {"products": [], "sections": []}
    if not re.fullmatch(r"[a-z][a-z0-9_-]*/v[1-9][0-9]*", ref):
        raise Rejected("项目资料版本无效")
    root = LIBRARIES / ref
    info = json.loads((root / "index.json").read_text())
    if info["id"] != ref:
        raise Rejected("项目资料版本不符")
    return root, info


def original(root, name, fingerprint):
    path = (root / name).resolve()
    if root.resolve() not in path.parents:
        raise Rejected("项目资料超出当前版本目录")
    data = path.read_bytes()
    if sha256_bytes(data) != fingerprint:
        raise Rejected("项目资料原件指纹不符")
    return data


def get_item(rows, key, value):
    found = next((item for item in rows if item[key] == value), None)
    if found is None:
        raise Rejected("当前项目资料中没有这条记录")
    return found


def shot_hash_matches(db, episode_id, shot, stored_hash, hist_cache):
    """Compare shot against v2 shot_fingerprint or legacy bare v1 shot_hash safely."""
    if not shot or not stored_hash:
        return False
    if isinstance(stored_hash, str) and stored_hash.startswith(timeline.V2_SHOT_PREFIX):
        return stored_hash == timeline.V2_SHOT_PREFIX + timeline.shot_fingerprint(shot)
    if sha256_bytes(canonical(shot)) == stored_hash:
        return True
    if db is None or not episode_id:
        return False
    plans = hist_cache.get("plans")
    if plans is None:
        rows = db.execute(
            "SELECT v.content FROM version v JOIN artifact a ON a.id=v.artifact_id "
            "WHERE a.episode_id=? AND a.stage='plan' ORDER BY v.display_no DESC, v.rowid DESC",
            (episode_id,),
        ).fetchall()
        plans = []
        for r in rows:
            try:
                doc = json.loads(r[0])
            except (ValueError, TypeError):
                continue
            if isinstance(doc, dict):
                plans.append({s["id"]: (s, sha256_bytes(canonical(s))) for s in doc.get("shots", []) if isinstance(s, dict) and s.get("id")})
        hist_cache["plans"] = plans
    sid = shot.get("id")
    cur_canon = timeline.canonical_shot(shot)
    for shot_map in plans:
        hist = shot_map.get(sid)
        if hist and hist[1] == stored_hash:
            return timeline.canonical_shot(hist[0]) == cur_canon
    return False


def conversion_evidence(source, working):
    """Byte identities differ across formats; decoded pixels must not."""
    with Image.open(BytesIO(source)) as a, Image.open(BytesIO(working)) as b:
        equal = a.size == b.size and a.convert('RGBA').tobytes() == b.convert('RGBA').tobytes()
        return dict(originalSha256=sha256_bytes(source), workingSha256=sha256_bytes(working),
                    pixelsEqual=equal, size=list(a.size), method='decoded-rgba-v1')


class ProjectLibraryMixin:
    def _project_resources(self, db, project_id, episode_id=None):
        from .sourcefiles import production
        if episode_id:
            self._episode_in(db, episode_id, project_id)
            ref = db.execute("SELECT library_ref FROM episode_resource_version WHERE episode_id=?", (episode_id,)).fetchone()
            if ref:
                return catalog(ref[0])
            # Episodes created before this catalog existed use their profile’s first catalog.
            return catalog(production(db, project_id).get("projectLibrary"))
        return catalog(production(db, project_id).get("projectLibrary"))

    def project_resources(self, project_id, episode_id=None):
        with connect(self.db_path) as db:
            _, items = self._project_resources(db, project_id, episode_id)
            return items

    def project_product_image(self, project_id, code, episode_id=None):
        with connect(self.db_path) as db:
            root, items = self._project_resources(db, project_id, episode_id)
        item = get_item(items["products"], "code", code)
        return original(root, item["path"], item["sha256"])

    def _project_section(self, root, section):
        data = original(root, section["path"], section["sourceSha256"])
        text = "".join(data.decode().splitlines(keepends=True)[section["start"]-1:section["end"]])
        if sha256_bytes(text.encode()) != section["sha256"]:
            raise Rejected("项目资料小节指纹不符")
        return dict(section, text=text)

    def project_section(self, project_id, section_id, episode_id=None):
        with connect(self.db_path) as db:
            root, items = self._project_resources(db, project_id, episode_id)
        return self._project_section(root, get_item(items["sections"], "id", section_id))

    def episode_project_sections(self, episode_id, stage):
        with connect(self.db_path) as db:
            record = db.execute("SELECT refs FROM stage_project_reference WHERE episode_id=? AND stage=?",
                                (episode_id, stage)).fetchone()
            return json.loads(record[0]) if record else []

    def set_project_sections(self, episode_id, stage, section_ids):
        if stage not in WRITING or not isinstance(section_ids, list) or not all(isinstance(k, str) for k in section_ids):
            raise Rejected("项目小节须指定创作阶段和小节编号")
        with transaction(self.db_path) as db:
            ep = self._episode_in(db, episode_id)
            root, items = self._project_resources(db, ep["project_id"], episode_id)
            selected = [self._project_section(root, get_item(items["sections"], "id", key))
                        for key in dict.fromkeys(section_ids)]
            db.execute("INSERT INTO stage_project_reference VALUES(?,?,?) ON CONFLICT(episode_id,stage) DO UPDATE SET refs=excluded.refs",
                       (episode_id, stage, dumps(selected)))
        return selected

    def use_project_product(self, episode_id, code, command_id):
        with transaction(self.db_path) as db:
            def run():
                return self._register_product_reference(db, episode_id, code)
            return self._command(db, command_id, "use_project_product", dict(episode=episode_id, code=code), run)

    def _product_baseline_version_ids(self, db, episode_id, code=None, primary_vid=None):
        """Return all registered baseline image version IDs (primary + extra angles) for a product."""
        row_data = None
        if code:
            row_data = db.execute(
                "SELECT version_id, source FROM episode_product WHERE episode_id=? AND code=?",
                (episode_id, code),
            ).fetchone()
        if row_data is None and primary_vid:
            row_data = db.execute(
                "SELECT version_id, source FROM episode_product WHERE episode_id=? AND version_id=?",
                (episode_id, primary_vid),
            ).fetchone()
        if not row_data:
            return []
        try:
            src = json.loads(row_data["source"] or "{}")
        except (ValueError, TypeError):
            src = {}
        extra = [v for v in (src.get("extraVersionIds") or []) if isinstance(v, str) and v.strip()]
        return list(dict.fromkeys([row_data["version_id"], *extra]))

    def use_uploaded_product(self, episode_id, need_key, version_ids, command_id, code=None):
        """Register one or more episode-uploaded original images as a product appearance baseline,
        adopt on the target asset_need without regeneration, and flag affected derived images/plan segments."""
        if not isinstance(need_key, str) or not need_key.strip():
            raise Rejected("请指定要绑定商品外观基准的素材条目")
        if not isinstance(version_ids, list) or not version_ids or any(not isinstance(v, str) or not v.strip() for v in version_ids):
            raise Rejected("请至少选择一张本集已上传的商品原图")
        deduped_ids = list(dict.fromkeys(v.strip() for v in version_ids))
        with transaction(self.db_path) as db:
            def run():
                ep = self._episode_in(db, episode_id)
                need = row(
                    db,
                    "SELECT * FROM asset_need WHERE episode_id=? AND need_key=? AND removed=0",
                    episode_id, need_key.strip(), missing="未找到对应的素材备图条目",
                )
                from .productoriginals import uploaded_originals
                allowed = {v['versionId'] for v in uploaded_originals(db, episode_id)}
                assets = []
                for vid in deduped_ids:
                    v = self.asset_version(vid, db)
                    if vid not in allowed:
                        raise Rejected("商品外观基准须选用本集已上传的图片原图")
                    assets.append(v)
                primary = assets[0]
                extra_ids = deduped_ids[1:]
                product_code = (code or need_key).strip()
                old_vid = need["adopted_version_id"]
                previous = db.execute('SELECT source FROM episode_product WHERE episode_id=? AND code=?',
                                      (episode_id, product_code)).fetchone()
                superseded = json.loads(previous[0] or '{}').get('supersededVersionIds', []) if previous else []
                if old_vid and old_vid != primary['id'] and old_vid not in superseded:
                    superseded = [*superseded, old_vid]
                ref = dict(
                    origin="episode_upload",
                    source="本集上传原图",
                    code=product_code,
                    needKey=need_key.strip(),
                    name=need["title"] or primary["name"],
                    versionId=primary["id"],
                    sha256=primary["sha256"],
                    extraVersionIds=extra_ids,
                    allVersionIds=deduped_ids,
                    supersededVersionIds=[vid for vid in superseded if vid not in deduped_ids],
                )
                db.execute(
                    "INSERT INTO episode_product(episode_id, code, version_id, source) VALUES(?,?,?,?) "
                    "ON CONFLICT(episode_id, code) DO UPDATE SET version_id=excluded.version_id, source=excluded.source",
                    (episode_id, product_code, primary["id"], dumps(ref)),
                )
                for vid in deduped_ids:
                    db.execute("INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)", (need["id"], vid))
                db.execute(
                    "UPDATE asset_need SET decision='reuse', decision_reason=?, adopted_version_id=?, adopted_by='director', "
                    "asset_id=?, base_version_id=NULL, generation_requested=0, revision=revision+1, updated_at=? WHERE id=?",
                    ("采用本集上传原图作为商品外观基准", primary["id"], primary["asset_id"], self.clock(), need["id"]),
                )
                # Scan affected derived images (generated/edited from old wrong baseline or depending on this need) and plan segments.
                affected_needs = []
                affected_versions = []
                affected_segments = []
                if old_vid and old_vid != primary["id"]:
                    for other in db.execute(
                        "SELECT need_key, depends_on, adopted_version_id FROM asset_need WHERE episode_id=? AND removed=0 AND need_key<>?",
                        (episode_id, need_key.strip()),
                    ):
                        deps = json.loads(other["depends_on"] or "[]")
                        if need_key.strip() in deps:
                            affected_needs.append(other["need_key"])
                            if other["adopted_version_id"]:
                                affected_versions.append(other["adopted_version_id"])
                    for req in db.execute(
                        "SELECT r.asset_version_id, b.spec FROM image_request r JOIN image_batch b ON b.id=r.batch_id "
                        "WHERE b.episode_id=? AND r.state='succeeded' AND r.asset_version_id IS NOT NULL",
                        (episode_id,),
                    ):
                        if old_vid in (req["spec"] or "") and req["asset_version_id"] not in affected_versions:
                            affected_versions.append(req["asset_version_id"])
                    plan_doc = self._adopted_content(db, episode_id, "plan") or {}
                    for shot in plan_doc.get("shots") or []:
                        if not isinstance(shot, dict):
                            continue
                        if old_vid in dumps(shot) and shot.get("segment") and shot["segment"] not in affected_segments:
                            affected_segments.append(shot["segment"])
                    impacts = []
                    if affected_versions:
                        impacts.append(dict(
                            target="workflow:asset_design",
                            reason=(
                                f"商品外观基准 {product_code} 已切换为本集上传原图（{len(deduped_ids)} 张）；"
                                f"需由专家对照新基准原图核查既有受影响画面（条目：{','.join(affected_needs) or '无'}；"
                                f"既有图版：{len(affected_versions)} 张），决定保留或局部重出。"
                            ),
                        ))
                    if affected_segments:
                        impacts.append(dict(
                            target="workflow:plan",
                            reason=(
                                f"商品外观基准 {product_code} 已切换为本集上传原图，需局部复核涉及该商品的分镜段："
                                + "、".join(affected_segments)
                            ),
                        ))
                    if impacts:
                        self._record_impacts(
                            db, dict(project_id=ep["project_id"], episode_id=episode_id),
                            impacts, "product_baseline_change", f"product:{product_code}:{primary['id']}",
                        )
                return dict(
                    code=product_code,
                    needKey=need_key.strip(),
                    versionId=primary["id"],
                    allVersionIds=deduped_ids,
                    affectedNeeds=affected_needs,
                    affectedVersions=affected_versions,
                    affectedSegments=affected_segments,
                )
            result = self._command(
                db, command_id, "use_uploaded_product",
                dict(episode=episode_id, needKey=need_key, versionIds=deduped_ids, code=code), run,
            )
        from .assetnoteexpert import verify_manual
        warnings = verify_manual(self, episode_id, [result['needKey']])
        return dict(result, noteWarnings=warnings) if warnings else result

    def _register_product_reference(self, db, episode_id, code):
        ep = self._episode_in(db, episode_id)
        prior = db.execute("SELECT version_id,source FROM episode_product WHERE episode_id=? AND code=?", (episode_id, code)).fetchone()
        if prior:
            ref = json.loads(prior['source'] or '{}')
            if ref.get('origin') == 'episode_upload':
                asset = self.asset_version(prior['version_id'], db)
                return dict(
                    versionId=prior['version_id'],
                    originalSha256=ref.get('sha256') or asset['sha256'],
                    allVersionIds=ref.get('allVersionIds') or [prior['version_id']],
                    origin='episode_upload',
                )
        root, items = self._project_resources(db, ep["project_id"], episode_id)
        item = get_item(items["products"], "code", code)
        if prior:
            ref = json.loads(prior['source'])
            asset = self.asset_version(prior['version_id'], db)
            proof = ref.get('conversion', {})
            if (proof.get('originalSha256'), proof.get('workingSha256'), proof.get('pixelsEqual')) != (item['sha256'], asset['sha256'], True):
                source = original(root, item['path'], item['sha256'])
                ref['conversion'] = conversion_evidence(source, self.store.read_blob(asset['sha256']))
                if not ref['conversion']['pixelsEqual']:
                    raise Rejected('已登记的商品工作图与目录原图画面不一致')
                db.execute('UPDATE episode_product SET source=? WHERE episode_id=? AND code=?', (dumps(ref), episode_id, code))
            return dict(versionId=prior[0], originalSha256=item["sha256"], conversion=ref['conversion'])
        source = original(root, item["path"], item["sha256"])
        # Keep the exact WebP. Register a lossless PNG for image generation and delivery.
        with Image.open(BytesIO(source)) as img:
            png = BytesIO()
            img.save(png, format="PNG")
        ref = dict(item, originalSha256=self.store.put_blob(source), conversion=conversion_evidence(source, png.getvalue()))
        asset = self.register_asset(ep["project_id"], item["name"], png.getvalue(), "product_reference",
                                    episode_id=episode_id, origin="project_library", note=dumps(ref), db=db)
        db.execute("INSERT INTO episode_product VALUES(?,?,?,?)", (episode_id, code, asset["versionId"], dumps(ref)))
        return dict(versionId=asset["versionId"], originalSha256=ref["originalSha256"], conversion=ref['conversion'])

    def _product_drawing_source(self,db,eid,board,master,sid):
        """Verify the actual successful generation/edit receipt, including resubmitted requests."""
        visited=set()
        while board and board not in visited:
            visited.add(board)
            req=db.execute("SELECT r.*,b.spec FROM image_request r JOIN image_batch b ON b.id=r.batch_id WHERE b.episode_id=? AND r.asset_version_id=? AND r.state='succeeded'",(eid,board)).fetchone()
            if not req:return False
            item=json.loads(req['spec'])['items'][self._original_ordinal(req)-1]
            if not item.get('target',{}).get('grid') or item.get('segments')!=[sid]:return False
            inputs=item.get('inputs',[])
            if master in inputs:return True
            parent=self.asset_version(board,db).get('source_version_id')
            board=parent if parent in inputs else None
        return False

    def save_product_placement(self, episode_id, code, shot_id, intent, scene_version=None, observation="", command_id=None):
        from .storage import canonical
        with transaction(self.db_path) as db:
            def run():
                product = row(db, "SELECT source,version_id FROM episode_product WHERE episode_id=? AND code=?", episode_id, code,
                              missing="请先登记本集所选商品主图")
                plan = self._adopted_content(db, episode_id, "plan") or {}
                shot = get_item(plan.get("shots", []), "id", shot_id)
                if not isinstance(intent, str) or not intent.strip():
                    raise Rejected("请填写使用理由、位置与朝向、需保留的识别特征")
                if scene_version == product["version_id"] and scene_version and observation:
                    raise Rejected("商品主图只能作为直接参考，实图观察须选本集的场面图、场景图或九宫格")
                if scene_version and scene_version != product["version_id"]:
                    asset = self.asset_version(scene_version, db)
                    if asset["episode_id"] != episode_id or asset["kind"] != "image" or asset["category"] not in ("state","scene","grid"):
                        raise Rejected("入景证据须选本集的场面图、场景图或九宫格")
                    drawing=asset['grid'] and self._product_drawing_source(db,episode_id,scene_version,product['version_id'],shot['segment'])
                    if (not isinstance(observation, str) or not observation.strip()) and not drawing:
                        raise Rejected("请记录实际看图所见的款式、自然性及接续")
                    # A re-upload of the catalog image cannot establish placement in a scene.
                    ref = self.asset_version(product["version_id"], db)
                    if asset["sha256"] in (ref["sha256"], json.loads(product["source"])["sha256"]):
                        raise Rejected("单独的商品主图不能作为场面证据")
                db.execute("INSERT INTO product_placement VALUES(?,?,?,?,?,?,?) ON CONFLICT(episode_id,code,shot_id) "
                           "DO UPDATE SET shot_hash=excluded.shot_hash,intent=excluded.intent,scene_version=excluded.scene_version,observation=excluded.observation",
                           (episode_id, code, shot_id, timeline.V2_SHOT_PREFIX + timeline.shot_fingerprint(shot), intent.strip(), scene_version,
                            observation.strip() if scene_version else ""))
                return {"ok": True}
            return self._command(db, command_id, "save_product_placement",
                                 [episode_id, code, shot_id, intent, scene_version, observation], run)

    def product_placements(self, episode_id, *, candidate=None, check_prompt_refs=True, sync_adopted=False, use_adopted=False):
        from .sourcefiles import production
        session = transaction if sync_adopted else connect
        with session(self.db_path) as db:
            ep = self._episode_in(db, episode_id)
            rule = db.execute("SELECT minimum FROM episode_product_rule WHERE episode_id=?", (episode_id,)).fetchone()
            minimum = rule[0] if rule else production(db, ep["project_id"]).get("minimumProductPlacements", 0)
            if sync_adopted or use_adopted:
                saved = db.execute("SELECT v.content FROM artifact a JOIN version v ON v.id=a.adopted_version_id "
                                   "WHERE a.episode_id=? AND a.stage='plan'", (episode_id,)).fetchone()
                plan = json.loads(saved[0]) if saved else {}
            else:
                plan = self._adopted_content(db, episode_id, "plan") or {}
            prompts = candidate if candidate is not None else self._adopted_content(db, episode_id, "prompts") or {}
            from .videogroups import read
            groups=read(db,episode_id,plan).get("generationMap",{}) if check_prompt_refs and prompts else {}
            by_source={p["segment"]:gid for gid,parts in groups.items() for p in parts}
            products = {p["code"]:json.loads(p["source"]) for p in db.execute("SELECT * FROM episode_product WHERE episode_id=?", (episode_id,))}
            product_versions = dict(db.execute("SELECT code,version_id FROM episode_product WHERE episode_id=?", (episode_id,)))
            from .imagechoices import requirements
            effective={r['versionId']:r for r in requirements(db,episode_id)}
            required=set(effective)
            uses = {v:r.get('autoBindings',{}) for v,r in effective.items()}
            from . import referenceops
            operations,_=referenceops.decisions(db,episode_id,plan)
            records = [dict(r) for r in db.execute("SELECT * FROM product_placement WHERE episode_id=? ORDER BY code,shot_id", (episode_id,))]
            byshot={s['id']:s for s in plan.get('shots',[])}
            hist_cache={}
            for item in records:
                item['drawingReference']=bool(item['scene_version'] and item['scene_version']!=product_versions[item['code']] and not item['observation'] and self._product_drawing_source(db,episode_id,item['scene_version'],product_versions[item['code']],byshot.get(item['shot_id'],{}).get('segment')))
                shot = byshot.get(item['shot_id'])
                if (sync_adopted or use_adopted) and shot and item['scene_version'] and all(
                    referenceops.permitted(operations, vid, [item['shot_id']])
                    for vid in (item['scene_version'], product_versions[item['code']])
                ):
                    stamp = timeline.V2_SHOT_PREFIX + timeline.shot_fingerprint(shot)
                    if sync_adopted and item['shot_hash'] != stamp:
                        db.execute("UPDATE product_placement SET shot_hash=? WHERE episode_id=? AND code=? AND shot_id=?",
                                   (stamp, episode_id, item['code'], item['shot_id']))
                    item['shot_hash'] = stamp
                item['_shotMatches']=shot_hash_matches(db, episode_id, byshot.get(item['shot_id']), item['shot_hash'], hist_cache)
        shots = {shot["id"]:shot for shot in plan.get("shots", [])}
        for item in records:
            shot = shots.get(item["shot_id"])
            shot_matches = item.pop('_shotMatches', False)
            sid = shot.get("segment") if shot else None
            if sid in by_source:
                item["sourceSegment"]=sid
                sid=by_source[sid]
            version = item["scene_version"]
            item['inactive']=bool(version and not referenceops.permitted(operations,version,[item['shot_id']]))
            refs = prompts.get("segments", {}).get(sid, {}).get("refs", [])
            issue = ""
            selected = uses.get(version, {}).get('product:'+item['code'])
            if selected and item['shot_id'] not in selected['shotIds']:
                issue = "该镜头不在当前商品入景选择中"
            elif not shot_matches:
                issue = "关联镜头已变动，须复核入景位置"
            elif not version:
                issue = "待绑定该镜头的商品参考"
            elif version not in required:
                issue = "商品参考未标必用"
            elif effective[version].get('effectiveScope') and item['shot_id'] not in effective[version]['shotIds']:
                issue = "专家已解除此镜头的商品参考用途"
            elif check_prompt_refs and not any(r.get("assetVersionId") == version for r in refs):
                issue = "采用提示词的对应段未引用该商品参考"
            item.update(segment=sid, issue=issue, product=products[item["code"]], directReference=(version==product_versions.get(item["code"])), dynamic="not_tested")
        return dict(minimum=minimum, products=list(products.values()), records=[r for r in records if not r['inactive']],
                    history=[r for r in records if r['inactive']],verified=sum(not item["issue"] and not item['inactive'] for item in records))
