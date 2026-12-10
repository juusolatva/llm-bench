"""Streamed replies: server-sent event parsing (read_stream, sse_events, StreamedReply), the fallback for servers
that don't stream, the time to the first token (prompt_seconds), the context check's prompt speed (pp_tok_per_s) and
their summary columns."""

import json
import socket
import threading

import pytest
from conftest import TASKS, Reply, opts, row, run_endpoint, sse_body

import llm_bench

STREAM = {"stream": True, "stream_options": {"include_usage": True}}
SSE = {"Content-Type": "text/event-stream"}


def client(url, stop=None, served=frozenset(), **kwargs):
    return llm_bench.ModelClient("label", url, "test/model", opts(**kwargs), stop or threading.Event(), served)


def chat(server, stop=None, served=frozenset(), **kwargs):
    payload = {"model": "test/model", "messages": [], **STREAM}
    return llm_bench.chat(client(server.url, stop, served, **kwargs), payload)


def delta(content=None, finish=None, **fields):
    """A streamed chunk with one choice whose delta has content (if given) and the other fields."""
    d = {**fields, **({"content": content} if content is not None else {})}
    return {"choices": [{"index": 0, "delta": d, "finish_reason": finish}]}


def sse_reply(*events, **kwargs):
    """A Reply whose body is the server-sent events (ended by [DONE]) with the event stream content type."""
    return Reply(body=sse_body(*events), headers=SSE, **kwargs)


USAGE = {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}


def test_chat_streams_when_asked(mock_server):
    s = mock_server(replies=["hello world"])
    result = chat(s)
    assert result[:4] == ("hello world", "stop", {"prompt_tokens": 10, "completion_tokens": 5}, None)
    assert result.first_token is not None
    assert 0 <= result.first_token <= result.seconds
    assert s.requests[0]["stream"] is True
    assert s.requests[0]["stream_options"] == {"include_usage": True}


def test_chat_accepts_a_plain_reply_to_a_streaming_request(mock_server):
    s = mock_server(replies=["hello"], streams=False)
    result = chat(s)
    assert result[:4] == ("hello", "stop", {"prompt_tokens": 10, "completion_tokens": 5}, None)
    assert result.first_token is None  # nothing to time


def test_stream_joins_text_and_reasoning(mock_server):
    s = mock_server(
        replies=[
            sse_reply(
                delta(role="assistant", content=""),
                delta(reasoning_content="think "),
                delta(reasoning_content="hard"),
                delta("```python\n"),
                delta("x = 1\n```", finish="stop"),
                USAGE,
            )
        ]
    )
    result = chat(s)
    assert (result.text, result.finish, result.reasoning) == ("```python\nx = 1\n```", "stop", "think hard")
    assert result.usage == {"prompt_tokens": 7, "completion_tokens": 3}


def test_stream_reads_any_sse_framing(mock_server):
    # CRLF line endings, comments (keep-alives), event and id fields, and one event's data split over two lines.
    body = (
        b": keep-alive\r\n\r\n"
        b"event: message\r\nid: 1\r\n"
        b'data: {"choices": [{"delta": {"content": "a"},\r\n'
        b'data: "finish_reason": null}]}\r\n\r\n'
        b'data:{"choices": [{"delta": {"content": "b"}, "finish_reason": "stop"}]}\r\n\r\n'
        b"data: [DONE]\r\n\r\n"
    )
    s = mock_server(replies=[Reply(body=body, headers=SSE)])
    assert chat(s)[:4] == ("ab", "stop", {}, None)


def test_stream_without_usage_reports_no_counts(mock_server):
    s = mock_server(replies=["hi"], stream_usage=False)
    result = chat(s)
    assert (result.text, result.usage, result.error) == ("hi", {}, None)


def test_stream_keeps_only_valid_counts(mock_server):
    usage = {"choices": [], "usage": {"prompt_tokens": -1, "completion_tokens": 4}}
    s = mock_server(replies=[sse_reply(delta("x", finish="stop"), usage)])
    assert chat(s).usage == {"completion_tokens": 4}


def test_stream_may_end_without_the_done_event(mock_server):
    body = sse_body(delta("x", finish="length")).removesuffix(b"data: [DONE]\n\n")
    s = mock_server(replies=[Reply(body=body, headers=SSE)])
    assert chat(s)[:4] == ("x", "length", {}, None)


def test_stream_may_end_without_the_last_blank_line(mock_server):
    body = b'data: {"choices": [{"delta": {"content": "a"}, "finish_reason": null}]}\n\n'
    body += b'data: {"choices": [{"delta": {"content": "b"}, "finish_reason": "stop"}]}'  # then the connection closes
    s = mock_server(replies=[Reply(body=body, headers=SSE)])
    assert chat(s)[:4] == ("ab", "stop", {}, None)


def test_stream_tolerates_empty_finish_reasons_and_events(mock_server):
    s = mock_server(replies=[sse_reply(b"", delta("a", finish=""), b" ", delta("b", finish="stop"))])
    assert chat(s)[:4] == ("ab", "stop", {}, None)


def test_hidden_reasoning_has_no_first_token(mock_server):
    # The reasoning tokens count, but the stream only carries the answer: its first token came after the reasoning.
    hidden = {"choices": [], "usage": {"completion_tokens": 9, "completion_tokens_details": {"reasoning_tokens": 8}}}
    s = mock_server(replies=[sse_reply(delta("x", finish="stop"), hidden)])
    assert chat(s).first_token is None
    shown = sse_reply(delta(reasoning_content="r"), delta("x", finish="stop"), hidden)
    s = mock_server(replies=[shown])
    assert chat(s).first_token is not None


@pytest.mark.parametrize("end", [b"", b"data: [DONE]\n\n"])
def test_stream_without_a_finish_reason_is_a_bad_response(mock_server, capsys, end):
    # Cut short, also by an intermediary that still sends the end event: not a reply to score.
    body = sse_body(delta("x"), {"object": "chat.completion.chunk"}).removesuffix(b"data: [DONE]\n\n") + end
    s = mock_server(replies=[Reply(body=body, headers=SSE)])
    assert chat(s)[3] == "bad_response"
    assert "the stream ended without a finish reason" in capsys.readouterr().err


def test_error_in_the_stream_is_a_bad_response(mock_server, capsys):
    error = {"error": {"message": "context size exceeded", "code": 400}}
    s = mock_server(replies=[sse_reply(delta("x"), error)])
    assert chat(s)[3] == "bad_response"
    assert "error in the stream" in capsys.readouterr().err
    s = mock_server(replies=[sse_reply(delta("x", finish="stop"), {"error": None})])  # a null error isn't one
    assert chat(s)[:2] == ("x", "stop")


@pytest.mark.parametrize(
    "chunk",
    [
        b"[1, 2]",  # not an object
        json.dumps({"choices": {"delta": {}}}).encode(),  # choices not a list
        json.dumps({"choices": ["x"]}).encode(),  # choice not an object
        json.dumps({"choices": [{"delta": "x"}]}).encode(),  # delta not an object
        json.dumps(delta(5)).encode(),  # content not a string
        json.dumps(delta("x", finish="stop\nfake log line")).encode(),
        json.dumps({"choices": [], "usage": [1]}).encode(),
    ],
)
def test_malformed_chunk_is_a_bad_response(mock_server, chunk, capsys):
    s = mock_server(replies=[sse_reply(delta("x"), chunk)])
    assert chat(s)[3] == "bad_response"
    assert "label: bad response:" in capsys.readouterr().err


def test_invalid_json_in_the_stream_is_a_bad_response(mock_server):
    s = mock_server(replies=[sse_reply(b"{not json")])
    assert chat(s)[3] == "bad_response"


def test_stream_from_another_model_is_rejected(mock_server, capsys):
    s = mock_server(replies=[sse_reply({**delta("x", finish="stop"), "model": "other"})])
    assert chat(s, served=frozenset({"test/model", "other"}))[3] == "wrong_model"
    assert "answered with another model, other" in capsys.readouterr().err


def test_stream_stops_reading_once_the_text_is_too_long(mock_server, monkeypatch):
    monkeypatch.setattr(llm_bench, "MAX_CONTENT_CHARS", 10)
    # The rest of the stream never comes: reading must stop at the cap, or the request would end in a timeout.
    body = sse_body(delta("x" * 6), delta("y" * 6)).removesuffix(b"data: [DONE]\n\n")
    s = mock_server(replies=[Reply(body=body, length=10**6, hold=30, headers=SSE)])
    result = chat(s, timeout=5)
    assert (result.text, result.error) == ("x" * 6 + "y" * 6, None)


def test_stream_keeps_reasoning_up_to_the_cap(mock_server, monkeypatch):
    monkeypatch.setattr(llm_bench, "MAX_CONTENT_CHARS", 10)
    events = [delta(reasoning_content="r" * 6) for _ in range(5)] + [delta("x", finish="stop")]
    s = mock_server(replies=[sse_reply(*events)])
    assert chat(s).reasoning == "r" * 12  # just over the cap: save_reasoning cuts it and marks the cut


def test_oversized_stream_is_a_bad_response(mock_server, monkeypatch, capsys):
    monkeypatch.setattr(llm_bench, "MAX_STREAM_BYTES", 500)
    s = mock_server(replies=[sse_reply(*[delta("x") for _ in range(20)], delta("", finish="stop"))])
    assert chat(s)[3] == "bad_response"
    assert "streamed reply exceeds 500 bytes" in capsys.readouterr().err


@pytest.mark.parametrize(
    "body",
    [
        b"data: " + json.dumps(delta("x" * 300)).encode() + b"\n\n",  # one long line
        b"".join(b"data: " + b"1" * 60 + b"\n" for _ in range(5)) + b"\n",  # an event of many lines
        b"data: " + b"x" * 1000,  # a line that never ends
    ],
)
def test_oversized_event_is_a_bad_response(mock_server, monkeypatch, capsys, body):
    monkeypatch.setattr(llm_bench, "MAX_RESPONSE_BYTES", 200)
    s = mock_server(replies=[Reply(body=body, headers=SSE)])
    assert chat(s)[3] == "bad_response"
    assert "streamed event exceeds 200 bytes" in capsys.readouterr().err


def test_stream_stops_at_the_timeout(mock_server):
    # The server sends a token, then stalls: the request's deadline still ends it.
    body = sse_body(delta("x")).removesuffix(b"data: [DONE]\n\n")
    s = mock_server(replies=[Reply(body=body, length=10**6, hold=30, headers=SSE)])
    assert chat(s, timeout=1)[3] == "timeout"  # without the deadline it would wait for the held stream to end


def test_dropped_stream_is_disconnected(mock_server, monkeypatch):
    # The body is shorter than announced and the connection closes: the model process died mid-reply.
    monkeypatch.setattr(llm_bench, "server_reachable", lambda *a: True)
    body = b"data: " + json.dumps(delta("x")).encode() + b"\n\n"
    s = mock_server(replies=[Reply(body=body, length=10**6, headers=SSE)])
    assert chat(s)[3] == "disconnected"


def test_interrupt_stops_reading_the_stream(mock_server, monkeypatch):
    # Ctrl-C arrives while the first chunk is handled: reading ends at the next line, so the second is never added.
    stop, added, real_add = threading.Event(), [], llm_bench.StreamedReply.add

    def add(self, chunk, seconds):
        added.append(chunk)
        stop.set()
        real_add(self, chunk, seconds)

    monkeypatch.setattr(llm_bench.StreamedReply, "add", add)
    s = mock_server(replies=[sse_reply(delta("a"), delta("b"), delta("c", finish="stop"))])
    with pytest.raises(llm_bench.Interrupted):
        chat(s, stop=stop)
    assert added == [delta("a")]


def test_stream_reads_a_chunked_reply():
    # Real servers stream with chunked transfer encoding; here an event is split across chunks.
    srv = socket.create_server(("127.0.0.1", 0))
    body = sse_body(delta("he"), delta("llo", finish="stop"), USAGE)

    def serve():
        conn, _ = srv.accept()
        with conn:
            read_request(conn)  # closing with unread data would reset the connection
            head = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n"
            conn.sendall(head + b"Connection: close\r\n\r\n")
            for i in range(0, len(body), 7):
                piece = body[i : i + 7]
                conn.sendall(b"%x\r\n%s\r\n" % (len(piece), piece))
            conn.sendall(b"0\r\n\r\n")

    with srv:
        t = threading.Thread(target=serve)
        t.start()
        payload = {"model": "test/model", "messages": [], **STREAM}
        result = llm_bench.chat(client(f"http://127.0.0.1:{srv.getsockname()[1]}/v1", timeout=5), payload)
        t.join()
    assert result[:4] == ("hello", "stop", {"prompt_tokens": 7, "completion_tokens": 3}, None)


def read_request(conn):
    """Read an HTTP request with a Content-Length body from the socket conn."""
    data = b""
    while b"\r\n\r\n" not in data:
        data += conn.recv(65536)
    head, _, body = data.partition(b"\r\n\r\n")
    length = int(
        next(line.split(b":")[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length"))
    )
    while len(body) < length:
        body += conn.recv(65536)


def test_first_token_is_the_first_output():
    reply = llm_bench.StreamedReply()
    reply.add(delta(role="assistant", content=""), 1.0)  # only the role: before prompt processing ends on some servers
    reply.add({"choices": [], "usage": None}, 1.5)
    assert reply.first_token is None
    reply.add(delta(reasoning="hmm"), 2.0)
    reply.add(delta("x"), 3.0)
    assert reply.first_token == 2.0


def test_first_token_of_an_empty_reply_is_its_end():
    reply = llm_bench.StreamedReply()
    reply.add(delta(role="assistant"), 1.0)
    reply.add(delta(finish="stop"), 4.0)
    assert (reply.first_token, reply.finish) == (4.0, "stop")


def test_finish_reason_is_kept_after_later_chunks():
    reply = llm_bench.StreamedReply()
    reply.add(delta("x", finish="length"), 1.0)
    reply.add(delta(finish=None), 2.0)  # e.g. a trailing chunk without one
    assert reply.result(3.0)[:2] == ("x", "length")


def test_stream_replaces_lone_surrogates(mock_server):
    s = mock_server(replies=[sse_reply(b'{"choices": [{"delta": {"content": "a\\ud800b"}, "finish_reason": "stop"}]}')])
    result = chat(s)
    assert result.text == "a?b"
    result.text.encode()


# --- prompt_seconds ---


def test_trial_records_the_time_to_the_first_token(mock_server, tmp_path):
    s = mock_server(replies=["first", "second"])
    (r,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], attempts=2)
    assert r["attempts"] == 2
    assert 0 < r["prompt_seconds"] <= r["usage_seconds"]
    assert all(req["stream"] is True for req in s.requests)
    assert all(req["stream_options"] == {"include_usage": True} for req in s.requests)
    assert not any("stream" in probe for probe in s.probes)  # probes need the usage counts: never streamed


def test_no_stream_sends_plain_requests(mock_server, tmp_path):
    s = mock_server(replies=[""])
    (r,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], stream=False)
    assert "stream" not in s.requests[0]
    assert "stream_options" not in s.requests[0]
    assert (r["prompt_seconds"], r["completion_tokens"]) == (None, 5)


@pytest.mark.parametrize("server_options", [{"streams": False}, {"stream_usage": False}])
def test_prompt_seconds_unknown_unless_every_reply_has_it(mock_server, tmp_path, server_options):
    # Without a stream there's no first token; without usage the reply isn't in usage_seconds, which prompt_seconds
    # must match for the generation speed.
    s = mock_server(replies=[""], **server_options)
    (r,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert r["prompt_seconds"] is None


def test_add_prompt_time():
    result = {"prompt_seconds": None}
    counted = {"completion_tokens": 3}
    assert llm_bench.add_prompt_time(result, counted, 0.5, True) is True
    assert llm_bench.add_prompt_time(result, counted, 0.25, True) is True
    assert result["prompt_seconds"] == 0.75
    assert llm_bench.add_prompt_time(result, {}, 0.5, True) is False  # no completion tokens reported
    assert result["prompt_seconds"] is None
    assert llm_bench.add_prompt_time(result, counted, 0.5, False) is False  # an earlier reply had none
    assert result["prompt_seconds"] is None
    result = {"prompt_seconds": None}
    assert llm_bench.add_prompt_time(result, counted, None, True) is False  # not streamed
    assert result["prompt_seconds"] is None


def test_request_error_keeps_the_earlier_replies_prompt_seconds(mock_server, tmp_path):
    s = mock_server(replies=["", Reply(status=500, body=b"{}")])
    (r,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], attempts=2)
    assert r["finish_reason"] == "http_500"
    assert r["prompt_seconds"] is not None


# --- pp_tok_per_s ---


def test_context_check_measures_the_prompt_speed(mock_server, tmp_path, monkeypatch):
    # Each probe takes 4 s on a stand-in clock; the speed is the full-size probe's prompt tokens over that time.
    replies, real_probe = [], llm_bench.probe

    def probe(client, content):
        replies.append(real_probe(client, content)._replace(seconds=4.0))
        return replies[-1]

    monkeypatch.setattr(llm_bench, "probe", probe)
    s = mock_server(replies=[""])
    (r,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert r["context"] == "ok"
    assert len(replies) == 3  # the warm-up, the calibration and the full-size prompt
    assert r["pp_tok_per_s"] == round(replies[-1].usage["prompt_tokens"] / 4.0, 1)


def test_prompt_speed_unknown_without_a_passed_check(mock_server, tmp_path):
    s = mock_server(replies=[""])
    (r,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], context_check=False)
    assert r["pp_tok_per_s"] is None
    s = mock_server(replies=[""], context=500)  # truncated: short
    (r,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert r["context"].startswith("short:")
    assert r["pp_tok_per_s"] is None


def test_full_size_probe_is_new_every_time(mock_server, tmp_path):
    # A server's prompt cache must not answer the timed probe from an earlier run.
    s = mock_server(replies=["", ""])
    run_endpoint(s, tmp_path, tasks=TASKS[:1])
    run_endpoint(s, tmp_path, tasks=TASKS[:1])
    prompts = [p["messages"][0]["content"] for p in s.probes]
    assert len(prompts) == 6  # per run: the warm-up, the calibration and the full-size prompt
    calibration, full = prompts[1::3], prompts[2::3]
    assert calibration[0] == calibration[1]  # untimed: no marker needed
    assert full[0] != full[1]
    assert all(p.startswith(llm_bench.CONTEXT_CHECK_PREFIX) for p in full)
    assert full[0].split("\n\n", 2)[2] == full[1].split("\n\n", 2)[2]  # only the marker differs


def test_prompt_speed_leaves_out_cached_tokens():
    def reply(usage, seconds=2.0):
        return llm_bench.ChatResult("", "length", usage, None, seconds, "")

    client_ = client("http://gpu-box/v1")
    assert llm_bench.prompt_speed(client_, reply({"prompt_tokens": 1000})) == 500.0
    cached = {"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 200}}
    assert llm_bench.prompt_speed(client_, reply(cached)) == 400.0
    bad_cache = {"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": "200"}}
    assert llm_bench.prompt_speed(client_, reply(bad_cache)) == 500.0  # not a count: ignored
    all_cached = {"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 1000}}
    assert llm_bench.prompt_speed(client_, reply(all_cached)) is None
    assert llm_bench.prompt_speed(client_, reply({})) is None
    assert llm_bench.prompt_speed(client_, reply({"prompt_tokens": 1000}, seconds=0.0)) is None


# --- results file and summary ---


def test_results_file_reads_the_new_columns(tmp_path):
    path = tmp_path / "results.csv"
    llm_bench_row = {k: "" for k in llm_bench.FIELDS} | {
        "endpoint": "e",
        "model": "m",
        "task": "py_a",
        "lang": "python",
        "passed": "1",
        "passed_on": "1",
        "prompt_seconds": "1.5",
        "pp_tok_per_s": "812.3",
    }
    path.write_text(",".join(llm_bench.FIELDS) + "\n" + ",".join(llm_bench_row[k] for k in llm_bench.FIELDS) + "\n")
    (r,) = llm_bench.read_results(path)
    assert (r["prompt_seconds"], r["pp_tok_per_s"], r["usage_seconds"]) == (1.5, 812.3, None)
    path.write_text(path.read_text().replace("812.3", "-1"))
    with pytest.raises(ValueError, match="pp_tok_per_s is -1.0, not a number from 0"):
        llm_bench.read_results(path)


def test_summarize_prompt_time_and_speeds():
    rows = [
        row("py_a", 1, run_id="r1", completion_tokens=100, usage_seconds=12.0, prompt_seconds=2.0, pp_tok_per_s=900.0),
        row("py_b", 0, run_id="r1", completion_tokens=50, usage_seconds=6.0, prompt_seconds=1.0, pp_tok_per_s=900.0),
        row("py_a", 1, run_id="r2", completion_tokens=100, usage_seconds=11.0, prompt_seconds=1.0, pp_tok_per_s=1100.0),
        row("py_b", 1, run_id="r2", completion_tokens=50, usage_seconds=6.0, prompt_seconds=2.0, pp_tok_per_s=1100.0),
    ]
    (g,) = llm_bench.summarize(rows)[0]
    assert g["prompt_s"] == pytest.approx(3.0)  # per round: py_a (2 + 1) / 2 + py_b (1 + 2) / 2
    assert g["gtps"] == pytest.approx(300 / (10 + 5 + 10 + 4))
    assert g["pp"] == pytest.approx(1000.0)  # the mean over runs, not over rows


def test_summarize_prompt_seconds_unknown_unless_every_reply_has_it():
    rows = [
        row("py_a", 1, usage_seconds=12.0, prompt_seconds=2.0),
        row("py_b", 1, usage_seconds=6.0, prompt_seconds=None),  # e.g. a row from an older version
    ]
    (g,) = llm_bench.summarize(rows)[0]
    assert g["prompt_s"] is None
    assert g["gtps"] == pytest.approx(5 / 10)  # from the trials that have it
    assert g["pp"] is None


def test_summary_shows_the_new_columns_only_with_data(capsys):
    plain = [row("py_a", 1)]
    llm_bench.print_summary(plain)
    out = capsys.readouterr().out
    assert "prompt_s" not in out
    assert "gen_tok/s" not in out
    assert "tok/s" in out.split()  # throughput stands in for the generation speed
    streamed = [row("py_a", 1, usage_seconds=3.0, prompt_seconds=1.0, pp_tok_per_s=1234.4)]
    llm_bench.print_summary(streamed)
    lines = capsys.readouterr().out.splitlines()
    header = next(line for line in lines if "pass@1" in line).split()
    values = next(line for line in lines if line.startswith("m ")).split()
    cells = dict(zip(header, values, strict=True))
    assert (cells["sec"], cells["prompt_s"], cells["gen_tok/s"]) == ("1.0", "1.0", "2.5")
    assert "tok/s" not in cells  # prompt_s, compl_tok and gen_tok/s give it
    assert "pp_tok/s" not in cells  # only in the summary CSV


def test_summary_keeps_throughput_while_some_model_has_no_generation_speed(capsys):
    rows = [
        row("py_a", 1, model="a", completion_tokens=100, usage_seconds=4.0, prompt_seconds=None),
        row("py_a", 1, model="b", completion_tokens=100, usage_seconds=5.0, prompt_seconds=None),
    ]
    llm_bench.print_summary(rows)
    lines = capsys.readouterr().out.splitlines()
    header = next(line for line in lines if "pass@1" in line).split()
    cells = {
        line.split()[0]: dict(zip(header, line.split(), strict=True)) for line in lines if line[:2] in ("a ", "b ")
    }
    assert (cells["a"]["tok/s"], cells["b"]["tok/s"]) == ("25.0", "20.0")
    rows[1]["prompt_seconds"] = 1.0  # b has a generation speed, a doesn't: tok/s stays, for both
    llm_bench.print_summary(rows)
    lines = capsys.readouterr().out.splitlines()
    header = next(line for line in lines if "pass@1" in line).split()
    cells = {
        line.split()[0]: dict(zip(header, line.split(), strict=True)) for line in lines if line[:2] in ("a ", "b ")
    }
    assert (cells["a"]["tok/s"], cells["a"]["gen_tok/s"]) == ("25.0", "-")
    assert (cells["b"]["tok/s"], cells["b"]["gen_tok/s"]) == ("20.0", "25.0")
    rows[0]["prompt_seconds"] = 2.0  # every model has a generation speed: tok/s goes
    llm_bench.print_summary(rows)
    header = next(line for line in capsys.readouterr().out.splitlines() if "pass@1" in line).split()
    assert "tok/s" not in header
    assert "gen_tok/s" in header


def test_summary_csv_has_the_new_columns(capsys):
    llm_bench.print_summary([row("py_a", 1, usage_seconds=3.0, prompt_seconds=1.0, pp_tok_per_s=1234.44)], "csv")
    header, values = capsys.readouterr().out.splitlines()
    rec = dict(zip(header.split(","), values.split(","), strict=True))
    assert (rec["prompt_seconds"], rec["gen_tok_per_s"], rec["pp_tok_per_s"]) == ("1.0", "2.5", "1234.4")
    llm_bench.print_summary([row("py_a", 1)], "csv")
    header, values = capsys.readouterr().out.splitlines()
    rec = dict(zip(header.split(","), values.split(","), strict=True))
    assert (rec["prompt_seconds"], rec["gen_tok_per_s"], rec["pp_tok_per_s"]) == ("", "", "")
