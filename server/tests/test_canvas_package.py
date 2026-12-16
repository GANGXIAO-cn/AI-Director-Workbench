"""An isolated, frozen delivery with the same segment sizes as a two-part HappyWan film."""
import json
import zipfile

import pytest

from helpers import Env
from workbench import h3export
from workbench.errors import Rejected
from workbench.images import png_bytes
from workbench.storage import canonical, sha256_bytes


def canvas_delivery(tmp_path, channel="fal"):
    env = Env(tmp_path)
    wb = env.wb
    with env.db() as db:
        if db.execute("SELECT 1 FROM delivery WHERE id='canvas-test'").fetchone():
            return env, "canvas-test"
    _, eid = env.new_episode(spec_overrides=dict(videoProfileId="happywan", videoChannel=channel,
                                                skipVideoGeneration=channel == "none"))
    did = "canvas-test"
    root = wb.store.root / did
    root.mkdir()
    files = {}

    def put(name, data):
        (root / name).write_bytes(data)
        files[name] = sha256_bytes(data)
        return files[name]

    put("00_图文对照.html", b"<p>Canvas fixture</p>")
    assets = []
    for i in range(1, 11):
        name = f"ref-{i}.png"
        assets.append(dict(id=f"ref-{i}", path=name, name=name, type="image", origin="new", version="v1",
                           sha256=put(name, png_bytes(64, 64, (10*i, 45, 95)))))
    segments = []
    for sid, seconds, order in [("seg-01", 44, range(1, 11)), ("seg-05", 21, range(10, 1, -1))]:
        refs = [dict(asset_id=f"ref-{n}", label=f"图片{i}", upload_order=i) for i, n in enumerate(order, 1)]
        text = (f"Reference media:\nImage 1 and Image {len(refs)}\nStory and camera:\nFollow Image 2.\n"
                'Shots:\nWalk.\nSound:\n"Image 99"\nMusic:\nNone')
        put(sid+".txt", text.encode())
        segments.append(dict(id=sid, duration_s=seconds, prompt=sid+".txt", prompt_format="happywan",
                             references=refs, generation_settings=dict(resolution="480p", audio=True)))
    episode = dict(schema_version=2, episode_id="E01", english_title="Canvas test", aspect_ratio="9:16",
                   videoChannel=channel, videoProfile=dict(format="happywan"), assets=assets, segments=segments)
    put("episode.json", canonical(episode))
    registry = canonical(dict(deliveryId=did, scope="full", files=files))
    (root / "manifest.json").write_bytes(registry)
    with env.db() as db:
        db.execute("INSERT INTO delivery VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (did, eid, "full", json.dumps([s["id"] for s in segments]), sha256_bytes(registry),
                    did, "deliverable", "{}", "fixture", wb.clock()))
    return env, did


@pytest.mark.parametrize("channel", ["fal", "none"])
def test_canvas_full_and_subset(tmp_path, channel):
    env, did = canvas_delivery(tmp_path, channel)
    wb = env.wb
    ids = ["seg-01", "seg-05"]
    preview = wb.package_preview(did, ids)
    with env.db() as db:
        assert not db.execute("SELECT 1 FROM package").fetchone()
    assert [s["params"]["duration"] for s in preview["segments"]] == [44, 21]
    result = wb.package(did, ids, "full", expected_preview=preview["previewHash"])
    with zipfile.ZipFile(result["path"]) as archive:
        project = json.loads(archive.read("project.json"))
    assert project["scope"] == "episode" and len(project["assets"]) == 10
    assert [len(s["refs"]) for s in project["segments"]] == [10, 9]
    for seg, row in zip(project["segments"], preview["segments"], strict=True):
        assert seg["mode"] == row["mode"] == "happywan"
        assert seg["params"] == row["params"]
        assert seg["params"]["resolution"] == "480p" and seg["params"]["audio"] is True
        assert "instanceType" not in seg["params"] and "seed" not in seg["params"]
        assert seg["prompt"] == (wb.store.root/did/(seg["id"]+".txt")).read_text()
    assert project["segments"][1]["refs"][0]["assetId"] == "ref-10"
    assert wb.package(did, ids, "full", expected_preview=preview["previewHash"])["packageId"] == result["packageId"]
    with pytest.raises(Rejected, match="重新预览"):
        wb.package(did, ids, "changed", {"resolution":"720p"}, preview["previewHash"])
    with pytest.raises(Rejected, match="5–15"):
        wb.package_preview(did, ids, canvas_mode="h3")
    for bad in ({"resolution":"768p"}, {"seed":3}, {"instanceType":"plus"}):
        with pytest.raises(Rejected):
            wb.package_preview(did, ids, bad)
    override = dict(resolution="720p", audio=False, candidates=2)
    subset = wb.package(did, ["seg-05"], "subset", {"resolution":"1080p"},
                        segment_overrides={"seg-05":override}, canvas_mode="happywan")["project"]
    assert subset["scope"] == "segments" and len(subset["assets"]) == 9
    assert subset["segments"][0]["params"] == dict(override, duration=21, ratio="9:16")
    assert wb.verify_delivery(did)["ok"]
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM package").fetchone()[0] == 2
    assert not any(ex.calls for ex in (env.codex, env.claude, env.ag))


def test_model_selection_and_reference_conversion(tmp_path):
    assert h3export.canvas_mode({"videoChannel":"h3", "videoProfile":{"format":"happywan"}}) == "h3"
    assert h3export.canvas_mode({"videoChannel":"fal", "videoProfile":{"format":"h3"}}) == "happywan"
    assert h3export.canvas_mode({"videoChannel":"none", "segments":[{"prompt_format":"happywan"}]}) == "happywan"
    assert h3export.canvas_mode({}) == "h3"
    raw = 'Follow <Picture 1>, <Video 1> and <Audio 1>. "Image 99"'
    native = 'Follow Image 1, Video 1 and Audio 1. "Image 99"'
    assert h3export.canvas_prompt(raw, "h3_official", "happywan") == native
    assert h3export.canvas_prompt(native, "happywan", "h3") == 'Follow 图片1, 视频1 and 音频1. "Image 99"'
    with pytest.raises(ValueError, match="Video 1"):
        h3export.check_prompt(dict(mode="happywan", id="G", prompt=native, refs=[dict(label="Image 1")]), {})
    env = Env(tmp_path)
    wb = env.wb
    did = env.full_episode(segments={"G01":[8000]})["delivery"]["deliveryId"]
    old = wb.package_preview(did, ["G01"])
    assert old["segments"][0]["mode"] == "h3"
    with pytest.raises(Rejected, match="重新预览"):
        wb.package(did, ["G01"], "switch", canvas_mode="happywan", expected_preview=old["previewHash"])
    seg = wb.package(did, ["G01"], "switch-ok", canvas_mode="happywan")["project"]["segments"][0]
    assert seg["mode"] == "happywan" and seg["params"]["resolution"] == "480p"
    assert seg["refs"][0]["label"] == "Image 1"
