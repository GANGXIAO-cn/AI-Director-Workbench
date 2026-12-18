"""Offline controls for the two director comparisons. Construct inputs only, never dispatch."""
import json
from dataclasses import replace
from pathlib import Path

import pytest

from workbench import topicbrief, topicresearch as research
from workbench.db import dumps
from workbench.executors.base import ExecRequest
from workbench.prompts import prompt_from

STORIES = {"A": "MILO 想赶在收摊前卖掉玩具，却引发邻居争抢，最后请大家轮流玩。", "B": "LEO 的饭碗总是滑走，MILO 把废纸箱折成防滑碗架。"}


def comparison_request(
    *, modern=True, direction="", signal=0.25, scores=(85, 30), stories=None, rule="两只猫只能用动作交流。", excerpt=""
):
    """Same two works, account, period, project rules, count, model and offline setting."""
    stories = STORIES if stories is None else stories
    snapshot = json.loads((Path(__file__).parents[2] / "contracts/examples/weights-1.json").read_text())
    snapshot["works"] = snapshot["works"][: len(scores)]
    for work, (code, summary), score in zip(snapshot["works"], stories.items(), scores):
        work.update(code=code, summary=summary)
        work["outcomes"][0].update(weight=score)
    snapshot["directions"] = snapshot["directions"][:1] if signal is not None else []
    if snapshot["directions"]:
        snapshot["directions"][0].update(weight=signal, state="signal" if signal else "neutral")
    refs = research.feedback_sources(snapshot)
    entries = [dict(role="project_settings", name="隔离样本", text=rule)]
    entries.extend(
        dict(role="topic_history", name="已发布作品 · " + code, text=text) for code, text in stories.items()
    )
    if excerpt:
        entries.append(dict(role="research_source", name="共享知识库 · 样本", text=excerpt))
    if direction or not modern:
        entries.append(
            dict(
                role="research_source",
                name="导演的研究方向",
                text=direction or "结合项目已有资料，自主提出不同的选题供我挑选，逐题推荐合适的篇幅和成片时长。",
            )
        )
    elif not excerpt:
        entries.append(dict(role="research_source", name="自主选题", text="依据项目设定、可用反馈和历史故事，自主提出有区别的新选题。"))
    entries, citations = research.research_inputs(entries)
    if refs:
        entries.append(research.feedback_entry(snapshot, stories if modern else None))
    req = ExecRequest(
        "offline", "topic_research", "topic_research", "", None, "new", Path("."), model="gpt-6-astra"
    )
    guidance = research.INSTRUCTIONS
    if refs:
        guidance += research.FEEDBACK_GUIDANCE if modern else research.LEGACY_FEEDBACK_GUIDANCE
    if not modern:
        return replace(
            req,
            schema=research.result_schema(3, refs),
            prompt=prompt_from(entries, guidance + "本次必须恰好生成 3 张新选题卡，参考故事不计入数量。", "topic_research"),
        )
    batch = topicbrief.Batch(
        dict(intent=topicbrief.intent(direction, excerpt), candidateCount=3),
        entries,
        guidance,
        refs,
        citations,
        list(stories.values()),
        [],
        [],
    )
    return batch.prepare(req, "offline", {})[0]


def test_change_one_variable():
    first = comparison_request()
    assert first == comparison_request()
    assert (
        first.prompt.replace('"weight":0.25', '"weight":-0.25')
        == comparison_request(signal=-0.25).prompt
        != first.prompt
    )
    swapped = (
        first.prompt.replace('"weight":85', '"weight":TEMP')
        .replace('"weight":30', '"weight":85')
        .replace('"weight":TEMP', '"weight":30')
    )
    assert swapped == comparison_request(scores=(30, 85)).prompt != first.prompt
    assert '"weight":0' in comparison_request(signal=0).prompt
    assert '"directions":[]' in comparison_request(signal=None).prompt
    assert "operating_feedback" not in comparison_request(signal=None, scores=()).prompt
    assert "反馈分歧分开说" in first.prompt
    assert first.prompt.replace("两只猫只能用动作交流。", "两只猫不能进入厨房。") == comparison_request(rule="两只猫不能进入厨房。").prompt
    changed = dict(STORIES, A="MILO 让出队首的位置。")
    assert first.prompt.replace(STORIES["A"], changed["A"]) == comparison_request(stories=changed).prompt


@pytest.mark.parametrize(
    "direction,excerpt", [("", ""), ("只做长篇", ""), ("家用制冰机闹误会", ""), ("不用热点，只拍室内", ""), ("", "收摊后归还围巾。")]
)
def test_same_data_before_and_after(direction, excerpt):
    before, after = [
        comparison_request(modern=m, direction=direction, excerpt=excerpt) for m in (False, True)
    ]
    assert before.model == after.model
    for req in (before, after):
        assert req.schema["properties"]["candidates"]["minItems"] == 3
        assert direction in req.prompt and excerpt in req.prompt and "public_trends" not in req.prompt
        for value in ('"weight":85', '"weight":30', '"weight":0.25', '"cite_id":"F1"', '"cite_id":"D1"'):
            assert req.prompt.count(value) == 1
    for story in STORIES.values():
        assert before.prompt.count(story) == 2 and after.prompt.count(story) == 1
    assert "nearest_code" not in before.prompt and "nearest_code" in after.prompt


def test_only_reuse_identical_summaries_and_roundtrip_wide_ledger():
    original = dict(
        schema_version="weights-1",
        version=12,
        works=[
            dict(
                work_uid="w" + code,
                code=code,
                summary=story,
                outcomes=[
                    dict(scope="facebook", window="D1", weight=score, state="scored") for score in range(50)
                ],
            )
            for code, story in STORIES.items()
        ],
        directions=[
            dict(
                scope="all",
                window="D1",
                series="PUGGY ROOM",
                purpose="regular",
                form="短篇",
                band_start_sec=60,
                labels=["局面失控", "主动改造"],
                weight=None,
                state="insufficient",
            )
        ],
    )
    copy = dumps(original)
    entry = research.feedback_entry(original, {"A": STORIES["A"], "B": "同号异文", "C": STORIES["B"]})
    ledger = json.loads(entry["text"][entry["text"].index("{") :])
    a, b = ledger["works"]
    assert a["同题摘要"] == "A" and "summary" not in a
    assert b["summary"] == STORIES["B"] and "同题摘要" not in b
    refs = research.feedback_sources(original)
    for w, work in zip(ledger["works"], original["works"], strict=True):
        for row, expected in zip(w["outcomes"], work["outcomes"], strict=True):
            decoded = dict(zip(ledger["单片列"], row, strict=True))
            assert refs[decoded.pop("cite_id")]["work_uid"] == work["work_uid"]
            assert decoded == expected
    assert dict(zip(ledger["方向列"], ledger["directions"][0])) == dict(original["directions"][0], cite_id=None)
    assert dumps(original) == copy
