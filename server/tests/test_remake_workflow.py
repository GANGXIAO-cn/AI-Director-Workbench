import subprocess
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from workbench.remakeapi import router as remake_router


def _make_sample_video(path: Path) -> Path:
    """Create a 10-second 2-scene synthetic MP4 with a hard cut at 5.0s and audio."""
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "color=c=0x114488:s=360x640:r=30:d=5.0",
        "-f", "lavfi", "-i", "color=c=0xcc8822:s=360x640:r=30:d=5.0",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=10.0",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
        "-map", "[v]", "-map", "2:a",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ], check=True)
    return path


def test_remake_5_step_end_to_end(tmp_path):
    app = FastAPI()
    app.include_router(remake_router(tmp_path))
    client = TestClient(app)

    video_path = _make_sample_video(tmp_path / "sample.mp4")

    # Entry: Upload video + director initial instructions + models config
    with video_path.open("rb") as fh:
        res = client.post(
            "/api/remake/sessions",
            files={"file": ("猫咪抢零食.mp4", fh, "video/mp4")},
            data={
                "projectId": "puggy",
                "projectName": "PUGGY ROOM",
                "initialInstructions": "把白猫换LEO，橘猫换MILO；第2段加上女主人坐在旁边笑着围观；蓝色塑料碗换成黄色陶瓷碗",
                "modelsJson": '{"visionModel":"gemini-video","imageProvider":"openai-images","videoChannel":"h3-ref2va"}',
            },
        )
    assert res.status_code == 200, res.text
    st = res.json()
    sid = st["id"]
    assert st["step"] == 1
    assert len(st["segments"]) >= 2
    assert len(st["cutAnalysis"]["waveform"]) == 64

    # Step 1: Manual cut adjustment -> confirm (silent background video recognition + initial asset wall)
    res_up = client.put(f"/api/remake/sessions/{sid}/segments", json={
        "segments": [
            {"start": 0.0, "end": 5.0, "label": "段 01"},
            {"start": 5.0, "end": 10.0, "label": "段 02"},
        ]
    })
    assert res_up.status_code == 200
    res_conf = client.post(f"/api/remake/sessions/{sid}/segments/confirm")
    assert res_conf.status_code == 200, res_conf.text
    st2 = res_conf.json()
    assert st2["step"] == 2
    assert set(st2["backgroundDescriptions"].keys()) == {"S01", "S02"}
    # Owner should be pre-added to S02 from director's initial instructions!
    assert any(a.get("isAddedRole") and "S02" in a["segments"] for a in st2["assets"])

    # Step 2: Manual asset card toggle (set char 1 to keep/unreplaced) + manually add another role
    res_patch = client.patch(f"/api/remake/sessions/{sid}/assets/asset_char_1", json={
        "patch": {"actionMode": "keep"}
    })
    assert res_patch.status_code == 200
    assert res_patch.json()["assets"][0]["boundAssetName"] == ""

    res_add = client.post(f"/api/remake/sessions/{sid}/assets/add-role", json={
        "name": "邻居大橘",
        "segments": ["S01"],
        "actionNote": "从窗外探头张望",
    })
    assert res_add.status_code == 200

    # Step 3: Build all-image Ref2VA prompts (<= 9 images, strict label isolation)
    res_p = client.post(f"/api/remake/sessions/{sid}/prompts/build")
    assert res_p.status_code == 200, res_p.text
    st3 = res_p.json()
    assert st3["step"] == 3
    for seg_id in ("S01", "S02"):
        p = st3["prompts"][seg_id]
        assert p["validation"]["ok"] is True
        assert p["validation"]["boundCount"] <= 9
        assert "<Video 1>" not in p["promptText"]

    # Step 4: Per-segment video generation & independent single-segment regenerate
    r_v1 = client.post(f"/api/remake/sessions/{sid}/videos/S01/generate")
    r_v2 = client.post(f"/api/remake/sessions/{sid}/videos/S02/generate")
    assert r_v1.status_code == 200 and r_v2.status_code == 200
    # Regenerate S02 independently -> R02, S01 stays R01
    r_v2_again = client.post(f"/api/remake/sessions/{sid}/videos/S02/generate")
    assert r_v2_again.status_code == 200
    vids = r_v2_again.json()["videos"]
    assert vids["S01"]["versionLabel"] == "R01"
    assert vids["S02"]["versionLabel"] == "R02"

    # Step 5: Fine cut with default brand large-font captions + unified 4-platform copy
    res_fc = client.post(f"/api/remake/sessions/{sid}/finecut/render", json={
        "captionStyle": "brand",
        "captions": [{"t0": 0.5, "t1": 2.5, "text": "A little *MILO*. Every day."}],
        "includeBrandOutro": False,
    })
    assert res_fc.status_code == 200, res_fc.text
    st5 = res_fc.json()
    assert st5["step"] == 5
    assert Path(st5["finecut"]["outputVideo"]).stat().st_size > 1000
    platforms = st5["publishCopy"]["platforms"]
    assert set(platforms.keys()) == {"youtube", "facebook", "instagram", "tiktok"}
    assert platforms["youtube"]["title"] and platforms["youtube"]["description"] and platforms["youtube"]["tags"]
    assert platforms["facebook"]["description"] and platforms["facebook"]["hashtags"] and "#" not in platforms["facebook"]["hashtags"]
    assert platforms["instagram"]["title"] == "" and platforms["instagram"]["description"] and "#" not in platforms["instagram"]["hashtags"]
    assert platforms["tiktok"]["description"] and platforms["tiktok"]["hashtags"].startswith("#")
