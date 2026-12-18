"""Loopback-only real frontend, disposable store, no external models, posts or feedback traffic."""
from pathlib import Path
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

import uvicorn

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "server"), str(ROOT / "server/tests")]
from helpers import Env
from test_social_publisher import fixture, package_fixture, status
from workbench import spfeedback
from workbench.app import create_app
from workbench.executors.fake import directed
from workbench.remake import RemakeStore
from workbench.storage import file_sha256
from workbench.videoqueue import VideoQueue


def check(sp):
    with tempfile.TemporaryDirectory(prefix="adw-sp-browser-") as tmp:
        root = Path(tmp)
        os.environ["ADW_ENV_FILE"] = str(root / ".env")
        env = Env(root)
        wb = env.wb
        pid = wb.create_project("puggy", "PUGGY ROOM · 隔离")["projectId"]
        raw = base64.b64decode((sp / "docs/integration/examples/video.mp4.b64").read_text())
        delivery, sha, final = package_fixture(env, pid, raw)
        with env.db() as db:
            eid = db.execute("SELECT episode_id FROM delivery WHERE id=?", (delivery,)).fetchone()[0]
        handoff = final.parent / "handoff.json"
        handoff.write_text('{"clips":[]}')
        (final.parent / "render.json").write_text(json.dumps(dict(state="已出片", published=sha)))
        with VideoQueue(wb.store.root, wb.credentials).db() as db:
            db.execute(
                "INSERT INTO soundtrack(delivery,brief,state,handoff) VALUES(?,?,?,?)",
                (delivery, "{}", "已就绪", str(handoff.relative_to(wb.store.root))),
            )
        path = root / "demo.mp4"
        path.write_bytes(raw)
        store = RemakeStore(wb.store.root, wb)
        state = store.create_session(
            video_bytes_path=path,
            original_filename="demo.mp4",
            project_id=pid,
            project_name="PUGGY ROOM",
            models={k: json.dumps(["codex", None]) for k in ("visionModel", "promptModel")},
        )
        sid = state["id"]
        movie = store._dir(sid) / "finecut" / (sid + "_成片.mp4")
        movie.parent.mkdir(exist_ok=True)
        movie.write_bytes(raw)
        state.update(step=5)
        state["finecut"].update(
            outputVideo=str(movie), renderedAt=1234567.789, renderSha256=file_sha256(movie)
        )
        store.save(state)
        calls = []

        def mock(token, path, etag=None):
            calls.append(path)
            if path == "/status":
                live = status()
                if calls.count("/status") == 2:
                    live["freshness"][0].update(delayed=True, reason="rate_limited")
                return live, None
            assert path == "/versions/1"
            body = fixture()
            with env.db() as db:
                body["works"][-1]["work_uid"]=db.execute("SELECT uid FROM sp_work WHERE source=?",("episode:"+eid,)).fetchone()[0]
            body["rule_version"] = "paired-v2+work-percentiles-v1"
            body["works"][0]["outcomes"].extend([
                dict(scope="instagram", window="D1", weight=93.75,state="scored"),
                dict(scope="all", window="D1", weight=81.25,state="scored"),
            ])
            body["directions"].append(dict(body["directions"][0], window="D7", weight=-0.5))
            body["works"][0]["outcomes"].append(dict(scope="youtube", window="D7", weight=50,state="uncompared"))
            return body, "testing"

        spfeedback.fetch = mock

        def research(request):
            result = directed(request, "codex")
            if request.kind == "topic_research":
                assert "自主选题" in request.prompt
                for i, card in enumerate(result["candidates"]):
                    if i==2:
                        card.pop("difference")
                        continue
                    card["feedback_use"] = dict(sources=["F4","D4"] if not i else [],
                                                reason="借鉴旧作的错位目标，改成两人交换线索。" if not i else "本题探索新场景。" * 16)
            return result

        for model in (env.codex, env.claude, env.ag):
            model.script = [research]
        from workbench import app as app_module

        if os.environ.get("ADW_WORKFLOW_WEB_ROOT"):
            app_module.REPO = Path(os.environ["ADW_WORKFLOW_WEB_ROOT"])
        app = create_app(wb, inline_worker=True)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            worker.start()
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(0.05)
                args = json.dumps(dict(port=port, pid=pid, sid=sid, delivery=delivery, digest=sha, eid=eid))
                subprocess.run(["node", Path(__file__).with_suffix(".cjs"), args], check=True)
                assert calls == ["/status", "/versions/1", "/status"], calls
            finally:
                server.should_exit = True
                worker.join(10)


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve())
