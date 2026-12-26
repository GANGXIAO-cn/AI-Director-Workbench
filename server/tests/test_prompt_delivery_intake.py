"""One check of the active template, reference list and selected delivery only."""
import copy

from helpers import Env
from test_videoformats import TEXT, WINDOWS, images
from workbench import stages


def test_bad_references_do_not_mask_other_inputs_or_invent_reference_counts():
    refs = [None, dict(kind="other"), dict(kind="image", label="图片1", shots=["A4"])]
    entry = dict(txt=None, refs=refs, sound="rain")
    before = copy.deepcopy(entry)
    problems = stages.check_segment_prompt("A", entry, 5000, "flex", ["A1"], profile=dict(maxSeconds=4))
    message = "；".join(p["problem"] for p in problems)
    assert all(p["segment"] == "A" for p in problems)
    assert all(key in message for key in ("refs", "第 1", "第 2", "作用镜头", "sound", "TXT", "秒数"))
    assert "参考数量" not in message and "上传顺序" not in message and "请提供本段实际参考图" not in message
    assert entry == before


def test_happywan_independent_media_times_and_locked_words_all_reported():
    windows = copy.deepcopy(WINDOWS)
    windows[1]["dialogueCues"] = [dict(text="Hello")]
    windows[2]["dialogueCues"] = [dict(text="Goodbye")]
    txt = TEXT.replace("Image 2 shows", "Image 7 shows").replace("0–2", "0–1").replace("2–3", "1–3")
    original = dict(prompt_format="happywan", refs=images(2), txt=txt)
    problems = stages.check_segment_prompt("A", original, 5000, "flex", windows=windows, profile=dict(format="happywan"))
    results = [p["problem"] for p in problems]
    assert all(any(word in p for p in results) for word in ("Image 的引用声明", "不存在的参考 Image 7",
                                                               "第 1 个分镜窗口", "第 2 个分镜窗口", "Hello", "Goodbye"))
    assert all("起止时间" not in p for p in results if "参考" in p or "引用声明" in p)
    assert not stages.check_segment_prompt("A", dict(original, txt=TEXT), 5000, "flex", windows=WINDOWS)


def test_official_reference_reported_once_across_source_and_packaged_text():
    text = "subject_definitions:\n图片2 shows the room.\ndetailed_description:\n[Shot 1] A door opens."
    entry = dict(prompt_format="h3_official", refs=images(1), txt=text)
    messages = [p["problem"] for p in stages.check_segment_prompt("A", entry, 5000, "flex")]
    assert messages.count("正文引用了不存在的参考 图片2") == 1


def test_one_missing_file_across_two_segments_keeps_both_locations_and_rechecks(tmp_path, monkeypatch):
    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(segments={"A": [8000], "B": [7000]}, deliver=False)
    eid, vid = case["eid"], case["img"]["versionId"]
    assert not wb.delivery_checklist(eid)["problems"]
    assert not wb.delivery_checklist(eid, "trial", ["B"])["problems"]
    before = [len(e.calls) for e in wb.executors.values()]
    reads = []
    original = wb.asset_bytes

    def missing(version_id):
        if version_id == vid:
            reads.append(version_id)
            raise OSError("测试中暂时无法读取同一原图")
        return original(version_id)

    monkeypatch.setattr(wb, "asset_bytes", missing)
    result = wb.delivery_checklist(eid)
    missing_rows = [p for p in result["problems"] if "测试中暂时无法读取同一原图" in p["problem"]]
    assert reads == [vid] and len(missing_rows) == 1
    root = missing_rows[0]
    assert (root["segment"], root["file"]) == ("A", "图片1")
    assert "B 的 图片1" in root["problem"]
    assert root["affectedSegments"] == ["A", "B"]
    assert root["locations"] == [dict(segment=sid, file="图片1") for sid in ("A", "B")]
    trial = wb.delivery_checklist(eid, "trial", ["B"])
    problem, = [p for p in trial["problems"] if "测试中暂时无法读取同一原图" in p["problem"]]
    assert problem["affectedSegments"] == ["B"] and reads == [vid, vid]
    monkeypatch.setattr(wb, "asset_bytes", original)
    assert not wb.delivery_checklist(eid)["problems"]
    assert env.art(eid, "prompts")["adopted_version_id"] == case["prompts"]
    assert [len(e.calls) for e in wb.executors.values()] == before and not env.images.sent


def test_shared_cut_has_two_writer_locations_and_one_delivery_finding(tmp_path, monkeypatch):
    from test_delivery_scope_integrity import happy_package

    def shifted(text):
        return text.replace("0–2 s", "0–1 s").replace("2–5 s", "1–5 s")

    env, eid, _, valid = happy_package(tmp_path, monkeypatch, shifted)
    entry = dict(prompt_format="happywan", refs=images(1), txt=shifted(valid))
    windows = [dict(order=i, duration_ms=ms) for i, ms in enumerate((2000, 3000), 1)]
    feedback = stages.check_segment_prompt("G01", entry, 5000, "flex", windows=windows)
    messages = [p["problem"] for p in feedback if "起止时间" in p["problem"]]
    assert len(messages) == 2
    issues, _ = env.wb.delivery_problems(eid, "full")
    shared, = [p for p in issues if "起止时间" in p["problem"]]
    assert shared["problem"] == messages[0] and shared["windowProblems"] == messages
    assert not env.wb.delivery_problems(eid, "trial", ["G02"])[0]


def test_gap_between_two_bad_windows_is_not_one_shared_cut(tmp_path, monkeypatch):
    from test_delivery_scope_integrity import happy_package

    def gap(text):
        return text.replace("0–2 s", "0–1 s").replace("2–5 s", "3–5 s")

    env, eid, _, _ = happy_package(tmp_path, monkeypatch, gap)
    issues, _ = env.wb.delivery_problems(eid, "full")
    times = [p for p in issues if "起止时间" in p["problem"]]
    assert len(times) == 2 and all("windowProblems" not in p for p in times)


def test_missing_required_original_does_not_create_a_second_assignment(tmp_path, monkeypatch):
    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(segments={"G01": [8000], "G02": [7000]}, deliver=False)
    eid, vid = case["eid"], case["img"]["versionId"]
    wb.mark_image(eid, vid, "required", ["S01", "S02"], command_id="must-use",
                  requirement=dict(reason="保留身份原图", targetSegments=["G01", "G02"]))
    previous = wb.asset_bytes
    called = []

    def missing(version):
        if version == vid:
            called.append(vid)
            raise OSError("模拟原图暂不可读")
        return previous(version)

    monkeypatch.setattr(wb, "asset_bytes", missing)
    result = wb.delivery_checklist(eid)
    blocked, = [p for p in result["problems"] if "模拟原图暂不可读" in p["problem"]]
    assert blocked["pendingReference"] and called == [vid]
    assert not any(p.get("kind") == "required_reference" for p in result["problems"])
    assert result["evidence"]["requiredImages"][0]["used"] == []
    monkeypatch.setattr(wb, "asset_bytes", previous)
    assert wb.delivery_checklist(eid)["evidence"]["requiredImages"][0]["used"] == ["G01", "G02"]
    assert not env.images.sent


def test_independent_shared_cuts_keep_their_own_window_pairs():
    from workbench.executors.fake import happywan_segment_text

    windows = [dict(id=f"A{n}", segment="A", order=n, continuation="cut", duration_ms=2000) for n in range(1, 5)]
    submitted = [dict(w, duration_ms=ms) for w, ms in zip(windows, [1000, 3000, 3000, 1000])]
    entry = dict(prompt_format="happywan", refs=images(1), txt=happywan_segment_text(submitted, images(1)))
    problems = stages.check_segment_prompt("A", entry, 8000, "flex", windows=windows)
    assert [p["sharedCut"] for p in problems if "起止时间" in p["problem"]] == [1, 1, 3, 3]
