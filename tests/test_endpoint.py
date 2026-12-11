"""The per-endpoint loop against the mock server: rows, model errors, retries with feedback, repeats, --resume
and usage counts. No sandbox needed: no reply here contains code to run."""

import csv
import json
import threading
import time
from types import SimpleNamespace

import pytest
from conftest import MODEL_DIR, TASKS, Reply, endpoint, opts, read_csv, run_endpoint

import llm_bench


def test_model_errors_skip_rest_of_model_only(mock_server, tmp_path):
    s = mock_server(models=["a", "b"], replies=[Reply(status=500, body=b"{}")] * 6)
    rows = run_endpoint(s, tmp_path, models=["a", "b"])
    for model in ("a", "b"):  # the next model still runs: the server is fine, the model isn't
        finishes = [r["finish_reason"] for r in rows if r["model"] == model]
        assert finishes == ["http_500"] * 3 + ["skipped"] * 2
    assert len(s.requests) == 6
    assert len(read_csv(tmp_path / "results.csv")) == 10  # every task has a row, so x/N stays honest
    assert {r["fail_stage"] for r in rows} == {"request"}


def test_model_error_streak_resets_on_success(mock_server, tmp_path):
    err = Reply(status=500, body=b"{}")
    s = mock_server(replies=[err, err, "no code here", err, err])
    finishes = [r["finish_reason"] for r in run_endpoint(s, tmp_path)]
    assert finishes == ["http_500", "http_500", "stop", "http_500", "http_500"]


def test_rate_limited_request_is_retried_not_recorded(mock_server, tmp_path):
    limited = Reply(status=429, body=b'{"error": "rate limit"}', headers={"Retry-After": "0"})
    s = mock_server(replies=[limited, limited, "no code here"])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], attempts=1)
    assert (row["finish_reason"], row["attempts"]) == ("stop", 1)  # the reply after the retries, as one attempt
    assert len(s.requests) == 3


def test_no_code_reply(mock_server, tmp_path):
    s = mock_server(replies=["", "   "])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], attempts=2)
    assert (row["passed"], row["attempts"], row["fail_stage"]) == (0, 2, "no_code")
    assert "did not contain any code" in s.requests[1]["messages"][-1]["content"]
    assert (tmp_path / f"runs/{MODEL_DIR}/py_t0/cfg/repeat_1/attempt_1/log.txt").read_text() == "[no code in reply]"


def test_colliding_model_ids_get_separate_transcripts(mock_server, tmp_path):
    s = mock_server(models=[".foo", "_foo"], replies=["", ""])
    run_endpoint(s, tmp_path, models=[".foo", "_foo"], tasks=TASKS[:1])
    dirs = sorted(p.name for p in (tmp_path / "runs").iterdir())
    assert dirs == sorted(llm_bench.model_dirs([".foo", "_foo"]).values())
    assert dirs[0] == "_foo"
    assert dirs[1].startswith("_foo~")
    for d in dirs:
        assert (tmp_path / "runs" / d / "py_t0/cfg/repeat_1/attempt_1/response.md").is_file()


def test_results_are_appended(mock_server, tmp_path):
    s = mock_server(replies=["", ""])
    run_endpoint(s, tmp_path, tasks=TASKS[:1])
    run_endpoint(s, tmp_path, tasks=TASKS[1:2])
    lines = (tmp_path / "results.csv").read_text().splitlines()
    assert lines[0] == ",".join(llm_bench.FIELDS)
    assert len(lines) == 3
    assert [r["task"] for r in read_csv(tmp_path / "results.csv")] == ["py_t0", "py_t1"]


def test_feedback_messages():
    assert "Output of `./t`" in llm_bench.feedback("test", "./t", "boom")
    assert "time limit" in llm_bench.feedback("time_limit", "./t", "")
    assert "did not contain any code" in llm_bench.feedback("no_code", None, None)


def test_load_failure_skips_model(mock_server, tmp_path):
    s = mock_server(models=["a", "b"], probe_reply=Reply(status=500, body=b'{"error": "out of memory"}'))
    rows = run_endpoint(s, tmp_path, models=["a", "b"], tasks=TASKS[:2])
    assert [(r["model"], r["finish_reason"], r["fail_stage"]) for r in rows] == [
        ("a", "http_500", "load"),
        ("a", "http_500", "load"),
        ("b", "http_500", "load"),
        ("b", "http_500", "load"),
    ]
    assert s.requests == []  # no task was sent


def test_load_time_is_separate_from_task_time(mock_server, tmp_path, monkeypatch):
    # llm_bench's clock moves only while waiting: 7 s for each request, plus 100 s for the load probe (which also
    # sends one). load_seconds covers that first probe only, not the context check that follows it.
    now, real_probe, real_chat = [0.0], llm_bench.probe, llm_bench.chat

    def probe(client, content):
        now[0] += 100
        return real_probe(client, content)

    def chat(client, payload):
        now[0] += 7
        return real_chat(client, payload)

    monkeypatch.setattr(llm_bench, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=time.sleep))
    monkeypatch.setattr(llm_bench, "probe", probe)
    monkeypatch.setattr(llm_bench, "chat", chat)
    s = mock_server(replies=[""])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert row["load_seconds"] == 107
    assert row["seconds"] == 7


@pytest.mark.parametrize(
    "server_options",
    [
        {"replies": [Reply(status=500, body=b"{}")]},  # the task's request fails
        {"replies": ["```python\nx = 1\n```"], "probe_reply": Reply(status=500, body=b"{}")},  # loading fails
    ],
)
def test_request_failing_after_interrupt_is_not_recorded(mock_server, tmp_path, monkeypatch, server_options):
    # Ctrl-C may also stop a server started from the same terminal, so the request in flight fails: that error says
    # nothing about the model, so neither a failed trial nor a "load" row for every remaining trial is written.
    s, stop = mock_server(**server_options), threading.Event()
    real_http_json = llm_bench.http_json

    def http_json(*args, **kwargs):
        stop.set()  # as if Ctrl-C arrived while waiting for the reply
        return real_http_json(*args, **kwargs)

    monkeypatch.setattr(llm_bench, "http_json", http_json)
    rows = []
    llm_bench.run_endpoint(endpoint(s, tmp_path), llm_bench.Run(opts(), TASKS[:3], rows, stop))
    assert rows == []
    assert llm_bench.read_results(tmp_path / "results.csv") == []


def test_interrupted_attempt_is_not_recorded(mock_server, tmp_path, monkeypatch):
    # Ctrl-C stops the sandbox mid-test: that failure says nothing about the solution, so the trial gets no row
    # (--resume runs it later) instead of a failed one.
    s, stop = mock_server(replies=["```python\nx = 1\n```"]), threading.Event()

    def check_reply(task, text, adir):
        stop.set()  # as if Ctrl-C arrived while the attempt was being built and tested
        return False, "test", "python3 test_solution.py", "Terminated"

    monkeypatch.setattr(llm_bench, "check_reply", check_reply)
    rows = []
    llm_bench.run_endpoint(endpoint(s, tmp_path), llm_bench.Run(opts(), TASKS[:1], rows, stop))
    assert rows == []
    assert llm_bench.read_results(tmp_path / "results.csv") == []


@pytest.mark.parametrize(
    ("resume", "rows", "want"),
    [
        (False, [("go_t", "stop")], True),  # without --resume every trial runs
        (True, [], True),
        (True, [("go_t", "stop")], False),  # finished
        (True, [("go_t", "http_500")], True),  # run again
        (True, [("py_t", "stop")], True),
    ],
)
def test_go_trials_left(tmp_path, resume, rows, want):
    csv_path = tmp_path / "results_e.csv"
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=llm_bench.FIELDS, restval="")
        w.writeheader()
        for task, finish in rows:
            w.writerow(
                {
                    "endpoint": "e",
                    "model": "m",
                    "task": task,
                    "lang": "go",
                    "passed": 1,
                    "passed_on": 1,
                    "finish_reason": finish,
                    "config": "cfg",
                }
            )
    tasks = [{"name": "go_t", "lang": "go", "config": "cfg"}, {"name": "py_t", "lang": "python", "config": "cfg"}]
    args = SimpleNamespace(resume=resume, repeat=1)
    endpoints = [llm_bench.Endpoint("e", "http://localhost:1/v1", ["m"], csv_path, tmp_path / "runs")]
    assert llm_bench.go_trials_left(args, endpoints, tasks) is want
    assert llm_bench.go_trials_left(args, endpoints, tasks[1:]) is False


def test_output_paths_creates_private_directories(tmp_path):
    # New output and transcript directories are the owner's alone; an existing directory keeps its mode.
    args = SimpleNamespace(output_dir=tmp_path / "new" / "out", tag=None)
    ((csv_path, runs_dir),) = llm_bench.output_paths(args, {"e": ["m"]}).values()
    for d in (tmp_path / "new", tmp_path / "new" / "out", tmp_path / "new" / "out" / "runs"):
        assert d.stat().st_mode & 0o077 == 0, d
    assert (csv_path, runs_dir) == (args.output_dir / "results_e.csv", args.output_dir / "runs" / "e")
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    llm_bench.output_paths(SimpleNamespace(output_dir=shared, tag="t"), {"e": ["m"]})
    assert shared.stat().st_mode & 0o777 == 0o755
    assert (shared / "runs").stat().st_mode & 0o077 == 0


def test_params_metadata_and_config_in_rows(mock_server, tmp_path):
    s = mock_server(replies=[""])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], params={"top_p": 0.5, "seed": 1})
    assert s.requests[0]["top_p"] == 0.5
    assert s.probes[0]["seed"] == 1
    assert (row["params"], row["run_id"], row["config"]) == ('{"seed":1,"top_p":0.5}', "test-run", "cfg")
    (csv_row,) = read_csv(tmp_path / "results.csv")
    assert list(csv_row) == llm_bench.FIELDS


def test_config_hash():
    task = {"name": "py_x", "lang": "python", "prompt": "p", "test": "t"}
    base = {"timeout": 1800, "max_tokens": 100, "attempts": 3}
    settings = llm_bench.settings_fingerprint(opts(**base))
    h = llm_bench.config_hash(settings, task)
    assert len(h) == 12
    assert h == llm_bench.config_hash(settings, dict(task))
    assert h != llm_bench.config_hash(settings, {**task, "prompt": "p2"})
    assert h != llm_bench.config_hash(settings, {**task, "test": "t2"})
    for change in ({"max_tokens": 101}, {"attempts": 2}, {"params": {"seed": 1}}):
        other = llm_bench.settings_fingerprint(opts(**{**base, **change}))
        assert h != llm_bench.config_hash(other, task)


def test_repeat_runs_each_task_k_times_repeat_major(mock_server, tmp_path):
    s = mock_server(replies=[""] * 4)
    rows = run_endpoint(s, tmp_path, tasks=TASKS[:2], repeat=2)
    assert [(r["task"], r["repeat"]) for r in rows] == [("py_t0", 1), ("py_t1", 1), ("py_t0", 2), ("py_t1", 2)]
    assert (tmp_path / f"runs/{MODEL_DIR}/py_t0/cfg/repeat_2/attempt_1").is_dir()
    assert len(s.probes) == 3  # one warm-up and context check per model, not per repeat


def test_repeat_numbers_continue_across_runs(mock_server, tmp_path):
    s = mock_server(replies=[""] * 2)
    run_endpoint(s, tmp_path, tasks=TASKS[:1])
    run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert [r["repeat"] for r in llm_bench.read_results(tmp_path / "results.csv")] == [1, 2]


def test_resume_skips_finished_and_retries_request_errors(mock_server, tmp_path):
    err = Reply(status=500, body=b"{}")
    s = mock_server(replies=["", err, ""])
    run_endpoint(s, tmp_path, tasks=TASKS[:2])  # t0 finishes, t1 gets http_500
    rows = run_endpoint(s, tmp_path, tasks=TASKS[:2], resume=True)
    assert [(r["task"], r["repeat"], r["finish_reason"]) for r in rows] == [("py_t1", 2, "stop")]
    rows = run_endpoint(s, tmp_path, tasks=TASKS[:2], resume=True)
    assert rows == []
    assert len(s.requests) == 3  # nothing left: not even a warm-up


def test_resume_with_repeat_tops_up(mock_server, tmp_path):
    s = mock_server(replies=[""] * 3)
    run_endpoint(s, tmp_path, tasks=TASKS[:1])
    rows = run_endpoint(s, tmp_path, tasks=TASKS[:1], repeat=3, resume=True)
    assert [r["repeat"] for r in rows] == [2, 3]


def test_resume_ignores_rows_with_other_config(mock_server, tmp_path):
    s = mock_server(replies=[""] * 2)
    run_endpoint(s, tmp_path, tasks=TASKS[:1])
    changed = [{**TASKS[0], "config": "other"}]  # e.g. the prompt changed
    assert len(run_endpoint(s, tmp_path, tasks=changed, resume=True)) == 1


def test_transcripts_of_other_configs_are_kept(mock_server, tmp_path):
    s = mock_server(replies=["first", "second"])
    run_endpoint(s, tmp_path, tasks=TASKS[:1])
    rows = run_endpoint(s, tmp_path, tasks=[{**TASKS[0], "config": "other"}])  # e.g. --attempts changed
    assert rows[0]["repeat"] == 1  # numbering restarts for the new config, but in its own directory
    for config, reply in (("cfg", "first"), ("other", "second")):
        response = tmp_path / f"runs/{MODEL_DIR}/py_t0/{config}/repeat_1/attempt_1/response.md"
        assert response.read_text() == reply


def test_length_budget_skips_rest_of_model(mock_server, tmp_path):
    long = Reply(body=json.dumps({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}).encode())
    s = mock_server(models=["a", "b"], replies=[long, long, long, long])
    rows = run_endpoint(s, tmp_path, models=["a", "b"], tasks=TASKS[:3], max_length_finishes=2)
    assert [(r["model"], r["finish_reason"], r["fail_stage"]) for r in rows] == [
        ("a", "length", "no_code"),
        ("a", "length", "no_code"),
        ("a", "skipped", "budget"),
        ("b", "length", "no_code"),
        ("b", "length", "no_code"),
        ("b", "skipped", "budget"),
    ]
    # Trials skipped by the budget are final: --resume doesn't give the model a new budget for them.
    assert run_endpoint(s, tmp_path, models=["a", "b"], tasks=TASKS[:3], max_length_finishes=2, resume=True) == []


def usage_reply(text="", **usage):
    return Reply(
        body=json.dumps(
            {
                "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, **usage},
            }
        ).encode()
    )


def test_reasoning_tokens_are_summed_over_attempts(mock_server, tmp_path):
    s = mock_server(
        replies=[
            usage_reply(completion_tokens_details={"reasoning_tokens": 7}),
            usage_reply(completion_tokens_details={"reasoning_tokens": 3}),
        ]
    )
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], attempts=2)
    assert row["reasoning_tokens"] == 10
    assert read_csv(tmp_path / "results.csv")[0]["reasoning_tokens"] == "10"


@pytest.mark.parametrize(
    "usage",
    [
        {},  # not reported
        {"completion_tokens_details": None},
        {"completion_tokens_details": "lots"},  # malformed: ignored, not a bad response
        {"completion_tokens_details": {"reasoning_tokens": "7"}},
        {"completion_tokens_details": {"reasoning_tokens": True}},
    ],
)
def test_reasoning_tokens_empty_when_not_reported(mock_server, tmp_path, usage):
    s = mock_server(replies=[usage_reply(**usage)])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert (row["finish_reason"], row["reasoning_tokens"]) == ("stop", None)
    assert read_csv(tmp_path / "results.csv")[0]["reasoning_tokens"] == ""


@pytest.mark.parametrize("reported", [(None, 4), (4, None)])
def test_reasoning_tokens_empty_unless_every_reply_reports_them(mock_server, tmp_path, reported):
    # A partial sum would sit next to the completion tokens of all replies, on another scale.
    s = mock_server(
        replies=[
            usage_reply() if n is None else usage_reply(completion_tokens_details={"reasoning_tokens": n})
            for n in reported
        ]
    )
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], attempts=2)
    assert (row["attempts"], row["reasoning_tokens"]) == (2, None)


def test_skipped_trials_have_no_reasoning_tokens(mock_server, tmp_path):
    s = mock_server(replies=[Reply(status=500, body=b"{}")] * 3)
    rows = run_endpoint(s, tmp_path)
    assert {r["reasoning_tokens"] for r in rows} == {None}


NO_USAGE = json.dumps({"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]}).encode()


def test_usage_seconds_count_only_replies_that_report_usage(mock_server, tmp_path):
    measured = usage_reply()
    measured.sleep = 0.1
    s = mock_server(replies=[Reply(body=NO_USAGE, sleep=0.5), measured])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], attempts=2)
    assert row["seconds"] >= 0.6
    assert 0.1 <= row["usage_seconds"] < 0.5  # only the second, measured reply
    assert float(read_csv(tmp_path / "results.csv")[0]["usage_seconds"]) == row["usage_seconds"]


def test_usage_seconds_zero_without_usage_or_reply(mock_server, tmp_path):
    s = mock_server(replies=[Reply(body=NO_USAGE), Reply(status=500, body=b"{}")])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], attempts=2)
    assert (row["finish_reason"], row["usage_seconds"]) == ("http_500", 0.0)


def test_usage_seconds_use_the_request_time_from_chat(monkeypatch, mock_server, tmp_path):
    real_chat = llm_bench.chat

    def chat_with_slow_server(*args):  # 0.3 s of waiting for the server around a request it says took 0.0004 s
        time.sleep(0.3)
        return real_chat(*args)._replace(seconds=0.0004)

    s = mock_server(replies=[usage_reply()])
    monkeypatch.setattr(llm_bench, "chat", chat_with_slow_server)
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert row["seconds"] >= 0.3  # all waiting, as before
    assert row["usage_seconds"] == 0.0004  # only the request, not rounded away


def test_usage_seconds_count_replies_that_report_zero_tokens(mock_server, tmp_path):
    zero, measured = usage_reply(completion_tokens=0), usage_reply()
    zero.sleep = 0.3
    s = mock_server(replies=[zero, measured])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], attempts=2)
    assert row["usage_seconds"] >= 0.3  # a reported 0 is a measurement, not a missing count


def test_durations_ignore_wall_clock_changes(monkeypatch, mock_server, tmp_path):
    readings = iter(range(10**9, 0, -1000))  # the wall clock jumps back 1000 s on every reading
    monkeypatch.setattr(llm_bench.time, "time", lambda: next(readings))
    s = mock_server(replies=[usage_reply()])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert (
        0 <= row["usage_seconds"] <= row["seconds"] + 0.005 < 5
    )  # seconds is rounded to 0.01 s, usage_seconds to 0.1 ms
    assert 0 <= row["load_seconds"] < 5


def reasoning_reply(reasoning, text="", finish="stop", **fields):
    message = {"content": text, "reasoning_content": reasoning}
    return Reply(body=json.dumps({"choices": [{"message": message, "finish_reason": finish}], **fields}).encode())


def test_reasoning_is_saved_beside_the_reply(mock_server, tmp_path):
    # A reply cut off at --max-tokens is often reasoning only: the transcript keeps it, to tell loops from long
    # reasoning, while the reply itself (no code) is scored as before.
    s = mock_server(replies=[reasoning_reply("step 1\nstep 2", finish="length"), ""])
    rows = run_endpoint(s, tmp_path, tasks=TASKS[:2])
    assert [(r["finish_reason"], r["fail_stage"]) for r in rows] == [("length", "no_code"), ("stop", "no_code")]
    first, second = (tmp_path / f"runs/{MODEL_DIR}/{t}/cfg/repeat_1/attempt_1" for t in ("py_t0", "py_t1"))
    assert (first / "reasoning.md").read_text() == "step 1\nstep 2"
    assert (first / "response.md").read_text() == ""
    assert not (second / "reasoning.md").exists()


def test_long_reasoning_is_cut_in_the_transcript(mock_server, tmp_path, monkeypatch):
    monkeypatch.setattr(llm_bench, "MAX_CONTENT_CHARS", 10)
    s = mock_server(replies=[reasoning_reply("r" * 25)])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert (row["finish_reason"], row["fail_stage"]) == ("stop", "no_code")  # not "oversized": only the text counts
    saved = (tmp_path / f"runs/{MODEL_DIR}/py_t0/cfg/repeat_1/attempt_1/reasoning.md").read_text()
    assert saved == "r" * 10 + llm_bench.REASONING_CUT_MARKER.format(limit=10)


def test_reply_from_another_model_skips_rest_of_model(mock_server, tmp_path):
    # The requested model is gone (a server answering with the loaded model instead): every further trial would
    # score the wrong model, so the rest are skipped at once, and --resume runs all of them again.
    s = mock_server(models=["a", "b"], replies=["", reasoning_reply("", model="b"), ""])
    rows = run_endpoint(s, tmp_path, models=["a", "b"], tasks=TASKS[:4])
    assert [(r["model"], r["finish_reason"], r["fail_stage"]) for r in rows[:4]] == [
        ("a", "stop", "no_code"),
        ("a", "wrong_model", "request"),
        ("a", "skipped", "request"),
        ("a", "skipped", "request"),
    ]
    assert [r["finish_reason"] for r in rows[4:]] == ["stop"] * 4  # the next model still runs
    assert len(s.requests) == 6
    assert [r["task"] for r in run_endpoint(s, tmp_path, models=["a"], tasks=TASKS[:4], resume=True)] == [
        "py_t1",
        "py_t2",
        "py_t3",
    ]


def test_warm_up_reply_from_another_model_skips_the_model(mock_server, tmp_path):
    s = mock_server(models=["a", "b"], probe_reply=reasoning_reply("", model="b"))
    rows = run_endpoint(s, tmp_path, models=["a"], tasks=TASKS[:2])
    assert [(r["finish_reason"], r["fail_stage"]) for r in rows] == [("wrong_model", "load")] * 2
    assert s.requests == []


@pytest.mark.parametrize(("tag", "recorded"), [("rocm", "rocm"), (None, "")])
def test_rows_record_the_tag(mock_server, tmp_path, tag, recorded):
    s = mock_server(replies=["no code here"])
    (row,) = run_endpoint(s, tmp_path, tasks=TASKS[:1], tag=tag)
    assert row["tag"] == recorded
    assert read_csv(tmp_path / "results.csv")[0]["tag"] == recorded


def sandbox_fails_for(*names):
    """A check_reply stub: the sandbox fails for the tasks named, and the others pass."""

    def check_reply(task, text, adir):
        adir.mkdir(parents=True)
        if task["name"] in names:
            return False, "sandbox", None, "bwrap: setting up uid map: Permission denied"
        return True, None, None, None

    return check_reply


def test_sandbox_error_ends_the_trial_without_feedback(mock_server, tmp_path, monkeypatch, capsys):
    # A sandbox that failed says nothing about the solution: no feedback, and --resume runs the trial again.
    s = mock_server(replies=["```python\nx = 1\n```"] * 3)
    monkeypatch.setattr(llm_bench, "check_reply", sandbox_fails_for("py_t0"))
    checks = []
    monkeypatch.setattr(llm_bench, "sandbox_problem", lambda: checks.append(1))  # None: the failure was transient
    rows = run_endpoint(s, tmp_path, tasks=TASKS[:2], attempts=3)
    got = [(r["task"], r["passed"], r["attempts"], r["finish_reason"], r["fail_stage"]) for r in rows]
    assert got == [("py_t0", 0, 1, "sandbox_error", "sandbox"), ("py_t1", 1, 1, "stop", None)]
    assert len(s.requests) == 2  # no second attempt for py_t0
    assert len(checks) == 1  # the sandbox was checked once, after the failure
    err = capsys.readouterr().err
    assert "m/test/model/py_t0: the sandbox failed, not the solution:\nbwrap: setting up uid map" in err
    monkeypatch.setattr(llm_bench, "check_reply", sandbox_fails_for())
    rows = run_endpoint(s, tmp_path, tasks=TASKS[:2], resume=True)
    assert [(r["task"], r["repeat"], r["passed"]) for r in rows] == [("py_t0", 2, 1)]


def test_broken_sandbox_stops_the_endpoint(mock_server, tmp_path, monkeypatch, capsys):
    s = mock_server(models=["a", "b"], replies=["```python\nx = 1\n```"] * 4)
    monkeypatch.setattr(llm_bench, "check_reply", sandbox_fails_for(*(t["name"] for t in TASKS)))
    monkeypatch.setattr(llm_bench, "sandbox_problem", lambda: "Failed to connect to bus: No such file or directory")
    rows = run_endpoint(s, tmp_path, models=["a", "b"], tasks=TASKS[:2])
    assert [(r["model"], r["task"], r["finish_reason"]) for r in rows] == [("a", "py_t0", "sandbox_error")]
    assert len(s.requests) == 1  # the other trials, and model b, are left for --resume
    assert {p["model"] for p in s.probes} == {"a"}
    err = capsys.readouterr().err
    assert "m: the sandbox stopped working:\nFailed to connect to bus" in err
    assert "stopping this endpoint; the trials it didn't run have no rows" in err


def test_interrupted_sandbox_check_is_not_reported_as_broken(mock_server, tmp_path, monkeypatch, capsys):
    # Ctrl-C during the check after a sandbox failure stops the check's sandbox too: that's an interruption.
    s, stop = mock_server(replies=["```python\nx = 1\n```"] * 2), threading.Event()
    monkeypatch.setattr(llm_bench, "check_reply", sandbox_fails_for("py_t0"))

    def sandbox_problem():
        stop.set()
        return "interrupted: no new sandbox starts"

    monkeypatch.setattr(llm_bench, "sandbox_problem", sandbox_problem)
    rows = []
    llm_bench.run_endpoint(endpoint(s, tmp_path), llm_bench.Run(opts(), TASKS[:2], rows, stop))
    assert [(r["task"], r["finish_reason"]) for r in rows] == [("py_t0", "sandbox_error")]
    assert len(s.requests) == 1
    assert "stopped working" not in capsys.readouterr().err
