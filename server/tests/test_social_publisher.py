"""Exercise only isolated stores and local simulated transports."""
import copy
import json
from pathlib import Path
import threading
from io import BytesIO
from urllib.parse import unquote
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from helpers import Env
from workbench import cuthistory, spworks, spexport, spanalysis, spfeedback
from workbench.app import create_app
from workbench.db import transaction, dumps
from workbench.errors import Conflict, Rejected
from workbench.executors.fake import quota_exhausted
from workbench.storage import canonical, sha256_bytes


def bound_env(tmp_path):
    env = Env(tmp_path)
    pid = env.wb.create_project("puggy", "隔离日常")["projectId"]
    with transaction(env.wb.db_path) as db:
        spworks.bind(db, pid)
    return env, pid


def package_fixture(env, pid, raw):
    wb = env.wb
    _, eid = env.new_episode(project_id=pid)
    key = "delivery-local"
    path = wb.store.root / "packages" / key
    path.mkdir(parents=True)
    fields = [
        ["youtube-title", "", "", "Two Cats"],
        ["youtube-description", "", "", "A story.\n#Cats"],
        ["youtube-tags", "", "", "funny cats,Milo"],
        ["instagram-description", "", "", "A caption."],
        ["instagram-hashtags", "", "", "cats milo"],
        ["facebook-description", "", "", "A story."],
        ["facebook-hashtags", "", "", "cats milo"],
        ["facebook-title", "", "", "Title"],
        ["tiktok-title", "", "", "Do not send"],
        ["suno-style", "", "", "No music data"],
    ]
    pack = dict(unifiedFourPlatform=True, fields=fields)
    versions = dict(publish="frozen")
    episode = canonical(dict(workbench=dict(adopted=versions, page=dict(publish=pack))))
    (path / "episode.json").write_bytes(episode)
    meta = canonical(dict(deliveryId=key, scope="full", files={"episode.json": sha256_bytes(episode)}))
    (path / "manifest.json").write_bytes(meta)
    with transaction(wb.db_path) as db:
        db.execute(
            "INSERT INTO delivery VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                eid,
                "full",
                "[]",
                sha256_bytes(meta),
                "packages/" + key,
                "deliverable",
                dumps(versions),
                "test",
                0,
            ),
        )
    folder = wb.store.root / "video-production" / key / "finecut"
    folder.mkdir(parents=True)
    movie = folder / "final.mp4"
    movie.write_bytes(raw)
    cuthistory.save(folder, movie, "已交片")
    digest = sha256_bytes(raw)
    return key, digest, movie


def test_bound_kickoff_export_and_reuse(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    wb = env.wb
    monkeypatch.setattr(
        spexport, "probe_video", lambda p: dict(hasVideo=True, duration=61, width=900, height=1600)
    )
    key, sha, movie = package_fixture(env, pid, b"archive")
    with env.db() as db:
        work = db.execute("SELECT uid FROM sp_work").fetchone()[0]
    movie.write_bytes(b"changed")
    cuthistory.save(movie.parent, movie, "待核验")
    second = sha256_bytes(movie.read_bytes())
    with pytest.raises(Rejected):
        spexport.export(wb, "episode", key, second)
    a = spexport.export(wb, "episode", key, sha)
    archive = spexport.archive_path(wb, a["manifest"]["delivery_uid"])
    before = archive.stat().st_mtime_ns
    with ZipFile(archive) as package:
        assert sorted(package.namelist()) == ["manifest.json", "movie.mp4"]
        assert package.read("movie.mp4") == b"archive"
        assert json.loads(package.read("manifest.json")) == a["manifest"]
    assert movie.read_bytes() == b"changed"
    assert spexport.export(wb, "episode", key, sha) == a
    assert archive.stat().st_mtime_ns == before
    m = a["manifest"]
    assert m["work_uid"] == work and m["video"]["sha256"] == sha
    assert set(m["platforms"]) == {"facebook", "instagram", "youtube"}
    assert m["platforms"]["instagram"] == dict(caption="A caption.", tags=["cats", "milo"])
    assert m["platforms"]["youtube"]["tags"] == ["funny cats", "Milo"]
    assert "title" not in m["platforms"]["facebook"]
    alt = spexport.export(wb, "episode", key, sha, kind="video")["manifest"]
    assert alt["version_uid"] == m["version_uid"] and alt["delivery_uid"] != m["delivery_uid"]
    assert alt["platforms"]["facebook"]["title"] == "Title"
    cuthistory.save(movie.parent, movie, "已交片")
    latest = spexport.export(wb, "episode", key, second)["manifest"]
    assert latest["work_uid"] == work and latest["version_uid"] != m["version_uid"]
    with ZipFile(archive, "w") as modified:
        modified.writestr("manifest.json", spexport.manifest_bytes(m))
        modified.writestr("movie.mp4", b"modified")
    with pytest.raises(Conflict):
        spexport.export(wb, "episode", key, sha)
    assert not env.codex.calls and not env.ag.calls


def test_remake_render_binding(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    store = spexport.RemakeStore(env.wb.store.root, env.wb)
    sid = "rmk_fake"
    path = store._dir(sid) / "finecut" / (sid + "_成片.mp4")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"previous")
    state = dict(
        id=sid,
        projectId=pid,
        title="old",
        step=5,
        segments=[dict(id="s1")],
        videos={"s1": dict(videoPath="new")},
        finecut=dict(
            outputVideo=str(path), renderedAt=1, renderClips=["old"], renderSha256=sha256_bytes(b"previous")
        ),
        publishCopy=dict(platforms={"youtube": dict(title="wrong")}),
        publishCopyRender=2,
    )
    store.save(state)
    monkeypatch.setattr(
        spexport, "probe_video", lambda p: dict(hasVideo=True, duration=60, width=900, height=1600)
    )
    export = lambda: spexport.export(env.wb, "remake", sid, "1")
    first = export()
    assert "上次渲染" in first["warnings"][0] and not first["manifest"]["platforms"]
    state.update(publishCopyRender=1, publishCopyError="failed")
    store.save(state)
    assert export() == first
    state.pop("publishCopyError")
    state["publishCopy"]["platforms"]["youtube"]["title"] = "actual"
    store.save(state)
    assert export()["manifest"]["platforms"]["youtube"]["title"] == "actual"
    with_copy = export()["manifest"]
    assert with_copy["work_uid"] == first["manifest"]["work_uid"]
    assert with_copy["version_uid"] == first["manifest"]["version_uid"]
    assert with_copy["delivery_uid"] != first["manifest"]["delivery_uid"]
    with ZipFile(spexport.archive_path(env.wb, first["manifest"]["delivery_uid"])) as package:
        assert not json.loads(package.read("manifest.json"))["platforms"]
    path.write_bytes(b"stale")
    with pytest.raises(Conflict):
        export()


def test_mapping_conflicts_and_no_duplicate(tmp_path):
    env, pid = bound_env(tmp_path)
    topic = env.wb.add_topic(pid, "N36", "旧作")["topicId"]
    works = [
        dict(
            work_uid="legacy",
            topic_id=topic,
            topic_code="N36",
            episode_id=None,
            episode_code=None,
            versions=[
                dict(
                    version_uid=f"v{i}",
                    sha256=str(i) * 64,
                    bytes=10,
                )
                for i in [1, 2]
            ],
        )
    ]
    m = dict(project_id="puggy-room", batch="b", works=works)
    with transaction(env.wb.db_path) as db:
        preview = spworks.mapping(db, pid, m)
        assert preview["inserted"] == 0 and preview["counts"] == {
            "sp_work": dict(total=1, existing=0, new=1),
            "sp_edition": dict(total=2, existing=0, new=2),
        }
        assert spworks.mapping(db, pid, m, apply=True)["inserted"] == 3
        assert spworks.mapping(db, pid, m, apply=True)["inserted"] == 0
        with pytest.raises(Conflict):
            spworks.mapping(db, pid, dict(m, works=[]), apply=True)
        dup = dict(m, batch="new", works=works * 2)
        assert spworks.mapping(db, pid, dup)["conflicts"]
        with pytest.raises(Conflict):
            spworks.mapping(db, pid, dup, apply=True)
        assert db.execute("SELECT count(*) FROM episode").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM topic_publication").fetchone()[0] == 0


def fixture(version=1):
    data = json.loads(
        (Path(__file__).resolve().parents[2] / "contracts/examples/weights-1.json").read_text()
    )
    data["version"] = version
    data["rule_version"] = "paired-release-" + str(version)
    return data


def status(version=1, floor=0):
    data = json.loads((Path(__file__).resolve().parents[2] / "contracts/examples/status-v2.json").read_text())
    data.update(version=version, invalid_through=floor, status="ready" if version else "not_ready")
    return data


def supply(monkeypatch, env, pid):
    history = []
    body = fixture()

    def fetch(token, path):
        history.append(path)
        if path == "/status":
            return status(body["version"]), None
        assert path == "/versions/" + str(body["version"])
        return copy.deepcopy(body), "tag"

    monkeypatch.setattr(spfeedback, "fetch", fetch)
    monkeypatch.setattr(env.wb.credentials, "get", lambda name: "offline")
    return history, body


def test_research_freezes_including_absence(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    wb = env.wb
    calls, body = supply(monkeypatch, env, pid)

    def create(n):
        return wb.start_topic_research(
            pid, "小猫搭车", "codex", "research" + str(n), candidate_count=1
        )

    def fail(turn):
        env.codex.script = [quota_exhausted]
        wb.execute_free_chat(turn["turnId"], turn["attemptId"])
        return env.codex.calls[-1].prompt

    first = create(0)
    assert "operating_feedback" not in fail(first)
    spfeedback.sync(wb, pid, lambda m: None)
    assert "operating_feedback" not in fail(
        wb.retry_free_chat(pid, first["turnId"], first["attemptId"], "retry0")
    )
    turn = create(1)
    assert "paired-release-1" in fail(turn)
    body.update(fixture(2))
    spfeedback.sync(wb, pid, lambda m: None)
    retry = wb.retry_free_chat(pid, turn["turnId"], turn["attemptId"], "retry1")
    prompt = fail(retry)
    assert "paired-release-1" in prompt and "paired-release-2" not in prompt
    for n in range(2, 12):
        assert "paired-release-2" in fail(create(n))
    assert len(calls) == 4
    assert wb.topic_researches(pid)["runs"][0]["feedback"]["version"] == 2


def test_click_coalescing(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    tasks = spfeedback.Tasks(env.wb)
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def pause(*args):
        calls.append(1)
        entered.set()
        release.wait(4)
        done.set()
        return "ok"

    monkeypatch.setattr(spfeedback, "sync", pause)
    assert tasks.view(pid)["remind"]
    assert not calls
    tasks.start(pid)
    assert entered.wait(2)
    assert tasks.start(pid)["busy"]
    release.set()
    assert done.wait(2) and len(calls) == 1


@pytest.mark.parametrize("status", [401, 403, 404, 503, 302, 200])
def test_http_failure_keeps_snapshot_and_hides_grant(tmp_path, monkeypatch, status):
    env, pid = bound_env(tmp_path)
    token = "sp2_" + "x" * 43
    with monkeypatch.context() as m:
        supply(m, env, pid)
        spfeedback.sync(env.wb, pid, lambda m: None)
    before = spfeedback.snapshot(env.wb, pid)
    calls = []

    def http(url, headers, timeout, follow_redirects):
        calls.append(url)
        assert headers["Authorization"] == "Bearer " + token and not follow_redirects
        return spfeedback.httpx.Response(
            status, headers={"location": "https://example.invalid/"}, text="<html>" + token
        )

    monkeypatch.setattr(spfeedback.httpx, "get", http)
    monkeypatch.setattr(env.wb.credentials, "get", lambda name: token)
    tasks = spfeedback.Tasks(env.wb)
    tasks.run(pid)
    view = tasks.view(pid)
    assert view["job"]["failed"] and token not in json.dumps(view)
    assert calls == [spfeedback.BASE + "/status"]
    assert before == spfeedback.snapshot(env.wb, pid)


def test_project_isolation_and_history_preview_guard(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    other = env.wb.create_project("marketing_tiktok", "独立营销")["projectId"]
    app = create_app(env.wb, inline_worker=True, token="offline")
    wakes = []
    monkeypatch.setattr(app.state.worker, "continue_changed", lambda: wakes.append(1))
    client = TestClient(app)
    root = "/api/social/projects/"
    headers = {"x-adw-token": "offline"}
    assert client.post(root + pid + "/sync").status_code == 403
    assert not client.get(root + other).json()["enabled"]
    assert client.post(root + other + "/bind", headers=headers).status_code == 422
    assert client.get(root + other + "/metrics").status_code == 404
    assert client.post(root + pid + "/later", headers=headers).status_code == 200
    assert not client.get(root + pid).json()["remind"]
    data = dict(project_id=spworks.PROJECT, batch="test", works=[])
    url = root + pid + "/history"
    preview = client.post(url, json=dict(mapping=data), headers=headers).json()
    data["batch"] = "changed"
    assert (
        client.post(
            url, json=dict(mapping=data, applyFingerprint=preview["fingerprint"]), headers=headers
        ).status_code
        == 409
    )
    with env.db() as db:
        assert not db.execute("SELECT * FROM sp_import").fetchall()
    assert not wakes and not env.codex.calls


def test_portable_copy_keeps_evidence_without_authorization(tmp_path, monkeypatch):
    from workbench.service import Workbench

    monkeypatch.delenv("ADW_ENV_FILE", raising=False)
    env, pid = bound_env(tmp_path)
    wb = env.wb
    token = "sp2_" + "a" * 43
    spfeedback.save_token(wb, pid, token)
    with monkeypatch.context() as m:
        supply(m, env, pid)
        spfeedback.sync(wb, pid, lambda m: None)
    run = wb.start_topic_research(pid, "小猫", "codex", "copy", candidate_count=1)
    env.codex.script = [quota_exhausted]
    wb.execute_free_chat(run["turnId"], run["attemptId"])
    out = tmp_path / "portable"
    wb.export_project_folder(pid, str(out))
    replica = Workbench(out, {})
    assert not replica.credentials.get(spfeedback.token_name(pid))
    assert token.encode() not in replica.db_path.read_bytes()
    assert replica.topic_researches(pid)["runs"][0]["feedback"]["version"] == 1
    assert spfeedback.Tasks(replica).view(pid)["bound"]


def test_cover_bytes_and_unverified_chapters(tmp_path, monkeypatch):
    from workbench.images import png_bytes

    env, pid = bound_env(tmp_path)
    key, sha, movie = package_fixture(env, pid, b"one movie")
    monkeypatch.setattr(
        spexport, "probe_video", lambda p: dict(hasVideo=True, duration=60, width=1600, height=900)
    )
    monkeypatch.setattr(
        spexport,
        "frozen_copy",
        lambda *a: dict(
            youtube=dict(description="A cat at 10:30.\nChapters:\n00:00 Start\n00:10 End\n#Cats")
        ),
    )
    export = lambda raw: spexport.export(env.wb, "episode", key, sha, cover=raw)
    with pytest.raises(Rejected):
        export(b"unreadable")
    first = export(png_bytes(2, 2))
    again = export(png_bytes(2, 2))
    assert again == first
    left = first["manifest"]
    right = export(png_bytes(3, 2))["manifest"]
    assert left["platforms"]["youtube"]["description"] == "A cat at 10:30.\n#Cats"
    assert right["delivery_uid"] != left["delivery_uid"] and right["version_uid"] == left["version_uid"]
    with ZipFile(spexport.archive_path(env.wb, left["delivery_uid"])) as package:
        assert package.read(left["covers"]["common"]) == png_bytes(2, 2)
        assert set(package.namelist()) == {"movie.mp4", "manifest.json", left["covers"]["common"]}


def test_regenerating_after_clip_change_does_not_mark_old_render(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    store = spexport.RemakeStore(env.wb.store.root, env.wb)
    sid = "rmk_older"
    state = dict(
        id=sid,
        projectId=pid,
        title="old",
        step=5,
        segments=[dict(id="s1")],
        videos={"s1": dict(videoPath="new")},
        finecut=dict(renderedAt=1, renderClips=["old"]),
    )
    store.save(state)
    monkeypatch.setattr(
        store, "_build_publish_copy", lambda state: dict(platforms={"youtube": dict(title="different")})
    )
    assert store.regenerate_publish_copy(sid)["publishCopyRender"] is None

    def change_render(state):
        state = store.load(sid)
        state["finecut"]["renderedAt"] = 2
        state["publishCopy"] = dict(title="current")
        store.save(state)
        raise ValueError("old request")

    monkeypatch.setattr(store, "_build_publish_copy", change_render)
    current = store.regenerate_publish_copy(sid)
    assert current["publishCopy"]["title"] == "current" and not current.get("publishCopyError")


@pytest.mark.parametrize("mode", ["episode", "remake"])
def test_inline_binding_safely_exports_without_grant(tmp_path, monkeypatch, mode):
    env = Env(tmp_path)
    wb = env.wb
    pid = wb.create_project("puggy", "同名项目")["projectId"]
    other = wb.create_project("puggy", "另一个日常项目")["projectId"]
    monkeypatch.setattr(
        spexport, "probe_video", lambda path: dict(hasVideo=True, width=900, height=1600, duration=61)
    )
    monkeypatch.setattr(spfeedback, "fetch", lambda *a: pytest.fail("导出禁止请求运营反馈"))
    if mode == "episode":
        key, sha, movie = package_fixture(env, pid, b"movie")
        lookup = key
        monkeypatch.setattr(spexport, "frozen_copy", lambda *args: {})
    else:
        store = spexport.RemakeStore(wb.store.root, wb)
        key, sha, lookup = "rmk_no_copy", "1", pid
        movie = store._dir(key) / "finecut" / (key + "_成片.mp4")
        movie.parent.mkdir(parents=True)
        movie.write_bytes(b"movie")
        store.save(
            dict(
                id=key,
                projectId=pid,
                title="无对应文案",
                step=5,
                segments=[],
                videos={},
                finecut=dict(
                    outputVideo=str(movie), renderedAt=1, renderClips=[], renderSha256=sha256_bytes(b"movie")
                ),
            )
        )
    app = create_app(wb, inline_worker=True, token="local")
    client = TestClient(app, headers={"x-adw-token": "local"})
    route = "/api/social/enabled/" + mode + "/" + lookup
    before = client.get(route).json()
    assert before["enabled"] and not before["bound"] and before["projectId"] == pid
    export = lambda **opts: client.post(
        "/api/social/export", data=dict(mode=mode, key=key, selected=sha, **opts)
    )
    assert export().status_code == 422 and export(bindProject=other).status_code == 409
    assert not client.get(route).json()["bound"]
    with env.db() as db:
        assert not db.execute("SELECT * FROM sp_package").fetchall()
    first = export(bindProject=pid, kind="video")
    assert first.status_code == 200, first.text
    assert client.get(route).json()["bound"] and first.json()["manifest"]["platforms"] == {
        "facebook": {"kind": "video"}
    }
    assert export(kind="video").json() == first.json()
    pkg = first.json()
    assert "folder" not in pkg and pkg["filename"].endswith(".zip")
    url = "/api/social/download/" + pkg["manifest"]["delivery_uid"]
    response = client.get(url, params={"name": pkg["name"]})
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    disposition = unquote(response.headers["content-disposition"])
    assert disposition.startswith("attachment;") and pkg["filename"] in disposition
    with ZipFile(BytesIO(response.content)) as z:
        assert z.testzip() is None and set(z.namelist()) == {"manifest.json", "movie.mp4"}
        assert json.loads(z.read("manifest.json")) == pkg["manifest"]
        assert sha256_bytes(z.read("movie.mp4")) == pkg["manifest"]["video"]["sha256"]
    assert client.get(url).content == response.content
    part = client.get(url, headers={"Range": "bytes=0-3"})
    assert part.status_code == 206 and part.content == response.content[:4]
    assert len(list((wb.store.root / "发布包").iterdir())) == 1
    reel = export().json()
    assert (
        not reel["manifest"]["platforms"]
        and reel["manifest"]["version_uid"] == first.json()["manifest"]["version_uid"]
    )
    assert reel["manifest"]["delivery_uid"] != first.json()["manifest"]["delivery_uid"]
    assert client.post("/api/social/projects/" + other + "/bind").status_code == 409
    assert not env.codex.calls and not env.ag.calls


def test_static_cover_preflight_without_writes(tmp_path, monkeypatch):
    from io import BytesIO
    import struct, zlib
    from PIL import Image

    env, pid = bound_env(tmp_path)
    key, sha, _ = package_fixture(env, pid, b"movie")
    monkeypatch.setattr(spexport, "probe_video", lambda p: pytest.fail("坏封面不应读片"))

    def picture(fmt, **opts):
        raw = BytesIO()
        Image.new("RGB", (48, 48), "red").save(raw, fmt, **opts)
        return raw.getvalue()

    for fmt in ("JPEG", "PNG", "WEBP"):
        assert spexport.cover_file(picture(fmt))["common"]
    animated = picture("PNG", save_all=True, append_images=[Image.new("RGB", (48, 48), "blue")], duration=100)
    large = bytearray(picture("PNG"))
    large[16:24] = struct.pack(">II", 8001, 5000)
    large[29:33] = struct.pack(">I", zlib.crc32(large[12:29]))
    for raw, reason in (
        (animated, "静态单帧"),
        (large, "4000 万"),
        (picture("JPEG")[:-5], "损坏"),
        (bytes(20 * 1024**2 + 1), "20 MiB"),
    ):
        with pytest.raises(Rejected, match=reason):
            spexport.export(env.wb, "episode", key, sha, cover=bytes(raw))
    with env.db() as db:
        assert not db.execute("SELECT * FROM sp_package").fetchall()
        assert not db.execute("SELECT * FROM sp_edition").fetchall()
    assert not (env.wb.store.root / "发布包").exists()


def test_research_reference_does_not_enter_production_or_change_accepted_story(tmp_path, monkeypatch):
    from test_topic_summaries import card, SUMMARY
    from workbench.topicresearch import distinct_cards

    env, pid = bound_env(tmp_path)
    wb = env.wb
    calls, body = supply(monkeypatch, env, pid)
    spfeedback.sync(wb, pid, lambda _: None)
    idea = card()
    assert distinct_cards([card("重复", premise=SUMMARY), idea], [SUMMARY]) == [idea]
    env.codex.script = [lambda req: dict(candidates=[idea])]
    turn = wb.start_topic_research(pid, "车站里的故事", "codex", "new", candidate_count=1)
    wb.execute_free_chat(turn["turnId"], turn["attemptId"])
    assert "paired-release-1" in env.codex.calls[0].prompt
    tid = wb.accept_research_topic(pid, turn["turnId"], 0, "研01", "choose")["topicId"]
    eid = wb.create_episode(pid, "E01")["episodeId"]
    wb.start_episode(eid, "topic", wb.executor_defaults(), topic_id=tid)

    def evidence():
        view = wb.episode_view(eid)
        with env.db() as db:
            return (
                wb._source_text(db, view["kickoff"]),
                [(a["stage"], a["adopted_version_id"]) for a in view["artifacts"]],
                list(db.execute("SELECT * FROM topic_summary")),
                list(db.execute("SELECT * FROM task")),
            )

    before = evidence()
    assert "paired-release-" not in before[0] and "operating_feedback" not in before[0]
    assert "共同完成表演" in before[0]
    body.update(fixture(2))
    spfeedback.sync(wb, pid, lambda _: None)
    assert before == evidence() and len(env.codex.calls) == 1 and len(calls) == 4
    assert not env.ag.calls and not env.claude.calls


def test_partial_retry_after_new_feedback_only_requests_missing_card(tmp_path, monkeypatch):
    from test_topic_summaries import card
    from workbench.service import Workbench

    env, pid = bound_env(tmp_path)
    wb = env.wb
    calls, body = supply(monkeypatch, env, pid)
    spfeedback.sync(wb, pid, lambda _: None)
    first = wb.start_topic_research(pid, "车站里的故事", "codex", "partial", candidate_count=2)
    env.codex.script = [lambda req: dict(candidates=[card("追回行李")]), quota_exhausted]
    wb.execute_free_chat(first["turnId"], first["attemptId"])
    original = wb.topic_researches(pid)["runs"][0]
    assert original["status"] == "waiting_quota" and original["completedCount"] == 1
    body.update(fixture(2))
    spfeedback.sync(wb, pid, lambda _: None)
    wb = Workbench(wb.store.root, wb.executors)
    retry = wb.retry_free_chat(pid, first["turnId"], first["attemptId"], "resume")
    env.codex.script = [lambda req: dict(candidates=[card("猫咪搭车", "MILO 为末班车找回了失踪的司机。")])]
    wb.execute_free_chat(retry["turnId"], retry["attemptId"])
    result = wb.topic_researches(pid)["runs"][0]
    assert result["status"] == "succeeded", result
    assert [req.schema["properties"]["candidates"]["minItems"] for req in env.codex.calls] == [2, 1, 1]
    assert [c["title"] for c in result["candidates"]] == ["追回行李", "猫咪搭车"]
    assert result["feedback"] == original["feedback"] and "paired-release-2" not in env.codex.calls[-1].prompt
    assert len(calls) == 4 and not wb.topics(pid)


@pytest.mark.parametrize("size", [52, 500])
def test_single_project_download_at_any_size(tmp_path, monkeypatch, size):
    env, pid = bound_env(tmp_path)
    wb = env.wb
    tasks = spfeedback.Tasks(wb)
    payload = fixture()
    payload["works"].extend(dict(work_uid=f"W{n:03d}", outcomes=[]) for n in range(9, size + 1))
    state = status()
    calls = []

    def get(url, headers, timeout, follow_redirects):
        calls.append(url)
        assert not follow_redirects
        assert headers == {"Authorization": "Bearer isolated", **({} if url.endswith("/status") else {"Accept": spfeedback.ACCEPT})}
        return spfeedback.httpx.Response(200, json=state if url.endswith("/status") else payload)

    monkeypatch.setattr(wb.credentials, "get", lambda name: "isolated")
    monkeypatch.setattr(spfeedback.httpx, "get", get)
    assert tasks.view(pid)["remind"]
    assert not calls
    tasks.run(pid)
    assert not tasks.view(pid)["job"]["failed"]
    base = spfeedback.BASE
    assert calls == [base + "/status", base + "/versions/1"]
    assert json.loads(spfeedback.snapshot(wb, pid)["body"]) == payload
    state["freshness"][0].update(delayed=True, reason="rate_limited")
    tasks.run(pid)
    view = tasks.view(pid)
    assert view["freshness"] == state["freshness"] and not view["remind"]
    monkeypatch.setattr(spfeedback, "today", lambda: "2099-02-09")
    assert tasks.view(pid)["remind"]
    with env.db() as db:
        ev = spanalysis.evidence(db, pid)
        assert ev["directions"] == payload["directions"]
        assert "references" not in ev and "references" not in payload
        assert ev["freshness"] == state["freshness"]
        assert ev["works"] == [w for w in payload["works"] if w["outcomes"]]
        for table in ("sp_work", "sp_edition", "topic", "episode"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchall()
    assert calls == [base + "/status", base + "/versions/1", base + "/status"]
    assert not env.codex.calls and not env.ag.calls


@pytest.mark.parametrize(
    "fault", ["project", "version", "schema", "raw", "repeat", "reference", "weight", "date"]
)
def test_broken_project_result_cannot_replace_valid_copy(tmp_path, monkeypatch, fault):
    env, pid = bound_env(tmp_path)
    calls, body = supply(monkeypatch, env, pid)
    tasks = spfeedback.Tasks(env.wb)
    tasks.run(pid)
    before = spfeedback.snapshot(env.wb, pid)
    body.update(fixture(2))
    if fault == "project":
        body["project_id"] = "other"
    if fault == "version":
        monkeypatch.setattr(
            spfeedback, "fetch", lambda token, path: (status(3) if path == "/status" else body, None)
        )
    if fault == "schema":
        body["schema_version"] = "1.0"
    if fault == "raw":
        body["works"][0]["targets"] = [{"account": "forbidden"}]
    if fault == "repeat":
        body["works"].append(body["works"][0])
    if fault == "reference":
        body["directions"][0]["counter_work_uid"] = "foreign"
    if fault == "weight":
        body["directions"][0]["weight"] = 2
    if fault == "date":
        body["generated_at"] = "2026-12-01"
    tasks.run(pid)
    assert tasks.view(pid)["job"]["failed"]
    assert spfeedback.snapshot(env.wb, pid) == before and before["version"] == 1
    assert len(calls) <= 4


def test_withdrawal_precedes_fetch_and_survives_failure(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    tasks = spfeedback.Tasks(env.wb)
    state = status()
    calls = []

    def get(url, **kw):
        calls.append(url)
        if url.endswith("/status"):
            return spfeedback.httpx.Response(200, json=state)
        if url.endswith("/2"):
            raise spfeedback.httpx.ReadTimeout("interrupted")
        if url.endswith("/3"):
            return spfeedback.httpx.Response(410)
        return spfeedback.httpx.Response(200, json=fixture(state["version"]))

    monkeypatch.setattr(env.wb.credentials, "get", lambda n: "isolated")
    monkeypatch.setattr(spfeedback.httpx, "get", get)

    def run(s, n):
        state.update(s)
        old = len(calls)
        tasks.run(pid)
        assert len(calls) == old + n
        return tasks.view(pid)

    assert run(status(None), 1)["version"] is None
    assert run(status(), 2)["version"] == 1
    assert run(status(2), 2)["version"] == 1
    assert run(status(2, 1), 2)["withdrawn"]
    assert spfeedback.snapshot(env.wb, pid) is None
    assert run(status(1), 1)["job"]["failed"]
    assert run(status(3, 1), 2)["withdrawn"]
    assert run(status(3), 1)["job"]["failed"]
    with env.db() as db:
        assert not spanalysis.evidence(db, pid)["directions"]
    assert run(status(4, 3), 2)["version"] == 4
    assert run(status(None, 4), 1)["withdrawn"]
    assert run(status(4, 0), 1)["withdrawn"]
    assert run(status(5, 4), 2)["version"] == 5


def test_old_grant_or_wrong_status_never_downloads(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    with pytest.raises(Rejected, match="V2"):
        spfeedback.save_token(env.wb, pid, "sp1_" + "a" * 43)
    calls = []
    monkeypatch.setattr(env.wb.credentials, "get", lambda name: "isolated")
    for invalid in (
        dict(project_id="elsewhere"),
        dict(schema_version="1.0"),
        dict(status="not_ready"),
        dict(version=True),
    ):

        def fetch(token, path):
            calls.append(path)
            return dict(status(), **invalid), None

        monkeypatch.setattr(spfeedback, "fetch", fetch)
        with pytest.raises(Rejected):
            spfeedback.sync(env.wb, pid, lambda msg: None)
    assert calls == ["/status"] * 4
    assert spfeedback.snapshot(env.wb, pid) is None


def test_examples_lookup_is_local_scoped_and_does_not_score(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    wb = env.wb
    other = wb.create_project("puggy", "另一个项目")["projectId"]
    topic = wb.add_topic(pid, "N36", "旧作")["topicId"]
    calls, body = supply(monkeypatch, env, pid)
    body["directions"][0].update(weight=-0.73)
    sid = "rmk_example"
    state = Path(wb.store.root) / "remake_sessions" / sid / "state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(dumps(dict(projectId=pid, id=sid, title="改编的标题", publishingWork="W002")))
    with transaction(wb.db_path) as db:
        db.execute("insert into sp_binding values(?,?)", (other, "another"))
        db.execute("insert into sp_work values(?,?,?,?)", (other, "W008", None, "remake:" + sid))
        db.execute("insert into topic_summary values(?,?,?)", (pid, "N36", "已存的创意摘要"))
        spworks.identity(db, pid, "history:" + topic, topic, saved="W001")
        spworks.identity(db, pid, "remake:" + sid, saved="W002")
        for digest in ("a", "b"):
            spworks.edition(db, pid, "W001", digest * 64, 10)
        db.execute("CREATE TABLE sp_target(secret TEXT)")
        db.execute("INSERT INTO sp_target VALUES('never-use-this')")
        db.execute("CREATE TABLE sp_snapshot(project_id TEXT,body TEXT,analysis TEXT)")
        db.execute("INSERT INTO sp_snapshot VALUES(?,?,?)", (pid, "old-v1", "not-json"))
        assert spanalysis.evidence(db, pid)["version"] is None
    spfeedback.sync(wb, pid, lambda msg: None)
    with env.db() as db:
        seen = []
        db.set_trace_callback(seen.append)
        ev = spanalysis.evidence(db, pid, root=wb.store.root)
        assert ev["directions"] == body["directions"]
        assert ev["works"][0]["code"] == "N36" and ev["works"][0]["summary"] == "已存的创意摘要"
        assert ev["works"][1]["title"] == "改编的标题"
        assert len(ev["works"]) == 8 and set(ev["works"][-1]) == {"work_uid", "outcomes"}
        assert not spanalysis.evidence(db, other, root=wb.store.root)["works"]
        state.write_text(dumps(dict(projectId=other, id=sid, title="别的项目")))
        assert "title" not in spanalysis.evidence(db, pid, root=wb.store.root)["works"][1]
        assert not any(
            name in q
            for name in ("sp_target", "sp_snapshot", "topic_publication", "sp_edition")
            for q in seen
        )
        assert db.execute("select * from sp_target").fetchone()[0] == "never-use-this"
    assert not env.ag.calls and not env.codex.calls and len(calls) == 2


def test_outcomes_without_directions_link_to_story_and_explain_creative_choice(tmp_path, monkeypatch):
    from test_topic_summaries import card

    env, pid = bound_env(tmp_path)
    wb = env.wb
    calls, body = supply(monkeypatch, env, pid)
    topic = wb.add_topic(pid, "研040", "旧故事正文")["topicId"]
    with transaction(wb.db_path) as db:
        db.execute("insert into topic_summary values(?,?,?)", (pid, "研040", "两猫争着给纪念牌盖爪印。"))
        spworks.identity(db, pid, "history:" + topic, topic, saved="W001")
    body.update(directions=[], works=[
        dict(work_uid="W001", outcomes=[
            dict(scope="instagram", window="D1", weight=50, state="uncompared"),
            dict(scope="youtube", window="D7", weight=78, state="scored")]),
        dict(work_uid="remote", outcomes=[dict(scope="youtube", window="D1", weight=50, state="uncompared")]),
        dict(work_uid="empty", outcomes=[]),
    ])
    spfeedback.sync(wb, pid, lambda _: None)
    turn = wb.start_topic_research(pid, "随意生成一个", "antigravity", "first", candidate_count=2)
    reason = "借鉴争着留印的动机，把争夺改成合作修钟。"
    env.ag.script = [
        lambda req: dict(candidates=[dict(card(), feedback_use=dict(sources=["F1"], reason=reason))]),
        quota_exhausted,
    ]
    wb.execute_free_chat(turn["turnId"], turn["attemptId"])
    before = wb.topic_researches(pid)["runs"][0]
    assert before["completedCount"] == 1
    frozen = before["feedback"]
    assert frozen["works"] == [dict(body["works"][0], code="研040", summary="两猫争着给纪念牌盖爪印。"),
                               body["works"][1]]
    assert not frozen["directions"] and "references" not in frozen
    body.update(fixture(2))
    spfeedback.sync(wb, pid, lambda _: None)
    retry = wb.retry_free_chat(pid, turn["turnId"], turn["attemptId"], "retry")
    env.ag.script = [lambda req: dict(candidates=[dict(card("新方向", "两猫去搭末班车。"),
                                                       feedback_use=dict(sources=[], reason="这次探索新方向。"))])]
    wb.execute_free_chat(retry["turnId"], retry["attemptId"])
    run = wb.topic_researches(pid)["runs"][0]
    assert run["status"] == "succeeded" and run["feedback"] == frozen
    assert [c["feedbackUse"] for c in run["candidates"]] == [
        dict(reason=reason, sources=[dict(group="works", index=0, outcome=0, work_uid="W001",version=1,
                                             **frozen["works"][0]["outcomes"][0])]),
        dict(reason="这次探索新方向。", sources=[])]
    assert len(calls) == 4 and len(env.ag.calls) == 3 and not env.codex.calls
    for request in env.ag.calls:
        assert "feedback_use" in request.schema["properties"]["candidates"]["items"]["required"]
        assert "旧故事正文" not in request.prompt and "paired-release-2" not in request.prompt
        entry = request.prompt.split("===== operating_feedback · ", 1)[1].split("\n\n=====", 1)[0]
        material = json.loads(entry[entry.index("{"):])
        assert material["works"][0]["outcomes"] == [dict(o,cite_id=f"F{i}") for i,o in enumerate(frozen["works"][0]["outcomes"],1)]
        assert material["works"][1]["outcomes"] == [dict(frozen["works"][1]["outcomes"][0],cite_id="F3")]
    tid = wb.accept_research_topic(pid, retry["turnId"], 0, "新01", "take")["topicId"]
    with env.db() as db:
        digest = db.execute("select * from topic_source where topic_id=?", (tid,)).fetchone()[2]
        text = wb.store.read_blob(digest).decode()
        assert reason not in text and "feedbackUse" not in text and "27,894" not in text
        assert db.execute("select count(*) from sp_work").fetchone()[0] == 1


def test_cumulative_window_preserves_publisher_scores_and_direction(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    calls, body = supply(monkeypatch, env, pid)
    body["rule_version"] = "paired-v2+work-percentiles-v1"
    body["works"][0]["outcomes"].extend([
        dict(scope="facebook", window="latest", weight=70, state="scored"),
        dict(scope="instagram", window="latest", weight=60, state="scored"),
        dict(scope="all", window="latest", weight=65, state="scored"),
    ])
    body["directions"][0]["window"] = "latest"
    spfeedback.sync(env.wb, pid, lambda _: None)
    turn = env.wb.start_topic_research(pid, "研究一个故事", "codex", "cumulative", candidate_count=1)
    env.codex.script = [quota_exhausted]
    env.wb.execute_free_chat(turn["turnId"], turn["attemptId"])
    assert "累计（latest）单独参考" in env.codex.calls[-1].prompt
    feedback = env.wb.topic_researches(pid)["runs"][0]["feedback"]
    assert feedback["works"][0]["outcomes"] == body["works"][0]["outcomes"]
    assert feedback["directions"] == body["directions"]
    assert len(calls) == 2
    for item in (body["works"][0]["outcomes"][1], body["directions"][0]):
        item["window"] = "unknown"
        with pytest.raises(Rejected):
            spfeedback.validate(body, body["version"])
        item["window"] = "latest"


def test_work_percentiles_are_separate_from_signed_directions_on_retry(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    wb = env.wb
    calls, body = supply(monkeypatch, env, pid)
    body["rule_version"] = "paired-v2+work-percentiles-v1"
    body["directions"][0].update(weight=-1)
    outcomes = [
        dict(scope="instagram", window="D1", weight=93.75, state="scored"),
        dict(scope="youtube", window="D1", weight=68.75, state="scored"),
        dict(scope="all", window="D1", weight=81.25, state="scored"),
        dict(scope="youtube", window="D7", weight=50, state="uncompared"),
    ]
    body["works"][0]["outcomes"] = outcomes
    spfeedback.sync(wb, pid, lambda _: None)
    turn = wb.start_topic_research(pid, "研究一个故事", "codex", "scores", candidate_count=1)
    env.codex.script = [quota_exhausted, quota_exhausted, quota_exhausted]
    wb.execute_free_chat(turn["turnId"], turn["attemptId"])
    first = wb.topic_researches(pid)["runs"][0]["feedback"]
    assert first["works"][0]["outcomes"] == outcomes and first["directions"][0]["weight"] == -1
    body.update(fixture(2))
    spfeedback.sync(wb, pid, lambda _: None)
    retry = wb.retry_free_chat(pid, turn["turnId"], turn["attemptId"], "resume-scores")
    wb.execute_free_chat(retry["turnId"], retry["attemptId"])
    for req in env.codex.calls:
        for clause in ("仅方向建议 D", "单片表现分", "不推断播放", "首日与第七日分开参考", "不能把单片高分",
                       "无同组对照", "不能当作跨平台证据", "不计算、合并或改写权重"):
            assert clause in req.prompt
        for outcome in outcomes:
            assert req.prompt.count('"weight":'+str(outcome["weight"])+',') == 1
    fresh = wb.start_topic_research(pid, "研究一个故事", "codex", "unscored", candidate_count=1)
    wb.execute_free_chat(fresh["turnId"], fresh["attemptId"])
    assert len(env.codex.calls) == 3 and len(calls) == 4
    assert "93.75" not in env.codex.calls[-1].prompt and "paired-release-2" in env.codex.calls[-1].prompt


def test_feedback_explanation_cannot_claim_others_or_invent_a_source():
    from test_topic_summaries import card
    from workbench import topicresearch

    refs = {"R1": ("导演", "一个故事")}
    sources = topicresearch.feedback_sources(fixture())
    for ids, reason in [(["F900"], "不在这轮"), (["R1"], "这是导演要求"), (["X1"], "禁止外部参考"), (["D1"], " ")]:
        idea = dict(card(), feedback_use=dict(sources=ids, reason=reason))
        with pytest.raises(Rejected):
            topicresearch.research_reply(dict(candidates=[idea]), refs, 1, sources)
    idea = dict(card(), feedback_use=dict(sources=["D1", "F1"], reason="只借鉴场景与动机。"))
    saved = json.loads(topicresearch.research_reply(dict(candidates=[idea]), refs, 1, sources))[0]
    assert saved["feedbackUse"]["sources"] == [dict(group="directions", index=0, version=1,**fixture()["directions"][0]),
        dict(group="works", index=0, outcome=0,version=1,work_uid="W001",**fixture()["works"][0]["outcomes"][0])]
    assert saved["source"] == "导演"


def test_compact_history_only_exact_sources_and_batch(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    topic = env.wb.add_topic(pid, "T12", "旧作")["topicId"]
    work = dict(
        work_uid="old",
        topic_id=topic,
        topic_code="T12",
        episode_id=None,
        episode_code=None,
        versions=[dict(version_uid=v, sha256=v * 64, bytes=100) for v in ("a", "b")],
    )
    data = dict(project_id=spworks.PROJECT, batch="compact", works=[work])
    old = copy.deepcopy(data)
    old["works"][0]["versions"][0]["targets"] = []
    monkeypatch.setattr(spworks, "LEGACY_SOURCES", {spworks.digest([pid, "episode:old"])})
    with transaction(env.wb.db_path) as db:
        before = db.total_changes
        with pytest.raises(Rejected):
            spworks.mapping(db, pid, old, apply=True)
        with pytest.raises(Conflict):
            spworks.identity(db, pid, "episode:old", topic, historical=True)
        assert db.total_changes == before
        new = spworks.identity(db, pid, "episode:new", topic, historical=True)
        assert new and spworks.identity(db, pid, "episode:new", topic, historical=True) == new
        assert spworks.mapping(db, pid, data, apply=True)["inserted"] == 3
        work["versions"].pop()
        with pytest.raises(Conflict):
            spworks.mapping(db, pid, data, apply=True)
        assert db.execute("select count(*) from sp_edition").fetchone()[0] == 2


def test_old_evidence_never_replays_operational_fields():
    from workbench.topicresearch import feedback_entry

    old = dict(
        version=1,
        platform="all",
        coverage=["private-id"],
        raw=["private-id"],
        groups=[dict(status="中性", examples=[["N36"], []], samples=[1, 0], account="private-id")],
        references=[dict(reason="保留的参考", remote="private-id")],
    )
    before = copy.deepcopy(old)
    text = feedback_entry(old)["text"]
    assert "N36" not in text and "保留的参考" not in text and "private-id" not in text and before == old


@pytest.mark.parametrize("mode", ["references", "one_platform", "youtube", "empty"])
def test_research_with_partial_or_empty_results_is_offline(tmp_path, monkeypatch, mode):
    from test_topic_summaries import card

    env, pid = bound_env(tmp_path)
    calls, body = supply(monkeypatch, env, pid)
    if mode == "references":
        with pytest.raises(Rejected):
            spfeedback.validate(dict(body,references=[dict(reason="禁止传入")]),1)
    if mode == "one_platform":
        body["directions"] = body["directions"][:1]
    else:
        body.update(works=[], directions=[])
    if mode == "youtube":
        body["works"] = [
            dict(work_uid="foreign", outcomes=[dict(scope="youtube", window="D7", weight=None, state="unavailable")])
        ]
    spfeedback.sync(env.wb, pid, lambda msg: None)
    run = env.wb.start_topic_research(pid, "车站里的故事", "codex", "research", candidate_count=1)
    env.codex.script = [lambda req: dict(candidates=[card("下一班车")])]
    env.wb.execute_free_chat(run["turnId"], run["attemptId"])
    result = env.wb.topic_researches(pid)["runs"][0]
    assert result["status"] == "succeeded"
    assert result["feedback"]["directions"] == body["directions"]
    assert result["feedback"]["works"] == body["works"]
    assert "references" not in result["feedback"]
    assert "禁止传入" not in env.codex.calls[0].prompt
    assert ("unavailable" in env.codex.calls[0].prompt) == (mode == "youtube")
    assert calls == ["/status", "/versions/1"] and len(env.codex.calls) == 1


def test_zip_coexists_with_previous_folder_and_refuses_damaged_or_unknown_files(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    wb = env.wb
    key, sha, _ = package_fixture(env, pid, b"archive")
    monkeypatch.setattr(
        spexport, "probe_video", lambda p: dict(hasVideo=True, duration=61, width=900, height=1600)
    )
    uid = "a" * 32
    from uuid import UUID

    monkeypatch.setattr(spexport, "uuid4", lambda: UUID(hex=uid))
    old = wb.store.root / "发布包" / uid
    old.mkdir(parents=True)
    (old / "manifest.json").write_bytes(b"historic")
    pkg = spexport.export(wb, "episode", key, sha)
    assert pkg["manifest"]["delivery_uid"] == uid
    client = TestClient(create_app(wb, inline_worker=True, token="offline"))
    root = "/api/social/download/"
    assert client.get(root + "b" * 32).status_code == 404
    assert client.get(root + "not-a-package").status_code == 422
    response = client.get(root + uid, params={"name": "../../标题\r\n/测试"})
    assert response.status_code == 200
    disposition = unquote(response.headers["content-disposition"])
    assert "/" not in disposition and "\r" not in disposition and "\n" not in disposition
    archive = spexport.archive_path(wb, uid)
    archive.write_bytes(b"damaged")
    assert client.get(root + uid).status_code == 409
    with pytest.raises(Conflict):
        spexport.export(wb, "episode", key, sha)
    assert archive.read_bytes() == b"damaged"
    assert (old / "manifest.json").read_bytes() == b"historic"
    assert not env.codex.calls and not env.ag.calls


def test_project_conclusions_without_combined_weight_reach_research_together(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    wb = env.wb
    calls, body = supply(monkeypatch, env, pid)
    body["works"] = [
        dict(work_uid="shared", outcomes=[
            dict(scope="instagram", window="D1", weight=39.23, state="scored"),
            dict(scope="youtube", window="D7", weight=88.12, state="scored"),
        ]),
        dict(work_uid="another", outcomes=[dict(scope="youtube", window="D1", weight=75.43, state="scored")]),
        dict(work_uid="empty", outcomes=[]),
    ]
    body["directions"] = []
    with pytest.raises(Rejected):
        spfeedback.validate(dict(body,references=[dict(ref_uid="R9",scope="instagram",reason="场景创意参考",avoid="避免重复")]),1)
    spfeedback.sync(wb, pid, lambda _: None)
    run = wb.start_topic_research(pid, "车站", "codex", "all-sites", candidate_count=1)
    env.codex.script = [quota_exhausted]
    wb.execute_free_chat(run["turnId"], run["attemptId"])
    frozen = wb.topic_researches(pid)["runs"][0]["feedback"]
    assert frozen["platform"] == "project"
    assert frozen["works"] == body["works"][:2] and not frozen["directions"]
    assert "references" not in frozen
    prompt = env.codex.calls[-1].prompt
    assert "场景创意参考" not in prompt
    for phrase in ("39.23","88.12","75.43"):
        assert prompt.count(phrase) == 1
    assert calls == ["/status", "/versions/1"] and len(env.codex.calls) == 1


def test_existing_single_platform_round_retries_with_its_original_evidence(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    wb = env.wb
    calls, body = supply(monkeypatch, env, pid)
    spfeedback.sync(wb, pid, lambda _: None)
    legacy = dict(schema_version="2.0", version=1, platform="facebook", directions=[], works=[],
                  references=[dict(ref_uid="R7", scope="facebook", reason="旧轮锁定参考", avoid="")])
    with monkeypatch.context() as m:
        m.setattr(spanalysis, "evidence", lambda *args, **kw: copy.deepcopy(legacy))
        run = wb.start_topic_research(pid, "车站", "codex", "old-round", candidate_count=1)
    env.codex.script = [quota_exhausted]
    wb.execute_free_chat(run["turnId"], run["attemptId"])
    body.update(fixture(2))
    spfeedback.sync(wb, pid, lambda _: None)
    retry = wb.retry_free_chat(pid, run["turnId"], run["attemptId"], "retry-old")
    env.codex.script = [quota_exhausted]
    wb.execute_free_chat(retry["turnId"], retry["attemptId"])
    prompt = env.codex.calls[-1].prompt
    assert "旧轮锁定参考" not in prompt and "paired-release-2" not in prompt
    assert wb.topic_researches(pid)["runs"][0]["feedback"] == spanalysis.creative_only(legacy)
    assert calls == ["/status", "/versions/1", "/status", "/versions/2"]
