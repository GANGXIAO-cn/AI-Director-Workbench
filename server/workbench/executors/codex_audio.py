"""One ephemeral Codex app-server turn. The exec command only accepts images."""
import json
import os
import subprocess
from threading import Timer

from .base import ExecOutcome
from .cli import ENV_KEEP, RUNNING, local_proxy_env, stop


def _turn(proc, req, cwd):
    def send(method, params, ident=None):
        message = dict(method=method, params=params)
        if ident is not None:
            message["id"] = ident
        proc.stdin.write(json.dumps(message).encode() + b"\n")
        proc.stdin.flush()

    send("initialize", dict(clientInfo=dict(name="adw_music", version="1.0")), 1)
    thread = None
    answer = None
    attached = False
    for line in proc.stdout:
        msg = json.loads(line)
        if "error" in msg or ("method" in msg and "id" in msg):
            break  # No external tools or approvals in an isolated listening turn.
        event = msg.get("method")
        params = msg.get("params", {})
        if msg.get("id") == 1:
            send("initialized", {})
            send("thread/start", dict(model=req.model, cwd=str(cwd), ephemeral=True,
                 approvalPolicy="never", sandbox="read-only",
                 developerInstructions="Use only the supplied audio. No tools or file access."), 2)
        elif msg.get("id") == 2:
            info = msg["result"]
            if info["model"] != req.model:
                break
            thread = info["thread"]["id"]
            turn = dict(threadId=thread, input=[dict(type="text", text=req.prompt),
                        dict(type="audio", url=req.audio_url)], outputSchema=req.schema)
            if req.effort:
                turn["effort"] = req.effort
            send("turn/start", turn, 3)
        elif event == "item/completed":
            item = params["item"]
            if item["type"] == "userMessage":
                attached = any(part["type"] == "audio" for part in item["content"])
            elif item["type"] == "agentMessage":
                answer = item["text"]
        elif event == "turn/completed":
            if thread and attached and answer and params["turn"]["status"] == "completed":
                return ExecOutcome(True, structured=json.loads(answer), session_id=thread,
                                   reported_model=req.model, isolation=dict(ephemeral=True, tools="disabled"))
            break
    return ExecOutcome(False, error_class="unavailable", diagnostic="未取得音频附件和试听完成回执")


def listen(binary, req, cwd, profile):
    flags = ["--disable", "memories", "--disable", "shell_tool", "--disable", "apps",
             "--disable", "plugins", "--disable", "multi_agent", "--disable", "skill_search",
             "--enable", "skip_host_skill_discovery", "-c", "project_doc_max_bytes=0",
             "-c", 'web_search="disabled"']
    env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
    env.update(local_proxy_env())
    env.update(profile)
    with subprocess.Popen([str(binary), "app-server", "--stdio", *flags], cwd=cwd, env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True) as proc:
        RUNNING[req.run_id] = proc
        timer = Timer(req.timeout, stop, (req.run_id,))
        timer.start()
        try:
            return _turn(proc, req, cwd)
        except (OSError, ValueError, KeyError, TypeError):
            return ExecOutcome(False, error_class="unavailable", diagnostic="音频输入或试听回执不可用")
        finally:
            timer.cancel()
            RUNNING.pop(req.run_id, None)
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
