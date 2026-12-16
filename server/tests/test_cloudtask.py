import json
from threading import Event

import httpx
import pytest

from workbench import cloudtask
from workbench.h3online import RunningHub


def test_retry_same_task_on_query_and_download_timeout_across_restart(tmp_path):
    calls=[]
    responses=[504,504,804,0,503,0,200]
    now=[1000.]
    class Clock:
        def __init__(self): self.interrupt=True
        def wait(self,seconds):
            if seconds>0 and self.interrupt:return True
            now[0]+=seconds
            return False
    clock=Clock()
    def send(req):
        v=responses.pop(0)
        if req.method=='POST':
            assert req.url.path=='/task/openapi/outputs'
            calls.append(json.loads(req.content)['taskId'])
            if v in (0,804):
                return httpx.Response(200,json=dict(code=v,data=[dict(nodeId='214',fileType='mp4',fileUrl='https://media.invalid/video')]))
        return httpx.Response(v,content=b'complete' if v==200 else b'')
    from unittest.mock import patch
    with httpx.Client(transport=httpx.MockTransport(send)) as client, patch.object(cloudtask,'time') as timer:
        timer.time.side_effect=lambda:now[0]
        hub=RunningHub(client,'https://www.runninghub.ai','sample')
        path=tmp_path/'partial'
        with pytest.raises(cloudtask.PollInterrupted):
            cloudtask.fetch_output(hub,'42',path,'214',submitted_at=900,stop=clock)
        r=cloudtask.timing(tmp_path)
        assert r['startedAt']==900 and r['nextCheck']==1024 and '504' in r['retryMessage']
        clock.interrupt=False
        assert cloudtask.fetch_output(hub,'42',path,'214',file_type='mp4',stop=clock)['code']==0
        r=cloudtask.timing(tmp_path)
        assert r['startedAt']==900 and r['endedAt']==1084 and now[0]==1108
        assert r['retryMessage']=='' and path.read_bytes()==b'complete' and calls==['42']*5


@pytest.mark.parametrize('status',[401,403])
def test_auth_failure_does_not_loop(tmp_path,status):
    with httpx.Client(transport=httpx.MockTransport(lambda _:httpx.Response(status))) as client:
        hub=RunningHub(client,'https://www.runninghub.ai','sample')
        with pytest.raises(httpx.HTTPStatusError):
            cloudtask.fetch_output(hub,'42',tmp_path/'partial','49',stop=Event())


def test_ambiguous_submission_sent_once(tmp_path,monkeypatch):
    from workbench import videosegment
    count=[]
    def create(*args):
        count.append(True)
        raise httpx.ReadTimeout('gateway')
    monkeypatch.setattr(RunningHub,'graph',lambda *args:{})
    monkeypatch.setattr(videosegment,'overrides',lambda *args,**kwargs:[])
    monkeypatch.setattr(RunningHub,'submit',create)
    args=(tmp_path,'d','S',tmp_path,dict(key='sample',site='https://www.runninghub.ai'))
    kwargs=dict(workflow='1',prepared=(dict(params=dict(seed=1,instanceType='plus')),{},{}))
    with pytest.raises(httpx.ReadTimeout):videosegment.generate(*args,**kwargs)
    with pytest.raises(ValueError,match='此前已提交'):videosegment.generate(*args,**kwargs)
    assert len(count)==1 and json.loads((tmp_path/'trial.json').read_text())['status']=='submitting'


def test_restart_after_h3_acceptance_resumes_original_task(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import subprocess
    from workbench import videosegment
    from workbench.production_steps import observe
    submissions=[]
    queries=[]
    steps=[]
    monkeypatch.setattr(RunningHub,"graph",lambda *_:{})
    monkeypatch.setattr(videosegment,"overrides",lambda *_args,**_kw:[])
    def submit(*_):
        submissions.append(True)
        return {"code":0,"data":{"taskId":"accepted-job"}}
    monkeypatch.setattr(RunningHub,"submit",submit)
    def fetch(hub,task,pending,*args,**kwargs):
        queries.append(task)
        if len(queries)==1:
            raise cloudtask.PollInterrupted()
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=32x32:d=0.2",
                        "-f","mp4",str(pending)],check=True)
        return {"code":0}
    monkeypatch.setattr(videosegment,"fetch_output",fetch)
    args=(tmp_path,"d","S",tmp_path,dict(key="sample",site="https://www.runninghub.ai"))
    kwargs=dict(workflow="1",prepared=(dict(params=dict(seed=1,instanceType="plus")),{},{}))
    with observe(steps.append):
        with pytest.raises(cloudtask.PollInterrupted):
            videosegment.generate(*args,**kwargs)
        assert json.loads((tmp_path/"trial.json").read_bytes())["task"]=="accepted-job"
        videosegment.generate(*args,**kwargs)
    assert len(submissions)==1 and queries==["accepted-job"]*2
    assert "正在向 H3 提交，本轮接单待确认" in steps
    assert json.loads((tmp_path/"trial.json").read_bytes())["status"]=="downloaded"


def test_workbench_deadline_and_director_recheck_keep_the_original_task(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from workbench import videosegment

    now = [3699.]
    timer = SimpleNamespace(time=lambda: now[0])
    monkeypatch.setattr(cloudtask, "time", timer)
    monkeypatch.setattr(videosegment, "time", timer)
    responses = iter([504, 813, 807])
    queried = []

    def query(task, *, timeout):
        queried.append((task, now[0], timeout))
        code = next(responses)
        if code == 504:
            raise httpx.ReadTimeout("network")
        return {"code": code, "data": {}}

    class Clock:
        def wait(self, seconds):
            now[0] += seconds
            return False

    receipt = tmp_path / "trial.json"
    receipt.write_text(json.dumps(dict(task="original", status="submitted", submittedAt=100.)))

    def receive():
        videosegment._receive_submitted(SimpleNamespace(query=query), "sample", tmp_path,
                                        json.loads(receipt.read_bytes()), Clock(), workbench_video=True)

    with pytest.raises(ValueError, match="已等待 1 小时"):
        receive()
    assert queried == [("original", 3699., 1.)]
    assert json.loads(receipt.read_bytes())["status"] == "timed_out"
    assert cloudtask.timing(tmp_path)["endedAt"] == 3700.
    now[0] = 3800.
    with pytest.raises(ValueError, match="已等待 1 小时"):
        receive()
    with pytest.raises(ValueError, match="已取消"):
        receive()
    with pytest.raises(ValueError, match="已取消"):
        receive()
    assert queried[1:] == [("original", 3800., 5.)] * 2
    saved = json.loads(receipt.read_bytes())
    assert (saved["task"], saved["status"], saved["code"]) == ("original", "cancelled", "807")
    assert cloudtask.timing(tmp_path)["endedAt"] == 3800.


def test_parked_old_807_survives_restart_without_query_or_duplicate_writes(tmp_path):
    import os
    from workbench import videosegment

    receipt = tmp_path / "trial.json"
    receipt.write_text(json.dumps(dict(task="original", status="query_error", code=807)))
    os.utime(receipt, (10000, 10000))
    clock = tmp_path / "cloud-task.json"
    clock.write_text(json.dumps(dict(task="original", startedAt=5000)))
    assert videosegment.reconcile_waiting_video(tmp_path) == "cancelled"
    assert cloudtask.timing(tmp_path)["endedAt"] == 10000
    saved = json.loads(receipt.read_bytes())
    assert (saved["status"], saved["code"], saved["task"]) == ("cancelled", "807", "original")
    stamps = (receipt.stat().st_mtime_ns, clock.stat().st_mtime_ns)
    assert videosegment.reconcile_waiting_video(tmp_path) == "cancelled"
    assert (receipt.stat().st_mtime_ns, clock.stat().st_mtime_ns) == stamps
    # A restart between the decision and clock writes can repair the clock from the receipt.
    clock.write_text(json.dumps(dict(task="original", startedAt=5000)))
    assert videosegment.reconcile_waiting_video(tmp_path) == "cancelled"
    assert cloudtask.timing(tmp_path)["endedAt"] == 10000
    videosegment.reset_failed(tmp_path)
    assert json.loads((tmp_path / "failed-submission.json").read_bytes()) == saved
    assert json.loads(receipt.read_bytes())["task"] is None


def test_download_recovery_is_outside_generation_deadline(tmp_path, monkeypatch):
    from types import SimpleNamespace

    now = [1905.]
    monkeypatch.setattr(cloudtask, "time", SimpleNamespace(time=lambda: now[0]))
    (tmp_path / "cloud-task.json").write_text(json.dumps(dict(
        task="original", startedAt=100, endedAt=1900, generationStatus="timed_out")))
    calls = []
    def send(req):
        calls.append(req.method)
        if req.method == "POST":
            assert json.loads(req.content)["taskId"] == "original"
            return httpx.Response(200, json={"code": 0, "data": [
                dict(nodeId="214", fileType="mp4", fileUrl="https://media.invalid/result")]})
        return httpx.Response(503 if calls.count("GET") == 1 else 200, content=b"completed")

    class Clock:
        def wait(self, seconds):
            now[0] += seconds
            return False

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        hub = RunningHub(client, "https://www.runninghub.ai", "sample")
        path = tmp_path / "result.partial"
        cloudtask.fetch_output(hub, "original", path, "214", file_type="mp4", stop=Clock(),
                               generation_timeout=1800)
    assert calls == ["POST", "GET", "POST", "GET"]
    assert path.read_bytes() == b"completed"
    assert cloudtask.timing(tmp_path)["endedAt"] == 1905.


def test_standalone_segment_query_keeps_provider_status(tmp_path):
    from types import SimpleNamespace
    from workbench import videosegment

    state = dict(task="standalone", status="submitted", submittedAt=1)
    (tmp_path / "trial.json").write_text(json.dumps(state))
    hub = SimpleNamespace(query=lambda task: {"code":807, "data":{}})
    with pytest.raises(ValueError, match="查询返回 807"):
        videosegment._receive_submitted(hub, "sample", tmp_path, state, Event(), workbench_video=False)
    assert json.loads((tmp_path / "trial.json").read_bytes())["status"] == "query_error"


def test_parked_deadline_uses_only_the_current_unfinished_generation(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from workbench import videosegment

    monkeypatch.setattr(videosegment, "time", SimpleNamespace(time=lambda: 4800))
    receipt = tmp_path / "trial.json"
    receipt.write_text(json.dumps(dict(task="current", status="query_error", code="unknown")))
    stamp = receipt.stat().st_mtime_ns
    clock = tmp_path / "cloud-task.json"
    for fields in [dict(task="older", startedAt=10), dict(task="current", startedAt=1201), dict(task="current", startedAt=3000),
                   dict(task="current", startedAt=10, endedAt=15, phase="下载")]:
        clock.write_text(json.dumps(fields))
        assert videosegment.reconcile_waiting_video(tmp_path) is None
        assert receipt.stat().st_mtime_ns == stamp
    clock.write_text(json.dumps(dict(task="current", startedAt=1200, observedOnly=True)))
    assert videosegment.reconcile_waiting_video(tmp_path) == "timed_out"
    assert cloudtask.timing(tmp_path)["endedAt"] == 4800
    assert json.loads(receipt.read_bytes())["code"] == "unknown"


def test_normal_poll_stops_at_deadline_and_caps_the_http_query(tmp_path, monkeypatch):
    from types import SimpleNamespace

    now = [1899.]
    monkeypatch.setattr(cloudtask, "time", SimpleNamespace(time=lambda: now[0]))
    queries = []
    def send(req):
        queries.append(req.extensions["timeout"])
        return httpx.Response(200, json={"code": 804, "data": {}})

    class Clock:
        def wait(self, seconds):
            now[0] += seconds
            return False

    with httpx.Client(transport=httpx.MockTransport(send), timeout=120.) as client:
        hub = RunningHub(client, "https://www.runninghub.ai", "sample")
        with pytest.raises(cloudtask.GenerationTimedOut) as error:
            cloudtask.fetch_output(hub, "original", tmp_path / "partial", "214", stop=Clock(),
                                   submitted_at=100., generation_timeout=1800)
    assert queries == [dict(connect=1., read=1., write=1., pool=1.)]
    assert error.value.query_code == "804" and error.value.deadline == now[0] == 1900.


def test_new_task_has_its_own_clock_and_requires_a_video_result(tmp_path, monkeypatch):
    from types import SimpleNamespace

    now = [2000.]
    monkeypatch.setattr(cloudtask, "time", SimpleNamespace(time=lambda: now[0]))
    (tmp_path / "cloud-task.json").write_text(json.dumps(dict(
        task="previous", startedAt=10, endedAt=15, generationStatus="cancelled")))
    unrelated = dict(code=0, data=[dict(nodeId="49", fileType="mp3", fileUrl="https://media.invalid/audio")])
    hub = SimpleNamespace(query=lambda task, **kwargs: unrelated)
    path = tmp_path / "partial"
    with pytest.raises(ValueError, match="正式输出"):
        cloudtask.fetch_output(hub, "next", path, "214", submitted_at=2000,
                               file_type="mp4", stop=Event(), generation_timeout=1800)
    clock = cloudtask.timing(tmp_path)
    assert clock["startedAt"] == 2000 and clock["task"] == "next" and "endedAt" not in clock
    now[0] = 3800.
    with pytest.raises(cloudtask.GenerationTimedOut):
        cloudtask.fetch_output(hub, "next", path, "214", file_type="mp4",
                               stop=Event(), generation_timeout=1800)
