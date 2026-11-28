"""Recreate export or dry audio from the exact sources and published cut decisions."""
import json
from pathlib import Path
import subprocess
import wave
from types import SimpleNamespace

from assemble import assemble, sha256
from render import clip_audio_filter, render_video
from source_versions import fingerprint


def sample_count(path):
    args = ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
            "stream=time_base,duration_ts", "-of", "json", str(path)]
    stream, = json.loads(subprocess.check_output(args))["streams"]
    if stream["time_base"] != "1/48000":
        raise ValueError("剪点音轨采样率与渲染设置不同")
    return int(stream["duration_ts"])


def video_seek_points(rough):
    packets = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,flags", "-of", "json", str(rough)]))["packets"]
    return [p["pts_time"] for p in packets if "K" in p["flags"]]


def pcm_hash(path):
    return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0",
        "-c:a", "pcm_s16le", "-f", "hash", "-hash", "sha256", "-"], text=True).strip()


def sources(recipe):
    clips = recipe["request"]["clips"]
    for clip in clips:
        if sha256(clip["file"]) != clip["sha256"]:
            raise ValueError("采用原片的版本已变化，无法按已发布剪点重建")
    return [clip["file"] for clip in clips]


def transferred_recipe(work):
    path = work/"历史精剪重建.json"
    if path.is_file():
        record = json.loads(path.read_bytes())
        timeline = json.loads((work/"timeline.json").read_bytes())
        if sha256(work/"timeline.json") == record["timelineSha256"]:
            return record
        def visual(value):
            return {k:v for k,v in value.items() if k not in ("events", "music", "bgm_gain_db")}
        if visual(timeline) == visual(record["timeline"]):
            return dict(record, timeline=timeline)
    return {}


def dry_audio(recipe, directory, *, measure_missing=False):
    rough = directory/"rough.m4a"
    assemble(sources(recipe), str(rough), preserve_source_frame=recipe["request"].get("preserveSourceFrame", False),
             audio_only=True)
    # A bare AAC track seeks differently from the original MP4 (decoder priming).
    # Give the demuxer the original seek points, without encoding any source picture.
    clock = directory/"audio-clock.mp4"
    duration = recipe["segments"]["total"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"color=s=16x16:r=30:d={duration:.6f}", "-i", str(rough), "-map", "0:v", "-map", "1:a",
                    "-c:v", "libx264", "-g", "1000000", "-sc_threshold", "0",
                    "-force_key_frames", ",".join(recipe["dry"]["seek"]), "-c:a", "copy", str(clock)], check=True)
    wav = directory/"dialog.wav"
    with wave.open(str(wav), "wb") as out:
        out.setparams((2, 2, 48000, 0, "NONE", ""))
        for i, (c, count) in enumerate(zip(recipe["timeline"]["clips"], recipe["dry"]["samples"], strict=True)):
            args = ["ffmpeg", "-v", "error", "-ss", f"{c['src0']:.4f}", "-t", f"{c['src1']-c['src0']+.2:.4f}",
                    "-i", str(clock), "-vn", "-af", clip_audio_filter(c), "-f", "s16le", "-ar", "48000", "-ac", "2", "-"]
            # The original encoder limits video frames; keep its measured audio sample count for each cut.
            chunk = subprocess.check_output(args)
            if count is None and measure_missing:
                count = len(chunk)//4
                recipe["dry"]["samples"][i] = count
            chunk = chunk[:count*4]
            if len(chunk) != count*4:
                raise ValueError("重建原声的采样数与交片记录不符")
            out.writeframesraw(chunk)
    if pcm_hash(wav) != recipe["dry"]["pcm"]:
        raise ValueError("重建原声与交付时的原声波形不一致")
    return wav


def baked_clips(recipe, directory, indices):
    rough = directory/"source.mp4"
    assemble(sources(recipe), str(rough), preserve_source_frame=recipe["request"].get("preserveSourceFrame", False))
    analysis = directory/"体检"
    analysis.mkdir()
    (analysis/"analysis.json").write_text(json.dumps(dict(source_fingerprint=fingerprint(rough))))
    clips = [dict(recipe["timeline"]["clips"][i]) for i in indices]
    render_video(SimpleNamespace(clips=clips), str(rough), str(directory), fill=recipe["timeline"].get("fill"))
    return {i: str(directory/"clips"/f"{n:02d}.mov") for n, i in enumerate(indices)}
