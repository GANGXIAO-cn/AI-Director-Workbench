"""Director-authorised audio-only repair through the existing finecut service."""
import json
import time

from . import filmedit
from .bundledfinecut import run_skill
from .mediarequests import request_lock
from .storage import canonical, file_sha256, write_atomic


def remix_existing_music(queue, delivery):
    if queue.is_ended(delivery):
        raise ValueError("本集制作已结束，无法重新混音")
    folder = queue.root / delivery / "finecut"
    from . import finecutmedia as media
    if not folder.is_dir():
        raise ValueError("请先完成现有成片")
    with media.exclusive(folder) as acquired:
        if not acquired or queue.is_ended(delivery):
            raise ValueError("本集精剪正在处理中或已结束")
        media.finish_publication(folder)
        return _remix(queue, delivery, folder)


def resume_interrupted(queue, delivery, folder):
    from . import finecutmedia as media
    work = folder/media.WORK
    if not media.recipe(work):
        return
    repair = work/"音轨修复"
    saved = media.read(repair/"original-render.json")
    request = media.read(repair/"request.json")
    if file_sha256(folder/"final.mp4") != request["originalMovieSha256"]:
        return
    write_atomic(folder/"render.json", canonical(saved))
    _remix(queue, delivery, folder)


def _remix(queue, delivery, folder):
    from . import cuthistory, finecutmedia as media
    work = folder / "精剪过程"
    repair = work / "音轨修复"
    with request_lock(repair, "remix"):
        saved = filmedit.status(folder)
        movie = folder / "final.mp4"
        if saved.get("state") != "已出片" or not movie.is_file():
            raise ValueError("请先完成现有成片，重混不重新拟表或剪视频")
        inputs = json.loads((folder/"inputs.json").read_bytes())
        bgm = queue.data / inputs["bgm"]
        if file_sha256(bgm) != inputs["bgmSha256"]:
            raise ValueError("配乐文件与已生成的本集配乐不同")
        if saved.get("audioRemix", {}).get("bgmSha256") == inputs["bgmSha256"]:
            return saved
        timeline_path = work/"timeline.json"
        frozen = media.recipe(work)
        timeline = frozen["timeline"] if frozen else media.read(timeline_path)
        timeline_hash = file_sha256(timeline_path)
        plan_path = work/"expert-plan.json"
        plan_hash = file_sha256(plan_path)
        movie_hash = file_sha256(movie)
        request = dict(movie=str(movie.resolve()), sourceAudio=str((work/"cut_raw.mov").resolve()),
                       bgm=str(bgm.resolve()), bodySeconds=timeline["total"],
                       directorRequest="使用已生成配乐只重新混音，视频和剪点不重做",
                       bgmSha256=inputs["bgmSha256"], originalMovieSha256=movie_hash)
        if timeline.get("sfx"):
            request["sfx"] = timeline["sfx"]
        if timeline.get("sourceGainOverrides") or timeline.get("sourceWindowOverrides"):
            from .cutwindows import remix_gains
            edit = frozen["edit"] if frozen else media.read(work/"edit.json")
            segments = frozen["segments"] if frozen else (
                media.read(work/"segments.json") if (work/"segments.json").is_file() else {})
            _, request["gainWindows"] = remix_gains(inputs, timeline, edit, segments.get("segments", []), [])
        if frozen:
            request["recipe"] = frozen
        write_atomic(repair/"request.json", canonical(request))
        write_atomic(repair/"original-render.json", canonical(saved))
        write_atomic(repair/"original-timeline.json", canonical(timeline))
        write_atomic(folder/"render.json", canonical(dict(saved, state="音轨重混中", action="使用已有配乐重混，保留视频和剪点")))
        try:
            with media.track(work):
                run_skill("remix", repair)
            result = json.loads((repair/"result.json").read_bytes())
            if (file_sha256(movie) != movie_hash or file_sha256(timeline_path) != timeline_hash
                    or file_sha256(plan_path) != plan_hash):
                raise ValueError("重混期间原成片或剪辑表发生变化，未替换当前成片")
            candidate = repair/"remixed.mp4"
            backup = repair/"original.mp4"
            if not frozen:
                if backup.exists():
                    raise ValueError("已有原成片备份，保留本轮结果供核对")
                # Legacy deliveries lack a published recipe. Preserve both mixes
                # while their timelines still point to the correct audio.
                original = dict(timeline=timeline, expert=media.read(plan_path))
                cuthistory.save(folder, movie, "已交片", cuthistory.note_for(saved.get("finalReview")),
                                digest=movie_hash)
                cuthistory.record_publication(folder, movie_hash, original, saved)
                cuthistory.save(folder, candidate)
                movie.rename(backup)
                try:
                    candidate.rename(movie)
                except OSError:
                    backup.rename(movie)
                    raise
            # Only the music layer changes; authored cuts and the visual review stay intact.
            timeline.update(music=result["music"], bgm_gain_db=result["gainDb"])
            timeline["events"] = [e for e in timeline.get("events", []) if e.get("kind") not in ("music_stop", "music_start")]
            for window in result["music"]:
                timeline["events"].extend([dict(kind="music_start", name="配乐重进", out=window["out0"]),
                                           dict(kind="music_stop", name="配乐结束", out=window["out1"])])
            if not frozen:
                write_atomic(timeline_path, canonical(timeline))
            result.update(bgmSha256=inputs["bgmSha256"], originalMovieSha256=movie_hash,
                          movieSha256=file_sha256(candidate if frozen else movie), editingPlanUnchanged=True,
                          completedAt=time.time(),
                          directorRequest=request["directorRequest"], visualReviewInherited=True)
            if not frozen:
                result["original"] = str(backup.relative_to(queue.data))
                write_atomic(repair/"result.json", canonical(result))
            value = dict(saved, state="已出片", audioRemix=result, endedAt=time.time(),
                         action="已用已有配乐重混；视频和剪点未改，音频未人工试听")
            if frozen:
                if queue.is_ended(delivery):
                    raise ValueError("本集已结束，取消切换重混成片")
                frozen.update(timeline=timeline, audioRemix=result)
                media.stage_publication(folder, candidate, value, frozen)
                media.finish_publication(folder)
                media.finish_cleanup(folder)
                return value
            cuthistory.save(folder, movie, "已交片", value["action"], digest=result["movieSha256"])
            cuthistory.record_publication(folder, result["movieSha256"],
                                         dict(timeline=timeline, expert=media.read(plan_path)), value)
            write_atomic(folder/"render.json", canonical(value))
            (repair/"混音说明.md").write_text(
                "使用本集已生成配乐重新混音。原声连续保留，配乐压低 7 dB 并自动给原声让位，结尾使用原曲尾段。\n"
                f"正片 {result['bodySeconds']:.3f} 秒，配乐覆盖 {result['musicSeconds']:.3f} 秒。\n"
                "视频流逐包校验一致，剪点、剪辑表与片尾画面未改，原片尾音轨沿用。原成片保存在同目录 original.mp4。\n"
                "本轮仅验证音轨重混及画面不变，沿用原视觉审核；已测量响度，未人工试听。\n", encoding="utf-8")
            return value
        except Exception:
            write_atomic(folder/"render.json", canonical(saved))
            raise
