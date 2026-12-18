"""Episode image preparation from an adopted script-level asset list."""
import json
import re

from .db import connect, dumps, new_id, transaction
from .errors import Conflict, Rejected, row


CATEGORIES = {"character":"identity", "identity":"identity", "scene":"scene", "location":"scene",
              "prop":"prop", "product":"product", "state":"state", "costume":"costume"}


def locked_board_scenes(db, eid):
    """Recover the 07 source of a scene overwritten by a legacy 08 batch repair.
    A later director adoption and unrelated image edits take precedence.
    """
    rows=db.execute("""
        SELECT n.need_key, picked.value AS source
        FROM asset_need n
        JOIN continuous_run c ON c.episode_id=n.episode_id
        JOIN command a ON a.command_id=c.id||':repair-adopt:'||n.need_key||':'||n.adopted_version_id
        JOIN json_each(c.cursor,'$.episodeImageReview.selected') picked ON picked.key=n.need_key
        JOIN json_each(c.cursor,'$.reviewReplacements') changed
          ON changed.key=picked.value AND changed.value=n.adopted_version_id
        JOIN run r ON r.id=json_extract(c.cursor,
            '$.judgmentReceipts."选图决定:'||json_extract(c.cursor,'$.episodeImageReview.runId')||'".runId')
        JOIN task t ON t.id=r.task_id AND t.stage='plan'
        WHERE n.episode_id=? AND n.kind IN ('scene','location') AND n.removed=0
          AND n.adopted_by='workbench' AND a.kind='adopt_asset_needs'
        """,(eid,))
    return {r['need_key']:r['source'] for r in rows}


def board_source_rows(wb,eid):
    rows=wb.asset_worksheet(eid)['rows']
    with connect(wb.db_path) as db:
        locked=locked_board_scenes(db,eid)
    if not locked:return rows
    return [dict(r,adopted_version_id=locked[r['need_key']]) if r['need_key'] in locked else r for r in rows]


def asset_product_code(asset):
    # Prose is not a catalog identity. Legacy associations are resolved by the expert.
    return asset.get('productCode') or None


def dependency_errors(assets):
    graph = {}
    for item in assets:
        key = item.get("id")
        dependencies = item.get("dependsOn", [])
        if not isinstance(key, str) or not key:
            return ["素材清单条目须有唯一 id"]
        if not isinstance(dependencies, list) or any(not isinstance(d, str) for d in dependencies):
            return [f"{key} 的 dependsOn 须为素材编号数组"]
        if len(set(dependencies)) != len(dependencies):
            return [f"{key} 含重复依赖"]
        graph[key] = dependencies
    missing = [(key, d) for key, deps in graph.items() for d in deps if d not in graph]
    if missing:
        return [f"{key} 依赖的素材不存在：{d}" for key, d in missing]
    pending = dict(graph)
    while pending:
        ready = [key for key, deps in pending.items() if not any(d in pending for d in deps)]
        if not ready:
            return ["素材依赖存在循环：" + "、".join(pending)]
        for key in ready:
            pending.pop(key)
    return []


class WorksheetMixin:
    def _derive_asset_sources(self, db, eid, assets):
        """Record the source of AI-drafted cards. A source alone never verifies a visual requirement."""
        if not isinstance(assets, list):
            return
        from .productoriginals import uploaded_originals
        fixed = {r[0] for r in db.execute("""SELECT role FROM episode_role_baseline WHERE episode_id=?
                                            UNION SELECT role FROM fixed_role_asset WHERE episode_id=?""", (eid, eid))}
        uploads = {v['versionId'] for v in uploaded_originals(db, eid)}
        for item in assets:
            if not isinstance(item, dict):
                continue
            role = item.get('roleId')
            ids = item.get('sourceVersionIds')
            if (item.get('kind') in ('identity', 'character') and item.get('stateId') in ('default', 'base', '', None)
                    and isinstance(role, str) and (role in fixed or self._resolve_fixed_role_id(db, eid, role))):
                status = 'verified'
            elif item.get('libraryEntryId'):
                # The content gate checks project, entry approval and category before saving.
                status = 'candidate'
            elif (item.get('kind') in ('prop', 'product') and
                  (item.get('productCode') or isinstance(ids, list) and ids and
                   all(isinstance(vid, str) and vid in uploads for vid in ids))):
                status = 'provided'
            elif item.get('evidenceStatus') == 'provided' and item.get('kind') in ('prop', 'product') and uploads:
                # Legacy requests can specify the kind of original without selecting a version.
                # Preserve the no-redraw constraint until the actual upload is identified.
                item.setdefault('sourceMode', 'uploaded_original')
                status = 'candidate'
            elif 'evidenceStatus' in item:
                status = 'planned'
            else:
                continue
            item['evidenceStatus'] = status

    def _asset_library_sources(self, db, episode_id, assets):
        """Resolve declared originals, including version references in pre-ID drafts."""
        wanted = [a for a in assets if a.get('libraryEntryId') is not None or
                  (a.get('evidenceStatus') == 'candidate' and not a.get('imagePrompt')
                   and not (a.get('kind') in ('prop','product') and
                            (asset_product_code(a) or a.get('sourceVersionIds') or a.get('sourceMode') == 'uploaded_original')))]
        if not wanted:
            return {}, []
        entries = db.execute("""SELECT l.id,l.usage,a.category,a.roles FROM library_entry l
            JOIN asset_version v ON v.id=l.asset_version_id JOIN asset a ON a.id=v.asset_id
            JOIN episode e ON e.project_id=l.project_id WHERE e.id=? AND l.status IN ('approved','limited')""",
            (episode_id,)).fetchall()
        sources, errors = {}, []
        for item in wanted:
            category = CATEGORIES.get(item.get('kind'), item.get('kind'))
            explicit = item.get('libraryEntryId')
            # Older inventories supplied stable versioned references in usage, without entry IDs.
            refs = set(re.findall(r'(?<![A-Za-z0-9_@.-])[A-Za-z0-9_-]+@[A-Za-z0-9_-]+(?![A-Za-z0-9_@.-])',
                                  str(item.get('description') or '')))
            matches = [e for e in entries if
                       (e['id'] == explicit if explicit is not None else (e['usage'] or '').partition(' · ')[0] in refs)
                       and (e['category'] == category or (category == 'state' and e['category'] == 'costume'))
                       and (category != 'identity' or item.get('roleId') in json.loads(e['roles']))]
            if explicit is not None and (asset_product_code(item) or item.get('sourceVersionIds') or item.get('sourceMode') == 'uploaded_original'):
                errors.append(f"{item['id']} 请明确选用商品原图或复用库原图")
            elif len(matches) == 1:
                sources[item['id']] = matches[0]
            elif explicit is None and category == 'identity' and item.get('stateId') in (None,'','base','default') and self._resolve_fixed_role_id(db, episode_id, item.get('roleId')):
                continue  # Worksheet initialization takes the project's registered identity original.
            else:
                errors.append(f"{item['id']} 须引用本项目已核准、类别对应的复用库编号；需新出图时填写出图提示词")
        return sources, errors

    def _worksheet_active(self,db,eid,continuous_id):
        if continuous_id is None:return
        run=row(db,'SELECT episode_id,state,pause_requested FROM continuous_run WHERE id=?',continuous_id)
        if run['episode_id']!=eid or run['state']!='running' or run['pause_requested']:
            raise Conflict('制作已暂停，图片结果保留为候选')

    def _asset_design_errors(self, db, episode_id, assets, *, reuse=None):
        errors = dependency_errors(assets)
        _, source_errors = reuse if reuse is not None else self._asset_library_sources(db, episode_id, assets)
        errors.extend(source_errors)
        ep = self._episode_in(db, episode_id)
        _, catalog = self._project_resources(db, ep['project_id'], episode_id)
        codes = {p['code'] for p in catalog['products']}
        script = self._adopted_content(db, episode_id, 'script') or {}
        scenes = {scene['id'] for scene in script.get('scenes', [])}
        for item in assets:
            scene_ids = item.get('sceneIds', [])
            if not isinstance(scene_ids, list):
                errors.append(f"{item['id']} 的 sceneIds 须为场号数组")
            else:
                for position, scene_id in enumerate(scene_ids):
                    if not isinstance(scene_id, str) or scene_id not in scenes:
                        errors.append(f"{item['id']} 的 sceneIds[{position}] 须为采用剧本内的场号，实收 {scene_id!r}")
            code = asset_product_code(item)
            if code is not None and (not isinstance(code, str) or code not in codes):
                errors.append(item['id'] + ' 的商品编号不在本集目录中')
            from .productoriginals import uploaded_originals
            ids = item.get('sourceVersionIds', [])
            if not isinstance(ids, list) or any(not isinstance(v, str) for v in ids):
                errors.append(item['id'] + ' 的 sourceVersionIds 须为上传原图编号数组')
            elif ids and not set(ids) <= {v['versionId'] for v in uploaded_originals(db, episode_id)}:
                errors.append(item['id'] + ' 引用的商品原图不属于本集实际上传的原图')
        chars = (self._adopted_content(db, episode_id, 'characters') or {}).get('characters') or []
        if chars:
            known_roles = {str(c.get('id')).casefold() for c in chars if isinstance(c, dict) and c.get('id')}
            for item in assets:
                role_id = item.get('roleId')
                if isinstance(role_id, str) and role_id.strip():
                    if (role_id.strip().casefold() not in known_roles
                            and not self._resolve_fixed_role_id(db, episode_id, role_id)):
                        errors.append(f"{item['id']} 的角色编号 {role_id} 不在本集角色表或项目固定角色清单中")
        return errors

    def _sync_asset_needs(self, db, episode_id, version_id, previous_id=None):
        version = row(db, "SELECT content FROM version WHERE id=?", version_id)
        assets = json.loads(version["content"])["assets"]
        previous = {}
        if previous_id:
            old_version = row(db,"SELECT content FROM version WHERE id=?",previous_id)
            previous = {a['id']:a for a in json.loads(old_version['content'])['assets']}
        reuse = self._asset_library_sources(db, episode_id, assets)
        sources, _ = reuse
        errors = self._asset_design_errors(db,episode_id,assets,reuse=reuse)
        if errors:
            raise Rejected("；".join(errors))
        existing = {r["need_key"]:r for r in db.execute("SELECT * FROM asset_need WHERE episode_id=?", (episode_id,))}
        now = self.clock()
        for position, item in enumerate(assets):
            key = item["id"]
            old = existing.pop(key, None)
            if old and not old['removed'] and previous.get(key) == item:
                if old['sort'] != position:
                    db.execute('UPDATE asset_need SET sort=? WHERE id=?',(position,old['id']))
                continue
            prompt = item.get("imagePrompt") or ""
            from .productoriginals import original_item
            direct_original = key in sources or (original_item(item) and item['kind'] in ('prop','product'))
            title = item.get("title") or item.get("name") or key
            source = sources.get(key)
            kind = 'costume' if source and source['category']=='costume' else item['kind']
            fields = (kind, item.get("roleId"), item.get("stateId"), dumps(item.get("sceneIds", [])),
                      title, item["description"], dumps(item.get("dependsOn", [])), version_id, position)
            if old:
                custom = old["image_prompt"] != old["source_prompt"]
                changed = custom and (old["prompt_changed"] or prompt != old["source_prompt"])
                db.execute("""UPDATE asset_need SET kind=?,role_id=?,state_id=?,scene_ids=?,title=?,description=?,
                    depends_on=?,source_version_id=?,sort=?,source_prompt=?,image_prompt=?,prompt_changed=?,
                    removed=0,revision=revision+1,updated_at=? WHERE id=?""",
                    (*fields, prompt, old["image_prompt"] if custom else prompt, bool(changed), now, old["id"]))
                if source and old['source_version_id'] != version_id and CATEGORIES.get(kind) != 'identity':
                    prior_sources, _ = self._asset_library_sources(db, episode_id, [previous[key]] if key in previous else [])
                    prior = prior_sources.get(key)
                    if not prior or prior['id'] != source['id']:
                        db.execute("""UPDATE asset_need SET decision='pending',adopted_version_id=NULL,adopted_by=NULL,
                            base_version_id=NULL,generation_requested=0 WHERE id=?""",(old['id'],))
                continue
            fixed = None
            if CATEGORIES.get(item["kind"]) == "identity" and item.get("stateId") in (None, "", "default", "base"):
                resolved_role = self._resolve_fixed_role_id(db, episode_id, item.get("roleId"))
                role_keys = [r for r in dict.fromkeys((item.get("roleId"), resolved_role)) if r]
                if role_keys:
                    marks = ",".join("?" for _ in role_keys)
                    fixed = db.execute(
                        f"""SELECT f.asset_version_id,v.asset_id FROM episode_role_baseline f
                        JOIN asset_version v ON v.id=f.asset_version_id WHERE f.episode_id=? AND f.role IN ({marks})""",
                        (episode_id, *role_keys),
                    ).fetchone()
                # 实测 122：项目已登记该角色固定身份图时，建表即采用登记原图，不让导演再选图。
                try:
                    if fixed is None and (resolved_role or item.get("roleId")):
                        self._use_fixed_role_db(db, episode_id, resolved_role or item["roleId"])
                except Rejected:
                    pass
                if fixed is None and role_keys:
                    marks = ",".join("?" for _ in role_keys)
                    fixed = db.execute(
                        f"""SELECT f.asset_version_id,v.asset_id FROM fixed_role_asset f
                        JOIN asset_version v ON v.id=f.asset_version_id WHERE f.episode_id=? AND f.role IN ({marks}) ORDER BY f.rowid DESC LIMIT 1""",
                        (episode_id, *role_keys),
                    ).fetchone()
            db.execute("""INSERT INTO asset_need(id,episode_id,need_key,kind,role_id,state_id,scene_ids,title,description,
                depends_on,source_version_id,sort,source_prompt,image_prompt,decision,adopted_version_id,asset_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (new_id(), episode_id, key, *fields, prompt, prompt, "reuse" if fixed else "generate" if prompt.strip() and not direct_original else "pending",
                 fixed["asset_version_id"] if fixed else None, fixed["asset_id"] if fixed else None, now, now))
            if not fixed and prompt.strip() and not direct_original:
                db.execute("UPDATE asset_need SET generation_requested=1 WHERE episode_id=? AND need_key=?", (episode_id, key))
        for old in existing.values():
            if not old["removed"]:
                db.execute("UPDATE asset_need SET removed=1,revision=revision+1,updated_at=? WHERE id=?", (now, old["id"]))

    def initialize_asset_worksheet(self, episode_id, version_id, command_id):
        with transaction(self.db_path) as db:
            def run():
                self._require_stress_clearance(db,episode_id)
                adopted = row(db, "SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='asset_design'", episode_id)
                if not version_id or adopted["adopted_version_id"] != version_id:
                    raise Conflict("素材清单采用版已变化")
                if not db.execute("SELECT 1 FROM asset_need WHERE episode_id=?", (episode_id,)).fetchone():
                    self._sync_asset_needs(db, episode_id, version_id)
                return dict(versionId=version_id)
            return self._command(db, command_id, "initialize_asset_worksheet", [episode_id,version_id], run)

    def asset_worksheet(self, episode_id):
        with connect(self.db_path) as db:
            db.execute("BEGIN")
            self._episode_in(db, episode_id)
            art = db.execute("SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='asset_design'", (episode_id,)).fetchone()
            rows = []
            for entry in db.execute("SELECT * FROM asset_need WHERE episode_id=? AND removed=0 ORDER BY sort", (episode_id,)):
                item = dict(entry)
                for key in ("depends_on", "scene_ids"):
                    item[key] = json.loads(item[key])
                item["candidates"] = [r[0] for r in db.execute("SELECT version_id FROM asset_need_candidate WHERE need_id=? ORDER BY rowid", (entry["id"],))]
                item["request"] = self._open_need_request(db, entry["id"])
                from .productoriginals import requires_original
                item['requires_original'] = requires_original(db, episode_id, item)
                rows.append(item)
            indexed = {r["need_key"]:r for r in rows}
            for item in rows:
                item["missing"] = [key for key in item["depends_on"] if not indexed.get(key, {}).get("adopted_version_id")]
            return dict(versionId=art[0] if art else None, rows=rows,
                        complete=bool(rows) and all(r["adopted_version_id"] or r["decision"]=="text_only" for r in rows))

    def _open_need_request(self, db, need_id):
        current = db.execute("""SELECT b.id AS batchId,b.state AS batchState,r.state FROM asset_need_request n
            JOIN image_request r ON r.id=n.request_id JOIN image_batch b ON b.id=r.batch_id
            WHERE n.need_id=? AND b.state!='cancelled' AND r.state IN ('pending','submitted','unknown')
            AND NOT EXISTS (SELECT 1 FROM image_request replacement WHERE replacement.replaces_id=r.id)
            ORDER BY r.rowid DESC LIMIT 1""", (need_id,)).fetchone()
        return dict(current) if current else None

    def _land_asset_need(self, db, eid, key, result):
        need = row(db, "SELECT id FROM asset_need WHERE episode_id=? AND need_key=?", eid, key)
        db.execute("INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)", (need["id"], result["versionId"]))
        db.execute("""UPDATE asset_need SET asset_id=?,generation_requested=0,revision=revision+1,updated_at=? WHERE id=?
                      AND decision!='reuse' AND adopted_version_id IS NULL""",
                   (result["assetId"], self.clock(), need["id"]))

    def set_asset_need(self, episode_id, need_key, revision, action, command_id, prompt=None, reason="", entry_id=None, version_id=None, product_code=None, continuous_id=None):
        with transaction(self.db_path) as db:
            def apply():
                self._worksheet_active(db,episode_id,continuous_id)
                self._require_stress_clearance(db,episode_id)
                need = row(db, "SELECT * FROM asset_need WHERE episode_id=? AND need_key=? AND removed=0", episode_id, need_key)
                if need["revision"] != revision or (self._open_need_request(db, need["id"]) and action not in ("edit_prompt","use_source","keep_prompt","reuse")):
                    raise Conflict("此项已更新或有进行中的请求，请刷新核对")
                changes = {}
                if action == 'generate':
                    from .productoriginals import check_generation
                    check_generation(db, episode_id, need)
                if action in ("edit_prompt", "use_source", "keep_prompt"):
                    value = need["source_prompt"] if action=="use_source" else need["image_prompt"] if action=="keep_prompt" else prompt
                    if not isinstance(value, str):
                        raise Rejected("提示词须为文字")
                    changes.update(image_prompt=value, prompt_changed=0)
                elif action == "text_only":
                    if not isinstance(reason, str) or not reason.strip():
                        reason_value = "导演选择只用文字"
                    else:
                        reason_value = reason.strip()
                    dependents = [r["title"] for r in db.execute("SELECT title,depends_on,decision FROM asset_need WHERE episode_id=? AND removed=0",(episode_id,))
                                  if r["decision"]!="text_only" and need_key in json.loads(r["depends_on"])]
                    if dependents:
                        raise Rejected("以下条目需要这张参考图，请先调整依赖："+"、".join(dependents))
                    changes.update(decision=action, decision_reason=reason_value, adopted_version_id=None, base_version_id=None,generation_requested=0)
                elif action in ("reuse","generate"):
                    base = None
                    if product_code is not None:
                        if action != "reuse" or need["kind"] not in ("prop", "product"):
                            raise Rejected("商品主图可直接用于道具或商品条目")
                        base = self._register_product_reference(db, episode_id, product_code)["versionId"]
                    elif entry_id:
                        source = row(db, "SELECT asset_version_id FROM library_entry WHERE id=?", entry_id)
                        image = self.asset_version(source["asset_version_id"], db)
                        expected = CATEGORIES.get(need["kind"], need["kind"])
                        if image["category"] != expected:
                            raise Rejected("素材类别与本项不一致，请选择同类素材或出新图")
                        if expected == "identity" and (not need["role_id"] or need["role_id"] not in image["roles"]):
                            raise Rejected("身份图的角色编号与本项不一致，请出新图")
                        copied = self._copy_library_image(db, entry_id, episode_id)
                        base = copied["versionId"]
                    elif version_id:
                        candidate = db.execute("SELECT version_id FROM asset_need_candidate WHERE need_id=? AND version_id=?",
                                               (need['id'],version_id)).fetchone()
                        baseline=db.execute('SELECT asset_version_id FROM episode_role_baseline WHERE episode_id=? AND role=?',
                                            (episode_id,need['role_id'])).fetchone() if CATEGORIES.get(need['kind'])=='identity' else None
                        if not candidate and not (baseline and baseline[0]==version_id):
                            raise Rejected('这张图不是本项候选或已登记身份基准')
                        base=version_id
                    if action=="reuse" and not base:
                        raise Rejected("请先选择复用图片")
                    if action=="reuse":
                        from .productoriginals import check_baseline
                        check_baseline(db, episode_id, need, base)
                        v = self._episode_image(db, episode_id, base)
                        self._adopt_episode_image(db, episode_id, base, v, self._image_references(db,v))
                        db.execute("INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)", (need["id"],base))
                        changes["asset_id"] = v["asset_id"]
                    changes.update(decision=action,decision_reason=reason,adopted_version_id=base if action=="reuse" else None,
                                   base_version_id=base if action=="generate" else None,generation_requested=int(action=="generate"))
                    if prompt is not None:
                        if not isinstance(prompt,str) or not prompt.strip():
                            raise Rejected("请填写出图提示词")
                        changes.update(image_prompt=prompt,prompt_changed=0)
                else:
                    raise Rejected("未知的备图操作")
                if 'adopted_version_id' in changes:
                    changes['adopted_by'] = ('workbench' if continuous_id else 'director') if changes['adopted_version_id'] else None
                assignments = ",".join(k+"=?" for k in changes)
                db.execute(f"UPDATE asset_need SET {assignments},revision=revision+1,updated_at=? WHERE id=?",
                           (*changes.values(),self.clock(),need["id"]))
                if action == 'generate' and not continuous_id:
                    return dict(needKey=need_key, directorImageRound=need["id"],
                                afterBatch=db.execute("SELECT coalesce(max(rowid),0) FROM image_batch").fetchone()[0])
                return dict(needKey=need_key)
            result = self._command(db, command_id, "set_asset_need", [episode_id,need_key,revision,action,prompt,reason,entry_id,version_id] + ([product_code] if product_code is not None else []), apply)
        if not continuous_id and action == 'reuse':
            from .assetnoteexpert import verify_manual
            warnings = verify_manual(self, episode_id, [need_key])
            if warnings:
                return dict(result, noteWarnings=warnings)
        return result

    def prepare_asset_batch(self, episode_id, needs, provider, size, command_id, model=None, quality=None,
                            budget_cents=None, *, prompt_proofs=None, markup_regions=None):
        with transaction(self.db_path) as db:
            def prepare():
                self._require_stress_clearance(db,episode_id)
                if not isinstance(needs,dict) or not needs:
                    raise Rejected("请勾选待出图条目")
                rows = {r["need_key"]:r for r in db.execute("SELECT * FROM asset_need WHERE episode_id=? AND removed=0", (episode_id,))}
                items = []
                for key, revision in needs.items():
                    r = rows.get(key)
                    if not r or r["revision"] != revision or r["decision"]!="generate" or not r["generation_requested"]:
                        raise Conflict("请刷新后重新核对待出图条目：" + key)
                    from .productoriginals import check_generation
                    check_generation(db, episode_id, r)
                    if self._open_need_request(db,r["id"]):
                        raise Conflict(r["title"]+" 有进行中或待核对请求")
                    deps = [rows.get(d) for d in json.loads(r["depends_on"])]
                    if any(not dep or not dep["adopted_version_id"] for dep in deps):
                        raise Rejected(r["title"]+" 的依赖图尚未采用")
                    deps.sort(key=lambda d: {"identity":0,"scene":1}.get(CATEGORIES.get(d["kind"]),2))
                    inputs = list(dict.fromkeys([v for v in [r["base_version_id"],*(dep["adopted_version_id"] for dep in deps)] if v]))
                    # Attach all registered angles (primary + extraVersionIds) for any product-baseline dependency.
                    for dep in deps:
                        if dep and dep["adopted_version_id"]:
                            for pvid in self._product_baseline_version_ids(db, episode_id, code=dep["need_key"], primary_vid=dep["adopted_version_id"]):
                                if pvid not in inputs:
                                    inputs.append(pvid)
                    design=json.loads(row(db,'SELECT content FROM version WHERE id=?',r['source_version_id'])['content'])
                    product=next((asset_product_code(item) for item in design['assets'] if item['id']==key),None)
                    if product:
                        if product not in self._kickoff(db,episode_id)['spec'].get('productDrawingReferences',[]):
                            raise Rejected('目录商品请复用主图；本集未授权该商品派生绘制')
                        pvids = self._product_baseline_version_ids(db, episode_id, code=product)
                        if not pvids:raise Rejected('请先登记本条目的商品主图')
                        for pvid in pvids:
                            if pvid not in inputs:inputs.append(pvid)
                    else:
                        # Also attach any uploaded product baseline directly registered under this need_key.
                        for pvid in self._product_baseline_version_ids(db, episode_id, code=key):
                            if pvid not in inputs:
                                inputs.append(pvid)
                    target = dict(name=r["title"], category=CATEGORIES.get(r["kind"],"reference"), needKey=key,
                                  roles=[r["role_id"]] if r["role_id"] else [])
                    items.append(dict(prompt=r["image_prompt"], inputs=inputs, target=target, needRevision=revision,
                                      needVersion=r["source_version_id"],segments=[]))
                options = dict(provider=provider, model=model, size=size, quality=quality)
                if provider is None:
                    selected = self.episode_image_channel(episode_id)
                    options = self._image_options(episode_id, dict(selected, size=size, quality=quality))
                operation = "generate"
                if markup_regions is not None:
                    if len(items) != 1 or not rows[items[0]["target"]["needKey"]]["base_version_id"]:
                        raise Rejected("局部标注须对应一张已选底图")
                    items[0]["markupRegions"] = markup_regions
                    operation = "edit"
                result = self._create_image_batch(db, episode_id, operation=operation, items=items,
                                                  budget_cents=budget_cents, command_id=None, follow_episode_channel=provider is None,
                                                  prompt_proofs=prompt_proofs, **options)
                for request in db.execute("SELECT id,ordinal FROM image_request WHERE batch_id=?", (result["batchId"],)):
                    need = rows[items[request["ordinal"]-1]["target"]["needKey"]]
                    db.execute("INSERT INTO asset_need_request VALUES(?,?)", (request["id"],need["id"]))
                return result
            payload = [episode_id, needs, provider, size, model, quality, budget_cents]
            if prompt_proofs is not None:
                payload.append(prompt_proofs)
            if markup_regions is not None:
                payload.append(dict(markupRegions=markup_regions))
            return self._command(db, command_id, "prepare_asset_batch", payload, prepare)

    def adopt_asset_needs(self, episode_id, selections, command_id, bulk=False, continuous_id=None):
        with transaction(self.db_path) as db:
            def apply():
                self._worksheet_active(db,episode_id,continuous_id)
                self._require_stress_clearance(db,episode_id)
                if not isinstance(selections,dict) or not selections:
                    raise Rejected("请选择要采用的候选图")
                for key, choice in selections.items():
                    need = row(db,"SELECT * FROM asset_need WHERE episode_id=? AND need_key=? AND removed=0",episode_id,key)
                    if (bulk or len(selections)>1) and CATEGORIES.get(need["kind"])=="identity":
                        raise Rejected("身份图须逐张采用")
                    if need["revision"] != choice["revision"] or self._open_need_request(db,need["id"]):
                        raise Conflict("条目已更新，请重新核对")
                    vid = choice["versionId"]
                    from .productoriginals import check_baseline
                    check_baseline(db, episode_id, need, vid)
                    row(db,"SELECT 1 FROM asset_need_candidate WHERE need_id=? AND version_id=?",need["id"],vid,missing="候选图不属于本项")
                    v = self._episode_image(db,episode_id,vid)
                    if v["category"] != CATEGORIES.get(need["kind"], need["kind"]):
                        raise Rejected("候选图类别与本项不一致，请重新生图")
                    self._adopt_episode_image(db,episode_id,vid,v,self._image_references(db,v))
                    db.execute("""UPDATE asset_need SET adopted_version_id=?,adopted_by=?,asset_id=?,generation_requested=0,base_version_id=NULL,
                        revision=revision+1,updated_at=? WHERE id=?""",(vid,"workbench" if continuous_id else "director",v["asset_id"],self.clock(),need["id"]))
                return dict(adopted=list(selections))
            result = self._command(db,command_id,"adopt_asset_needs",[episode_id,selections,bulk],apply)
        if not continuous_id:
            from .assetnoteexpert import verify_manual
            warnings = verify_manual(self, episode_id, selections)
            if warnings:
                return dict(result, noteWarnings=warnings)
        return result
