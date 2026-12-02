"""Replace only the soundtrack of a finished movie; copy every original video packet."""
import json
import subprocess
from types import SimpleNamespace

from common import probe, run
from render import mix, loudness


def music_windows(total, duration):
    # Loop the existing score as needed, then close with its actual ending.
    ending = min(12., total, duration)
    stop, at = total - ending, 0.
    windows = []
    while at < stop - .0001:
        end = min(stop, at + duration)
        windows.append(dict(out0=at, out1=end, bgm0=0, fade_in=min(.08, (end-at)/2), fade_out=min(.08, (end-at)/2)))
        at = end
    windows.append(dict(out0=stop, out1=total, bgm0=duration-ending,
                        fade_in=min(.08, ending/2), fade_out=min(1.5, ending/2)))
    return windows


def video_hash(path):
    return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0",
                                    "-c:v", "copy", "-f", "hash", "-hash", "sha256", "-"], text=True).strip()


def remix(work, request):
    from pathlib import Path
    from rebuild import transferred_recipe
    if "recipe" not in request and not Path(request["sourceAudio"]).is_file():
        historical = transferred_recipe(Path(work).parent)
        if historical:
            request = dict(request, recipe=historical)
    if "recipe" in request:
        import tempfile
        from rebuild import dry_audio
        with tempfile.TemporaryDirectory(prefix="adw-dry-") as scratch:
            source = dry_audio(request["recipe"], Path(scratch))
            return remix(work, {k:v for k,v in request.items() if k != "recipe"} | {"sourceAudio": str(source)})
    original, source, bgm = (request[k] for k in ("movie", "sourceAudio", "bgm"))
    total = request["bodySeconds"]
    windows = request['music'] if 'music' in request else music_windows(total, probe(bgm)["duration"])
    gain=request.get('gain',-7)
    intervals=request.get('gainWindows') or []
    if intervals:
        adjusted=work/"dialog-adjusted.wav"
        filters=[f"volume={v['db']}dB:enable='gte(t,{v['start']})*lt(t,{v['end']})'" for v in intervals]
        run(["ffmpeg","-v","error","-y","-i",source,"-vn","-af",",".join(filters),"-c:a","pcm_s24le",str(adjusted)])
        source=str(adjusted)
    mix(SimpleNamespace(total=total), str(work), bgm=bgm, music=windows,
        bgm_gain_db=gain, sfx=request.get("sfx",[]), duck=True, raw_audio=source)
    movie_seconds = probe(original)["duration"]
    audio = f"[1:a]apad,atrim=0:{total:.6f},asetpts=PTS-STARTPTS[body]"
    if movie_seconds - total > .01:
        audio += (f";[0:a]atrim=start={total:.6f},asetpts=PTS-STARTPTS[tail];"
                  "[body][tail]concat=n=2:v=0:a=1[a]")
    else:
        audio += ";[body]anull[a]"
    output = work / "remixed.mp4"
    run(["ffmpeg", "-v", "error", "-y", "-i", original, "-i", str(work/"master.wav"),
         "-filter_complex", audio, "-map", "0:v:0", "-map", "[a]", "-c:v", "copy",
         "-c:a", "aac", "-b:a", "256k", "-t", str(movie_seconds), "-movflags", "+faststart", str(output)])
    before, after = video_hash(original), video_hash(output)
    if before != after:
        raise ValueError("重混后视频数据不一致，保留原成片")
    info = probe(str(output))
    if not info.get("has_audio") or abs(info["duration"]-movie_seconds) > .04:
        raise ValueError("重混后时长或音轨不一致，保留原成片")
    report = dict(videoPacketsUnchanged=True, videoHash=after, bodySeconds=total,
                  duration=info["duration"], musicSeconds=sum(w["out1"]-w["out0"] for w in windows),
                  music=windows, gainDb=gain, duck=True, originalSoundPreserved=True, outroAudioPreserved=True,
                  audioListened=False, loudness=loudness(str(work/"master.wav")))
    (work/"result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
