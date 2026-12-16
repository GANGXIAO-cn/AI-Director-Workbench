"""Track publication completion separately from episodes still producing video and music."""
from contextlib import closing
import sqlite3
import json
from .db import dumps
from .workflow import ORDER, OPTIONAL


def basis(db, eid):
    return {r['stage']:r['adopted_version_id'] for r in db.execute(
        'SELECT stage,adopted_version_id FROM artifact WHERE episode_id=? AND adopted_version_id IS NOT NULL', (eid,))}


def pending_completion_impacts(wb, db, eid):
    """Use the same live scopes as delivery_problems; old advisory notes are not gates."""
    from .timeline import layout
    plan = wb._adopted_plan(db,eid) or {}
    segments = [s['id'] for s in layout(plan)['segments']]
    targets = {'prompts:'+sid for sid in segments} | {'joint:'+a+'-'+b for a,b in zip(segments,segments[1:])}
    from .delivery import version_notice
    return any(not version_notice(r) and r['kind'] in ('workflow_change','decision_change','supplement_change','palette_change') or r['target_ref'] in targets
               for r in db.execute("SELECT kind,target_ref,source_ref FROM impact WHERE episode_id=? AND state='pending'",(eid,)))


def current_deliveries(db, eid, versions):
    rows = db.execute("SELECT id,versions FROM delivery WHERE episode_id=? AND scope='full' AND state='deliverable' "
                      "AND NOT EXISTS (SELECT 1 FROM storage_removed WHERE kind='delivery' AND owner=delivery.id AND removed_at>0) "
                      "ORDER BY created_at DESC,rowid DESC", (eid,))
    return [row["id"] for row in rows if all(versions.get(k)==v for k,v in json.loads(row["versions"]).items())]


PROGRESS_STEPS = (
    ("story", "01 故事方向"),
    ("characters", "02 角色设定"),
    ("world", "03 世界规则"),
    ("treatment", "04 场次划分"),
    ("script", "05 剧本编写"),
    ("stress", "06 故事审查"),
    ("asset_design", "07 素材生成"),
    ("plan", "08 分镜制作"),
    ("prompts", "09 分段提示"),
    ("publish", "10 发布文案"),
    ("delivery", "11 交付核验"),
    ("package", "12 影音制作"),
    ("finecut", "13 导演精剪"),
)
STAGE_LABELS = {
    **dict(PROGRESS_STEPS),
    "worksheet": "备图工作单",
    "shot_assets": "按镜头补图",
    "assets": "全部图片",
    "space": "空间锁定",
    "review": "分镜审核",
}
_ROUTE_TO_STEP = {
    **{k: k for k, _ in PROGRESS_STEPS},
    "worksheet": "asset_design",
    "shot_assets": "asset_design",
    "assets": "asset_design",
    "space": "asset_design",
    "review": "plan",
}


def _queue_has_delivery(root, deliveries):
    path = root / "video-production/queue.sqlite"
    if not deliveries or not path.is_file():
        return False
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as queue:
        tables = {r[0] for r in queue.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("soundtrack", "job"):
            if table in tables and any(
                queue.execute(f"SELECT 1 FROM {table} WHERE delivery=?", (d,)).fetchone() for d in deliveries
            ):
                return True
    return False


def _active_queue_status(root, deliveries):
    """Return a concise Chinese label if any unpaused, unended video/music queue job is active."""
    path = root / "video-production/queue.sqlite"
    if not deliveries or not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as queue:
            tables = {r[0] for r in queue.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            active_deliveries = list(deliveries)
            if "episode_control" in tables:
                blocked = {
                    r[0]
                    for r in queue.execute(
                        "SELECT delivery FROM episode_control WHERE paused=1 OR ended=1"
                    )
                }
                active_deliveries = [d for d in active_deliveries if d not in blocked]
            if not active_deliveries:
                return None
            marks = ",".join("?" * len(active_deliveries))
            if "job" in tables:
                states = {
                    r[0]
                    for r in queue.execute(
                        f"SELECT DISTINCT state FROM job WHERE delivery IN ({marks}) "
                        "AND state IN ('排队中','生成中','审片中','待核对')",
                        active_deliveries,
                    )
                }
                if "审片中" in states:
                    return "影音审片中"
                if "生成中" in states:
                    return "影音生成中"
                if states:
                    return "影音排队中"
            if "soundtrack" in tables:
                has_bgm = queue.execute(
                    f"SELECT 1 FROM soundtrack WHERE delivery IN ({marks}) "
                    "AND state IN ('排队中','生成中','待核对') LIMIT 1",
                    active_deliveries,
                ).fetchone()
                if has_bgm:
                    return "配乐生成中"
    except sqlite3.Error:
        return None
    return None


def _short_stage_action(stage_label):
    text = (stage_label or "").strip()
    if len(text) > 3 and text[:2].isdigit() and text[2] == " ":
        text = text[3:].strip()
    return f"{text}中" if text and not text.endswith("中") else (text or "运行中")


def episode_running_info(wb, db, eid, prog):
    """Return (is_running, concise_label) for live sidebar and navigation status."""
    q_label = _active_queue_status(wb.store.root, prog.get("currentDeliveries") or ())
    if q_label:
        return True, q_label
    img_active = db.execute(
        "SELECT 1 FROM image_request r JOIN image_batch b ON b.id=r.batch_id "
        "WHERE b.episode_id=? AND r.state IN ('queued','running','submitted') LIMIT 1",
        (eid,),
    ).fetchone()
    if img_active:
        return True, "出图中"
    run_row = db.execute(
        "SELECT t.stage, r.purpose FROM run r JOIN task t ON t.id=r.task_id "
        "WHERE t.episode_id=? AND r.status IN ('queued','running') "
        "ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1",
        (eid,),
    ).fetchone()
    if run_row:
        purpose = run_row["purpose"] or ""
        if purpose == "review":
            return True, "独审中"
        if purpose == "expert":
            return True, "专家裁决中"
        stage_label = STAGE_LABELS.get(run_row["stage"], "")
        return True, _short_stage_action(stage_label) if stage_label else "执行中"
    if prog.get("runState") == "running":
        stage_label = prog.get("currentStageLabel") or ""
        if stage_label and stage_label not in ("已成片", "尚未开工"):
            return True, _short_stage_action(stage_label)
        return True, "自动制作中"
    return False, ""


def film_progress(wb, db, eid, deliveries):
    from .filmedit import progress
    start = db.execute("SELECT state, delivery, publish FROM film_start WHERE episode_id=?", (eid,)).fetchone()
    started_current = start["delivery"] if start and start["delivery"] in deliveries else None
    did = started_current or next(iter(deliveries), None)
    if did and did in deliveries:
        ready, finished = progress(wb.store.root, db, did)
        if ready:
            return True, True, finished
    if started_current:
        return True, False, None
    if start and not start["delivery"] and start["state"] in ("待开工", "等待自动重试", "开工受阻"):
        pub = db.execute("SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='publish'", (eid,)).fetchone()
        if pub and pub[0] and start["publish"] == pub[0]:
            return True, False, None
    # Historical or manual film runs for a current delivery may predate film_start.
    if _queue_has_delivery(wb.store.root, deliveries):
        return True, False, None
    return False, False, None


def video_started(wb, db, eid, deliveries, film=None):
    if not deliveries:
        return False
    if film and film[1]:
        return True
    start = db.execute("SELECT state, delivery FROM film_start WHERE episode_id=?", (eid,)).fetchone()
    if start and start["delivery"] in deliveries and start["state"] == "已开工":
        return True
    return _queue_has_delivery(wb.store.root, deliveries)


def episode_progress(wb, db, eid):
    """Compute the unified progress and current entry route matching the workspace catalog and workflow entry."""
    kickoff = bool(db.execute("SELECT 1 FROM kickoff WHERE episode_id=?", (eid,)).fetchone())
    entry = db.execute("SELECT source_intent, initial_stage FROM workflow_entry WHERE episode_id=?", (eid,)).fetchone()
    step_keys = [k for k, _ in PROGRESS_STEPS]
    start_stage = entry["initial_stage"] if entry and entry["initial_stage"] in step_keys else "story"
    applicable_steps = PROGRESS_STEPS[step_keys.index(start_stage):]
    adopted = {
        r["stage"]: r["adopted_version_id"]
        for r in db.execute("SELECT stage, adopted_version_id FROM artifact WHERE episode_id=?", (eid,))
    }
    skipped = {
        r["stage"]: r["reason"]
        for r in db.execute(
            "SELECT stage, reason FROM optional_stage_choice WHERE episode_id=? AND reason IS NOT NULL AND reason<>''",
            (eid,),
        )
    }
    needs = db.execute(
        "SELECT count(*), count(CASE WHEN adopted_version_id IS NOT NULL OR decision='text_only' THEN 1 END) "
        "FROM asset_need WHERE episode_id=? AND removed=0",
        (eid,),
    ).fetchone()
    materials_confirmed = bool(needs[0] and needs[0] == needs[1])
    spaces = [r[0] for r in db.execute("SELECT status FROM space_item WHERE episode_id=?", (eid,))]
    space_pending = bool(spaces) and any(s != "confirmed" for s in spaces)
    adopted_versions = {k: v for k, v in adopted.items() if v}
    from .externalfilm import chosen
    from .filmauto import skips_video
    choice = chosen(wb, db, eid)
    has_choice = bool(choice and choice["available"])
    text_only = skips_video(db, eid)
    deliveries_cur = current_deliveries(db, eid, adopted_versions)
    if text_only and not adopted_versions.get("publish"):
        deliveries_cur = []
    film = film_progress(wb, db, eid, deliveries_cur)
    vid_started = video_started(wb, db, eid, deliveries_cur, film)
    run = db.execute(
        "SELECT state, reason, cursor FROM continuous_run WHERE episode_id=? ORDER BY rowid DESC LIMIT 1",
        (eid,),
    ).fetchone()
    run_state = run["state"] if run else None
    run_cursor = json.loads(run["cursor"] or "{}") if run else {}
    run_active = bool(run and run_state in ("running", "waiting_external", "paused", "blocked"))
    run_stage = run_cursor.get("stage") if run and run_state not in ("done", "cancelled") else None
    run_phase = run_cursor.get("phase") if run_active else None

    states = {}
    for key, _ in applicable_steps:
        if key in OPTIONAL:
            states[key] = "done" if adopted.get(key) else ("skipped" if skipped.get(key) else "pending")
        elif key == "asset_design":
            states[key] = "done" if (adopted.get("asset_design") and materials_confirmed) else "pending"
        elif key == "delivery":
            states[key] = "done" if deliveries_cur else "pending"
        elif key == "package":
            states[key] = "skipped" if text_only else ("done" if film[1] else "pending")
        elif key == "finecut":
            states[key] = "done" if (has_choice if choice else film[2]) else "pending"
        else:
            states[key] = "done" if adopted.get(key) else "pending"

    first_pending = next((k for k, _ in applicable_steps if states[k] == "pending"), None)
    # A director can deliver a finished movie while the separate text check is still pending.
    all_completed = has_choice or first_pending is None
    current_step = None
    current_route = start_stage

    if kickoff:
        mapped_route = None
        if run_active and not all_completed and run_stage in _ROUTE_TO_STEP and _ROUTE_TO_STEP[run_stage] in states:
            if run_stage == "assets" or (run_stage == "asset_design" and run_phase in ("images", "image_review", "image_fix")):
                mapped_route = "worksheet" if not materials_confirmed else "assets"
            elif run_stage == "asset_design" and adopted.get("asset_design") and not materials_confirmed and run_phase not in ("draft", "review", "repair", "judgment"):
                mapped_route = "worksheet"
            else:
                mapped_route = run_stage
        if mapped_route:
            current_route = mapped_route
            current_step = _ROUTE_TO_STEP[mapped_route]
        elif all_completed:
            current_route = "finecut"
            current_step = None
        elif text_only and deliveries_cur:
            current_route = "delivery"
        else:
            current_step = first_pending
            if first_pending == "asset_design":
                if not adopted.get("asset_design"):
                    current_route = "asset_design"
                elif not materials_confirmed:
                    current_route = "worksheet"
                elif space_pending:
                    current_route = "space"
                else:
                    current_route = "worksheet"
            else:
                current_route = first_pending

    if current_step and states.get(current_step) == "pending":
        states[current_step] = "now"

    steps = [dict(key=k, label=label, state=states[k]) for k, label in applicable_steps]
    done_count = sum(1 for s in steps if s["state"] in ("done", "skipped"))
    return dict(
        kickoff=kickoff,
        adopted=adopted,
        skipped=skipped,
        materialsConfirmed=materials_confirmed,
        spacePending=space_pending,
        currentDeliveries=deliveries_cur,
        film=film,
        videoStarted=vid_started,
        runState=run_state,
        aiStage=run_stage,
        steps=steps,
        doneCount=done_count,
        total=len(applicable_steps),
        currentStage=current_route,
        currentStageLabel="已成片" if (kickoff and all_completed) else (STAGE_LABELS.get(current_route, current_route) if kickoff else "尚未开工"),
        allCompleted=kickoff and all_completed,
        directorChoice=choice,
        skipVideoGeneration=text_only,
    )


def episode_status_badge(db, episode_id, kickoff_id, prog, deliveries=None, closure=None):
    """Single source of truth for episode status label and badge tone across home and project views."""
    if deliveries is None:
        deliveries = [dict(r) for r in db.execute(
            "SELECT id, scope, state, created_at FROM delivery WHERE episode_id=? ORDER BY created_at",
            (episode_id,),
        )]
    if closure is None:
        row = db.execute("SELECT id, state FROM closure WHERE episode_id=?", (episode_id,)).fetchone()
        closure = dict(row) if row else None
    adopted = prog["adopted"]
    full = [d for d in deliveries if d["scope"] == "full"]
    current_delivered = bool(prog["currentDeliveries"])
    _, film_ready, _ = prog["film"]
    run_state = prog["runState"]
    choice = prog.get("directorChoice")
    if choice:
        if not choice["available"]:
            return "所选成片文件缺失", "amber"
        return ("已成片 · 导演手动上传" if choice["manual"] else "已成片 · 导演已选"), "green"
    if (full or deliveries) and (full or deliveries)[-1]["state"] == "needs_recheck":
        return "交付待复核", "amber"
    if prog["allCompleted"]:
        if closure and closure["state"] in ("open", "staged"):
            return "已成片 · 待收尾", "blue"
        return "已成片", "green"
    if current_delivered:
        if prog.get("skipVideoGeneration"):
            return "交付核验已完成 · 不生成视频", "green"
        if film_ready:
            return ("已暂停 · 精剪中", "amber") if run_state == "paused" else ("精剪中", "blue")
        if prog["videoStarted"]:
            return ("已暂停 · 视频制作中", "amber") if run_state == "paused" else ("视频制作中", "blue")
        if closure and closure["state"] in ("open", "staged"):
            return "图文已交付 · 待收尾", "blue"
        return "图文已交付 · 待生成视频", "green"
    if run_state == "paused" and kickoff_id:
        return "已暂停", "amber"
    if run_state in ("waiting_external", "blocked") and kickoff_id:
        return ("等候外部服务" if run_state == "waiting_external" else "制作受阻"), "amber"
    if any(adopted.get(s) for s in ("characters", "treatment", "script", "asset_design", "plan", "prompts", "publish")):
        return "制作中", "green"
    if adopted.get("story"):
        return "故事已成稿", "green"
    reviewed = db.execute(
        "SELECT count(*) FROM review r JOIN version v ON v.id=r.version_id JOIN artifact a ON a.id=v.artifact_id "
        "WHERE a.episode_id=? AND a.stage='story'",
        (episode_id,),
    ).fetchone()[0]
    if reviewed:
        return "故事稿待审", "amber"
    has_story_draft = db.execute(
        "SELECT 1 FROM artifact a JOIN version v ON v.artifact_id=a.id WHERE a.episode_id=? AND a.stage='story' LIMIT 1",
        (episode_id,),
    ).fetchone()
    if has_story_draft:
        return "开发中", "blue"
    if kickoff_id:
        return "已开工", "blue"
    return "待开工", ""


def current(wb, db, eid, film=None):
    saved = db.execute('SELECT * FROM episode_completion WHERE episode_id=?', (eid,)).fetchone()
    if not saved or not saved['completed_at']:
        return dict(completed=False, completedAt=None)
    valid = json.loads(saved['basis']) == basis(db, eid)
    valid = valid and not pending_completion_impacts(wb,db,eid)
    completed_at = saved["completed_at"]
    if valid:
        if film is None:
            film = film_progress(wb, db, eid, current_deliveries(db, eid, json.loads(saved["basis"])))
        producing, _, finished = film
        if producing:
            valid = bool(finished)
            completed_at = finished
    if valid:
        frozen = db.execute('SELECT basis FROM version_publish_basis WHERE version_id=?', (saved['publish_version_id'],)).fetchone()
        valid = bool(frozen) and json.loads(frozen[0])['segments'] == wb._publish_basis(db, eid)['segments']
    return dict(completed=bool(valid), completedAt=completed_at if valid else None,
                publishVersionId=saved['publish_version_id'])


def adopted(wb, db, art, vid, completed_at=None):
    eid = art['episode_id']
    if art['stage'] != 'publish':
        db.execute('UPDATE episode_completion SET completed_at=NULL WHERE episode_id=?', (eid,))
        db.execute("UPDATE episode SET state='in_production' WHERE id=? AND state='delivered'", (eid,))
        return
    versions = basis(db, eid)
    locked = wb._kickoff(db, eid).get('sourceIntent') == 'locked_screenplay'
    required = [s for s in ORDER if s not in OPTIONAL and (not locked or s not in ('story','characters','treatment'))]
    complete = all(versions.get(s) for s in required)
    frozen = db.execute('SELECT basis FROM version_publish_basis WHERE version_id=?',(vid,)).fetchone()
    complete = complete and bool(frozen) and json.loads(frozen[0])['segments'] == wb._publish_basis(db,eid)['segments']
    complete = complete and not pending_completion_impacts(wb,db,eid)
    at = (wb.clock() if completed_at is None else completed_at) if complete else None
    db.execute('INSERT INTO episode_completion VALUES(?,?,?,?) ON CONFLICT(episode_id) DO UPDATE SET '
               'publish_version_id=excluded.publish_version_id,basis=excluded.basis,completed_at=excluded.completed_at',
               (eid, vid, dumps(versions), at))
    if at is not None:
        db.execute("UPDATE episode SET state='delivered',revision=revision+1 WHERE id=?", (eid,))
        db.execute("UPDATE topic SET status='已制作' WHERE episode_id=?", (eid,))


def backfill(wb, db):
    """Use existing adoption evidence; never equate list archival with completion."""
    rows = list(db.execute("SELECT a.episode_id,a.adopted_version_id,max(d.created_at) AS adopted_at FROM artifact a "
                           "JOIN adoption d ON d.artifact_id=a.id AND d.version_id=a.adopted_version_id "
                           "WHERE a.stage='publish' AND NOT EXISTS (SELECT 1 FROM episode_completion c WHERE c.episode_id=a.episode_id AND c.completed_at IS NOT NULL) "
                           "GROUP BY a.episode_id,a.adopted_version_id"))
    for r in rows:
        later = db.execute("SELECT 1 FROM adoption d JOIN artifact a ON a.id=d.artifact_id WHERE a.episode_id=? "
                           "AND d.created_at>? LIMIT 1", (r['episode_id'],r['adopted_at'])).fetchone()
        if later: continue
        if db.execute('SELECT 1 FROM episode_completion WHERE episode_id=?',(r['episode_id'],)).fetchone():
            versions=basis(db,r['episode_id'])
            delivered=any(all(versions.get(k)==v for k,v in json.loads(d[0]).items())
                          for d in db.execute("SELECT versions FROM delivery WHERE episode_id=? AND scope='full' AND state='deliverable'",(r['episode_id'],)))
            if not delivered: continue
        old_state=db.execute('SELECT state FROM episode WHERE id=?',(r['episode_id'],)).fetchone()[0]
        adopted(wb,db,dict(episode_id=r['episode_id'],stage='publish'),r['adopted_version_id'],r['adopted_at'])
        if not current(wb,db,r['episode_id'])['completed']:
            db.execute('UPDATE episode_completion SET completed_at=NULL WHERE episode_id=?',(r['episode_id'],))
            db.execute('UPDATE episode SET state=? WHERE id=?',(old_state,r['episode_id']))
