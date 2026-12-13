import base64
import io
import json
import threading
import wave
from types import SimpleNamespace

import pytest

from workbench import productionmusic, videosegment
from workbench.executors.base import ExecOutcome
from workbench.videoqueue import VideoQueue
from test_chat_api_receipts import api, mock_transport
from test_responses_api import official, request, response


def track(path, seconds):
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, 24000, 0, "NONE", ""))
        w.writeframes(b"\x80\x01\x80\xfe" * (12000 * seconds))


@pytest.fixture
def music(tmp_path, monkeypatch):
    q = VideoQueue(tmp_path)
    folder = q.root / "d" / "music"
    folder.mkdir(parents=True)
    path = folder / "soundtrack.wav"
    track(path, 3)
    with q.db() as db:
        db.execute("INSERT INTO soundtrack(delivery,brief,state,audio) VALUES('d',?,'已就绪',?)",
                   (json.dumps(dict(segments=[], publish={})), str(path.relative_to(q.data))))
    calls = []
    def start(req):
        calls.append(req)
        return ExecOutcome(True, structured=dict(heard=True, summary="起初舒缓，随后鼓点进入",
            cues=[dict(seconds=1.2, sound="低鼓进入", advice="可接脚步")]))
    executor = SimpleNamespace(start=start, supports_audio=lambda model: True)
    slot = dict(model="gpt-6.3-astra", provider="codex", effort="low")
    def select(data, delivery, role="expert", stage="package"):
        assert (role, stage) == ("expert", "package")
        return executor, slot, {}, tmp_path
    monkeypatch.setattr(videosegment, "episode_expert", select)
    return q, path, calls, executor, slot


def advance(q):
    with q.db() as db:
        productionmusic.advance(q, db)


def settle(q):
    advance(q)
    for t in list(q.running.values()):
        t.join(10)
        assert not t.is_alive()
    advance(q)
    info = q.view("d")["music"]
    return info, json.loads((q.data / info["handoff"]).read_bytes())


def test_listen_full_audio_and_handoff_once(music):
    q, path, calls, executor, slot = music
    info, handoff = settle(q)
    assert len(calls) == 1
    assert calls[0].audio_url.startswith("data:audio/wav;base64,")
    with wave.open(io.BytesIO(base64.b64decode(calls[0].audio_url.split(",")[1]))) as w:
        assert w.getnframes() == w.getframerate() * 3
    assert info["listened"] and handoff["bgmListened"]
    assert handoff["bgmListening"] == info["listening"] == dict(
        summary="起初舒缓，随后鼓点进入", cues=[dict(seconds=1.2, sound="低鼓进入", advice="可接脚步")])
    assert "未试听" not in info["action"]
    for seconds, count in ((3, 1), (4, 2)):
        with q.db() as db:
            db.execute("UPDATE soundtrack SET handoff=NULL")
        track(path, seconds)
        info, handoff = settle(VideoQueue(q.data))
        assert info["listened"] and len(calls) == count


@pytest.mark.parametrize("mode", ["other", "unsupported", "failed", "unheard", "bad_time"])
def test_no_false_listening_or_blocked_cut(music, mode):
    q, path, calls, executor, slot = music
    if mode == "other":
        slot["model"] = "gpt-6.2-astra"
    if mode == "unsupported":
        executor.supports_audio = lambda model: False
    def start(req):
        calls.append(req)
        if mode == "failed":
            return ExecOutcome(False, error_class="timeout")
        return ExecOutcome(True, structured=dict(heard=mode!="unheard", summary="意见",
            cues=[dict(seconds=45 if mode=="bad_time" else 1, sound="声音", advice="建议")]))
    executor.start = start
    info, handoff = settle(q)
    assert not info["listened"] and not handoff["bgmListened"] and "未试听" in info["action"]
    assert "bgmListening" not in handoff
    assert len(calls) == (0 if mode in ("other", "unsupported") else 1)


def test_paused_and_inflight_do_not_duplicate(music):
    q, path, calls, executor, slot = music
    q.pause("d", True)
    advance(q)
    assert not q.running and not q.view("d")["music"]["handoff"]
    q.pause("d", False)
    gate, entered = threading.Event(), threading.Event()
    original = executor.start
    def wait(req):
        entered.set()
        gate.wait(5)
        return original(req)
    executor.start = wait
    advance(q)
    try:
        assert entered.wait(3)
        advance(q)
        info = q.view("d")["music"]
        assert not info["listened"] and not info["handoff"] and "正在试听" in info["action"]
    finally:
        gate.set()
    info, handoff = settle(q)
    assert info["listened"] and len(calls) == 1


def test_official_audio_attachment_does_not_enter_receipt(tmp_path, official, monkeypatch):
    import httpx
    req = request(tmp_path)
    req.purpose = "music_listening"
    req.model = "gpt-6.3-astra"
    req.audio_url = "data:audio/wav;base64,UklGRg=="
    sent = []
    def handle(r):
        sent.append(json.loads(r.content)["input"][0]["content"])
        return httpx.Response(200, json=dict(response(), model=req.model))
    mock_transport(monkeypatch, handle)
    assert official.start(req).ok
    assert len(sent)==1 and sent[0][-1]==dict(type="input_audio", audio_url=req.audio_url)
    assert req.audio_url not in (req.workdir/"api-dispatch-1.json").read_text()


def test_editor_receives_listening_notes(music, monkeypatch):
    from workbench import bundledfinecut, filmedit
    q, *_ = music
    _, inputs = settle(q)
    work = q.root / "d" / "finecut"
    (work/"体检").mkdir()
    for name, data in (("segments", dict(segments=[])), ("体检/analysis", dict(issues=[], shots=[], contact_sheets=[])),
                       ("bgm_beats", dict(bpm=100, downbeats=[], duration=3)), ("outro-duration", 0)):
        (work/(name+".json")).write_text(json.dumps(data))
    class Captured(Exception):
        pass
    def start(req):
        assert req.purpose == "finecut" and not req.audio_url
        assert "低鼓进入" in req.prompt and "可接脚步" in req.prompt
        raise Captured
    monkeypatch.setattr(bundledfinecut, "episode_expert", lambda *a: (SimpleNamespace(start=start), {}, {}, work))
    monkeypatch.setattr(bundledfinecut, "episode_editing_policy", lambda *a: {"instructions":""})
    monkeypatch.setattr(bundledfinecut, "episode_min_final_seconds", lambda *a: 0)
    monkeypatch.setattr(filmedit, "script_material", lambda *a: ({}, set()))
    with pytest.raises(Captured):
        bundledfinecut.editing_plan(q.data, "d", work, inputs)
