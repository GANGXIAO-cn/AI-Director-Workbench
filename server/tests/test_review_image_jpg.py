"""Isolated tests for converting non-JPEG review images to original-resolution JPEG copies."""
import io
import json
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from workbench import videoreview
from workbench.storage import canonical, file_sha256, sha256_bytes


def _noisy_png(path: Path, size=(1200, 900), seed=1):
    # Deterministic high-entropy RGB image so PNG is large (~1.5-2 MB) while JPEG is small (~150 KB).
    w, h = size
    raw = bytearray(w * h * 3)
    x = seed * 1103515245 + 12345
    for y in range(h):
        row = y * w * 3
        for col in range(w):
            x = (x * 1103515245 + 12345) & 0x7FFFFFFF
            v = (x >> 16) & 0xFF
            idx = row + col * 3
            raw[idx] = (v + col) & 0xFF
            raw[idx + 1] = (v + y) & 0xFF
            raw[idx + 2] = (v ^ ((col + y) & 0xFF)) & 0xFF
    img = Image.frombytes("RGB", size, bytes(raw))
    img.save(path, format="PNG")
    return path


def _jpeg_sheet(path: Path, size=(448, 280)):
    img = Image.new("RGB", size, (40, 80, 120))
    img.save(path, format="JPEG", quality=86)
    return path


def test_media_verdict_converts_png_to_original_resolution_jpg_and_reuses_receipt(tmp_path, monkeypatch):
    ref_png = _noisy_png(tmp_path / "ref-1.png", size=(1024, 768), seed=7)
    ref_bytes_before = ref_png.read_bytes()
    ref_sha_before = file_sha256(ref_png)
    frame_jpg = _jpeg_sheet(tmp_path / "frames-1.jpg")
    # Limit sits well below the raw PNG (~2 MB) and well above the JPEG copy (~350 KB).
    byte_limit = len(ref_bytes_before) // 2

    calls = []

    def start(req):
        calls.append(req)
        total = sum(Path(p).stat().st_size for p in req.images)
        if total > byte_limit:
            return SimpleNamespace(
                ok=False,
                error_class="unavailable",
                diagnostic='{"status": "ERROR", "error": "Invalid prompt: total inline media exceeds 30MB limit"}',
            )
        return SimpleNamespace(ok=True, structured=dict(action="采用", reason="画面清楚"))

    executor = SimpleNamespace(start=start, supports_images=lambda _m=None: True)
    monkeypatch.setattr(
        "workbench.videosegment.episode_expert",
        lambda *_a, **_kw: (executor, dict(provider="agy", model="test-vision"), {}, None),
    )
    monkeypatch.setattr("workbench.expertrules.check_media_hold", lambda *_a, **_kw: None)
    monkeypatch.setattr("workbench.expertrules.media_context", lambda *_a, **_kw: None)

    schema = videoreview.decision_schema(["采用", "局部返工"])
    folder = tmp_path / "expert"

    first = videoreview.media_verdict(
        tmp_path, "d1", "expert", "video_decision", folder, "请审片", schema, images=[ref_png, frame_jpg]
    )
    assert first["result"]["action"] == "采用"
    assert len(calls) == 1
    sent_ref, sent_frame = [Path(p) for p in calls[0].images]
    # Original PNG untouched; sent copy is original-resolution JPEG; existing JPEG untouched.
    assert ref_png.read_bytes() == ref_bytes_before
    assert sent_ref != ref_png and sent_ref.suffix == ".jpg"
    assert sent_ref.stat().st_size < byte_limit
    with Image.open(sent_ref) as sent_im:
        assert sent_im.format == "JPEG"
        assert sent_im.size == (1024, 768)
    assert sent_frame == frame_jpg

    # Basis uses original image hashes, so unchanged input reuses saved receipt without another call.
    expected_basis = sha256_bytes(
        canonical([dict(provider="agy", model="test-vision"), "请审片", schema, [ref_sha_before, file_sha256(frame_jpg)]])
    )
    assert first["basis"] == expected_basis
    second = videoreview.media_verdict(
        tmp_path, "d1", "expert", "video_decision", folder, "请审片", schema, images=[ref_png, frame_jpg]
    )
    assert second == first
    assert len(calls) == 1

    # Changing the original PNG invalidates basis and dispatches a fresh review with the updated JPG copy.
    _noisy_png(ref_png, size=(1024, 768), seed=99)
    assert file_sha256(ref_png) != ref_sha_before
    third = videoreview.media_verdict(
        tmp_path, "d1", "expert", "video_decision", folder, "请审片", schema, images=[ref_png, frame_jpg]
    )
    assert len(calls) == 2
    assert third["basis"] != first["basis"]
    assert Path(calls[1].images[0]) != sent_ref
