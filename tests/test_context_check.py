"""The context size check before a model's trials."""

import json
import threading
from types import SimpleNamespace

import pytest
from conftest import TASKS, Reply, opts, run_endpoint

import llm_bench


@pytest.mark.parametrize(
    ("server", "options", "context"),
    [
        ({}, {}, "ok"),
        ({}, {"max_tokens": 5000}, "ok"),
        ({"context": 500}, {}, "short:500"),  # server truncates prompts to its context
        ({"context": 3000}, {"max_tokens": 5000}, "short:3000"),
        ({"reject_over": 800}, {}, "rejected:http_400"),  # even the calibration prompt is refused
        ({"reject_over": 3000}, {"max_tokens": 5000}, "rejected:http_400"),  # only the full-size prompt is refused
        ({"probe_reply": Reply(body=b'{"choices": [{"message": {"content": "OK"}}]}')}, {}, "unchecked"),  # no usage
    ],
)
def test_context_check(mock_server, tmp_path, server, options, context):
    s = mock_server(replies=[""], **server)
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], **options)
    assert row["context"] == context
    assert row["finish_reason"] == "stop"  # the task still runs
    if context == "ok":
        need = llm_bench.context_needed(opts(**options))
        assert len(s.probes) == 3
        prompt_tokens = 10 + len(s.probes[2]["messages"][0]["content"].split())  # mock: 1 token per word
        assert 0.97 * need <= prompt_tokens <= need - 1  # room for the probe's completion token


def probe_usage(prompt_tokens):
    return Reply(
        body=json.dumps(
            {
                "choices": [{"message": {"content": "OK"}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 1},
            }
        ).encode()
    )


@pytest.mark.parametrize(
    ("warm_up", "calibration", "context", "message"),
    [
        (1, 1.0000000000000002, "unchecked", "reports no token usage"),  # a fraction: no count, not 2e23 filler words
        (1, "5000", "unchecked", "reports no token usage"),
        (10, 11, "short:11", "0.0005 tokens per word"),  # too few tokens per word: the calibration prompt was cut off
        (10, 50_000, "unchecked", "25 tokens per word"),
    ],
)
def test_context_check_rejects_implausible_counts(
    mock_server, tmp_path, capsys, warm_up, calibration, context, message
):
    s = mock_server(replies=[""], probe_reply=[probe_usage(warm_up), probe_usage(calibration)])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert row["context"] == context
    assert len(s.probes) == 2  # warm-up and calibration: no filler prompt is built from these counts
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("reported", [None, "4000", 4000.5])
def test_context_check_unchecked_without_full_size_count(mock_server, tmp_path, capsys, reported):
    # The calibration counts are fine, but the full-size prompt's count is missing or invalid: that's not "short:0".
    full_size = (
        Reply(body=b'{"choices": [{"message": {"content": "OK"}, "finish_reason": "length"}]}')
        if reported is None
        else probe_usage(reported)
    )
    s = mock_server(replies=[""], probe_reply=[probe_usage(10), probe_usage(2010), full_size])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert row["context"] == "unchecked"
    assert len(s.probes) == 3
    assert "no token usage for the" in capsys.readouterr().err


def test_context_check_ok_when_the_short_prompt_already_fills_the_need(mock_server, tmp_path):
    # A server whose own prompt makes even the warm-up need more tokens than required: no filler prompt to build.
    need = llm_bench.context_needed(opts())
    s = mock_server(replies=[""], probe_reply=[probe_usage(need + 5)])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert row["context"] == "ok"
    assert len(s.probes) == 1


@pytest.mark.parametrize(
    ("failure", "error"), [(Reply(close=True), "disconnected"), (Reply(body=b"{"), "bad_response")]
)
def test_context_check_unchecked_when_the_full_size_prompt_fails(mock_server, tmp_path, capsys, failure, error):
    # Only an HTTP error is the server rejecting the prompt; a dropped connection or a bad reply says nothing.
    s = mock_server(replies=[""], probe_reply=[probe_usage(10), probe_usage(2010), failure])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert row["context"] == "unchecked"
    assert f"failed: {error})" in capsys.readouterr().err


def test_context_check_disabled(mock_server, tmp_path):
    s = mock_server(replies=[""], context=500)
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], context_check=False)
    assert row["context"] == "unchecked"
    assert len(s.probes) == 1


def test_full_size_prompt_leaves_room_for_the_probe_reply(monkeypatch):
    # Servers that refuse a prompt plus max_tokens over their context (vLLM, the llama.cpp server) must accept the
    # full-size prompt plus the probe's completion token when their context holds exactly the need, even with an
    # exact tokens-per-word estimate (here 1 token per filler word on top of a 10-token base).
    client = llm_bench.ModelClient("label", "http://gpu-box/v1", "test/model", opts(max_tokens=5000), threading.Event())
    need = llm_bench.context_needed(client.opts)

    def probe(client, content):
        tokens = 10 + len(content.removeprefix(llm_bench.CONTEXT_CHECK_PREFIX).split())
        if tokens + 1 > need:
            return llm_bench.request_failed("http_400", 0.1)
        return llm_bench.ChatResult("", "length", {"prompt_tokens": tokens, "completion_tokens": 1}, None, 0.1, "")

    monkeypatch.setattr(llm_bench, "probe", probe)
    assert llm_bench.check_full_context(client, 10, 1.0)[0] == "ok"


def test_default_max_tokens_fill_a_32k_context():
    # The default --max-tokens is the largest whose context need, with the default attempts, fits 32768 tokens.
    defaults = SimpleNamespace(attempts=llm_bench.DEFAULT_ATTEMPTS, max_tokens=llm_bench.DEFAULT_MAX_TOKENS)
    assert llm_bench.context_needed(defaults) == 32768
