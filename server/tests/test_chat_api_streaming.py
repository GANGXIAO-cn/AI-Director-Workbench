"""Streaming must survive packet splits and preserve complete or partial results correctly."""
import json

import httpx
import pytest

from test_chat_api_receipts import api, mock_transport, load_receipt
from workbench.executors.base import ExecRequest
from workbench.executors import chat_api


def chunk(content=None, finish=None, usage=None):
    data = dict(id="chatcmpl-stream-test", model="actual-model", choices=[] if usage else [
        dict(index=0, delta={} if content is None else dict(content=content), finish_reason=finish)])
    if usage:
        data['usage'] = usage
    return ('data: ' + json.dumps(data, ensure_ascii=False) + '\r\n\r\n').encode()


def request(tmp_path):
    return ExecRequest('stream-test', 'free_chat', 'free_chat', '返回测试结果', None, 'new',
                       tmp_path/'work', model='selected-model', effort='high')


def test_stream_split_utf8_packets_usage_and_progress(tmp_path, monkeypatch, api):
    _, executor = api
    req = request(tmp_path)
    marker = req.workdir/'api-dispatch-1.json'
    raw = req.workdir.parent/'raw-response-1.txt'
    clock = [10.0]
    monkeypatch.setattr(chat_api, 'monotonic', lambda:clock[0])
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield b': heartbeat\r\n\r\n'
            clock[0] += 2
            yield chunk()  # An event is not yet visible text.
            clock[0] += 3
            first = chunk('{"reply":"早上')
            for byte in first:
                yield bytes([byte])
            saved = load_receipt(marker)
            assert saved['requestId'] == 'req-stream-test'
            assert saved['outputChars'] == len('{"reply":"早上')
            assert raw.read_text() == '{"reply":"早上'
            clock[0] += 5
            yield chunk('好"}')
            yield chunk(finish='stop')
            yield chunk(usage=dict(prompt_tokens=10, completion_tokens=20, total_tokens=30,
                                  prompt_tokens_details=dict(cached_tokens=8, cache_write_tokens=2),
                                  completion_tokens_details=dict(reasoning_tokens=15)))
            yield b'data: [DONE]\r\n\r\n'
    def handle(r):
        payload = json.loads(r.content)
        assert payload['model'] == 'selected-model' and payload['reasoning_effort'] == 'high'
        assert payload['stream'] is False and 'stream_options' not in payload
        return httpx.Response(200, headers={'content-type':'text/event-stream','x-request-id':'req-stream-test'}, stream=Body())
    mock_transport(monkeypatch, handle)
    outcome = executor.start(req)
    assert outcome.ok and outcome.structured == {'reply':'早上好'}
    assert outcome.reported_model == 'actual-model'
    saved = load_receipt(marker)
    assert saved['state'] == 'returned' and saved['streamComplete']
    assert saved['usage']['total_tokens'] == 30 and saved['responseCompleteMs'] == 10000
    assert saved['usage']['completion_tokens_details']['reasoning_tokens'] == 15
    assert saved['usage']['prompt_tokens_details'] == {'cached_tokens':8, 'cache_write_tokens':2}
    assert saved['firstEventMs'] == 2000 and saved['firstTextMs'] == 5000
    assert saved['textDurationMs'] == 5000 and saved['totalMs'] == 10000
    assert saved['effort'] == 'high' and saved['reportedModel'] == 'actual-model'
    assert saved['startedAt'] > 0
    assert raw.read_text() == '{"reply":"早上好"}'
    assert chat_api.unresolved_dispatch(req.workdir) is None


@pytest.mark.parametrize('ending', ['eof', 'disconnect', 'malformed', 'error_event'])
def test_partial_stream_is_saved_but_never_adopted_or_resent(tmp_path, monkeypatch, api, ending):
    _, executor = api
    req = request(tmp_path)
    calls = []
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield chunk('{"reply":"看起来完整"}')
            if ending == 'disconnect':
                raise httpx.RemoteProtocolError('connection lost')
            if ending == 'malformed':
                yield b'data: broken-json\n\n'
            if ending == 'error_event':
                yield b'data: {"error":{"message":"upstream failed"}}\n\n'
    def handle(r):
        calls.append(r)
        return httpx.Response(200, headers={'content-type':'text/event-stream'}, stream=Body())
    mock_transport(monkeypatch, handle)
    outcome = executor.start(req)
    assert not outcome.ok and outcome.error_class == 'submission_unknown'
    saved = load_receipt(req.workdir/'api-dispatch-1.json')
    assert saved['state'] == 'submitted' and saved['errorPhase'] == 'response_stream'
    assert (req.workdir.parent/'raw-response-1.txt').read_text() == '{"reply":"看起来完整"}'
    assert executor.start(req).error_class == 'submission_unknown'
    assert len(calls) == 1


def test_lost_tail_after_finish_keeps_complete_answer(tmp_path, monkeypatch, api):
    _, executor = api
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield chunk('{"reply":"完整结果"}')
            yield chunk(finish='stop')
            raise httpx.RemoteProtocolError('lost usage trailer')
    mock_transport(monkeypatch, lambda r:httpx.Response(200, headers={'content-type':'text/event-stream'}, stream=Body()))
    req = request(tmp_path)
    outcome = executor.start(req)
    assert outcome.ok and outcome.structured['reply'] == '完整结果'
    saved = load_receipt(req.workdir/'api-dispatch-1.json')
    assert saved['state'] == 'returned' and saved['streamTailError'] == 'RemoteProtocolError'
    assert 'usage' not in saved
    assert 'totalMs' in saved and 'textDurationMs' in saved


def test_length_limit_is_reported_with_partial_text(tmp_path, monkeypatch, api):
    _, executor = api
    body = chunk('{"reply":"还没完') + chunk(finish='length') + b'data: [DONE]\n\n'
    mock_transport(monkeypatch, lambda r:httpx.Response(200,headers={'content-type':'text/event-stream'},content=body))
    req = request(tmp_path)
    outcome = executor.start(req)
    assert outcome.error_class == 'truncated_response'
    assert (req.workdir.parent/'raw-response-1.txt').read_text() == '{"reply":"还没完'


def test_disconnect_before_headers_records_exact_phase(tmp_path, monkeypatch, api):
    _, executor = api
    def fail(r):
        raise httpx.RemoteProtocolError('Server disconnected without sending a response')
    mock_transport(monkeypatch, fail)
    req = request(tmp_path)
    assert executor.start(req).error_class == 'submission_unknown'
    saved = load_receipt(req.workdir/'api-dispatch-1.json')
    assert saved['errorPhase'] == 'response_headers'
    assert 'requestId' not in saved and 'responseHeadersMs' not in saved
    assert 'totalMs' in saved and 'textDurationMs' not in saved


def test_stream_reports_actual_service_tier(tmp_path, monkeypatch, api):
    _, executor = api
    body = chunk('{"reply":"ok"}', finish='stop')
    body += b'data: {"choices":[],"service_tier":"default","usage":{"completion_tokens_details":{"reasoning_tokens":0}}}\n\n'
    body += b'data: [DONE]\n\n'
    mock_transport(monkeypatch, lambda r:httpx.Response(200, headers={'content-type':'text/event-stream'}, content=body))
    req = request(tmp_path)
    assert executor.start(req).ok
    saved = load_receipt(req.workdir/'api-dispatch-1.json')
    assert saved['serviceTier'] == 'default'
    assert saved['usage']['completion_tokens_details']['reasoning_tokens'] == 0
    assert 'prompt_tokens_details' not in saved['usage']
