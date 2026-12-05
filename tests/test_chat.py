"""Request handling: chat()'s failure classification (HTTP errors, malformed or truncated replies, dropped
connections, timeouts, server down) against the mock server."""

import json
import threading
import time

import pytest
from conftest import MockServer as llm_bench_mock_server
from conftest import Reply, free_port, opts

import llm_bench


def chat(server, **kwargs):
    payload = {"model": "test/model", "messages": []}
    return llm_bench.chat(client(server.url, **kwargs), payload)


def client(url, stop=None, **kwargs):
    return llm_bench.ModelClient("label", url, "test/model", opts(**kwargs), stop or threading.Event())


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (Reply(status=500, body=b'{"error": "model crashed"}'), "http_500"),
        (Reply(status=400, body=b'{"error": "context length exceeded"}'), "http_400"),
        (Reply(body=b"not json"), "bad_response"),
        (Reply(body=b'{"error": "no choices"}'), "bad_response"),
        (Reply(body=b'{"choices": []}'), "bad_response"),
        (Reply(body=b'{"choices": [{"message": {"content": 5}}]}'), "bad_response"),
        (Reply(body=b'{"choices": [{"message": {"content": "x"}}], "usage": 3}'), "bad_response"),
        (Reply(body=b'{"choices":', length=1000), "bad_response"),  # body cut off
        (Reply(close=True), "disconnected"),  # server still answers /models
    ],
)
def test_chat_classifies_failures(mock_server, reply, error):
    s = mock_server(replies=[reply])
    assert chat(s)[:4] == ("", None, {}, error)


@pytest.mark.parametrize(("length", "hold"), [(None, 0), (10**9, 10)])  # a complete body and a stalled one
def test_chat_refuses_redirect(mock_server, capsys, length, hold):
    s = mock_server(
        replies=[
            Reply(
                status=307,
                body=b"<html>Moved</html>",
                length=length,
                hold=hold,
                headers={"Location": "http://127.0.0.1:9/v1/chat"},
            )
        ]
    )
    t0 = time.monotonic()
    assert chat(s, timeout=5)[:4] == ("", None, {}, "http_307")
    assert time.monotonic() - t0 < 4
    err = capsys.readouterr().err
    assert "redirect to 'http://127.0.0.1:9/v1/chat' not followed" in err
    assert "Moved</html>" not in err
    assert len(s.requests) == 1
    assert s.gets == []


@pytest.mark.parametrize(
    ("usage", "want"),
    [
        ({"prompt_tokens": "10", "completion_tokens": 5}, {"completion_tokens": 5}),
        ({"prompt_tokens": 10, "completion_tokens": 1.5}, {"prompt_tokens": 10}),
        ({"prompt_tokens": -1, "completion_tokens": True}, {}),
        (
            {"prompt_tokens": None, "completion_tokens": 0, "total_tokens": "x"},
            {"completion_tokens": 0, "total_tokens": "x"},
        ),
    ],
)
def test_chat_drops_invalid_token_counts(mock_server, usage, want):
    # Not a bad response: the server just reports no usable count, as if it reported none.
    s = mock_server(
        replies=[
            Reply(
                body=json.dumps(
                    {"choices": [{"message": {"content": "x"}, "finish_reason": "stop"}], "usage": usage}
                ).encode()
            )
        ]
    )
    assert chat(s)[:4] == ("x", "stop", want, None)


def test_chat_drops_absurd_token_counts(mock_server):
    # Counts that can't be real would overflow float arithmetic in the summary and the context check.
    usage = {"prompt_tokens": llm_bench.MAX_TOKEN_COUNT + 1, "completion_tokens": 10**400}
    body = json.dumps({"choices": [{"message": {"content": "x"}, "finish_reason": "stop"}], "usage": usage})
    s = mock_server(replies=[Reply(body=body.encode())])
    assert chat(s)[:4] == ("x", "stop", {}, None)


@pytest.mark.parametrize("finish", [5, ["stop"], "x" * 101, "stop\nfake log line"])
def test_chat_rejects_an_invalid_finish_reason(mock_server, finish):
    body = json.dumps({"choices": [{"message": {"content": "x"}, "finish_reason": finish}]})
    s = mock_server(replies=[Reply(body=body.encode())])
    assert chat(s)[3] == "bad_response"


def test_chat_replaces_lone_surrogates(mock_server):
    # JSON allows "\ud800", which Python can't write as UTF-8 to the transcript or the solution file.
    s = mock_server(replies=[Reply(body=b'{"choices": [{"message": {"content": "a\\ud800b"}}]}')])
    text, finish, _, error, _ = chat(s)
    assert (text, finish, error) == ("a?b", None, None)
    text.encode()


def test_chat_deeply_nested_reply_is_a_bad_response(mock_server, monkeypatch, capsys):
    # Whether json.loads runs out of stack depends on the machine, so the parse failure is simulated.
    real = llm_bench.json.loads
    nested = b"[" * 100000

    def loads(data, *args, **kwargs):
        if data == nested:
            raise RecursionError("maximum recursion depth exceeded")
        return real(data, *args, **kwargs)

    monkeypatch.setattr(llm_bench.json, "loads", loads)
    s = mock_server(replies=[Reply(body=nested)])
    assert chat(s)[3] == "bad_response"
    assert "nested too deeply" in capsys.readouterr().err


def test_chat_timeout(mock_server):
    s = mock_server(replies=[Reply(text="late", sleep=3)])
    assert chat(s, timeout=1)[3] == "timeout"


def test_chat_success(mock_server):
    s = mock_server(replies=["hello"])
    text, finish, usage, error, seconds = chat(s)
    assert (text, finish, usage, error) == ("hello", "stop", {"prompt_tokens": 10, "completion_tokens": 5}, None)
    assert 0 < seconds < 5  # duration of the request


def test_chat_server_down_retries_then_gives_up(monkeypatch, capsys):
    monkeypatch.setattr(llm_bench, "SERVER_RETRY_DELAYS_S", (0, 0))
    down = client(f"http://127.0.0.1:{free_port()}/v1")
    with pytest.raises(llm_bench.ServerDown):
        llm_bench.chat(down, {})
    assert capsys.readouterr().err.count("retrying in 0s") == 2


def test_chat_request_seconds_exclude_server_retry_waits(monkeypatch):
    real_http_json, calls = llm_bench.http_json, []

    def flaky_http_json(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionRefusedError("server restarting")
        return real_http_json(*args, **kwargs)

    with llm_bench_mock_server(replies=["hello"]) as s:
        monkeypatch.setattr(llm_bench, "http_json", flaky_http_json)
        monkeypatch.setattr(llm_bench, "server_reachable", lambda *a: False)
        monkeypatch.setattr(llm_bench, "SERVER_RETRY_DELAYS_S", (0.5,))
        text, _, _, error, seconds = chat(s)
    assert (text, error) == ("hello", None)
    assert seconds < 0.4  # the 0.5 s wait for the server isn't part of the request


def test_chat_server_down_interrupted(monkeypatch):
    monkeypatch.setattr(llm_bench, "SERVER_RETRY_DELAYS_S", (60,))
    stop = threading.Event()
    stop.set()
    down = client(f"http://127.0.0.1:{free_port()}/v1", stop)
    with pytest.raises(llm_bench.Interrupted):
        llm_bench.chat(down, {})
