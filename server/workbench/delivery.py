"""Publish pack, image-text delivery (staging dir → verify → rename) and the local H3 packager handoff."""
import ast
import importlib.util
import json
import os
import subprocess
from pathlib import Path
import re
import hashlib
import tempfile
import zipfile

from . import videogroups, finecut, h3export, readable, shotrefs, imagechoices, referenceops, publishing, stages, timeline, rhythm, deliverypage, promptreceipt, acting
from .db import connect, dumps, new_id, transaction
from .methodpack import load_config
from .images import image_size
from .errors import NotFound, Rejected, loads, row
from .storage import canonical, sha256_bytes, write_atomic

DEFAULT_PACKAGER = Path(__file__).resolve().parents[2] / "resources/h3-packager/packager.py"
from .specs import RATIOS, validate_spec, frame_geometry, h3_preset_defaults
MAX_FILE = 30 * 1024 ** 2


def version_notice(item):
    # Historical adoption propagation only recorded a source version and target stage.
    stage, sep, version = (item["source_ref"] or "").partition(":")
    return (item["kind"] == "workflow_change" and item["target_ref"].startswith("workflow:")
            and stage in stages.WRITABLE and bool(sep and version))


def package_references(db, eid, adopted, rules, plan, prompts):
    by_id = {r['versionId']:r for r in rules}
    for row in db.execute('SELECT * FROM delivery_reference WHERE episode_id=? AND plan_version=? AND prompt_version=? ORDER BY rowid',
                          (eid, adopted['plan'], adopted['prompts'])):
        rule = by_id.get(row['asset_version'])
        entry = prompts.get('segments', {}).get(row['segment'])
        if not rule or dumps(rule) != row['requirement'] or not entry:
            continue
        refs = entry['refs']
        if any(r['assetVersionId'] == row['asset_version'] for r in refs):
            continue
        ref = dict(kind='image', assetVersionId=rule['versionId'], role=rule.get('reason') or rule['name'])
        targets = [sh['id'] for sh in plan['shots'] if sh['segment']==row['segment'] and sh['id'] in rule['shotIds']]
        if targets:
            ref['shots'] = targets
        refs.append(ref)
        ref['label'] = stages.expected_labels(refs)[-1]


def package_geometry(root, manifest, files):
    def read_asset(asset):
        name = asset["path"]
        if name not in files or files[name] != asset["sha256"]:
            raise ValueError("九宫格原图与交付文件清单不符")
        return (root / name).read_bytes()
    return frame_geometry(manifest, read_asset)


def verify_sound_fields(root, episode, files):
    for seg in episode["segments"]:
        if seg.get("prompt_format") != "readable_v3":
            if episode.get("h3_rules") == "v1":
                raise ValueError(f"{seg['id']}：h3_rules 要求 readable_v3")
            continue
        if seg["prompt"] not in files:
            raise ValueError(f"{seg['id']}：分段 TXT 未登记")
        readable.check_h3_sound(seg, (root / seg["prompt"]).read_text())
        settings = seg.get("generation_settings") or {}
        readable.check_audio_switch(seg["id"], settings.get("audio", True), seg.get("full_silence"),
                                    seg.get("native_bgm") == "generate")


def fmt(ms):
    return f"{ms // 60000:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


class DeliveryMixin:
    def _mark_deliveries_stale(self, db, episode_id, reason, *, stage=None, adopted=None, reviewed=None, segment=None):
        for d in db.execute("SELECT * FROM delivery WHERE episode_id=? AND state='deliverable'", (episode_id,)).fetchall():
            versions = json.loads(d["versions"])
            if stage and (stage not in versions or versions[stage] == adopted):
                continue
            if reviewed and (versions.get("prompts") != reviewed or segment not in json.loads(d["segments"])):
                continue
            db.execute("UPDATE delivery SET state='needs_recheck' WHERE id=?", (d["id"],))
            db.execute('UPDATE episode_completion SET completed_at=NULL WHERE episode_id=?',(episode_id,))
            db.execute("UPDATE episode SET state='in_production' WHERE id=? AND state='delivered'",(episode_id,))
            db.execute("INSERT INTO ledger VALUES(?,?,?,?,?,?,?,?,?)",
                       (new_id(), self._episode_in(db, episode_id)["project_id"], episode_id, d["id"],
                        "needs_recheck", reason, "", d["id"], self.clock()))

    def _require_current_delivery(self, db, delivery_id):
        if db.execute("SELECT 1 FROM storage_removed WHERE kind='delivery' AND owner=? AND removed_at>0 LIMIT 1", (delivery_id,)).fetchone():
            raise Rejected("这份中间交付文件已清理，请选择最终交付版本")
        if row(db, "SELECT state FROM delivery WHERE id=?", delivery_id)["state"] == "needs_recheck":
            raise Rejected("这份交付之后有上游改动或新的审查意见，请重新核验后再出包")

    def script_plan_budget(self, episode_id, script_version, plan_version):
        with connect(self.db_path) as db:
            def content(stage, vid):
                item = row(db, "SELECT v.content FROM version v JOIN artifact a ON a.id=v.artifact_id "
                               "WHERE a.episode_id=? AND a.stage=? AND v.id=?", episode_id, stage, vid)
                return json.loads(item["content"])
            script = content("script", script_version)
            plan = content("plan", plan_version)
        return timeline.script_budget(script, plan, timeline.layout(plan)["segments"])

    # ============================================================ publish settings / pack
    def publish_settings(self, project_id):
        return self._effective_publish_settings(project_id, self.get_setting(f"publish:{project_id}"))

    def _effective_publish_settings(self, project_id, custom, *, legacy=False):
        with connect(self.db_path) as db:
            project = row(db, "SELECT config_id,production FROM project WHERE id=?", project_id)
        profile = load_config(project["config_id"]).get("production", {})
        prod = {**profile, **json.loads(project["production"])}
        default_format = prod.get("publishCopyFormat")
        if default_format is None and project["config_id"] == "puggy":
            default_format = profile.get("publishCopyFormat")
        if custom is not None and not isinstance(custom, dict):
            raise Rejected("发布设置须为对象")
        defaults = prod.get("publishDefaults")
        # Existing PUGGY projects may have frozen the earlier 8–12 default in their project profile.
        current_defaults = profile.get("publishDefaults", {})
        if (current_defaults.get("tag_policy") and defaults and "tag_policy" not in defaults
                and defaults.get("target_extra_tags") == 8 and defaults.get("max_extra_tags") == 12):
            defaults = {**defaults, "tag_policy": current_defaults["tag_policy"], "max_extra_tags": current_defaults["max_extra_tags"]}

        source = prod.get("publishSettings")
        legacy_source = prod.get("legacyPublishSettings")
        if legacy and legacy_source:
            source = source or legacy_source
        elif source == legacy_source:
            source = None
        if source and prod.get("assetRoot"):
            path = Path(prod["assetRoot"]) / source
            if path.is_file():
                defaults = json.loads(path.read_text())
        if defaults is None and custom is None:
            return publishing.settings(None)
        effective = {"copy_format": default_format, **(defaults or {}), **(custom or {})}
        if effective.get("tag_policy") == "platform_v1":
            old_target = effective.pop("target_extra_tags", None)
            if current_defaults.get("tag_policy") and old_target == 8 and effective.get("max_extra_tags") == 12:
                effective["max_extra_tags"] = current_defaults["max_extra_tags"]
        return publishing.settings(effective)

    def _import_publish_settings(self, project_id, data):
        # A pre-change package identifies its layout by its separate Suno Title block.
        legacy = re.search(rb"(?m)^#{2,3} Title[ \t]*\r?$", data) is not None
        return self._effective_publish_settings(project_id, self.get_setting(f"publish:{project_id}"), legacy=legacy)

    def set_publish_settings(self, project_id, settings):
        effective = self._effective_publish_settings(project_id, settings)
        self.put_setting(f"publish:{project_id}", effective)

    def import_publish_pack(self, project_id, name, data, source="upload"):
        cfg = self._import_publish_settings(project_id, data)
        if cfg.get("copy_format") != "instrumental_v1":
            raise Rejected("项目未配置配乐发布包检查")
        diagnostic = None
        try:
            publishing.check_copy_pack(data.decode("utf-8"), cfg)
        except (Rejected, UnicodeDecodeError) as exc:
            diagnostic = str(exc)
        digest = self.store.put_blob(data)
        iid = new_id()
        with transaction(self.db_path) as db:
            db.execute("INSERT INTO historical_check VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (iid, project_id, "publish_pack", Path(name).name, source, digest, dumps(cfg),
                        int(diagnostic is None), diagnostic, self.clock()))
        return dict(importId=iid, sha256=digest, parseStatus="parsed" if diagnostic is None else "failed", diagnostic=diagnostic)

    def _publish_basis(self, db, episode_id):
        versions = {r["stage"]:r["adopted_version_id"] for r in db.execute(
            "SELECT stage,adopted_version_id FROM artifact WHERE episode_id=? AND stage IN ('story','plan','prompts')",
            (episode_id,))}
        story = self._adopted_content(db, episode_id, "story") or {}
        plan = self._adopted_plan(db, episode_id) or {}
        prompts = self._adopted_content(db, episode_id, "prompts") or {}
        k_row = db.execute("SELECT spec FROM kickoff WHERE episode_id=?", (episode_id,)).fetchone()
        spec = json.loads(k_row["spec"]) if k_row and k_row["spec"] else {}
        aspect_ratio = spec.get("aspectRatio") or "9:16"
        shots = {s["id"]:s for s in plan.get("shots", [])}
        rows = []
        grouped=videogroups.read(db,episode_id,plan)
        windows={part["segment"]:(gid,part) for gid,parts in grouped.get("generationMap",{}).items() for part in parts}
        for seg in timeline.layout(plan)["segments"]:
            gid,part=windows.get(seg["id"],(seg["id"],None))
            sound = prompts.get("segments", {}).get(gid, {}).get("sound") or {}
            rows.append(dict(segment=seg["id"], at=fmt(seg["start_ms"])+"–"+fmt(seg["end_ms"]),
                             nativeBgm=bool(sound.get("bgm")), silent=bool(sound.get("silent")),
                             actions=[dict(shot=s, action=shots[s].get("action","")) for s in seg["shots"]]))
            if part:
                rows[-1].update(generation=gid,sourceWindow=part)
        return dict(versions=versions, aspectRatio=aspect_ratio, synopsis=story.get("synopsis",""), segments=rows)

    def compose_publish(self, episode_id, version_id=None, *, package_basis=None):
        with connect(self.db_path) as db:
            ep = row(db, "SELECT * FROM episode WHERE id=?", episode_id)
            art = row(db, "SELECT id,adopted_version_id FROM artifact WHERE episode_id=? AND stage='publish'", episode_id)
            vid = version_id or art["adopted_version_id"]
            if not vid:
                raise Rejected("发布包尚未采用")
            content = json.loads(self._version_of(db, vid, art["id"])["content"])
            snapshot = db.execute("SELECT settings FROM version_publish_config WHERE version_id=?", (vid,)).fetchone()
            cfg = json.loads(snapshot[0]) if snapshot else self.publish_settings(ep["project_id"])
            frozen = db.execute("SELECT basis FROM version_publish_basis WHERE version_id=?", (vid,)).fetchone()
            basis = json.loads(frozen[0]) if frozen else self._publish_basis(db, episode_id)
            k_row = db.execute("SELECT spec FROM kickoff WHERE episode_id=?", (episode_id,)).fetchone()
            ep_spec = json.loads(k_row["spec"]) if k_row and k_row["spec"] else {}
        if package_basis and frozen:
            content=dict(content,cues=publishing.package_cues(content.get('cues') or [],basis,package_basis))
            basis=package_basis
        aspect_ratio = (basis or {}).get("aspectRatio") or ep_spec.get("aspectRatio") or "9:16"
        return self._compose_publish_content(content, cfg, basis, bool(frozen), aspect_ratio=aspect_ratio)

    def _compose_publish_content(self, content, cfg, basis, frozen, *, aspect_ratio=None):
        aspect = str(aspect_ratio or (basis or {}).get("aspectRatio") or "9:16").strip() or "9:16"
        chapters = publishing.chapters_from_basis(basis)
        # The independent score is a publication choice, never inferred from a clip's audio.
        music = content.get("music") or "enabled"
        raw_platforms = content.get("platforms")
        has_four_platforms = isinstance(raw_platforms, dict) and bool(raw_platforms)
        if has_four_platforms:
            unified_platforms = publishing.normalize_four_platform_copy(
                raw_platforms,
                aspect_ratio=aspect,
                chapters=chapters,
                cfg=cfg,
                fallback_title=str(content.get("title") or ""),
                segments=basis.get("segments") if frozen else None,
            )
            yt = unified_platforms["youtube"]
            fb = unified_platforms["facebook"]
            title = yt["title"]
            body_joined = fb["description"] or publishing._clean_description(yt["description"])
            tags = [t.strip() for t in yt["tags"].split(",") if t.strip()]
            strict = cfg.get("copy_format") == "instrumental_v1"
            suno_fields = {}
            for key, _lbl in publishing.MUSIC_FIELDS:
                val = content.get(key)
                if isinstance(val, str) and val.strip():
                    suno_fields[key] = val.strip()
            if strict:
                publishing.check_score(suno_fields)
            cues = publishing.cue_rows(content.get("cues") or [], music, basis.get("segments", []), strict, frozen=bool(frozen))
            fields = dict(title=title, body=body_joined, tags=yt["tags"], **suno_fields)
            labels = dict(publishing.CORE, **{k: v for k, v in publishing.MUSIC_FIELDS})
            unified_md = publishing.format_unified_platforms_markdown(unified_platforms)
            prefix = cfg.get("title_prefix", "")
            english_title = title[len(prefix):] if prefix and title.startswith(prefix) else title
            platforms = {
                pname: {
                    **pdata,
                    "tagList": pdata["tags"],
                    "pureDescription": pdata["description"],
                    **({"caption": pdata["description"]} if pname == "instagram" else {}),
                }
                for pname, pdata in unified_platforms.items()
            }
            return dict(
                fields=fields,
                copyText=unified_md,
                fieldLabels=labels,
                settings=cfg,
                platforms=platforms,
                unifiedPlatforms=unified_platforms,
                unifiedPlatformsMarkdown=unified_md,
                isUnifiedFourPlatform=True,
                aspectRatio=aspect,
                hasYouTubeTimestamps=(aspect == "16:9"),
                music="备用" if music == "backup" else "启用",
                musicState=music,
                cueBasis=basis,
                basisFrozen=bool(frozen),
                cues=cues,
                englishTitle=english_title,
                website=cfg.get("website"),
            )
        if not all(isinstance(content.get(k), str) and content[k].strip() for k in ("title","body")):
            raise Rejected("发布标题与正文须有实际内容")
        prefix = cfg.get("title_prefix", "")
        title = content["title"] if content["title"].startswith(prefix) else prefix + content["title"]
        body_text = content["body"].strip()
        fixed_lines = cfg["body_fixed_lines"]
        if fixed_lines:
            body_text = body_text.splitlines()[0]
        emoji = cfg.get("hook_emoji")
        if emoji and not body_text.endswith(" " + emoji):
            body_text = body_text.removesuffix(emoji).rstrip() + " " + emoji
        body = [body_text, *fixed_lines]
        fixed = cfg.get("fixed_tags", [])
        tags = publishing.unique_tags([*fixed, *(content.get("tags") or [])])
        by_platform = cfg.get("tag_policy") == "platform_v1"
        if by_platform:
            tags = publishing.youtube_keywords(tags)
        elif len(tags) - len(publishing.unique_tags(fixed)) > cfg["max_extra_tags"]:
            raise Rejected(f"本集标签最多 {cfg['max_extra_tags']} 个")
        for ch in cfg.get("forbidden_chars", []):
            if ch in title or any(ch in b for b in [*body, *tags]):
                raise Rejected(f"发布文案含禁止字符 {ch}")
        if len(title) > cfg.get("title_max_chars", 100):
            raise Rejected("发布标题过长")
        hashtags = " ".join("#" + t for t in tags)
        fields = dict(title=title, body="\n".join(body), tags=hashtags, **publishing.field_values(content,cfg))
        strict = cfg.get("copy_format") == "instrumental_v1"
        if strict:
            fields["tags"] = ", ".join(tags)
        labels = dict(publishing.CORE, **{f["key"]:f["label"] for f in cfg["additional_fields"]})
        if by_platform:
            candidates = content.get("tags") or []
            public_limit = cfg["max_extra_tags"]
            facebook_source = fields.get("facebook_topics") or fields.get("public_topics", "")
            destinations = (
                ("public_topics", "YouTube 简介话题", fields.get("public_topics", ""), min(public_limit, 60)),
                ("facebook_topics", "Facebook 公开话题", facebook_source, public_limit),
                ("instagram_topics", "Instagram 公开话题", facebook_source, min(public_limit, 5)),
            )
            labels["tags"] = publishing.YOUTUBE_LABEL
            for key, label, source, limit in destinations:
                topics = publishing.public_topics(source, candidates, fixed, title, fields["body"], limit)
                fields[key] = " ".join("#" + t for t in topics)
                labels[key] = label
        copy_text = publishing.pack_markdown(fields, labels, cfg)
        problems = []
        try:
            checked = publishing.check_copy_pack(copy_text, cfg) if strict else None
        except Rejected as exc:
            problems.append(str(exc))
        try:
            cues = publishing.cue_rows(content.get("cues") or [], music, basis["segments"], strict, frozen=bool(frozen))
        except Rejected as exc:
            problems.append(str(exc))
        if problems:
            raise Rejected("；".join(problems))
        platform_description = "\n\n".join(s for s in (fields["body"], hashtags) if s)
        platforms = dict(youtube=dict(title=title, description=platform_description),
                         facebook=dict(title=title, description=platform_description),
                         instagram=dict(caption=checked["instagram_caption"] if checked else f"{title}\n{fields['body']}\n{hashtags}"))
        if by_platform:
            public_description = "\n\n".join(filter(None, [fields["body"], fields["public_topics"]]))
            facebook_description = "\n\n".join(filter(None, [fields["body"], fields["facebook_topics"]]))
            instagram_caption = "\n\n".join(filter(None, [title, fields["body"], fields["instagram_topics"]]))
            platforms = dict(youtube=dict(title=title, description=public_description, tags=tags),
                             facebook=dict(title=title, description=facebook_description),
                             instagram=dict(caption=instagram_caption))
        if cfg.get("platform") == "tiktok_shop":
            limit = cfg["max_extra_tags"] if cfg.get("tag_policy") == "tiktok_shop_v1" else None
            publishing.check_tiktok_copy(title, fields["body"], tags, limit)
            platforms = dict(tiktok=dict(title=title, description=platform_description))
        unified_platforms = publishing.build_unified_platforms(
            title,
            fields["body"],
            tags,
            extra_fields={
                "public_topics": fields.get("public_topics", ""),
                "facebook_topics": fields.get("facebook_topics", ""),
                "instagram_topics": fields.get("instagram_topics", ""),
                "tiktok_topics": fields.get("tiktok_topics", ""),
            },
            fixed_tags=fixed,
            cfg=cfg,
            aspect_ratio=aspect,
            chapters=chapters,
        )
        # Attach separated description/hashtags/tags directly on each platform entry for new videos
        for pname, pdata in unified_platforms.items():
            if pname in platforms:
                platforms[pname] = {**platforms[pname], "hashtags": pdata["hashtags"], "tagList": pdata["tags"], "pureDescription": pdata["description"]}
            else:
                platforms[pname] = pdata
        english_title = title[len(prefix):] if title.startswith(prefix) else title
        if strict and (not re.search("[A-Za-z]", english_title) or re.search("[\u3400-\u9fff]", english_title)):
            raise Rejected("本集须有英文视频标题")
        return dict(fields=fields, copyText=copy_text, fieldLabels=labels, settings=cfg, platforms=platforms,
                    unifiedPlatforms=unified_platforms,
                    unifiedPlatformsMarkdown=publishing.format_unified_platforms_markdown(unified_platforms),
                    isUnifiedFourPlatform=False,
                    aspectRatio=aspect,
                    hasYouTubeTimestamps=(aspect == "16:9"),
                    music="备用" if music == "backup" else "启用",
                    musicState=music, cueBasis=basis, basisFrozen=bool(frozen),
                    cues=cues, englishTitle=english_title, website=cfg.get("website"))

    # ============================================================ delivery checks
    def _role_receipts(self, db, episode_id):
        rows=db.execute("""SELECT a.stage,a.adopted_version_id AS version,
                (SELECT display_no FROM version v WHERE v.id=a.adopted_version_id) AS number,
                (SELECT r.id FROM review r WHERE r.version_id=a.adopted_version_id AND r.scope=''
                 AND r.pass=a.stage ORDER BY r.rowid DESC LIMIT 1) AS review,
                (SELECT reason FROM ai_decision d WHERE d.episode_id=a.episode_id AND d.ref=a.adopted_version_id
                 AND d.kind='expert_judgment' AND json_extract(d.detail,'$.recordKind') IS NULL AND d.reverted_at IS NULL ORDER BY d.rowid DESC LIMIT 1) AS ruling
            FROM artifact a WHERE a.episode_id=? AND a.stage IN ('story','script','stress','plan','prompts','publish')
            AND a.adopted_version_id IS NOT NULL ORDER BY a.rowid""",(episode_id,))
        from .revisionreview import acceptance
        receipts = []
        for rec in rows:
            item = dict(rec)
            from .effectiveversions import receipt as effective_receipt
            released = effective_receipt(db, rec['version'])
            if released:
                item['effectiveRelease'] = released
            if rec['stage']=='script' and not item.get('ruling'):
                confirmed=db.execute("""SELECT verify.value FROM repair_plan p,json_each(p.steps) writing,json_each(p.steps) verify
                    WHERE p.episode_id=? AND p.state='done' AND json_extract(writing.value,'$.versionId')=?
                    AND json_extract(writing.value,'$.action')='revise' AND json_extract(verify.value,'$.action')='verify'
                    AND json_extract(verify.value,'$.state')='done' ORDER BY p.created_at DESC LIMIT 1""",(episode_id,rec['version'])).fetchone()
                if confirmed:
                    item['reviewedIssues']=json.loads(confirmed[0]).get('findings',[])
                    if item['reviewedIssues']:item['ruling']='06 已逐项复核本次剧本修改'
            if rec['stage'] in ('story','script','plan'):
                receipt = acceptance(db, rec['version'])
                if receipt:
                    item['revisionAcceptance'] = receipt
            receipts.append(item)
        return receipts

    def delivery_checklist(self, episode_id, scope="full", segments=None):
        checked=set()
        evidence={}
        problems, _=self.delivery_problems(episode_id,scope,segments,False,_checked=checked,_evidence=evidence)
        for issue in problems:
            # The checklist displays the primary segment and file already. Keep this
            # summary out of the automated repair key used by continuous production.
            others = issue.get("locations", [])[1:]
            if others:
                issue["problem"] += "。同一文件还用于" + "、".join(
                    f"{loc['segment']} 的 {loc['file']}" for loc in others)
            if issue.get("pendingReference"):
                issue["problem"] += "。原文件可读后再核对必用图引用"
            if issue.get("windowProblems"):
                issue["problem"] = "同一切点：" + "；".join(issue["windowProblems"])
        groups=(("稿件与待复核的修改",{"story","characters","world","treatment","script","stress","asset_design","publish","recheck"}),
                ("分段、时长与角色",{"plan","spec","cast"}),
                ("提示词、参考文件与必用图",{"prompts","assets","space","review"}))
        rows=[]
        for title, stages in groups:
            issues=[p for p in problems if p['stage'] in stages]
            state='有问题' if issues else '已核验' if title in checked else '尚未核验'
            rows.append(dict(title=title,state=state))
        receipts=evidence.pop("receipts")
        return dict(groups=rows,problems=problems,roleReceipts=receipts,evidence=evidence,segments=evidence.get("segments", []),
                    includesPublish=scope=='full' and any(rec['stage']=='publish' for rec in receipts))

    def delivery_problems(self, episode_id, scope="full", segments=None, require_publish=True, *, _checked=None, _evidence=None, _sync_products=False):
        from .workflow import ORDER, OPTIONAL
        if scope not in ("full", "trial"):
            raise Rejected("scope须为full或trial")
        problems = []
        with connect(self.db_path) as db:
            db.execute("BEGIN")
            ep = row(db, "SELECT * FROM episode WHERE id=?", episode_id)
            adopted = {s: db.execute("SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage=?",
                                     (episode_id, s)).fetchone() for s in (*ORDER, "publish")}
            adopted = {k: (v[0] if v else None) for k, v in adopted.items()}
            workflow_documents = {stage: self._adopted_content(db, episode_id, stage)
                                  for stage, vid in adopted.items() if vid}
            skipped_stages = {r["stage"]: r["reason"] for r in db.execute(
                "SELECT stage,reason FROM optional_stage_choice WHERE episode_id=?", (episode_id,))}
            locked = self._kickoff(db, episode_id).get("sourceIntent") == "locked_screenplay"
            needed = tuple(s for s in ORDER if s not in OPTIONAL and (not locked or s not in ("story","characters","treatment"))) if scope == "full" else ("plan", "prompts")
            if scope == "full" and require_publish:
                needed = (*needed, "publish")
            for stage in needed:
                if not adopted[stage]:
                    problems.append(dict(stage=stage, segment=None, file=None, problem=f"{'发布文案' if stage == 'publish' else stage} 尚未采用"))
            if scope == "full":
                unconfirmed=db.execute("SELECT count(*) FROM production_supplement WHERE episode_id=? AND state='proposed'",(episode_id,)).fetchone()[0]
                if unconfirmed:
                    problems.append(dict(stage="space",segment=None,file=None,problem=f"有 {unconfirmed} 条制作补充未经导演确认"))
            if _evidence is not None:
                _evidence["receipts"] = self._role_receipts(db, episode_id)
            if not adopted["plan"]:
                return problems, None
            plan = self._adopted_content(db, episode_id, "plan")
            from .promptbindings import prompt_plan
            original=plan
            plan=prompt_plan(db,episode_id,plan)
            if self.adoption_gate(adopted['plan'],db).get('bindingPending'):
                problems.append(dict(stage='plan',kind='binding_acceptance',planVersionId=adopted['plan'],
                                     segment=None,file=None,problem='当前引用修订尚待专家局部验收'))
            story = self._adopted_content(db, episode_id, "story") or {}
            directions = finecut.directions(db, episode_id) if scope == "full" else None
            script = self._adopted_content(db, episode_id, "script") or {}
            cast = videogroups.matrix(plan,self._cast_matrix(db, episode_id))
            script=videogroups.script_view(script,plan)
            pr = self._adopted_content(db, episode_id, "prompts") or {}
            spec = json.loads(row(db, "SELECT spec FROM kickoff WHERE episode_id=?", episode_id)["spec"])
            required = imagechoices.requirements(db, episode_id,plan)
            from . import deliveryrepair
            deliveryrepair.apply_saved(db,episode_id,adopted,spec,plan,pr)
            package_references(db, episode_id, adopted, required, plan, pr)
            package_state=deliveryrepair.snapshot(db,episode_id,adopted,spec)
            cue_basis=self._publish_basis(db,episode_id) if scope=='full' and adopted['publish'] else None
            if cue_basis and not plan.get("generationMap"):
                for cue,seg in zip(cue_basis['segments'],timeline.layout(plan)['segments']):
                    cue['at']=fmt(seg['start_ms'])+'–'+fmt(seg['end_ms'])
            pending = [dict(r) for r in db.execute("SELECT * FROM impact WHERE episode_id=? AND state='pending'", (episode_id,))]
            for item in pending:
                if item['kind']=='local_revision':
                    owner,kind,key=item['target_ref'].split(':',2)
                    if scope=='full' or (kind=='segment' and key in (segments or [])):
                        problems.append(dict(stage=owner,kind='local_revision',localImpact=item['id'],
                                             segment=key if kind=='segment' else None,file=None,problem=item['reason']))
            if scope == "full":
                for item in pending:
                    if not version_notice(item) and item["kind"] in ("workflow_change","decision_change","supplement_change","palette_change"):
                        target_stage = item["target_ref"][9:] if str(item.get("target_ref") or "").startswith("workflow:") else None
                        problems.append(dict(stage="recheck", targetStage=target_stage, impactId=item["id"], segment=None, file=None, problem="待复核：" + item["reason"]))
        if _checked is not None:
            _checked.add("稿件与待复核的修改")
        lay = timeline.layout(plan)
        segs = [s for s in lay["segments"] if scope == "full" or s["id"] in (segments or [])]
        if _evidence is not None:
            _evidence.update(segments=[s["id"] for s in segs], durationMs=sum(s["duration_ms"] for s in segs),
                             shots=sum(len(s["shots"]) for s in segs))
        if scope == "trial" and (not segments or len(segs) != len(set(segments))):
            problems.append(dict(stage="plan", segment=None, file=None, problem="试验范围须选择存在的生成段"))
        try:
            maximum = validate_spec(spec)["segmentMaxSeconds"]
        except Rejected as exc:
            problems.append(dict(stage="spec", segment=None, file=None, problem=str(exc)))
            maximum = 15
        if scope == "full" and spec.get("targetDuration") == "over_60" and lay["total_ms"] <= 60000:
            problems.append(dict(stage="spec", kind="total_duration", segment=None, file=None, problem="本集目标时长要求严格超过 60 秒"))
        checked_sources={p["segment"] for s in segs for p in plan.get("generationMap",{}).get(s["id"],[])}
        if checked_sources:
            for source in timeline.layout(original)["segments"]:
                if source["id"] in checked_sources and source["duration_ms"]>maximum*1000:
                    problems.append(dict(stage="plan",kind="segment_duration",segment=source["id"],file=None,problem=f"原拍摄段超过本集设定的 {maximum} 秒上限"))
        maximum=spec.get("videoProfile",{}).get("maxSeconds",maximum)
        for seg in segs:
            if seg["duration_ms"] > maximum * 1000:
                problems.append(dict(stage="plan", kind="segment_duration",segment=seg["id"], file=None, problem=f"超过本集设定的 {maximum} 秒上限"))
        for p in timeline.check(original if plan.get("generationMap") else plan):
            if p["segment"] is None or p["segment"] in checked_sources or any(s["id"] == p["segment"] for s in segs):
                problems.append(dict(stage="plan", segment=p["segment"], file=None, problem=p["problem"]))
        try:
            baselines = self.project_role_assets(ep["project_id"])["roles"]
            by_role = {str(alias).casefold():r for r in baselines for alias in (r["id"],r.get("name")) if alias}
            if by_role:
                selected = {s["id"] for s in segs}
                for r in cast["rows"]:
                    if r["segment"] not in selected:
                        continue
                    for role, cell in r["cells"].items():
                        if cell["status"] == "ok" and role.casefold() in by_role and cell.get("assetVersionId"):
                            image = self.asset_version(cell["assetVersionId"])
                            if image["category"] == "identity" and image["sha256"] != by_role[role.casefold()]["sha256"]:
                                problems.append(dict(stage="cast", segment=r["segment"], file=image["name"], problem="固定角色不匹配现行角色基准"))
        except Rejected as exc:
            problems.append(dict(stage="cast", segment=None, file=None, problem=str(exc)))
        blocked = self.blocked_segments(episode_id)
        if _checked is not None:
            _checked.add("分段、时长与角色")
        if not adopted["prompts"]:
            return problems, None
        with connect(self.db_path) as db:
            scoped = {s["id"]:pr["segments"][s["id"]] for s in segs if s["id"] in pr.get("segments",{})}
            for error in self._prompt_reference_errors(db, episode_id, scoped):
                problems.append(dict(stage="prompts", segment=None, file=None, problem=error))
            grid_drifts = [
                d
                for d in referenceops.plan_reference_drifts(
                    db, episode_id, None, plan, check_grid_content=False,
                    segment_ids=None if scope == "full" else {s["id"] for s in segs}
                )
                if d.get("kind") == "grid_cell_binding"
            ]
        image_usage = {}
        decoded_images = {}
        # A missing original can have a different upload label in every segment.
        # Preserve the first repair address and keep every affected use on that finding.
        unavailable = {}

        def missing_file(vid, sid, label, message):
            if vid not in unavailable:
                unavailable[vid] = dict(stage="assets", segment=sid, file=label, problem=message,
                                        affectedSegments=[], locations=[])
                problems.append(unavailable[vid])
            issue = unavailable[vid]
            if sid not in issue["affectedSegments"]:
                issue["affectedSegments"].append(sid)
            issue["locations"].append(dict(segment=sid, file=label))

        order=[s['id'] for s in sorted(plan.get('segments',[]),key=lambda s:s['order'])]
        joints={'joint:'+a+'-'+b:[a,b] for a,b in zip(order,order[1:])}
        source_to_group={part["segment"]:gid for gid,parts in plan.get("generationMap",{}).items() for part in parts}
        if source_to_group:
            base_order=[s["id"] for s in timeline.layout(original)["segments"]]
            joints.update({"joint:"+a+"-"+b:list(dict.fromkeys([source_to_group[a],source_to_group[b]]))
                           for a,b in zip(base_order,base_order[1:])})
            blocked={gid:[reason for p in parts for reason in blocked.get(p["segment"],[])] for gid,parts in plan["generationMap"].items()}
        windows_by_segment = {}
        for shot in plan["shots"]:
            windows_by_segment.setdefault(shot["segment"], []).append(shot)
        for seg in segs:
            entry = (pr.get("segments") or {}).get(seg["id"])
            if not entry:
                problems.append(dict(stage="prompts", segment=seg["id"], file=None, problem="缺少提示词"))
                continue
            cut_findings = {}
            for p in stages.check_segment_prompt(seg["id"], entry, seg["duration_ms"], seg["strategy"], seg["shots"],
                                                 profile=plan.get("videoProfile"), windows=windows_by_segment.get(seg["id"], [])):
                cut = p.get("sharedCut")
                if cut in cut_findings:
                    cut_findings[cut]["windowProblems"].append(p["problem"])
                    continue
                issue = dict(stage="prompts", segment=seg["id"], file=f"prompts/{seg['id']}.txt", problem=p["problem"])
                if cut is not None:
                    issue["windowProblems"] = [p["problem"]]
                    cut_findings[cut] = issue
                problems.append(issue)
            profile=spec.get("videoProfile",{})
            totals={"audio":0,"video":0}
            refs = entry.get("refs") if isinstance(entry, dict) else None
            for ref in refs if isinstance(refs, list) else []:
                if not isinstance(ref, dict) or not isinstance(ref.get("assetVersionId"), str):
                    continue  # Already reported by the per-reference check above.
                vid = ref["assetVersionId"]
                if vid in unavailable:
                    missing_file(vid, seg["id"], ref.get("label"), unavailable[vid]["problem"])
                    continue
                try:
                    data = self.asset_bytes(vid)
                except (NotFound, OSError, ValueError) as exc:
                    missing_file(vid, seg["id"], ref.get("label"), f"素材缺失或指纹不符：{exc}")
                    continue
                try:
                    kind=ref.get("kind")
                    if kind in totals and profile:
                        asset=self.asset_version(ref["assetVersionId"])
                        if profile["format"]=="happywan":
                            from .falvideo import _duration
                            duration=_duration(asset,data)
                        else:
                            duration=h3export.media_duration(self.store.blob_path(asset["sha256"]),kind,asset["name"])
                        totals[kind]+=duration
                        limit=profile.get("max"+kind.title()+"Seconds",45 if profile["format"]=="happywan" else 15)
                        if totals[kind]>limit:
                            raise ValueError(f"同类参考累计 {totals[kind]:g} 秒，上限 {limit} 秒")
                    elif len(data) > MAX_FILE:
                        problems.append(dict(stage="assets", segment=seg["id"], file=ref["label"], problem="单素材超过 30 MiB"))
                    elif ref.get("kind") == "image":
                        if vid not in decoded_images:
                            decoded_images[vid] = image_size(data) is not None
                        if not decoded_images[vid]:
                            missing_file(vid, seg["id"], ref.get("label"), "采用的图片原文件无法完整解码")
                        else:
                            image_usage.setdefault(sha256_bytes(data), set()).add(seg["id"])
                except (NotFound, OSError, ValueError) as exc:
                    problems.append(dict(stage="assets", segment=seg["id"], file=ref.get("label"), problem=f"素材缺失或指纹不符：{exc}"))
            for reason in blocked.get(seg["id"], []):
                problems.append(dict(stage="space", segment=seg["id"], file=None, problem=reason))
            for imp in pending:
                t = imp["target_ref"]
                affected=joints.get(t,[])
                if t.startswith("prompts:") and t[8:] in source_to_group:affected=[source_to_group[t[8:]]]
                if t == f"prompts:{seg['id']}" or seg['id'] in affected:
                    problems.append(dict(stage="recheck", targetStage="prompts", impactId=imp["id"], segment=seg["id"], affectedSegments=affected or [seg['id']], file=None, problem=f"待复核：{imp['reason']}"))
        if spec.get("aspectRatio") not in RATIOS:
            problems.append(dict(stage="spec", segment=None, file=None, problem="画幅不在 H3 支持范围"))
        rhythm_result = None
        try:
            rhythm_result = rhythm.check(plan,pr.get("segments",{}),[s["id"] for s in segs])
        except (ValueError,TypeError,KeyError) as exc:
            problems.append(dict(stage="prompts",segment=None,file=None,problem=str(exc)))
        placements = self.product_placements(episode_id, use_adopted=True, sync_adopted=_sync_products)
        if scope == "full" and placements["verified"] < placements["minimum"]:
            reason = "、".join(dict.fromkeys(p["issue"] for p in placements["records"] if p["issue"]))
            problems.append(dict(stage="assets", kind="product_reference", segment=None, file=None,
                                 problem=f"商品入景覆盖 {placements['verified']}/{placements['minimum']}："
                                         + (reason or "对应镜头须绑定商品参考，并随该段交付")))
        frozen, choice_problems = imagechoices.check_scope(required, plan, scope, [s["id"] for s in segs], image_usage)
        for issue in choice_problems:
            source = unavailable.get(issue.get("versionId"))
            if source and issue.get("kind") == "required_reference" and set(issue["affectedSegments"]).issubset(source["affectedSegments"]):
                # The version is already referenced. Recheck the binding once the file
                # can be read, without issuing a second order to add that same reference.
                source["pendingReference"] = True
                continue
            if issue.get('kind') == 'binding_drift':
                issue['planVersionId'] = adopted['plan']
            problems.append(issue)
        for d in grid_drifts:
            problems.append(dict(stage="assets", kind="grid_binding_drift",
                                 affectedSegments=[d["segment"]] if d.get("segment") else [],
                                 segment=d.get("segment"), file=d.get("name"),
                                 planVersionId=adopted['plan'], versionId=d['versionId'], cell=d['cell'],
                                 bindingRevision=d['revision'], previousAction=d['oldAction'],
                                 shotIds=[d["shotId"]], problem=d["reason"]))
        for rule in frozen:
            if rule["sha256"] in image_usage or rule["versionId"] in unavailable:
                continue
            try:
                self.store.read_blob(rule["sha256"])
            except (ValueError, OSError):
                problems.append(dict(stage="assets", segment=None, file=rule["name"], problem="必用原版本不存在或原图指纹不符"))
        if _evidence is not None:
            _evidence.update(promptSegments=list(scoped), readableImages=sum(decoded_images.values()),
                             requiredImages=[dict(name=r["name"], used=r["usedHere"]) for r in frozen])
        if _checked is not None:
            _checked.add("提示词、参考文件与必用图")
        return problems, dict(cueBasis=cue_basis,packageState=package_state,workflowDocuments=workflow_documents, skippedStages=skipped_stages, requiredImages=frozen, allRequirements=required, ep=ep, adopted=adopted, story=story, directions=directions, script=script, plan=plan, prompts=pr, lay=lay, segs=segs, spec=spec, cast=cast,
                              rhythm=rhythm_result,placements=[p for p in placements["records"] if not p["issue"] and p["segment"] in {s["id"] for s in segs}])

    # ============================================================ deliver
    def deliver(self, episode_id, scope, command_id, segments=None, pre_publication=False):
        result = self._deliver(episode_id, scope, command_id, segments, pre_publication)
        with connect(self.db_path) as db:
            expert = self._cooperation_mode(db,episode_id) == 'expert'
            active = db.execute("SELECT id FROM continuous_run WHERE episode_id=? AND state IN "
                                "('running','waiting_external','paused')",(episode_id,)).fetchone()
        if expert or active:
            from . import expertrules
            from .cloudtask import PollInterrupted
            pack = self.delivery_view(result['deliveryId'])
            scope_key = dumps(pack['revisionScope'])
            label = '11 '+' '.join(pack['revisionScope'])
            if active:
                self._expert_rule_result(active[0],'delivery',scope_key,pack['id'],label,number=pack['revision'])
            else:
                try:
                    expertrules.media_item(self.store.root,pack['id'],'delivery',scope_key,pack['id'],label,number=pack['revision'])
                except PollInterrupted:
                    result=dict(result,expertRuleHold=expertrules.media_hold(self.store.root,pack['id']))
        return result

    def _local_output(self, db, prior):
        if "packageId" in prior:
            source = row(db, "SELECT relpath FROM package WHERE id=?", prior["packageId"])
            return dict(prior, path=str(self.store._inside(self.store.root/source["relpath"])))
        source = row(db, "SELECT relpath FROM delivery WHERE id=?", prior["deliveryId"])
        path = self.store._inside(self.store.root/source["relpath"])
        return dict(prior, path=str(path), html=str(path/"00_图文对照.html"))

    def _check_delivery_inputs(self, db, episode_id, scope, ctx):
        """Recheck the frozen inputs inside the transaction that publishes or reuses a packet."""
        current = {r[0]:r[1] for r in db.execute("SELECT stage,adopted_version_id FROM artifact WHERE episode_id=?", (episode_id,))}
        if any(current.get(stage) != version for stage,version in ctx["adopted"].items()):
            raise Rejected("写入交付期间采用版本发生变化，请重新核验")
        from . import deliveryrepair
        if deliveryrepair.snapshot(db,episode_id,current,ctx['spec'])!=ctx['packageState']:
            raise Rejected('待交付段或引用已更新，请按当前文件重新核验')
        if self._kickoff(db, episode_id)["spec"] != ctx["spec"]:
            raise Rejected("写入交付期间本集规格发生变化，请重新核验")
        if imagechoices.requirements(db, episode_id,ctx["plan"]) != ctx["allRequirements"]:
            raise Rejected("写入交付期间必用图发生变化，请重新核验")
        if scope == "full" and finecut.directions(db, episode_id) != ctx["directions"]:
            raise Rejected("写入交付期间交接要求发生变化，请重新核验")
        if videogroups.matrix(ctx["plan"],self._cast_matrix(db, episode_id)) != ctx["cast"]:
            raise Rejected("写入交付期间角色设定发生变化，请重新核验")

    def _deliver(self, episode_id, scope, command_id, segments=None, pre_publication=False):
        if type(pre_publication) is not bool:
            raise Rejected("交接模式须为布尔值")
        payload = dict(e=episode_id, s=scope, g=segments)
        if pre_publication:
            payload['prePublication'] = True
        with connect(self.db_path) as db:
            prior = self._existing_command(db, command_id, "deliver", payload)
            if prior and self.verify_delivery(prior['deliveryId'])['ok']:
                return self._local_output(db, prior)
        problems, ctx = self.delivery_problems(episode_id, scope, segments, require_publish=not pre_publication, _sync_products=(scope == "full"))
        if problems:
            raise Rejected("结构阻断：交付核验未通过", detail=problems)
        ep, segs = ctx["ep"], ctx["segs"]
        # Compare against the original packet using its own embedded delivery id.
        # No historical file may be replaced or silently accepted after external edits.
        with connect(self.db_path) as db:
            candidates = [r for r in db.execute("""SELECT d.*,c.result FROM delivery d
                JOIN command c ON c.command_id=d.command_id AND c.kind='deliver'
                WHERE d.episode_id=? AND d.scope=? AND d.state='deliverable'
                AND NOT EXISTS (SELECT 1 FROM storage_removed WHERE kind='delivery' AND owner=d.id)
                ORDER BY d.rowid DESC""",(episode_id,scope))
                if (not prior or prior['deliveryId']==r['id'])
                and json.loads(r['versions'])==ctx['adopted']
                and sorted(json.loads(r['segments']))==sorted(s['id'] for s in segs)]
        previous = candidates[0] if candidates else None
        from .effectiveversions import LIMIT
        if not prior and len(candidates)>=LIMIT:
            valid=[]
            for packet in candidates:
                if self.verify_delivery(packet['id'])['ok']:
                    valid.append(packet)
                if len(valid)==LIMIT:
                    with transaction(self.db_path) as db:
                        self._check_delivery_inputs(db, episode_id, scope, ctx)
                        self._require_current_delivery(db,valid[0]['id'])
                        saved=self._command(db,command_id,'deliver',payload,lambda:json.loads(valid[0]['result']))
                        return self._local_output(db,saved)
        if prior and not previous:
            raise Rejected('原交付包无法核实，请按当前采用版重新核验')
        did = previous['id'] if previous else new_id()
        parent = self.store.root / "projects" / ep["project_id"] / "episodes" / episode_id / "deliveries"
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent, prefix=".staging-") as work:
            staging = Path(work)
            files = self._write_delivery(staging, did, scope, ctx)
            if previous:
                expected = dict(deliveryId=did, scope=scope, files=files)
                if sha256_bytes(canonical(expected)) == previous['manifest_hash']:
                    root = self.store._inside(self.store.root / previous['relpath'])
                    check = self.verify_delivery(did)
                    if any(e['problem']!='缺失' or e['file'] not in files for e in check['errors']):
                        raise Rejected('原交付包有外部改动，须重新核验',detail=check['errors'])
                    with transaction(self.db_path) as db:
                        self._check_delivery_inputs(db, episode_id, scope, ctx)
                        self._require_current_delivery(db,did)
                        for error in check['errors']:
                            rel=error['file']
                            dest=root/rel
                            if root.resolve() not in dest.resolve().parents or dest.is_symlink():
                                raise Rejected('交付文件路径已改变')
                            if not dest.exists():
                                dest.parent.mkdir(parents=True,exist_ok=True)
                                os.link(staging/rel,dest)
                        if check['errors'] and not self.verify_delivery(did)['ok']:
                            raise Rejected('交付包补齐后校验失败')
                        saved=self._command(db,command_id,'deliver',payload,lambda:json.loads(previous['result']))
                        return self._local_output(db,saved)
                if prior:
                    raise Rejected('原交付包与当前输入不符，不能重放原请求')
                did=new_id()
                files=self._write_delivery(staging,did,scope,ctx)
            for rel, digest in files.items():          # verify by actually reading what was written
                if sha256_bytes((staging / rel).read_bytes()) != digest:
                    raise Rejected(f"写入校验失败：{rel}")
            manifest = dict(deliveryId=did, scope=scope, files=files)
            write_atomic(staging / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode())
            final = parent / did
            manifest_hash = sha256_bytes(canonical(manifest))
            result = dict(deliveryId=did, scope=scope, path=str(final), html=str(final / "00_图文对照.html"),
                          segments=[s["id"] for s in segs], manifestHash=manifest_hash)
            with transaction(self.db_path) as db:
                self._check_delivery_inputs(db, episode_id, scope, ctx)
                prior = self._existing_command(db, command_id, "deliver", payload)
                if prior:
                    return self._local_output(db, prior)
                os.rename(staging, final)
                db.execute("INSERT INTO delivery VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (did, episode_id, scope, dumps([s["id"] for s in segs]), manifest_hash,
                            final.relative_to(self.store.root).as_posix(), "deliverable", dumps(ctx["adopted"]), command_id,
                            self.clock()))
                if scope == "full" and ctx['adopted']['publish']:
                    from .completion import current as completion_current, adopted as complete
                    if not completion_current(self,db,episode_id)['completed']:
                        complete(self,db,dict(episode_id=episode_id,stage='publish'),ctx['adopted']['publish'])
                    db.execute("UPDATE episode SET state='delivered', revision=revision+1 WHERE id=?", (episode_id,))
                    db.execute("UPDATE topic SET status='已制作' WHERE episode_id=?", (episode_id,))
                    db.execute("INSERT INTO ledger VALUES(?,?,?,?,?,?,?,?,?)",
                               (new_id(), ep["project_id"], episode_id, did, "delivery", f"图文已交付（{len(segs)} 段）",
                                "", f"delivery:{did}", self.clock()))
                db.execute("INSERT INTO command VALUES(?,?,?,?,?)", (command_id, "deliver", sha256_bytes(canonical(payload)), dumps(result), self.clock()))
        return result

    def _write_delivery(self, root: Path, did, scope, ctx):
        files = {}

        def put(rel, data: bytes):
            write_atomic(root / rel, data)
            files[rel] = sha256_bytes(data)

        ep, plan, pr, segs, spec = ctx["ep"], ctx["plan"], ctx["prompts"], ctx["segs"], ctx["spec"]
        publish = self.compose_publish(ep["id"],ctx["adopted"]["publish"],package_basis=ctx["cueBasis"]) if scope == "full" and ctx["adopted"]["publish"] else None
        english = publish["englishTitle"] if publish else (ep["title"] or ep["display_code"]) + (" trial" if scope == "trial" else "")
        from . import generationids
        labels = generationids.index(plan)
        assets, seg_entries, used = [], [], set()
        def pack_asset(version, directory):
            safe = re.sub(r"[^\w\-\u4e00-\u9fff]", "_", version["name"])[:60]
            data = self.store.read_blob(version["sha256"])
            ext = deliverypage.media_suffix(version["kind"], version["name"], data)
            rel = f"{directory}/{safe}_v{version['version_no']}_{version['sha256'][:8]}{ext}"
            self.store.materialize_blob(version["sha256"], root / rel)
            files[rel] = version["sha256"]
            return rel

        prompt_paths = set()
        package_ms = 0
        for seg in segs:
            entry = pr["segments"][seg["id"]]
            refs = []
            for n, ref in enumerate(entry["refs"], 1):
                v = self.asset_version(ref["assetVersionId"])
                if v["id"] not in used:
                    used.add(v["id"])
                    rel = pack_asset(v, "assets")
                    assets.append(dict(id=v["id"], path=rel, type=v["kind"], sha256=v["sha256"],
                                       origin=h3export.asset_origin(v), version=f"v{v['version_no']}",
                                       name=v["name"], category="grid" if v["grid"] else v["category"]))
                refs.append(dict(asset_id=v["id"], label=ref["label"], upload_order=n, role=ref.get("role", "")))
                if ref.get("shots"):
                    refs[-1]["shots"] = ref["shots"]
            prompt_file = "prompts/" + deliverypage.link(seg["id"]).replace("/", "%2F") + ".txt"
            if len(prompt_file.encode()) > 230 or prompt_file.casefold() in prompt_paths:
                prompt_file = "prompts/by-id/" + sha256_bytes(seg["id"].encode()) + ".txt"
            prompt_paths.add(prompt_file.casefold())
            put(prompt_file, entry["txt"].encode())
            settings = dict(entry.get("generation_settings") or {})
            inherited = {} if spec.get("videoChannel","h3") not in ("h3","none") else {key:value for key,value in h3_preset_defaults(spec).items() if key not in settings}
            settings.update(inherited)
            settings.setdefault("audio", not (entry.get("sound") or {}).get("silent", False))
            if spec.get("videoProfile"):
                sound=entry.get("sound") or {}
                locked=bool(sound.get("dialogue") or any(s.get("dialogueCues") for s in plan["shots"] if s["segment"]==seg["id"]))
                output=spec.get("videoOutput",{})
                profile=spec["videoProfile"]
                audio=profile.get("audio",True)
                if profile.get("soundMode")=="inherit":
                    audio=output.get("audio",audio)
                settings["audio"]=bool(locked or (audio and not sound.get("silent")))
                if output.get("resolution") and spec.get("videoChannel")!="h3":
                    settings["resolution"]=output["resolution"]
            seg_entries.append(dict(id=seg["id"], name=seg["id"], duration_s=seg["duration_ms"] / 1000
                                    if seg["duration_ms"] % 1000 else seg["duration_ms"] // 1000,
                                    start=fmt(package_ms), references=refs, prompt=prompt_file,
                                    generation_settings=settings, label_style="chinese", strategy=seg["strategy"]))
            if entry.get("prompt_format") in ("h3_official","happywan"):
                seg_entries[-1]["prompt_format"] = entry["prompt_format"]
            if plan.get("generationMap"):
                if seg["id"] in labels:
                    seg_entries[-1].update(displayId=labels[seg["id"]],name=labels[seg["id"]])
                seg_entries[-1]["sources"]=plan["generationMap"][seg["id"]]
            if inherited:
                seg_entries[-1]["workbenchPresetParams"] = list(inherited)
            package_ms += seg["duration_ms"]
            if entry.get("prompt_format") == "readable_v3":
                seg_entries[-1].update(prompt_format="readable_v3",reference_strategy=seg["strategy"],
                                       native_bgm="generate" if (entry.get("sound") or {}).get("bgm") else "none",
                                       full_silence=bool((entry.get("sound") or {}).get("silent")))
        manifest = dict(schema_version=2, episode_id=ep["display_code"], english_title=english,
                        aspect_ratio=spec.get("aspectRatio"), scope=scope, segments=seg_entries,
                        design_duration_s=package_ms / 1000, video_check=dict(status="not_tested"),
                        assets=[{k: a[k] for k in ("id", "path", "type", "sha256", "origin", "version", "name", "category")} for a in assets],
                        workbench=dict(deliveryId=did, adopted=ctx["adopted"], requiredImages=ctx["requiredImages"], flow="storyboard-translation-v1"))
        if spec.get("musicChannel"):
            manifest["musicChannel"] = spec["musicChannel"]
        if spec.get("videoProfile"):
            manifest.update(videoChannel=spec["videoChannel"],videoModel=spec["videoModel"],
                            videoProfile=spec["videoProfile"],generationOrder=[s["id"] for s in ctx["lay"]["segments"]],
                            generationSources={s["id"]:dict(
                                segments=[p["segment"] for p in plan.get("generationMap",{}).get(s["id"],[])] or [s["id"]],
                                shots=s["shots"]) for s in ctx["lay"]["segments"]})
        if scope == "full":
            from .workflow import STAGES, METHOD_REF
            documents = {}
            for stage, label in STAGES:
                if stage not in ctx["workflowDocuments"]:
                    continue
                rel = f"九阶段成果/{label}.json"
                put(rel, canonical(ctx["workflowDocuments"][stage]))
                documents[stage] = dict(path=rel, sha256=files[rel], version=ctx["adopted"][stage])
            manifest["workbench"]["workflow"] = dict(method=METHOD_REF, documents=documents,
                                                       skipped=ctx["skippedStages"])
        if all(seg.get("prompt_format") == "readable_v3" for seg in seg_entries):
            manifest["h3_rules"] = "v1"
        budget = dict(scriptVersion=ctx["adopted"]["script"], planVersion=ctx["adopted"]["plan"],
                      scope=scope, **timeline.script_budget(ctx["script"], plan, segs))
        selected = {seg["id"] for seg in segs}
        if any(shot.get("dialogueCues") for shot in plan["shots"] if shot["segment"] in selected):
            budget["dialogueTiming"] = acting.report(plan, selected)
        put("分段与时长预算.json", json.dumps(budget, ensure_ascii=False, indent=2).encode())
        manifest["workbench"]["timingBudget"] = "分段与时长预算.json"
        review = ctx.get("rhythm") or {}
        if review.get("report"):
            put("镜头充分性联合表.md",rhythm.markdown(review["rows"]).encode())
            put("镜头节奏核对.json",json.dumps(review["report"],ensure_ascii=False,indent=2).encode())
            config = dict(version=2, plan="镜头充分性联合表.md")
            if review["legacy"]:
                manifest["workbench"]["partialShotRhythm"] = dict(**config, segments=list(review["report"]["segment_shot_counts"]))
            else:
                manifest["shot_rhythm"] = config
        review_lines = ["# 本次图文交付", "09按采用分镜编写，内容检查在写作任务内完成；未执行提示词后的整体独审。", "实际视频动态效果：not_tested。"]
        with connect(self.db_path) as db:
            plan_review=self._latest_review(db,ctx["adopted"]["plan"])
            if plan_review:
                review_lines.append("08分镜审核原结论："+plan_review['original_decision'])
                manifest["workbench"]["planReview"] = dict(id=plan_review['id'],decision=plan_review['original_decision'])
            if (receipt := self.adoption_gate(ctx["adopted"]["plan"], db).get("revisionAcceptance")):
                review_lines.extend([f"08 分镜沿用 R{receipt['firstNumber']:02d} 首审，本版由专家返修验收。",
                                     "本轮核对："+ "、".join(receipt['checked']),
                                     "沿用上版："+ "、".join(receipt['inherited']),
                                     "接点："+ "、".join(receipt['handoffs']),
                                     "返修要求："+receipt['instruction'], "专家验收："+receipt['reason']])
                manifest["workbench"]["planRevisionAcceptance"] = receipt
            elif not plan_review:
                ancestor=db.execute("""WITH RECURSIVE lineage(id,depth) AS (
                    SELECT base_id,1 FROM version WHERE id=? UNION ALL
                    SELECT v.base_id,l.depth+1 FROM version v JOIN lineage l ON v.id=l.id)
                    SELECT v.display_no,r.id FROM lineage l JOIN version v ON v.id=l.id
                    JOIN review r ON r.version_id=v.id ORDER BY l.depth,r.pass_no DESC LIMIT 1""",
                    (ctx["adopted"]["plan"],)).fetchone()
                if ancestor:
                    review_lines.append(f"08采用稿沿用 R{ancestor['display_no']:02d} 的版本链。独审记录属于该前序版本。")
                    manifest["workbench"]["ancestorPlanReview"] = ancestor["id"]
                else:
                    review_lines.append("08采用稿暂无独审记录。")
            if shotrefs.plan_enabled(plan):
                matrix=self._cast_matrix(db,ctx['ep']['id'])
                packets={seg['id']:shotrefs.segment_packet(self,db,ctx['ep']['id'],plan,matrix,seg['id'],
                           ctx['prompts']['segments'][seg['id']]) for seg in segs}
                manifest["workbench"]["shotBindingPolicy"] = "actual-inputs-v1"
                shotrefs.export_packets(root,manifest,put,packets=packets)
        placements = ctx["placements"]
        for p in placements:
            if p.get('drawingReference'):
                review_lines.append(f"- 商品 {p['code']} · {p['segment']}/{p['shot_id']} · 主图仅作九宫格绘制参考，视频只接收本段九宫格 {p['scene_version']} · 动态 not_tested")
                continue
            if p.get('directReference'):
                review_lines.append(f"- 商品 {p['code']} {p['product']['name']} · {p['segment']}/{p['shot_id']} · 独立商品参考 {p['scene_version']} · 交付文件 {next(a['sha256'] for a in assets if a['id']==p['scene_version'])} · 目录原图 {p['product']['sha256']} · 动态 not_tested")
                continue
            review_lines.append(f"- 商品 {p['code']} {p['product']['name']} · {p['segment']}/{p['shot_id']} · 场面版本 {p['scene_version']} · "
                                f"主图 {p['product']['sha256']} · 看图观察：{p['observation']} · 动态 not_tested")
        put("review.md", "\n".join(review_lines).encode())
        pack = deliverypage.publish_snapshot(publish) if publish else None
        if publish:
            put("01_发布包.md", deliverypage.publish_markdown(english,pack).encode())
        if scope == "full":
            handoff = finecut.snapshot(ctx, did, publish or dict(englishTitle=english, music="未配置剪辑配乐", cues=[]))
            handoff["sourceFiles"] = dict(manifest["workbench"]["workflow"]["documents"])
            for key,label in (("story","故事稿"),("script","剧本"),("plan","制作方案")):
                path = f"交接来源/{label}.json"
                put(path, canonical(ctx[key]))
                handoff["sourceFiles"][key] = dict(path=path, sha256=files[path], version=ctx["adopted"][key])
            manifest["workbench"]["finecut"] = handoff
            put("03_精剪交接.md", finecut.render(handoff).encode())
        by_id = {a["id"]: a for a in assets}
        versions = self.episode_assets(ep["id"])
        # Inputs may come from a project library or a predecessor episode.
        local_ids = {v["id"] for v in versions}
        versions.extend(self.asset_version(a["id"]) for a in assets if a["id"] not in local_ids)
        gallery = []
        with connect(self.db_path) as db:
            selected_images = {r[0] for r in db.execute('SELECT adopted_version_id FROM asset_need WHERE episode_id=? AND removed=0', (ep['id'],))}
        selected_images.update(v['id'] for v in versions if set(v.get('marks',[])) & {'required','adopted'})
        for v in versions:
            if v.get('cleanedAt') or v["kind"] != "image" or v['id'] not in used | (selected_images if scope == 'full' else set()):
                continue
            rel = by_id[v["id"]]["path"] if v["id"] in used else pack_asset(v, "补选区")
            uses = [s["id"] for s in seg_entries if any(r["asset_id"] == v["id"] for r in s["references"])]
            with connect(self.db_path) as db:known=[dict(r) for r in db.execute("SELECT * FROM accepted_image_issue WHERE asset_version_id=?",(v["id"],))]
            from .progress_expert import provisional_image_issues
            with connect(self.db_path) as db:provisional=provisional_image_issues(db,ep['id'],v['id'])
            gallery.append(dict(provisionalIssues=provisional,knownIssues=known,id=v["id"], name=v["name"], version=f"v{v['version_no']}", path=rel,
                                segments=uses, marks=v.get("marks", [])))
        image_paths = {v["id"]: v["path"] for v in gallery}
        bindings = []
        selected = {s["id"]: {r["asset_id"] for r in s["references"]} for s in seg_entries}
        for row_ in ctx["cast"]["rows"]:
            sid = row_["segment"]
            if sid not in selected:
                continue
            for role, cell in sorted(row_["cells"].items()):
                item = dict(role=role, segment=sid, status=cell["status"], cells=cell["cells"], note=cell["note"])
                if cell.get("depictsMoment"):
                    item["depictsMoment"] = cell["depictsMoment"]
                vid = cell.get("assetVersionId")
                if vid:
                    version = self.asset_version(vid)
                    if vid not in image_paths:
                        image_paths[vid] = pack_asset(version, "角色基准")
                    item.update(id=vid, name=version["name"], version=f"v{version['version_no']}",
                                path=image_paths[vid], uploaded=vid in selected[sid])
                bindings.append(item)
        roster = {}
        for role, record in ctx["cast"]["roster"].items():
            listed = [r for r in bindings if r["role"] == role]
            if scope == "trial" and not any(r["status"] != "absent" for r in listed):
                continue
            roster[role] = dict(record, segments=[r["segment"] for r in listed if r["status"] != "absent"],
                                unconfirmed=[sid for sid in selected if not any(r["segment"] == sid for r in listed)])
            if record.get("assetVersionId"):
                vid = record["assetVersionId"]
                if vid not in image_paths:
                    image_paths[vid] = pack_asset(self.asset_version(vid), "角色基准")
                roster[role]["path"] = image_paths[vid]
        manifest["workbench"]["page"] = dict(version=2, project=ctx["ep"]["display_code"]+" · "+english,
                                             images=gallery, requiredImages=ctx["requiredImages"], publish=pack, bindings=bindings, roster=roster)
        with connect(self.db_path) as db:
            fix=db.execute("SELECT scope FROM continuous_run WHERE episode_id=? AND mode='fix' AND state='running' ORDER BY created_at DESC,rowid DESC LIMIT 1",(ctx['ep']['id'],)).fetchone()
        if fix:
            manifest['workbench']['changes']=[dict(type=item['type'],segments=item['segments'],scenes=item['scenes'],needKeys=item['needKeys'],instruction=item['instruction'],reason=item['reason']) for item in json.loads(fix['scope'])]
        manifest["workbench"]["frameGeometry"] = package_geometry(root, manifest, files)
        put("episode.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode())
        put("00_图文对照.html", deliverypage.render(root, manifest, files).encode())
        imagechoices.verify_manifest(manifest, files)
        verify_sound_fields(root, manifest, files)
        deliverypage.verify(root, manifest, files)
        return files

    def package_file(self,package_id):
        with connect(self.db_path) as db:
            rel=row(db,"SELECT relpath FROM package WHERE id=?",package_id)["relpath"]
        path=(self.store.root / rel).resolve()
        with connect(self.db_path) as db:
            from .storage_maintenance import removed
            if removed(db, rel): raise NotFound("旧 H3 包已按 10 天保留规则清理")
        if (self.store.root / "packages").resolve() not in path.parents or not path.is_file():raise NotFound("未找到已导出的 H3 包")
        return path

    def delivery_view(self, delivery_id):
        with connect(self.db_path) as db:
            d = loads(row(db, "SELECT * FROM delivery WHERE id=?", delivery_id), "segments", "versions")
            from .storage_maintenance import removed
            d['cleanedAt'] = db.execute("SELECT max(removed_at) FROM storage_removed WHERE kind='delivery' AND owner=?", (delivery_id,)).fetchone()[0]
            d["packages"]=[dict(id=r["id"],filename=Path(r["relpath"]).name,cleanedAt=removed(db,r['relpath'])) for r in db.execute("SELECT id,relpath FROM package WHERE delivery_id=? ORDER BY created_at DESC,rowid DESC",(delivery_id,))]
            def scope_key(segments, versions):
                if d["scope"] == "trial":
                    return ("trial", *sorted(set(segments)))
                return ("full", "正式图文包" if versions.get("publish") else "材料交接包", *sorted(set(segments)))
            group = scope_key(d["segments"], d["versions"])
            history = db.execute("SELECT segments,versions FROM delivery WHERE episode_id=? AND scope=? "
                                 "AND rowid<=(SELECT rowid FROM delivery WHERE id=?)",
                                 (d["episode_id"], d["scope"], delivery_id))
            d["revision"] = sum(scope_key(json.loads(r[0]), json.loads(r[1])) == group for r in history)
            d["revisionScope"] = list(group)
        root = self.store.root / d["relpath"]
        manifest = json.loads((root / "manifest.json").read_text())
        d["files"] = manifest["files"]
        d["html"] = str(root / "00_图文对照.html")
        if not d["cleanedAt"]:
            try:
                episode = json.loads((root / "episode.json").read_bytes())
                d["canvasMode"] = h3export.canvas_mode(episode)
                from . import generationids
                d["displayIds"] = {s["id"]:s["displayId"] for s in generationids.delivery_rows(self.store.root, delivery_id)
                                   if s.get("displayId")}
            except (OSError, ValueError, AttributeError, TypeError):
                # Keep damaged deliveries visible to the existing offline verifier.
                pass
        return d

    def verify_delivery(self, delivery_id):
        """Offline re-check: every listed file exists with the same fingerprint, and nothing else crept in."""
        with connect(self.db_path) as db:
            record = row(db, "SELECT relpath,manifest_hash,segments,episode_id FROM delivery WHERE id=?", delivery_id)
            code = row(db, "SELECT display_code FROM episode WHERE id=?", record["episode_id"])["display_code"]
            cleaned = db.execute("SELECT max(removed_at) FROM storage_removed WHERE kind='delivery' AND owner=?", (delivery_id,)).fetchone()[0]
            if cleaned:
                return dict(ok=False,cleanedAt=cleaned,episodeId=code,segments=json.loads(record['segments']),
                            errors=[dict(file='交付记录',problem='中间交付文件已按 10 天规则清理')])
        root = self.store.root / record["relpath"]
        errors = []
        result = dict(segments=json.loads(record["segments"]), episodeId=code, errors=errors)
        try:
            manifest = json.loads((root / "manifest.json").read_bytes())
            if sha256_bytes(canonical(manifest)) != record["manifest_hash"]:
                raise ValueError("清单指纹与交付记录不符")
        except (OSError, ValueError) as exc:
            errors.append(dict(file="manifest.json", problem=str(exc)))
            return dict(result, ok=False)
        files = manifest["files"]
        for rel, digest in files.items():
            p = root / rel
            try:
                if root.resolve() not in p.resolve().parents or p.is_symlink():
                    errors.append(dict(file=rel, problem="交付文件路径已改变"))
                elif not p.is_file():
                    errors.append(dict(file=rel, problem="缺失"))
                elif sha256_bytes(p.read_bytes()) != digest:
                    errors.append(dict(file=rel, problem="指纹不符（外部修改须重新核图、登记版本并复审）"))
            except OSError as exc:
                errors.append(dict(file=rel, problem=str(exc)))
        extra = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()
                       and str(p.relative_to(root)) not in files and p != root / "manifest.json")
        errors += [dict(file=x, problem="清单外文件") for x in extra]
        if not errors:
            try:
                episode = json.loads((root / "episode.json").read_bytes())
                if "frameGeometry" in episode.get("workbench", {}):
                    if package_geometry(root, episode, files) != episode["workbench"]["frameGeometry"]:
                        raise ValueError("根据交付原图复算的画幅与登记结果不同")
                if "requiredImages" in episode.get("workbench", {}):
                    imagechoices.verify_manifest(episode, files)
                if "page" in episode.get("workbench", {}):
                    deliverypage.verify(root, episode, files)
            except (ValueError, OSError, KeyError, TypeError) as exc:
                errors.append(dict(file="00_图文对照.html", problem=str(exc)))
        if not errors:
            try:
                verify_sound_fields(root, episode, files)
            except (ValueError, OSError, KeyError, TypeError) as exc:
                errors.append(dict(file="episode.json", problem=str(exc)))
        if not errors and "prompt_review" in episode:
            try:
                promptreceipt.verify_package(root, episode, files)
            except (ValueError, OSError, KeyError, TypeError) as exc:
                errors.append(dict(file="review.md", problem=str(exc)))
        if not errors and "镜头节奏核对.json" in files:
            def read_listed(name):
                if name not in files:
                    raise ValueError(f"镜头节奏核对引用了交付清单外的文件 {name}")
                return (root / name).read_text()
            try:
                episode = json.loads(read_listed("episode.json"))
                partial = episode.get("workbench", {}).get("partialShotRhythm")
                if partial:
                    eligible = [s for s in episode["segments"] if s.get("prompt_format") == "readable_v3"]
                    if [s["id"] for s in eligible] != partial["segments"]:
                        raise ValueError("可核对的交付段号与节奏报告范围不同")
                    episode = dict(episode, segments=eligible, shot_rhythm=partial)
                if rhythm.packaged_report(episode, read_listed) != json.loads(read_listed("镜头节奏核对.json")):
                    raise ValueError("根据交付 TXT 与联合表复算的镜头节奏结果不同")
            except (KeyError, TypeError, OSError, ValueError, ArithmeticError) as exc:
                errors.append(dict(file="镜头节奏核对.json", problem=str(exc)))
        return dict(result, ok=not errors)

    # ============================================================ packager handoff
    def _packager_path(self):
        return Path(self.get_setting("packager_path") or os.environ.get("ADW_PACKAGER_PATH") or DEFAULT_PACKAGER).expanduser()

    def packager_status(self):
        path = self._packager_path()
        result = dict(path=str(path), sha256=None, state="unavailable", lastPackage=None)
        try:
            if not path.is_file():
                raise ValueError("找不到本地打包器")
            if path.suffix != ".py":
                raise ValueError("请选择 Python 打包器文件")
            raw = path.read_bytes()
            result["sha256"] = sha256_bytes(raw)
            functions = {node.name for node in ast.parse(raw, str(path)).body if isinstance(node, ast.FunctionDef)}
            missing = sorted({"load_project", "package_contents", "write_zip"} - functions)
            if missing:
                raise ValueError("缺少打包入口 " + "、".join(missing))
            result["state"] = "ready"
            with connect(self.db_path) as db:
                last = db.execute("SELECT p.id,p.created_at,p.sha256 FROM package p JOIN package_tool t ON t.package_id=p.id "
                                  "WHERE t.tool_sha256=? ORDER BY p.created_at DESC LIMIT 1", (result["sha256"],)).fetchone()
            if last:
                result["lastPackage"] = dict(last)
        except (OSError, SyntaxError, ValueError) as exc:
            result["reason"] = str(exc)
        return result

    def _packager(self):
        path = self._packager_path()
        try:
            raw = path.read_bytes()
            spec = importlib.util.spec_from_file_location("h3_packager", path)
            if spec is None or spec.loader is None:
                raise ValueError("请选择 Python 打包器文件")
            mod = importlib.util.module_from_spec(spec)
            exec(compile(raw, str(path), "exec"), mod.__dict__)
            if not all(callable(getattr(mod,name,None)) for name in ("load_project", "package_contents", "write_zip")):
                raise ValueError("打包入口不完整")
            return mod, sha256_bytes(raw)
        except (OSError, SyntaxError, ImportError, ValueError) as exc:
            raise Rejected(f"无法加载本地打包器 {path}：{exc}") from exc

    def _prepare_package(self, delivery_id, segments, overrides, segment_overrides, canvas_mode=None):
        if canvas_mode not in (None, "h3", "happywan"):
            raise Rejected("画布模型只能选择 H3 或 HappyWan")
        if overrides is not None and (not isinstance(overrides, dict) or overrides.keys() - h3export.OPTIONS):
            raise Rejected("导出覆盖项仅支持分辨率、声音、候选、档位和种子")
        if not isinstance(segments, list) or not 1 <= len(segments) <= 200 or not all(isinstance(s,str) for s in segments):
            raise Rejected("每包须选择 1–200 个生成段")
        if segment_overrides is not None and (not isinstance(segment_overrides, dict)
                or segment_overrides.keys() - set(segments)
                or any(not isinstance(values, dict) or values.keys() - h3export.OPTIONS
                       for values in segment_overrides.values())):
            raise Rejected("单段覆盖须指定本次导出的段号和有效参数")
        with connect(self.db_path) as db:
            self._require_current_delivery(db, delivery_id)
        verified = self.verify_delivery(delivery_id)
        if not verified["ok"]:
            errors = verified["errors"]
            raise Rejected("交付验包失败：" + "、".join(str(e["file"]) for e in errors), detail=errors)
        d = self.delivery_view(delivery_id)
        root = self.store.root / d["relpath"]
        registry = dict(deliveryId=delivery_id, scope=d["scope"], files=d["files"])
        if sha256_bytes(canonical(registry)) != d["manifest_hash"]:
            raise Rejected("交付文件清单已变化")
        # The packager checks the requested segments, regardless of writing style.
        mod, tool_sha = self._packager()
        try:
            project = mod.load_project(str(root / "00_图文对照.html"))
            if sha256_bytes(project["raw"]) != d["files"]["episode.json"]:
                raise ValueError("集清单与登记版本不同")
            mode = canvas_mode or h3export.canvas_mode(project["data"])
            if mode == "happywan":
                for values in [overrides or {}, *(segment_overrides or {}).values()]:
                    if values.keys() - h3export.HAPPY_OPTIONS:
                        raise ValueError("HappyWan 不支持设置 H3 档位或种子")
                    if "resolution" in values and values["resolution"] not in ("480p", "720p", "1080p"):
                        raise ValueError("HappyWan 分辨率请选择 480p、720p 或 1080p")
            inputs = h3export.unique_inputs(project, segments, overrides, segment_overrides, d.get("displayIds"))
            inputs["canvas_mode"] = mode
            filename, package, files = mod.package_contents(inputs, segments, None)
            if d["scope"] == "trial":
                package["scope"] = "segments"
            sources = {s["id"]:s for s in project["data"]["segments"]}
            for packed in package["segments"]:
                seg = sources[packed["id"]]
                if mode == "happywan" and packed.get("mode") != mode:
                    raise ValueError("当前自定义打包器不支持 HappyWan，请使用工作台内置打包器")
                packed["mode"] = mode
                if packed["id"] in d.get("displayIds", {}):
                    packed["displayId"] = d["displayIds"][packed["id"]]
                if mode == "happywan":
                    from .videoformats import native_label
                    for ref in packed["refs"]:
                        ref["label"] = native_label(ref["label"])
                if seg.get("prompt_format") == "readable_v3":
                    readable.check_audio_switch(seg["id"], packed["params"]["audio"], seg.get("full_silence"),
                                                seg.get("native_bgm") == "generate")
                name = seg["prompt"]
                raw = (root / name).read_bytes()
                if sha256_bytes(raw) != d["files"].get(name):
                    raise ValueError(f"{name} 在验包后发生变化")
                text = raw.decode("utf-8")
                if packed["prompt"] != text.replace("\r\n", "\n").replace("\r", "\n"):
                    raise ValueError(f"{name} 与打包器读入的内容不同")
                packed["prompt"] = h3export.canvas_prompt(text, seg.get("prompt_format"), mode)
            h3export.prepare(package, files, project, lambda aid:h3export.asset_origin(self.asset_version(aid)))
        except (ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
            raise Rejected(f"打包器拒绝：{exc}") from exc
        return d, mod, tool_sha, filename, package, files, project

    def package_preview(self, delivery_id, segments, overrides=None, segment_overrides=None, canvas_mode=None):
        _, _, tool_sha, _, package, _, project = self._prepare_package(delivery_id, segments, overrides, segment_overrides, canvas_mode)
        assets = {a["id"]:a for a in project["data"]["assets"]}
        sources = {s["id"]:s for s in project["data"]["segments"]}
        preview = []
        for seg in package["segments"]:
            source = sources[seg["id"]]
            refs = []
            ordered = sorted(source["references"], key=lambda r:r["upload_order"])
            for ref, packed in zip(ordered, seg["refs"], strict=True):
                asset = assets[ref["asset_id"]]
                refs.append(dict(label=packed["label"], role=ref.get("role", ""), name=asset.get("name") or asset["path"],
                                 sourceId=asset["id"], packedId=packed["assetId"], path=asset["path"], kind=asset["type"],
                                 version=asset["version"], sha256=asset["sha256"]))
            origins = {key:"本次单段覆盖" if key in (segment_overrides or {}).get(seg["id"], {}) else
                       "本次覆盖" if key in (overrides or {}) else
                       "本集有效规格" if key in source.get("workbenchPresetParams", []) else
                       "单段设置" if key in source.get("generation_settings", {}) else "打包器默认"
                       for key in seg["params"]}
            origins.update(ratio="本集画幅", duration="单段时长")
            preview.append(dict(id=seg["id"], **({"displayId":seg["displayId"]} if seg.get("displayId") else {}), mode=seg["mode"], strategy=source.get("strategy") or source.get("reference_strategy"), params=seg["params"], origins=origins, refs=refs))
        return dict(deliveryId=delivery_id, manifestHash=package["manifestSha256"], toolHash=tool_sha, segments=preview,
                    previewHash=sha256_bytes(canonical([delivery_id, tool_sha, package])))

    def package(self, delivery_id, segments, command_id, overrides=None, expected_preview=None, segment_overrides=None, canvas_mode=None):
        payload = dict(delivery=delivery_id, segments=segments, overrides=overrides or {})
        if canvas_mode is not None:
            payload["canvasMode"] = canvas_mode
        if segment_overrides:
            payload["segmentOverrides"] = segment_overrides
        if expected_preview is not None:
            payload["preview"] = expected_preview
        with connect(self.db_path) as db:
            self._require_current_delivery(db, delivery_id)
            prior = self._existing_command(db, command_id, "package", payload)
            if prior:
                return self._local_output(db, prior)
        d, mod, tool_sha, filename, package, files, _ = self._prepare_package(delivery_id, segments, overrides, segment_overrides, canvas_mode)
        if expected_preview is not None and expected_preview != sha256_bytes(canonical([delivery_id, tool_sha, package])):
            raise Rejected("打包器或出包内容已变化，请重新预览")
        pid = new_id()
        out = self.store.root / "packages" / delivery_id
        out.mkdir(parents=True, exist_ok=True)
        if d["scope"] == "trial" or Path(filename).name != filename or len(filename.encode()) > 240:
            filename = f"{d['scope']}_{pid}.h3project.zip"
        path = out / filename
        with tempfile.TemporaryDirectory(dir=out, prefix=".staging-") as work:
            pending = Path(work) / path.name
            with pending.open("xb") as stream:
                mod.write_zip(stream, package, files)
            try:
                h3export.verify_zip(pending, package)
            except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
                raise Rejected(f"H3 ZIP 核对失败：{exc}") from exc
            digest = hashlib.sha256()
            with pending.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            with transaction(self.db_path) as db:
                self._require_current_delivery(db, delivery_id)
                def register():
                    if path.exists():
                        raise Rejected("目标 ZIP 已存在，请重新出包")
                    pending.rename(path)
                    db.execute("INSERT INTO package VALUES(?,?,?,?,?,?,?)",
                               (pid, delivery_id, dumps(segments), str(path.relative_to(self.store.root)),
                                digest.hexdigest(), dumps(package), self.clock()))
                    db.execute("INSERT INTO package_tool(package_id,tool_sha256) VALUES(?,?)", (pid, tool_sha))
                    return dict(packageId=pid, path=str(path), project=package)
                return self._command(db, command_id, "package", payload, register)
