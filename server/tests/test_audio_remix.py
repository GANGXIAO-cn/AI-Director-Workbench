import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from workbench.audioremix import remix_existing_music
from workbench.storage import file_sha256


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg")
def test_remix_keeps_video_cuts_original_and_outro_and_adds_existing_score(tmp_path):
    import numpy as np

    folder = tmp_path/"video-production/d1/finecut"
    work = folder/"精剪过程"
    work.mkdir(parents=True)
    movie = folder/"final.mp4"
    bgm = tmp_path/"score.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=30:d=1.5",
                    "-f", "lavfi", "-i", "sine=frequency=1000:duration=1.5", "-c:v", "libx264", "-c:a", "aac",
                    "-shortest", str(movie)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=400:duration=0.8", str(bgm)], check=True)
    # Reuse the same tiny video as the clean source, rather than copying a media tree.
    (work/"cut_raw.mov").symlink_to(movie)
    receipt = dict(state="已出片", published="r1", revision="r1", finalReview=dict(audio="未试听", decision="old"))
    (folder/"render.json").write_text(json.dumps(receipt))
    inputs = dict(bgm="score.wav", bgmSha256=file_sha256(bgm))
    (folder/"inputs.json").write_text(json.dumps(inputs))
    clips = [dict(src0=0, src1=1, out0=0, out1=1)]
    (work/"timeline.json").write_text(json.dumps(dict(total=1, clips=clips, music=[], events=[], outro="unchanged")))
    (work/"expert-plan.json").write_text('{"cuts":"keep"}')
    plan_hash = file_sha256(work/"expert-plan.json")
    original_hash = file_sha256(movie)
    queue = SimpleNamespace(data=tmp_path, root=tmp_path/"video-production", is_ended=lambda _: False)
    result = remix_existing_music(queue, "d1")
    repair = work/"音轨修复"
    assert result["state"] == "已出片" and result["published"] == "r1"
    assert result["finalReview"] == receipt["finalReview"]
    assert result["audioRemix"]["videoPacketsUnchanged"]
    assert result["audioRemix"]["musicSeconds"] == 1
    assert file_sha256(repair/"original.mp4") == original_hash
    assert file_sha256(work/"expert-plan.json") == plan_hash
    assert json.loads((work/"timeline.json").read_text())["clips"] == clips
    assert result["audioRemix"]["audioListened"] is False

    def samples(path, start=.1, seconds=.6):
        data = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", str(start), "-i", str(path), "-t", str(seconds),
                                        "-vn", "-ar", "8000", "-ac", "1", "-f", "f32le", "-"])
        return np.frombuffer(data, dtype="float32")
    before, after = samples(repair/"original.mp4"), samples(movie)
    def amplitude(values, hz):
        return abs(np.mean(values * np.exp(-2j*np.pi*hz*np.arange(len(values))/8000)))
    assert amplitude(after, 400) > 20*amplitude(before, 400)
    assert amplitude(after, 1000) > .01  # Original sound survives the new score.
    old_tail, new_tail = samples(repair/"original.mp4", 1.1, .3), samples(movie, 1.1, .3)
    assert np.corrcoef(old_tail, new_tail)[0, 1] > .99
    # Repeating the same repair is idempotent and does not replace its preserved original.
    assert remix_existing_music(queue, "d1")["audioRemix"] == result["audioRemix"]


def test_ended_production_is_not_remixed(tmp_path):
    queue = SimpleNamespace(is_ended=lambda _: True)
    with pytest.raises(ValueError, match="已结束"):
        remix_existing_music(queue, "d1")
