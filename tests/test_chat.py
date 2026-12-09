"""Request handling: chat()'s failure classification (HTTP errors, malformed or truncated replies, dropped
connections, timeouts, server down) and its retries of rate-limited requests, against the mock server."""

import email.message
import email.utils
import io
import json
import threading
import time
import urllib.error
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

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
    text, finish, _, error, _, _ = chat(s)[:6]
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
    text, finish, usage, error, seconds, reasoning = chat(s)[:6]
    assert (text, finish, usage, error) == ("hello", "stop", {"prompt_tokens": 10, "completion_tokens": 5}, None)
    assert reasoning == ""  # none returned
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
        text, _, _, error, seconds, _ = chat(s)[:6]
    assert (text, error) == ("hello", None)
    assert seconds < 0.4  # the 0.5 s wait for the server isn't part of the request


def test_chat_server_down_interrupted(monkeypatch):
    monkeypatch.setattr(llm_bench, "SERVER_RETRY_DELAYS_S", (60,))
    stop = threading.Event()
    stop.set()
    down = client(f"http://127.0.0.1:{free_port()}/v1", stop)
    with pytest.raises(llm_bench.Interrupted):
        llm_bench.chat(down, {})


class RecordingStop(threading.Event):
    """A stop event whose waits return at once and are recorded (in seconds) in waits."""

    def __init__(self):
        super().__init__()
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return self.is_set()


def rate_limited(retry_after=None):
    return Reply(
        status=429,
        body=b'{"error": "rate limit exceeded"}',
        headers={"Retry-After": retry_after} if retry_after is not None else None,
    )


def test_chat_retries_a_rate_limited_request_after_retry_after(mock_server, capsys):
    s = mock_server(replies=[rate_limited("7"), rate_limited("1.2"), "hello"])
    stop = RecordingStop()
    text, _, _, error, _, _ = chat_with(s, stop)[:6]
    assert (text, error) == ("hello", None)
    assert stop.waits == [7, 2]  # Retry-After rounded up
    assert len(s.requests) == 3
    err = capsys.readouterr().err
    assert 'HTTP 429: {"error": "rate limit exceeded"}' in err
    assert "rate limited; retrying in 7s" in err


def test_chat_seconds_are_the_last_request_after_rate_limit_retries(monkeypatch):
    # Each refused request takes 2 s and the one that succeeds 0.5 s on a fake clock: chat() reports 0.5.
    clock = [0.0]
    reply = {"choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}]}

    def http_json(url, payload=None, timeout=60, api_key=None):
        clock[0] += 2 if len(calls) < 2 else 0.5
        calls.append(url)
        if len(calls) <= 2:
            headers = email.message.Message()
            headers["Retry-After"] = "3"
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", headers, io.BytesIO(b"slow down"))
        return reply

    calls = []
    monkeypatch.setattr(llm_bench, "http_json", http_json)
    monkeypatch.setattr(llm_bench, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    stop = RecordingStop()
    text, _, _, error, seconds, _ = llm_bench.chat(client("http://gpu-box/v1", stop), {"model": "test/model"})[:6]
    assert (text, error, seconds) == ("hello", None, 0.5)
    assert stop.waits == [3, 3]
    assert len(calls) == 3


def test_chat_rate_limit_without_retry_after_backs_off_then_fails(mock_server, monkeypatch, capsys):
    monkeypatch.setattr(llm_bench, "RATE_LIMIT_RETRY_DELAYS_S", (1, 2, 3))
    s = mock_server(replies=[rate_limited() for _ in range(5)])
    stop = RecordingStop()
    result = chat_with(s, stop)
    assert result[:4] == ("", None, {}, "http_429")
    assert stop.waits == [1, 2, 3]
    assert len(s.requests) == 4  # the first request and 3 retries
    assert "rate limited; giving up after 3 retries" in capsys.readouterr().err


def test_chat_rate_limit_with_long_retry_after_fails_at_once(mock_server, capsys):
    s = mock_server(replies=[rate_limited(str(llm_bench.MAX_RETRY_AFTER_S + 1)), "hello"])
    stop = RecordingStop()
    assert chat_with(s, stop)[3] == "http_429"
    assert stop.waits == []
    assert len(s.requests) == 1
    assert f"over {llm_bench.MAX_RETRY_AFTER_S}s; giving up" in capsys.readouterr().err


def test_chat_rate_limit_wait_interrupted(mock_server):
    s = mock_server(replies=[rate_limited("60"), "hello"])
    stop = RecordingStop()
    stop.set()
    with pytest.raises(llm_bench.Interrupted):
        chat_with(s, stop)
    assert stop.waits == [60]
    assert len(s.requests) == 1


def test_chat_does_not_retry_other_http_errors(mock_server):
    s = mock_server(replies=[Reply(status=503, body=b"busy", headers={"Retry-After": "1"}), "hello"])
    stop = RecordingStop()
    assert chat_with(s, stop)[3] == "http_503"
    assert stop.waits == []


def chat_with(server, stop):
    return llm_bench.chat(client(server.url, stop), {"model": "test/model", "messages": []})


@pytest.mark.parametrize(
    ("value", "want"),
    [
        ("0", 0),
        (" 30 ", 30),
        ("1.5", 2),
        ("1e3", None),
        ("-5", None),
        ("1234567890", None),  # over 9 digits: not a plausible wait
        ("\u0663", None),  # a digit, but not an ASCII one
        ("soon", None),
        ("", None),
        (None, None),
        ("Thu, 01 Jan 1970 00:00:00 GMT", 0),  # in the past
        ("Thu, 01 Jan 1970 00:00:00 -0000", 0),  # no time zone claim: read as UTC
    ],
)
def test_retry_after_seconds(value, want):
    headers = email.message.Message()
    if value is not None:
        headers["Retry-After"] = value
    assert llm_bench.retry_after_seconds(headers) == want


@pytest.mark.parametrize(("seconds_later", "want"), [(120, 120), (119.5, 120), (0.25, 1), (-30, 0)])
def test_retry_after_seconds_http_date(monkeypatch, seconds_later, want):
    # The date is a whole second; "now" is fixed so that a wait of a fraction of a second is rounded up.
    date = datetime(2026, 12, 6, 12, 2, 0, tzinfo=UTC)
    now = date - timedelta(seconds=seconds_later)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(llm_bench, "datetime", FixedClock)
    headers = email.message.Message()
    headers["Retry-After"] = email.utils.format_datetime(date, usegmt=True)
    assert llm_bench.retry_after_seconds(headers) == want


def test_retry_after_seconds_without_headers():
    assert llm_bench.retry_after_seconds(None) is None


def message_reply(message, **fields):
    """A scripted chat completion reply with message (a dict) as its message and fields at its top level."""
    return Reply(body=json.dumps({"choices": [{"message": message, "finish_reason": "stop"}], **fields}).encode())


@pytest.mark.parametrize(
    ("message", "want"),
    [
        ({"content": "x", "reasoning_content": "think"}, "think"),  # LM Studio, llama.cpp server
        ({"content": "x", "reasoning": "think"}, "think"),  # vLLM, OpenRouter
        ({"content": "x", "reasoning_content": "", "reasoning": "think"}, "think"),
        ({"content": "x", "reasoning_content": "a\ud800b"}, "a?b"),  # written to the transcript as UTF-8
        ({"content": "x"}, ""),
        ({"content": "x", "reasoning": {"text": "think"}}, ""),  # not a string: ignored, the reply still counts
        ({"content": "x", "reasoning_content": None, "reasoning": 5}, ""),
    ],
)
def test_chat_returns_the_reasoning_beside_the_content(mock_server, message, want):
    s = mock_server(replies=[message_reply(message)])
    text, finish, _, error, _, reasoning = chat(s)[:6]
    assert (text, finish, error, reasoning) == ("x", "stop", None, want)
    reasoning.encode()


SERVED = frozenset(
    {
        "test/model",
        "test/model@q4_k_m",
        "test/model-2507",
        "test/model-2024-08-06",
        "test/model-20250929",
        "test/model-\u0662\u0660\u0662\u0665\u0660\u0669\u0662\u0669",
        "other/model",
    }
)


def chat_served(server, served=SERVED):
    """chat() for test/model on an endpoint that lists served."""
    client = llm_bench.ModelClient("label", server.url, "test/model", opts(), threading.Event(), served)
    return llm_bench.chat(client, {"model": "test/model", "messages": []})


@pytest.mark.parametrize(
    "named",
    [
        "other/model",
        "test/model@q4_k_m",
        "test/model-2507",
        "test/model-\u0662\u0660\u0662\u0665\u0660\u0669\u0662\u0669",  # a date only in non-ASCII digits
    ],
)
def test_chat_reply_from_another_listed_model_is_wrong_model(mock_server, capsys, named):
    # LM Studio answers a request for a model it no longer has with whichever model is loaded, and says so in the
    # reply's "model". A variant of the requested model (another quantization or version) is another model too.
    s = mock_server(replies=[message_reply({"content": "x"}, model=named)])
    assert chat_served(s)[:4] == ("", None, {}, "wrong_model")
    assert f"label: the server answered with another model, {named}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "named",
    [
        "test/model",
        "test/model-2024-08-06",  # a dated snapshot of the requested alias (OpenAI)
        "test/model-20250929",  # the same in another date format (Anthropic)
        "provider/internal-name",  # not a listed model: hosted APIs often answer with a name of their own
        "",
        None,
        5,
        ["other/model"],  # not hashable: mustn't break the lookup
    ],
)
def test_chat_accepts_reply_names_that_are_not_another_listed_model(mock_server, named):
    s = mock_server(replies=[message_reply({"content": "x"}, model=named)])
    assert chat_served(s)[:4] == ("x", "stop", {}, None)


def test_chat_without_listed_models_accepts_any_name(mock_server):
    s = mock_server(replies=[message_reply({"content": "x"}, model="other/model")])
    assert chat_served(s, frozenset())[:4] == ("x", "stop", {}, None)
