"""Isolated list pagination, archive and playback-state checks."""
import pytest

from helpers import Env
from test_progress_and_image_assess_recovery import (
    _adopt_stage, _insert_delivery, _seed_full_delivery_episode, _setup_queue_handoff,
)
from workbench.db import transaction
from workbench.errors import Rejected


def codes(result):
    return [e["display_code"] for e in result["episodes"]]


@pytest.mark.parametrize("count", [100, 500])
def test_page_reads_only_visible_cards_and_searches_entire_project(tmp_path, monkeypatch, count):
    env = Env(tmp_path)
    wb = env.wb
    pid, first = env.new_episode()
    with transaction(wb.db_path) as db:
        db.executemany("INSERT INTO episode(id,project_id,display_code,title,created_at) VALUES (?,?,?,?,?)", [
            (f"id-{i}", pid, f"E{i:02d}", "猫和 MiLo" if i == 8 else "测试", wb.clock() + i)
            for i in range(2, count + 1)
        ])
    old = wb.project_view(pid)
    assert len(old["episodes"]) == count
    reads = []
    read = wb._adopted_content

    def capture(db, eid, stage):
        reads.append((eid, stage))
        return read(db, eid, stage)

    monkeypatch.setattr(wb, "_adopted_content", capture)
    initial = wb.project_episode_page(pid)
    assert codes(initial) == [f"E{i:02d}" for i in range(count, count-20, -1)]
    assert initial["total"] == count
    assert initial["counts"] == dict(all=count, finished=0, archived=0, producing=1)
    assert initial["activeEpisode"]["id"] == first
    assert "episodes" not in initial["project"]
    assert {eid for eid, stage in reads} == {ep["id"] for ep in initial["episodes"]}
    reads.clear()
    home = wb.project_overview(pid, home=True)
    assert not reads
    assert home["project"]["reservedEpisodeCodes"] == old["reservedEpisodeCodes"]
    assert codes(home) == [f"E{i:02d}" for i in range(1, count + 1)]
    assert home["episodes"][0]["label"] == "已开工"
    assert "progressSteps" not in home["episodes"][0]
    assert codes(wb.project_episode_page(pid, sort="oldest"))[:2] == ["E01", "E02"]
    assert codes(wb.project_episode_page(pid, page=2, page_size=50, sort="code_asc"))[-2:] == ["E99", "E100"]
    assert codes(wb.project_episode_page(pid, page_size=100, sort="code_desc"))[0] == f"E{count}"
    for needle in ("猫和", " milo ", "e8", "E08", "08", "8"):
        hits = wb.project_episode_page(pid, search=needle, sort="code_asc")
        assert codes(hits)[0] == "E08"
    assert codes(wb.project_episode_page(pid, status="producing")) == ["E01"]
    empty = wb.project_episode_page(pid, page=50, search="不存在")
    assert (empty["total"], empty["page"], empty["episodes"]) == (0, 1, [])
    with pytest.raises(Rejected):
        wb.project_episode_page(pid, page_size=500)
    assert not env.codex.calls and not env.claude.calls


def test_archive_and_restore_are_atomic_and_do_not_resume_or_rewrite(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()
    other = wb.create_episode(pid, "E02", "第二集")["episodeId"]
    with transaction(wb.db_path) as db:
        db.execute("INSERT INTO continuous_run(id,episode_id,target_stage,state,created_at,updated_at) "
                   "VALUES('test',?,'delivery','running',1,1)", (eid,))
    ids = [other, eid]
    producing = wb.project_episode_page(pid, status="producing")
    assert producing["episodes"][0]["running"]
    with pytest.raises(Rejected, match="E01 正在运行"):
        wb.set_archived("episode", ids, True)
    with transaction(wb.db_path) as db:
        assert not db.execute("SELECT 1 FROM episode_archive").fetchone()
        db.execute("UPDATE continuous_run SET state='paused' WHERE id='test'")
        state = tuple(db.execute("SELECT * FROM continuous_run WHERE id='test'").fetchone())
        unchanged = [tuple(x) for x in db.execute("SELECT * FROM episode ORDER BY id")]
        runs = db.execute("SELECT count(*) FROM run").fetchone()[0]
    assert wb.set_archived("episode", ids, True)["count"] == 2
    current = wb.project_episode_page(pid)
    assert current["episodes"] == [] and current["activeEpisode"] is None
    assert current["counts"] == dict(all=0, archived=2, producing=0, finished=0)
    home = wb.project_overview(pid, home=True)
    assert home["episodes"] == [] and set(home["project"]["reservedEpisodeCodes"]) == {"E01", "E02"}
    archive = wb.project_episode_page(pid, status="archived", search="e1", page=2)
    assert archive["page"] == 1 and codes(archive) == ["E01"]
    assert archive["episodes"][0]["archived"] and not archive["episodes"][0]["running"]
    assert wb.set_archived("episode", ids, False)["count"] == 2
    assert codes(wb.project_episode_page(pid, status="producing")) == ["E01"]
    with env.db() as db:
        assert state == tuple(db.execute("SELECT * FROM continuous_run WHERE id='test'").fetchone())
        assert unchanged == [tuple(x) for x in db.execute("SELECT * FROM episode ORDER BY id")]
        assert db.execute("SELECT count(*) FROM run").fetchone()[0] == runs
    assert not env.codex.calls and not env.claude.calls


def test_page_requires_current_film_and_protects_render_in_progress(tmp_path):
    env, pid, eid = _seed_full_delivery_episode(tmp_path)
    wb = env.wb
    stages = ("story", "characters", "world", "treatment", "script", "stress", "asset_design",
              "plan", "prompts", "publish")
    versions = {st: _adopt_stage(env, eid, st) for st in stages}
    with transaction(wb.db_path) as db:
        db.execute("INSERT INTO asset_need(id,episode_id,need_key,title,kind,scene_ids,description,image_prompt,"
                   "source_prompt,depends_on,source_version_id,decision,removed,sort,created_at,updated_at) "
                   "VALUES('n1',?,'chair','矮椅','prop','[]','木椅','提示','提示','[]',?,'text_only',0,1,1,1)",
                   (eid, versions["asset_design"]))
    _insert_delivery(env, eid, "current", versions)
    assert codes(wb.project_episode_page(pid, status="producing")) == ["E27"]
    _setup_queue_handoff(env, "current", finished=False)
    receipt = wb.store.root / "video-production/current/finecut/render.json"
    receipt.write_text('{"state":"渲染中"}')
    assert wb.project_episode_page(pid)["episodes"][0]["running"]
    with pytest.raises(Rejected, match="E27 正在运行"):
        wb.set_archived("episode", [eid], True)
    _setup_queue_handoff(env, "current", finished=True)
    complete = wb.project_episode_page(pid, status="finished")
    assert complete["counts"] == dict(all=1, finished=1, producing=0, archived=0)
    assert codes(complete) == ["E27"] and not complete["episodes"][0]["running"]
    assert complete["activeEpisode"] is None
    assert complete["episodes"][0]["progressSteps"] == wb.project_overview(pid)["episodes"][0]["progressSteps"]
    versions["publish"] = _adopt_stage(env, eid, "publish", "new-publish")
    _insert_delivery(env, eid, "replacement", versions, created_at=20.0)
    assert wb.project_episode_page(pid, status="finished")["total"] == 0
    assert codes(wb.project_episode_page(pid, status="producing")) == ["E27"]
