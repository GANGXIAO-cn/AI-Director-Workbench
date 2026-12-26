"""Instrumental Sound via Codex app-server. No agent turn or arbitrary tool dispatch."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlsplit

import httpx

from .cloudtask import PollInterrupted
from .executors.cli import CodexExecutor, ENV_KEEP, local_proxy_env
from .storage import canonical, write_atomic


class SoundError(ValueError):
    """Safe for display. Never expose raw app responses, temporary URLs or credentials."""


class Terminal(SoundError):
    pass


def duration(value):
    seconds = float(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
    if not 0.1 <= seconds <= 180:
        raise SoundError("GPT Sound 单次支持 0.1 至 180 秒，本次未提交。")
    return seconds


@contextmanager
def session():
    binary = CodexExecutor().binary()
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    login = home / "auth.json"
    if not binary or not login.is_file():
        raise SoundError("请先在本机安装 Codex 并登录 ChatGPT。")
    profile = home / "adw-sound"
    profile.mkdir(mode=0o700, exist_ok=True)
    link = profile / "auth.json"
    if not link.is_symlink():
        try:
            link.symlink_to(login.resolve())
        except FileExistsError:
            pass
    if link.resolve() != login.resolve():
        raise SoundError("配乐连接与本机 Codex 登录不一致。")
    env = {k:os.environ[k] for k in ENV_KEEP if k in os.environ}
    env.update(local_proxy_env(), HOME=str(profile), CODEX_HOME=str(profile))
    args = [str(binary), "app-server", "--stdio"]
    for key, value in {"features.apps":True, "features.plugins":False, "features.shell_tool":False,
                       "features.memories":False, "features.skip_host_skill_discovery":True,
                       "project_doc_max_bytes":0}.items():
        args.extend(["-c", key+"="+json.dumps(value)])
    with subprocess.Popen(args, env=env, cwd=profile, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True) as proc:
        seq = 0
        def rpc(method, params, notify=False):
            nonlocal seq
            seq += 1
            msg = dict(method=method, params=params)
            if not notify:
                msg["id"] = seq
            timer = threading.Timer(300 if method=="mcpServer/tool/call" else 75, proc.kill)
            timer.start()
            try:
                proc.stdin.write(canonical(msg)+b"\n")
                proc.stdin.flush()
                if notify:
                    return
                for line in proc.stdout:
                    response = json.loads(line)
                    if "method" in response and "id" in response:
                        raise SoundError("Codex 请求额外授权，未确认配乐结果。")
                    if response.get("id") == seq:
                        if "result" in response:
                            return response["result"]
                        break
                raise SoundError("Codex 连接中断，未确认配乐结果。")
            finally:
                timer.cancel()
        try:
            rpc("initialize", dict(clientInfo=dict(name="adw_sound",version="1"),
                                   capabilities=dict(experimentalApi=True)))
            rpc("initialized", {}, True)
            tid = rpc("thread/start", dict(ephemeral=True, cwd=str(profile), sandbox="read-only",
                                           approvalPolicy="never"))["thread"]["id"]
            servers = rpc("mcpServerStatus/list", dict(threadId=tid, detail="toolsAndAuthOnly", limit=100))
            tools = next((r["tools"] for r in servers["data"] if r["name"]=="codex_apps"), {})
            if not {"sound.generate_audio", "sound.get_audio_result"}.issubset(tools):
                raise SoundError("本机 Codex 未连接 GPT Sound，请检查登录和网络。")
            def call(tool, arguments):
                if tool not in ("sound.generate_audio", "sound.get_audio_result"):
                    raise SoundError("不支持的配乐操作")
                return rpc("mcpServer/tool/call", dict(threadId=tid, server="codex_apps",
                                                       tool=tool, arguments=arguments))
            yield call
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()


def _read(result):
    blocks = result.get("content", [])
    links = [b for b in blocks if b["type"]=="resource_link"]
    info = dict(result.get("structuredContent") or {})
    texts = []
    for b in blocks:
        if b["type"] != "text":
            continue
        text = b["text"]
        texts.append(text)
        try:
            body = json.loads(text)
            if isinstance(body,dict):
                info.update(body)
        except ValueError:
            pass
    text = "\n".join(texts)
    task = re.search(r"task[ _-]?id\s*[:=]\s*[`\"]?([a-z0-9_-]+)", text, re.I)
    status = info.get("status") or info.get("state")
    if not status:
        found = re.search(r"\b(unconfirmed|pending|unknown|blocked|failed|error)\b", text, re.I)
        status = "completed" if links else (found[1] if found else "unknown")
    delay = re.search(r"(?:wait|after|in)\s+(\d+)\s*(?:s|seconds)", text, re.I)
    return (info.get("task_id") or (task[1] if task else None), str(status).lower(), links,
            info.get("poll_after_seconds") or info.get("retry_after_seconds") or (delay[1] if delay else 15))


def _download(link, dest):
    size = link["size"]
    limit = 116000000 if dest.suffix==".wav" else 10485760
    url = link.get("_meta",{}).get("openai/downloadUrl","")
    parts = urlsplit(url)
    if (not link["uri"].startswith("sediment://") or type(size) is not int or not 0<size<=limit
            or parts.scheme!="https" or not re.fullmatch(r"sdmnt[a-z0-9]+\.oaiusercontent\.com",parts.netloc)):
        raise SoundError("GPT Sound 文件信息不完整，请取回原任务。")
    if dest.exists():
        if dest.stat().st_size != size:
            raise SoundError("已保存的配乐文件与原回执大小不符。")
        return
    with httpx.Client(proxy=local_proxy_env().get("HTTPS_PROXY"),timeout=120,follow_redirects=False) as client:
        with client.stream("GET",url) as response:
            if response.status_code != 200:
                raise SoundError("GPT Sound 文件下载未完成，请取回原任务。")
            data = bytearray()
            for chunk in response.iter_bytes():
                if len(data)+len(chunk)>size:
                    raise SoundError("GPT Sound 文件长度超出回执。")
                data.extend(chunk)
            if len(data)!=size:
                raise SoundError("GPT Sound 文件未收全，请取回原任务。")
            write_atomic(dest, data)


def _validate(wav, seconds):
    info = subprocess.check_output(["ffprobe","-v","error","-select_streams","a:0",
                  "-show_entries","stream=duration","-of","csv=p=0",str(wav)])
    if abs(float(info)-seconds)>0.11:
        raise SoundError("配乐时长与本次要求不符，请核对原任务。")
    subprocess.run(["ffmpeg","-v","error","-xerror","-i",str(wav),"-map","0:a:0","-f","null","-"],
                   check=True,stderr=subprocess.DEVNULL)


def render(folder, spec, record, check=lambda: None, stop=None, *, attempted=False, task=None):
    """Persist intent before submitting. A crash without a receipt never implies rejection."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stop = stop or threading.Event()
    receipt = folder / "sound-receipt.json"
    wav, latents = folder / "soundtrack.wav", folder / "soundtrack.dat"
    seconds = duration(spec["seconds"])
    description = "Instrumental underscore only. No speech, vocals or lyrics. " + spec["style"]
    if spec.get("exclude"):
        description += "\nAvoid: " + spec["exclude"]
    if spec.get("cues"):
        description += "\nMusic cues in chronological order: " + json.dumps(spec["cues"],ensure_ascii=False)
    args = dict(seconds=seconds, caption=dict(description=description), seed=spec["seed"])
    digest = hashlib.sha256(canonical(args)).hexdigest()
    state = (json.loads(receipt.read_bytes()) if receipt.exists()
             else dict(submitted=bool(attempted or task), digest=digest, task=task))
    if task and state.get("task") != task:
        raise SoundError("保存的配乐回执与原单不一致。")
    if state["digest"] != digest:
        raise SoundError("原配乐请求的内容已变化，无法接续。")

    def save(**changes):
        state.update(changes)
        write_atomic(receipt, canonical(state))
        record(state)

    if state.get("failed"):
        raise Terminal("GPT Sound 未能生成本次配乐。")
    if wav.is_file() and latents.is_file() and state["submitted"]:
        _validate(wav, seconds)
        return wav
    if state["submitted"] and not state.get("task"):
        raise SoundError("提交结果未知，已保留记录，未重复生成。")
    if not state["submitted"]:
        check()
    with session() as call:
        deadline = time.monotonic()+16*60
        queried = False
        while True:
            if stop.is_set():
                raise PollInterrupted()
            if state.get("task"):
                result = call("sound.get_audio_result", dict(task_id=state["task"]))
                queried = True
            else:
                check()
                save(submitted=True)
                result = call("sound.generate_audio", args)
            task, status, links, delay = _read(result)
            if task and state.get("task") and state["task"] != task:
                raise SoundError("配乐回执与原任务不符。")
            save(task=task or state.get("task"), status=status)
            if result.get("isError") and queried and status not in ("failed","blocked","cancelled","canceled"):
                raise SoundError("未能确认原配乐任务状态，请沿原连接核对。")
            if result.get("isError") or status in ("failed","error","blocked","cancelled","canceled"):
                save(failed=True)
                raise Terminal("GPT Sound 未能生成本次配乐。")
            if links:
                for link in links:
                    target = {"audio/wav":wav,"application/octet-stream":latents}.get(link.get("mimeType"))
                    if target:
                        _download(link, target)
                if wav.is_file() and latents.is_file():
                    _validate(wav, seconds)
                    save(status="completed")
                    return wav
            if not state.get("task"):
                raise SoundError("尚未取得配乐任务号，未重复生成。")
            if status == "pending":
                seconds_left = deadline-time.monotonic()
                wait = max(1, float(delay))
                if wait > seconds_left:
                    raise SoundError("GPT Sound 仍在处理，可继续查询原任务。")
                if stop.wait(wait):
                    raise PollInterrupted()
            elif queried or status=="unconfirmed":
                raise SoundError("尚未取回完整配乐，已保留原任务。")
