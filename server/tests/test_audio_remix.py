import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from workbench.audioremix import remix_existing_music
from workbench.storage import file_sha256


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg")
def test_remix_keeps_video_cuts_original_and_outro_and_adds_existing_score(tmp_path,monkeypatch):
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

    # Send a numeric gain edit through the production renderer using the existing tiny media.
    from workbench import bundledfinecut
    monkeypatch.setattr(bundledfinecut,'episode_editing_policy',lambda *_:{'includeBrandOutro':False})
    inputs['clips']=[dict(segment='G01',video=str(movie.relative_to(tmp_path)))]
    cut=dict(segment='G01',source_db=0)
    (work/'edit.json').write_text(json.dumps(dict(clips=[cut],gain=-7)))
    (work/'expert-plan.json').write_text(json.dumps(dict(plan=dict(cuts=[cut]))))
    original_run=bundledfinecut.run_skill
    actions=[]
    def tracked(action,location):
        actions.append(action)
        return original_run(action,location)
    monkeypatch.setattr(bundledfinecut,'run_skill',tracked)
    change=dict(edits=[dict(action='source_db',segment='G01',value=-3),dict(action='bgm_db',segment='',value=-12)])
    adjusted=bundledfinecut.render(tmp_path,'d1',inputs,[change],folder/'adjusted.mp4')
    assert actions==['remix'] and adjusted['videoPacketsUnchanged'] and adjusted['gainDb']==-12
    current=json.loads((work/'timeline.json').read_bytes())
    assert current['clips']==clips and current['sourceGainOverrides']=={'G01':-3}


def test_ended_production_is_not_remixed(tmp_path):
    queue = SimpleNamespace(is_ended=lambda _: True)
    with pytest.raises(ValueError, match="已结束"):
        remix_existing_music(queue, "d1")
