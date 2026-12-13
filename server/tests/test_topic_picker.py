"""Home and kickoff load only usable cards. Comparison is a separate read."""
import json
from unittest.mock import patch

import pytest

from helpers import Env
from workbench import topicsummary
from workbench.errors import NotFound


def test_picker_keeps_all_codes_but_reads_only_eligible_sources(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    pid = wb.create_project("_template", "候选卡")["projectId"]
    other = wb.create_project("_template", "另一个项目")["projectId"]
    assert wb.topics(pid, picker=True) == dict(items=[], usedCodes=[])
    wb.add_topic(other, "X01", "其他项目的故事")
    runtime = dict(form="短篇", minSeconds=60, maxSeconds=90)
    original = wb.add_topic(pid, "A01", "追赶末班车", runtime=runtime)["topicId"]
    parked = wb.add_topic(pid, "A02", "错过末班车")["topicId"]
    waiting = wb.add_topic(pid, "A03", "待整理", origin="选题池/旧稿")["topicId"]
    linked = wb.add_topic(pid, "A04", "已绑定剧集")["topicId"]
    dropped = wb.add_topic(pid, "A05", "弃用的故事")["topicId"]
    eid = wb.create_episode(pid, "E01")["episodeId"]
    wb.set_topic_intent(parked, "搁置")
    wb.drop_topic(dropped)
    digest = wb.store.put_blob(json.dumps(dict(candidates=[dict(id="A01", title="末班车")])).encode())
    skipped = wb.store.put_blob(json.dumps(dict(candidates=[dict(id="A02", title="旧题")])).encode())
    with env.db() as db:
        db.execute("UPDATE topic SET episode_id=? WHERE id=?", (eid, linked))
        db.execute("INSERT INTO topic_publication VALUES(?,?,?,?,?,?)",
                   (original, "YT", "1", "末班车", "2026-11-10", "url"))
        db.executemany("INSERT INTO topic_source VALUES(?,?,?)",
                       [(original, "source", digest), (parked, "parked", skipped)])
    codes = ["A01", "A02", "A03", "A04", "A05"]
    assert wb.topics(pid, picker=True) == dict(items=[], usedCodes=codes)
    restored = wb.add_topic(pid, "A06", "追赶末班车", origin="restore:" + original)["topicId"]
    with patch.object(wb.store, "read_blob", wraps=wb.store.read_blob) as read:
        picked = wb.topics(pid, picker=True)
        read.assert_called_once_with(digest)
    assert picked["usedCodes"] == codes + ["A06"]
    assert picked["items"] == [dict(id=restored, project_id=pid, code="A06", title="末班车",
                                   premise="追赶末班车", runtime=runtime, status="候选", intent="想拍",
                                   episode_id=None, publication=None)]
    wb.set_topic_intent(waiting, "想拍")
    assert [card["id"] for card in wb.topics(pid, picker=True)["items"]] == [waiting, restored]
    wb.set_topic_intent(restored, "弃用")
    assert [card["id"] for card in wb.topics(pid, picker=True)["items"]] == [waiting]
    assert wb.topics(other, picker=True)["usedCodes"] == ["X01"]


def test_listing_never_compares_all_cards_and_comparison_stays_project_scoped(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    pid = wb.create_project("_template", "相似题")["projectId"]
    other = wb.create_project("_template", "其他")["projectId"]
    with env.db() as db:
        db.executemany("INSERT INTO topic VALUES(?,?,?,?,?,?,?,?,?,?)", [
            (f"id-{i}", pid, f"T{i:03}", f"小猫追赶末班车第{i}次", "", "", "候选" if i < 8 else "已制作",
             None, "user", i) for i in range(120)])
        db.executemany("INSERT INTO topic_publication VALUES(?,?,?,?,?,?)", [
            ("id-119", "YT", "b", "较晚发布", "2026-12-02", "url2"),
            ("id-119", "YT", "a", "较早发布", "2026-12-01", "url1")])
    with patch.object(topicsummary, "comparison_topics", wraps=topicsummary.comparison_topics) as compare:
        picked = wb.topics(pid, picker=True)
        listing = wb.topics(pid, include_similar=False)
        assert len(picked["items"]) == 8 and len(picked["usedCodes"]) == len(listing) == 120
        assert all("similar" not in t for t in listing)
        assert [r["platform_id"] for r in listing[-1]["publications"]] == ["a", "b"]
        assert listing[-1]["intent"] == "已拍"
        assert not compare.called
        with pytest.raises(NotFound):
            wb.topic_matches(other, "id-0")
        matches = wb.topic_matches(pid, "id-0")
        assert compare.call_count == 1
        assert len(matches) == 3 and all(hit["title"] != "T000" for hit in matches)
    assert matches == wb.topics(pid, status="候选")[0]["similar"]
    assert not env.codex.calls and not env.claude.calls and not env.ag.calls and not env.images.sent
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM episode").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM run").fetchone()[0] == 0
