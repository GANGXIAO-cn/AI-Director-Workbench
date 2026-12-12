"""Regression tests for unified 13-step external progress/routing and image-assessment format recovery."""
import json
import sqlite3
from contextlib import closing

import pytest

from helpers import Env
from test_image_assess import assessment, fixture as image_fixture, reply
from workbench import filmedit
from workbench.db import connect, dumps, transaction
from workbench.errors import Rejected
from workbench.executors.fake import FakeExecutor, draft


def _text_reply(text):
    return lambda req: dict(draft(req), kind="discussion", changes=[], directorRequest="", reply=text)


def _seed_full_delivery_episode(tmp_path, *, skip_optional=False, bgm=True):
    """Build a kicked-off episode through full image-text delivery."""
    env = Env(tmp_path)
    pid = env.wb.create_project("_template", "进度核对项目")["projectId"]
    ep = env.wb.create_episode(pid, "E27", "MILO Test")
    eid = ep["episodeId"]
    env.wb.start_episode(
        eid,
        "idea",
        idea_text="橘猫把熊塞进压缩袋",
        executor_plan={"create": {"provider": "codex"}, "review": {"provider": "codex"}},
        cooperation_mode="advanced",
    )
    return env, pid, eid


def _adopt_stage(env, eid, stage, version_id=None):
    """Quickly create and adopt a dummy artifact version for progress-tracking tests."""
    with transaction(env.wb.db_path) as db:
        pid = db.execute("SELECT project_id FROM episode WHERE id=?", (eid,)).fetchone()["project_id"]
        art = db.execute("SELECT id, adopted_version_id FROM artifact WHERE episode_id=? AND stage=?", (eid, stage)).fetchone()
        if not art:
            aid = f"art-{eid}-{stage}"
            db.execute(
                "INSERT INTO artifact(id,project_id,episode_id,stage,adopted_version_id,revision) VALUES(?,?,?,?,NULL,0)",
                (aid, pid, eid, stage),
            )
        else:
            aid = art["id"]
        vid = version_id or f"ver-{eid}-{stage}"
        no = db.execute("SELECT coalesce(max(display_no),0)+1 FROM version WHERE artifact_id=?", (aid,)).fetchone()[0]
        body = {"segments": [{"id": "SEG01", "order": 1}], "shots": [{"id": "S01", "segment": "SEG01", "order": 1, "duration_ms": 5000}]} if stage == "plan" else {}
        db.execute(
            "INSERT INTO version(id,artifact_id,display_no,origin,content,blob_hash,note,created_at) VALUES(?,?,?,'ai',?,?,'',?)",
            (vid, aid, no, dumps(body), f"sha-{vid}", float(no)),
        )
        db.execute("UPDATE artifact SET adopted_version_id=?, revision=revision+1 WHERE id=?", (vid, aid))
        return vid


def _insert_delivery(env, eid, did, versions, *, scope="full", state="deliverable", created_at=10.0):
    with transaction(env.wb.db_path) as db:
        db.execute(
            "INSERT INTO delivery(id,episode_id,scope,segments,versions,relpath,manifest_hash,state,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (did, eid, scope, "[]", dumps(versions), f"deliveries/{did}", f"mh-{did}", state, created_at),
        )


def _setup_queue_handoff(env, did, *, finished=False, with_bgm=True):
    qpath = env.wb.store.root / "video-production/queue.sqlite"
    qpath.parent.mkdir(parents=True, exist_ok=True)
    handoff_dir = env.wb.store.root / "video-production" / did / "finecut"
    handoff_dir.mkdir(parents=True, exist_ok=True)
    handoff_rel = str((handoff_dir / "handoff.json").relative_to(env.wb.store.root))
    payload = {"delivery": did, "clips": [{"segment": "SEG01", "video": "v.mp4"}]}
    if with_bgm:
        payload["bgm"] = "bgm.wav"
    (handoff_dir / "handoff.json").write_text(json.dumps(payload))
    with closing(sqlite3.connect(qpath)) as qdb:
        qdb.execute(
            "CREATE TABLE IF NOT EXISTS soundtrack(delivery TEXT PRIMARY KEY, brief TEXT, state TEXT, account TEXT, task TEXT, attempted INTEGER DEFAULT 0, error TEXT DEFAULT '', audio TEXT, handoff TEXT)"
        )
        qdb.execute(
            "CREATE TABLE IF NOT EXISTS job(delivery TEXT, segment TEXT, state TEXT, adopted TEXT)"
        )
        qdb.execute(
            "INSERT OR REPLACE INTO soundtrack(delivery, brief, state, audio, handoff) VALUES(?,?,?,?,?)",
            (did, "{}", "已就绪", "bgm.wav" if with_bgm else "", handoff_rel),
        )
        qdb.execute("INSERT INTO job(delivery, segment, state, adopted) VALUES(?,?,?,?)", (did, "SEG01", "已采用", "v1"))
        qdb.commit()
    if finished:
        (handoff_dir / "final.mp4").write_bytes(b"fake-mp4")
        with connect(env.wb.db_path) as db:
            rev = filmedit.revision_for(handoff_dir / "handoff.json", filmedit.notes(db, did))
        (handoff_dir / "render.json").write_text(
            json.dumps({"state": "已出片", "published": rev, "revision": rev, "endedAt": 1234.0})
        )


def test_external_13_step_progress_and_stage_entries(tmp_path):
    """外部 13 步逐格进度、标签与入口跳转与内部目录保持一致（含跳过、暂停、待生成视频、视频中、关闭BGM、精剪中、已成片）。"""
    env = Env(tmp_path)
    pid = env.wb.create_project("_template", "十三步验收")["projectId"]
    eid = env.wb.create_episode(pid, "E27", "MILO Vacuum")["episodeId"]

    # 1. 未开工
    ep = env.wb.project_overview(pid)["episodes"][0]
    assert ep["progressTotal"] == 13
    assert len(ep["progressSteps"]) == 13
    assert ep["progress"] == 0
    assert ep["label"] == "待开工"
    assert ep["currentStageLabel"] == "尚未开工"

    # 2. 开工 + 走完 01~06（其中 03 跳过）→ 停在 07 素材清单
    env.wb.start_episode(
        eid,
        "idea",
        idea_text="橘猫压缩大熊",
        executor_plan={"create": {"provider": "codex"}, "review": {"provider": "codex"}},
        cooperation_mode="advanced",
    )
    versions = {}
    for st in ("story", "characters", "treatment", "script", "stress"):
        versions[st] = _adopt_stage(env, eid, st)
    with transaction(env.wb.db_path) as db:
        db.execute("INSERT INTO optional_stage_choice(episode_id,stage,reason) VALUES(?,?,?)", (eid, "world", "无需世界规则"))
    ep = env.wb.project_overview(pid)["episodes"][0]
    by_key = {s["key"]: s["state"] for s in ep["progressSteps"]}
    assert by_key["story"] == "done" and by_key["world"] == "skipped" and by_key["stress"] == "done"
    assert by_key["asset_design"] == "now"
    assert by_key["plan"] == "pending"
    assert ep["currentStage"] == "asset_design"
    assert ep["currentStageLabel"] == "07 素材生成"

    # 3. 07 素材清单已采用但备图未确认 → 入口进入备图工作单；暂停时保留暂停标签
    versions["asset_design"] = _adopt_stage(env, eid, "asset_design")
    with transaction(env.wb.db_path) as db:
        db.execute(
            "INSERT INTO asset_need(id,episode_id,need_key,title,kind,scene_ids,description,image_prompt,source_prompt,depends_on,source_version_id,removed,sort,created_at,updated_at) "
            "VALUES('n1',?,'chair','矮椅','prop','[]','木矮椅','prompt','prompt','[]',?,0,1,1,1)",
            (eid, versions["asset_design"]),
        )
        db.execute(
            "INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,reason,created_at,updated_at) "
            "VALUES('c-pause',?,'delivery','paused',?,'已按你的要求暂停',1,1)",
            (eid, json.dumps({"stage": "assets", "phase": "images"})),
        )
    ep = env.wb.project_overview(pid)["episodes"][0]
    assert ep["currentStage"] == "worksheet"
    assert ep["label"] == "已暂停"
    assert {s["key"]: s["state"] for s in ep["progressSteps"]}["asset_design"] == "now"

    # 4. 确认备图 + 完成 08、09、发布文案、有效整集交付，但尚未启动视频 → 显示“待生成视频”，入口进 package
    with transaction(env.wb.db_path) as db:
        db.execute("UPDATE asset_need SET decision='text_only' WHERE id='n1'")
        db.execute("UPDATE continuous_run SET state='done' WHERE id='c-pause'")
    for st in ("plan", "prompts", "publish"):
        versions[st] = _adopt_stage(env, eid, st)
    _insert_delivery(env, eid, "del-cur", versions)

    ep = env.wb.project_overview(pid)["episodes"][0]
    by_key = {s["key"]: s["state"] for s in ep["progressSteps"]}
    assert by_key["delivery"] == "done"
    assert by_key["package"] == "now"
    assert by_key["finecut"] == "pending"
    assert ep["label"] == "图文已交付 · 待生成视频"
    assert ep["currentStage"] == "package"
    assert not ep["filmCompleted"]

    # 首页与侧栏 recent 也携带同一当前入口与状态标签
    listed = env.wb.list_projects()[0]["recent"][0]
    assert listed["currentStage"] == "package"
    assert listed["label"] == ep["label"] and listed["tone"] == ep["tone"]

    # 5. 启动视频生成（film_start 已开工）→ 标签变为“视频制作中”，首页与详情一致
    with transaction(env.wb.db_path) as db:
        db.execute("INSERT INTO film_start(episode_id,publish,state,delivery,error) VALUES(?,?,'已开工','del-cur','')", (eid, versions["publish"]))
    ep = env.wb.project_overview(pid)["episodes"][0]
    assert ep["label"] == "视频制作中"
    assert ep["currentStage"] == "package"
    listed = env.wb.list_projects()[0]["recent"][0]
    assert listed["label"] == "视频制作中" and listed["tone"] == ep["tone"]

    # 6. 视频就绪（关闭 BGM 无配乐场景），进入精剪 → 标签“精剪中”，入口进 finecut
    _setup_queue_handoff(env, "del-cur", finished=False, with_bgm=False)
    ep = env.wb.project_overview(pid)["episodes"][0]
    by_key = {s["key"]: s["state"] for s in ep["progressSteps"]}
    assert by_key["package"] == "done" and by_key["finecut"] == "now"
    assert ep["label"] == "精剪中"
    assert ep["currentStage"] == "finecut"
    assert env.wb.list_projects()[0]["recent"][0]["label"] == "精剪中"

    # 7. 精剪成片完成 → 13 格全完成，标签“已成片”
    _setup_queue_handoff(env, "del-cur", finished=True, with_bgm=False)
    ep = env.wb.project_overview(pid)["episodes"][0]
    assert ep["filmCompleted"] is True
    assert ep["progress"] == 13
    assert all(s["state"] in ("done", "skipped") for s in ep["progressSteps"])
    assert ep["label"] == "已成片"
    assert ep["currentStage"] == "finecut"
    assert env.wb.list_projects()[0]["recent"][0]["label"] == "已成片"


def test_old_delivery_video_and_finecut_do_not_complete_current_version(tmp_path):
    """旧交付包对应的旧视频/旧精剪，绝不能冒充当前最新版本的交付包已完成。"""
    env, pid, eid = _seed_full_delivery_episode(tmp_path)
    versions = {st: _adopt_stage(env, eid, st) for st in ("story", "characters", "world", "treatment", "script", "stress", "asset_design", "plan", "prompts", "publish")}
    with transaction(env.wb.db_path) as db:
        db.execute(
            "INSERT INTO asset_need(id,episode_id,need_key,title,kind,scene_ids,description,image_prompt,source_prompt,depends_on,source_version_id,decision,removed,sort,created_at,updated_at) "
            "VALUES('n1',?,'chair','矮椅','prop','[]','木矮椅','prompt','prompt','[]',?,'text_only',0,1,1,1)",
            (eid, versions["asset_design"]),
        )
    # 旧交付包 d-old 已经视频 + 精剪全完成
    _insert_delivery(env, eid, "d-old", dict(versions), created_at=10.0)
    with transaction(env.wb.db_path) as db:
        db.execute("INSERT INTO film_start(episode_id,publish,state,delivery,error) VALUES(?,?,'已开工','d-old','')", (eid, versions["publish"]))
    _setup_queue_handoff(env, "d-old", finished=True, with_bgm=True)

    # 后来更新了 publish 版本，生成新版有效交付包 d-new，但 d-new 尚未启动视频
    versions["publish"] = _adopt_stage(env, eid, "publish", version_id="ver-publish-v2")
    _insert_delivery(env, eid, "d-new", dict(versions), created_at=20.0)

    ep = env.wb.project_overview(pid)["episodes"][0]
    by_key = {s["key"]: s["state"] for s in ep["progressSteps"]}
    assert by_key["delivery"] == "done"
    assert by_key["package"] == "now"
    assert by_key["finecut"] == "pending"
    assert ep["filmCompleted"] is False
    assert ep["label"] == "图文已交付 · 待生成视频"
    assert ep["currentStage"] == "package"


def test_image_assess_format_failure_never_rewrites_asset_design_and_advances_round(tmp_path):
    """图片评估格式重试失败后：1）不派发 07 内容返修；2）纠偏回传原回复；3）唤醒后不重复消费旧失败回执；4）成功后继续复用。"""
    env, eid, vid = image_fixture(tmp_path)
    from workbench.continuous import Halt, adopted as adopted_map
    with transaction(env.wb.db_path) as db:
        base = adopted_map(db, eid)
        stamp = env.wb._continuous_user_stamp(db, eid, [])
        db.execute(
            "INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,reason,created_at,updated_at) "
            "VALUES('cid-fmt',?,'delivery','running',?,'',1,1)",
            (eid, json.dumps({"stage": "assets", "phase": "images", "ownedRuns": [], "queue": [], "base": base, "userStamp": stamp, "formatRound": 0})),
        )

    before = len(env.codex.calls)
    env.codex.script = [
        _text_reply("第1次自然语言观察：画面里的铃铛清晰完整。"),
        _text_reply("第2次自然语言观察：画面里的铃铛清晰完整。"),
        reply([assessment(vid)]),
    ]

    # 第一轮（formatRound=0）：2 次均返回自然语言 → 进入 waiting_external，绝不写入 nextRepair
    with pytest.raises(Halt):
        env.wb.assess_images(eid, [vid], "assess-cmd-1", need_key="bell", continuous_id="cid-fmt")

    assert len(env.codex.calls) - before == 2
    # 第二次重试正文契约里必须包含上一轮原回复与格式报错
    second_manifest = json.loads((env.codex.calls[before + 1].workdir.parent / "input-manifest.json").read_text())
    contract_text = "\n".join(
        env.wb.store.read_blob(e["sha256"]).decode()
        for e in second_manifest["inputs"]
        if e.get("name") == "评估回包契约"
    )
    assert "第1次自然语言观察" in contract_text
    assert "JSON 数组" in contract_text

    rec = env.wb._continuous_record("cid-fmt")
    assert rec["state"] == "waiting_external"
    assert not rec["cursor"].get("nextRepair")
    assert rec["cursor"].get("formatRound", 0) >= 1

    # 后台唤醒不能重发。导演换型号并明确恢复才可再补跑一次。
    env.wb._continuous_update("cid-fmt", state="running")
    with pytest.raises(Halt):
        env.wb.assess_images(eid, [vid], "assess-cmd-1", need_key="bell", continuous_id="cid-fmt")
    assert len(env.codex.calls) - before == 2
    env.wb.save_episode_expert(eid, "codex", "changed-model")
    with transaction(env.wb.db_path) as db:
        db.execute("UPDATE continuous_run SET state='failed' WHERE id='cid-fmt'")
        env.wb._claim_resume(db, 'cid-fmt')
    result = env.wb.assess_images(eid, [vid], "assess-cmd-1", need_key="bell", continuous_id="cid-fmt")
    assert len(env.codex.calls) - before == 3
    assert result[0]["versionId"] == vid and result[0]["verdict"] == "usable"
    third_manifest = json.loads((env.codex.calls[before + 2].workdir.parent / "input-manifest.json").read_text())
    third_contract = "\n".join(
        env.wb.store.read_blob(e["sha256"]).decode()
        for e in third_manifest["inputs"]
        if e.get("name") == "评估回包契约"
    )
    assert "第2次自然语言观察" in third_contract

    # 再次调用同一 command_id → 直接复用已成功结果，不再触发第 4 次模型调用
    reused = env.wb.assess_images(eid, [vid], "assess-cmd-1", need_key="bell", continuous_id="cid-fmt")
    assert len(env.codex.calls) - before == 3
    assert reused[0]["versionId"] == vid


def test_legacy_image_assess_repair_and_queued_run_cleaned_preserving_latest_adopted(tmp_path):
    """历史残留的错误返修指令与已入队错误改稿任务会被安全清理，沿用当前最新采用版，且不误伤专家正式内容返修。"""
    env, pid, eid = _seed_full_delivery_episode(tmp_path)
    r06 = _adopt_stage(env, eid, "asset_design", version_id="ver-r06")

    # 1. 未派发的错误 nextRepair 在恢复时被清空，不生成新版本
    from workbench.continuous import adopted as adopted_map
    with transaction(env.wb.db_path) as db:
        base = adopted_map(db, eid)
        stamp = env.wb._continuous_user_stamp(db, eid, [])
        db.execute(
            "INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,reason,created_at,updated_at) "
            "VALUES('cid-clean',?,'delivery','running',?,'',1,1)",
            (
                eid,
                json.dumps(
                    {
                        "stage": "asset_design",
                        "phase": "judgment",
                        "ownedRuns": [],
                        "queue": [],
                        "base": base,
                        "userStamp": stamp,
                        "nextRepair": {
                            "stage": "asset_design",
                            "method": "guided",
                            "reason": "图片评估格式重试后仍不合格：图片评估 reply 须为 JSON 数组",
                        },
                    }
                ),
            ),
        )
    env.wb._expert_repair_step("cid-clean")
    rec = env.wb._continuous_record("cid-clean")
    assert rec["cursor"].get("nextRepair") is None
    art = env.wb._continuous_art(eid, "asset_design")
    assert art["adopted_version_id"] == r06 and len(art["versions"]) == 1

    # 2. 已进入执行队列的错误改稿任务会被取消为 stopped 并移出队列，绝不执行
    with transaction(env.wb.db_path) as db:
        db.execute(
            "INSERT INTO task(id,project_id,episode_id,artifact_id,stage,goal,executor_plan,created_at) "
            "VALUES('t-bogus',?,?,?,'asset_design',?,?,1)",
            (
                pid,
                eid,
                art["id"],
                "基于当前版本逐项修复。具体问题：图片评估格式重试后仍不合格：图片评估 reply 须为 JSON 数组",
                dumps({"create": {"provider": "fake"}, "review": {"provider": "fake"}}),
            ),
        )
        db.execute(
            "INSERT INTO run(id,task_id,purpose,provider,session_mode,input_hash,manifest_relpath,status,created_at) "
            "VALUES('run-bogus','t-bogus','revise','fake','fresh','h','m.json','queued',1)",
        )
    env.wb._continuous_cursor("cid-clean", queue=["run-bogus"])
    env.wb._continuous_execute("cid-clean")
    with connect(env.wb.db_path) as db:
        st = db.execute("SELECT status, reason FROM run WHERE id='run-bogus'").fetchone()
    assert st["status"] == "stopped" and "取消" in (st["reason"] or "")
    assert env.wb._continuous_record("cid-clean")["cursor"]["queue"] == []


def test_observation_only_single_adopted_image_keeps_observation_without_approval_verdict(tmp_path):
    """单张已采用图的纯观察补录兼容保存中文观察，但绝不伪造审核通过结论；正式选图仍严格拒收。"""
    env, eid, vid = image_fixture(tmp_path)
    with transaction(env.wb.db_path) as db:
        db.execute("UPDATE asset_need SET adopted_version_id=? WHERE episode_id=? AND need_key='bell'", (vid, eid))

    plain = "画面中是一只白底五视图胖橘猫角色转面，穿黄色连帽卫衣，不证明具体场次动作。"
    env.codex.script = [_text_reply(plain), _text_reply(plain), _text_reply(plain)]

    # 1. 单张已采用 + observationOnly=True → 保存纯观察，verdict 为 observation（非 usable）
    obs = env.wb.assess_images(
        eid,
        [vid],
        "obs-only-1",
        need_key="bell",
        context=dict(observationOnly=True, instruction="复看这张已采用的状态图，补写观察。"),
    )
    assert len(obs) == 1
    assert obs[0]["observation"] == plain
    assert obs[0]["verdict"] == "observation"
    assert obs[0]["recordKind"] == "observation"
    assert obs[0]["reason"] == ""

    # 2. 正式评估（非 observationOnly）返回同样纯文字 → 依然严格拒收
    with pytest.raises(Rejected, match="格式重试"):
        env.wb.assess_images(eid, [vid], "formal-assess-1", need_key="bell")


def test_observation_only_rejects_structured_json_pointing_to_wrong_image(tmp_path):
    """纯观察兼容只接受非 JSON 普通文字；结构化 JSON 指向错误图片 ID 时必须拒收，绝不记到目标图上。"""
    env, eid, vid = image_fixture(tmp_path)
    with transaction(env.wb.db_path) as db:
        db.execute("UPDATE asset_need SET adopted_version_id=? WHERE episode_id=? AND need_key='bell'", (vid, eid))

    wrong_json = reply([assessment("wrong-image-id", observation="这是另一张图的观察")])
    env.codex.script = [wrong_json, wrong_json]

    with pytest.raises(Rejected, match="格式重试"):
        env.wb.assess_images(
            eid,
            [vid],
            "obs-wrong-id",
            need_key="bell",
            context=dict(observationOnly=True, instruction="复看这张已采用的状态图，补写观察。"),
        )
    assert env.wb.image_assessments(eid, "bell") == []


def test_assess_images_resume_after_pause_with_saved_reply_does_not_conflict_command_id(tmp_path):
    """格式补正过程中回包已保存但尚未入库时暂停再恢复，不触发同一命令号冲突，可顺利接续或进入下一次补正。"""
    env, eid, vid = image_fixture(tmp_path)
    from workbench.continuous import adopted as adopted_map

    with transaction(env.wb.db_path) as db:
        base = adopted_map(db, eid)
        stamp = env.wb._continuous_user_stamp(db, eid, [])
        db.execute(
            "INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,reason,created_at,updated_at) "
            "VALUES('cid-resume',?,'delivery','running',?,'',1,1)",
            (eid, json.dumps({"stage": "assets", "phase": "images", "ownedRuns": [], "queue": [], "base": base, "userStamp": stamp, "formatRound": 1})),
        )

    # 先模拟第 1 轮 format:0 已发出并已落盘 result.json（格式不合格），但尚未调用 finish_image_assess 就暂停
    env.codex.script = [
        _text_reply("暂停前落盘的纯文字回包"),
        reply([assessment(vid)]),
    ]
    pre = env.wb.prepare_image_assess(eid, [vid], "resume-cmd:r1:format:0", "bell", {"formatRetry": "旧轮次格式错", "previousReply": "r0原回复"})
    env.wb.execute_run(pre["runId"])
    assert env.wb.image_assessments(eid, "bell") == []

    # 恢复后再次进入 assess_images（formatRound 仍为 1）：
    # 必须先接续已有的 r1:format:0（不触发同一命令号已用于不同内容），再自动推进到 r1:format:1 并成功入库
    before = len(env.codex.calls)
    result = env.wb.assess_images(eid, [vid], "resume-cmd", need_key="bell", continuous_id="cid-resume")
    assert len(env.codex.calls) - before == 1
    assert result[0]["versionId"] == vid and result[0]["verdict"] == "usable"
    # r1:format:1 的契约里应带入暂停前落盘的那段回复
    retry_manifest = json.loads((env.codex.calls[-1].workdir.parent / "input-manifest.json").read_text())
    retry_contract = "\n".join(
        env.wb.store.read_blob(e["sha256"]).decode()
        for e in retry_manifest["inputs"]
        if e.get("name") == "评估回包契约"
    )
    assert "暂停前落盘的纯文字回包" in retry_contract


def test_locked_screenplay_progress_starts_at_script_and_reaches_full_completion(tmp_path):
    """从“已锁定剧本”开工的项目按 05 剧本起始计算适用阶段，不跳回故事方向，完成后能正常算满。"""
    env, pid, eid = _seed_full_delivery_episode(tmp_path)
    with transaction(env.wb.db_path) as db:
        db.execute(
            "INSERT OR REPLACE INTO workflow_entry(episode_id,source_intent,initial_stage) VALUES(?,?,?)",
            (eid, "locked_screenplay", "script"),
        )
        db.execute(
            "INSERT OR REPLACE INTO optional_stage_choice(episode_id,stage,reason) VALUES(?,?,?)",
            (eid, "stress", "导演已锁定剧本，默认不做故事审查"),
        )

    # 1. 刚开工（01~04 未采用）→ 适用阶段为 05~13 共 9 步，入口直接进 05 剧本
    ep = env.wb.project_overview(pid)["episodes"][0]
    assert ep["progressTotal"] == 9
    assert [s["key"] for s in ep["progressSteps"]][0] == "script"
    assert ep["currentStage"] == "script"
    assert ep["currentStageLabel"] == "05 剧本编写"
    assert ep["progressSteps"][0]["state"] == "now"

    # 2. 走完 05、07~09、发布文案、有效交付、视频与精剪 → 9/9 全满，已成片
    versions = {}
    for st in ("script", "asset_design", "plan", "prompts", "publish"):
        versions[st] = _adopt_stage(env, eid, st)
    with transaction(env.wb.db_path) as db:
        db.execute(
            "INSERT INTO asset_need(id,episode_id,need_key,title,kind,scene_ids,description,image_prompt,source_prompt,depends_on,source_version_id,decision,removed,sort,created_at,updated_at) "
            "VALUES('n-lock',?,'chair','矮椅','prop','[]','木矮椅','prompt','prompt','[]',?,'text_only',0,1,1,1)",
            (eid, versions["asset_design"]),
        )
    _insert_delivery(env, eid, "del-lock", versions)
    _setup_queue_handoff(env, "del-lock", finished=True, with_bgm=True)

    ep = env.wb.project_overview(pid)["episodes"][0]
    assert ep["filmCompleted"] is True
    assert ep["progress"] == 9 and ep["progressTotal"] == 9
    assert ep["label"] == "已成片"
    assert ep["currentStage"] == "finecut"


def test_observation_only_rejects_fenced_malformed_json(tmp_path):
    """带代码块的语法错误 JSON（如多逗号）仍属于结构化回包，必须拒收并走补正，绝不当成普通观察保存。"""
    env, eid, vid = image_fixture(tmp_path)
    with transaction(env.wb.db_path) as db:
        db.execute("UPDATE asset_need SET adopted_version_id=? WHERE episode_id=? AND need_key='bell'", (vid, eid))

    fenced_bad_json = '```json\n[{"versionId": "wrong-image-id", "observation": "另一张图的观察",}]\n```'
    env.codex.script = [_text_reply(fenced_bad_json), _text_reply(fenced_bad_json)]

    with pytest.raises(Rejected, match="格式重试"):
        env.wb.assess_images(
            eid,
            [vid],
            "obs-fenced-bad-json",
            need_key="bell",
            context=dict(observationOnly=True, instruction="复看这张已采用的状态图，补写观察。"),
        )
    assert env.wb.image_assessments(eid, "bell") == []
