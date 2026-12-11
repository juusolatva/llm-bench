"""Aggregating result rows into per-model scores (summarize)."""

import pytest
from conftest import RUN1, RUN2, RUN3, row

import llm_bench


def test_summarize_repeats():
    rows = [row("py_a", 1), row("py_a", 2), row("py_b", 0), row("py_b", 0)]
    (g,) = llm_bench.summarize(rows)[0]
    assert (g["n"], g["p1"], g["pass"], g["trials"]) == (2, 0.5, 1.0, [2, 2])  # py_a passed twice, once at attempt 1
    assert g["var1"] == pytest.approx(0.5)  # p=0.5 over 2 trials: 0.25 * 2/1
    assert (g["ct"], g["s"], g["load"]) == (10, 2.0, 2.0)  # means per round, summed over tasks


def test_summarize_leaves_out_request_errors_that_were_run_again():
    # A trial that hit http_500, then passed on --resume: one round, not a failed and a passed one.
    rows = [
        row("py_a", 0, run_id=RUN1, finish_reason="http_500", prompt_tokens=0, completion_tokens=0, seconds=0.0),
        row("py_b", 1, run_id=RUN1),
        row("py_c", 0, run_id=RUN1, finish_reason="skipped", fail_stage="request"),  # nothing replaced it
        row("py_a", 1, run_id=RUN2),
    ]
    (g,) = llm_bench.summarize(rows)[0]
    assert (g["n"], g["pass"], g["trials"], g["retried"]) == (3, 2.0, [1, 1, 1], 1)
    assert (g["var"], g["ct"], g["s"]) == (0.0, 15, 3.0)  # no spread, means not diluted by the error row
    assert g["per_task"]["py_a"] == {"lang": "python", "trials": 1, "passed": 1, "passed_on_first": 1}


def test_summarize_counts_request_errors_that_nothing_replaced():
    # Within one run a request error is a failed round; a later run replaces only as many as it has trials,
    # oldest first, and a retry that failed again can be replaced by a still later one.
    rows = [row("py_a", 1, run_id=RUN1), row("py_a", 0, run_id=RUN1, finish_reason="http_500")]
    (g,) = llm_bench.summarize(rows)[0]
    assert (g["pass"], g["trials"], g["retried"]) == (0.5, [2], 0)
    errors = [row("py_a", 0, run_id=RUN1, finish_reason="disconnected", seconds=float(i)) for i in range(3)]
    (g,) = llm_bench.summarize([*errors, row("py_a", 1, run_id=RUN2)])[0]
    assert (g["pass"], g["trials"], g["retried"]) == (pytest.approx(1 / 3), [3], 1)
    assert g["s"] == pytest.approx((1 + 2 + 1) / 3)  # the oldest error (0 s) was replaced
    retry_failed = [row("py_a", 0, run_id=r, finish_reason="http_500") for r in (RUN1, RUN2)]
    (g,) = llm_bench.summarize(retry_failed)[0]
    assert (g["pass"], g["trials"], g["retried"]) == (0.0, [1], 1)  # one round that failed, not two
    (g,) = llm_bench.summarize([*retry_failed, row("py_a", 1, run_id=RUN3)])[0]
    assert (g["pass"], g["trials"], g["retried"]) == (1.0, [1], 2)


def test_summarize_keeps_a_failed_context_check_from_any_task():
    # Whichever task comes last, a trial run under a failed context check keeps the warning.
    for order in (1, -1):
        rows = [row("py_a", 1, context="short:4000"), row("py_b", 1, context="unchecked"), row("py_c", 1)]
        (g,) = llm_bench.summarize(rows[::order])[0]
        assert g["context"] == "short:4000"
    assert llm_bench.summarize([row("py_a", 1, context="unchecked"), row("py_b", 1)])[0][0]["context"] == "ok"
    assert llm_bench.summarize([row("py_a", 1, context="")])[0][0]["context"] == "unchecked"


def test_summarize_keeps_newest_task_version_and_splits_settings():
    rows = [row("py_a", 0, config="old"), row("py_a", 1, config="new"), row("py_a", 1, settings="s2")]
    groups, dropped = llm_bench.summarize(rows)
    assert dropped == 1
    assert sorted((g["settings"], g["pass"]) for g in groups) == [("s1", 1.0), ("s2", 1.0)]


def test_summarize_scores_all_models_on_the_same_task_version():
    # Model a only has trials of py_a's old version; model b was re-run after the task changed.
    rows = [
        row("py_a", 1, model="a", config="old", run_id="20261101T000000Z"),
        row("py_b", 1, model="a", run_id="20261101T000000Z"),
        row("py_a", 0, model="b", config="old", run_id="20261101T000000Z"),
        row("py_a", 1, model="b", config="new", run_id="20261102T000000Z"),
    ]
    groups, dropped = llm_bench.summarize(rows)
    assert dropped == 2
    assert {g["model"]: (g["n"], g["pass"]) for g in groups} == {"a": (1, 1.0), "b": (1, 1.0)}


def test_summarize_newest_task_version_is_the_latest_run_not_the_last_row():
    # Results files can be passed in any order: the newest version is the one from the latest run.
    rows = [
        row("py_a", 1, model="a", config="new", run_id="20261102T000000Z"),
        row("py_a", 0, model="b", config="old", run_id="20261101T000000Z"),
        row("py_b", 1, model="b", run_id="20261101T000000Z"),
    ]
    groups, dropped = llm_bench.summarize(rows)
    assert dropped == 1
    assert {g["model"]: g["n"] for g in groups} == {"a": 1, "b": 1}  # b keeps only py_b


def test_newest_configs():
    rows = [
        row("py_a", 0, config="v2", run_id="20261102T000000.000Z"),
        row("py_a", 0, config="v1", run_id="20261101T000000.000Z"),  # older run, later row
        row("py_a", 0, config="v0"),  # old file without run_id
        row("py_b", 0, config="b1"),
        row("py_b", 0, config="b2"),  # no run_id: row order decides
        row("py_a", 0, config="s2", settings="s2"),
    ]
    assert llm_bench.newest_configs(rows) == {("s1", "py_a"): "v2", ("s1", "py_b"): "b2", ("s2", "py_a"): "s2"}


def test_newest_configs_ranks_whole_second_run_ids_first_within_their_second():
    rows = [
        row("py_a", 0, config="new", run_id="20261107T202918.123Z"),
        row("py_a", 0, config="old", run_id="20261107T202918Z"),
    ]  # older version wrote whole seconds
    assert llm_bench.newest_configs(rows) == {("s1", "py_a"): "new"}


def test_new_run_id_has_milliseconds():
    from datetime import UTC, datetime

    assert llm_bench.new_run_id(datetime(2026, 11, 7, 20, 29, 18, 123456, UTC)) == "20261107T202918.123Z"
    assert llm_bench.new_run_id(datetime(2026, 11, 7, 20, 29, 18, 999, UTC)) == "20261107T202918.000Z"


def test_summarize_omits_models_without_current_trials():
    rows = [row("py_a", 1, model="a", config="old", run_id="1"), row("py_a", 1, model="b", config="new", run_id="2")]
    groups, dropped = llm_bench.summarize(rows)
    assert (dropped, [g["model"] for g in groups]) == (1, ["b"])


def test_summarize_throughput_counts_only_trials_with_a_reply():
    rows = [
        row("py_a", 1, completion_tokens=100, seconds=10.0),
        row("py_b", 0, completion_tokens=50, seconds=5.0, finish_reason="oversized"),  # a reply, just too long
        row("py_c", 0, completion_tokens=0, seconds=30.0, finish_reason="timeout"),
        row("py_d", 0, completion_tokens=0, seconds=2.0, finish_reason="http_500"),
        row("py_e", 0, completion_tokens=0, seconds=0.0, finish_reason="skipped"),
    ]
    (g,) = llm_bench.summarize(rows)[0]
    assert g["tps"] == pytest.approx(10.0)  # 150 tokens in 15 s


def test_summarize_throughput_unknown_without_replies():
    (g,) = llm_bench.summarize([row("py_a", 0, completion_tokens=0, seconds=30.0, finish_reason="timeout")])[0]
    assert g["tps"] is None


def test_summarize_reasoning_tokens_mean_per_round():
    rows = [
        row("py_a", 1, reasoning_tokens=20),
        row("py_a", 1, reasoning_tokens=10),
        row("py_b", 1, reasoning_tokens=4),
        row("py_b", 0, reasoning_tokens=None, completion_tokens=0, finish_reason="timeout"),  # no reply
        row("py_a", 1, model="n", reasoning_tokens=None),
    ]
    groups = {g["model"]: g for g in llm_bench.summarize(rows)[0]}
    assert groups["m"]["rt"] == pytest.approx(17.0)  # py_a: mean 15; py_b: (4 + 0) / 2, like completion tokens
    assert groups["n"]["rt"] is None


def test_summarize_reasoning_tokens_unknown_unless_every_reply_reports_them():
    # e.g. an upgraded old file topped up with a round from a server that reports them
    rows = [row("py_a", 1, reasoning_tokens=None), row("py_a", 1, reasoning_tokens=400)]
    (g,) = llm_bench.summarize(rows)[0]
    assert g["rt"] is None


def test_summarize_throughput_skips_replies_without_token_usage():
    rows = [
        row("py_a", 1, completion_tokens=100, seconds=10.0),
        row("py_b", 1, completion_tokens=0, seconds=30.0),
    ]  # the server reported no usage
    groups = llm_bench.summarize(rows + [row("py_a", 1, model="n", completion_tokens=0)])[0]
    assert {g["model"]: g["tps"] for g in groups} == {"m": pytest.approx(10.0), "n": None}


def test_summarize_seconds_per_pass_counts_failed_trials():
    # Reply time per round over passes per round: the failed trial's time counts, and passing more lowers it.
    rows = [row("py_a", 1, seconds=10.0), row("py_a", 0, seconds=30.0), row("py_b", 1, seconds=20.0)]
    groups = llm_bench.summarize(rows + [row("py_a", 0, model="n")])[0]
    assert {g["model"]: g["spp"] for g in groups} == {"m": pytest.approx(40.0 / 1.5), "n": None}


def test_summarize_seconds_per_passing_trial_leaves_out_failed_trials():
    # Passed trials' time per round over passes per round: a timeout or a reply cut off at the token limit
    # doesn't count, and a task passed in every round weighs more than one passed in some.
    rows = [
        row("py_a", 1, seconds=10.0),
        row("py_a", 0, seconds=60.0, finish_reason="timeout"),
        row("py_b", 2, seconds=20.0),
        row("py_b", 1, seconds=30.0),
        row("py_c", 0, seconds=90.0, finish_reason="length"),
        row("py_c", 0, seconds=90.0, finish_reason="length"),
    ]
    groups = llm_bench.summarize(rows + [row("py_a", 0, model="n", seconds=60.0)])[0]
    assert {g["model"]: g["pps"] for g in groups} == {"m": pytest.approx((10 / 2 + 50 / 2) / 1.5), "n": None}


def test_summarize_per_task_counts():
    rows = [row("py_a", 1), row("py_a", 2), row("py_a", 0), row("go_b", 0, lang="go")]
    (g,) = llm_bench.summarize(rows)[0]
    assert g["per_task"] == {
        "py_a": {"lang": "python", "trials": 3, "passed": 2, "passed_on_first": 1},
        "go_b": {"lang": "go", "trials": 1, "passed": 0, "passed_on_first": 0},
    }


def test_log_escapes_control_characters(capsys):
    llm_bench.log("server said: \x1b]0;title\x07 \u202eevil\nnext\tline", err=True)
    assert capsys.readouterr().err == "server said: \\x1b]0;title\\x07 \\u202eevil\nnext\tline\n"


def test_summarize_reasoning_tokens_unknown_when_an_error_ended_trial_had_replies():
    # py_b got a 100-token reply without reasoning usage, then a request error: its completion tokens count, so
    # its unknown reasoning tokens can't count as zero.
    rows = [
        row("py_a", 1, completion_tokens=100, reasoning_tokens=40),
        row("py_b", 0, completion_tokens=100, reasoning_tokens=None, attempts=2, finish_reason="http_500"),
    ]
    (g,) = llm_bench.summarize(rows)[0]
    assert (g["ct"], g["rt"]) == (200, None)


def test_summarize_reasoning_tokens_unknown_when_an_error_followed_a_reply_without_usage():
    # Attempt 1 got a reply without any usage (0 tokens), attempt 2 a request error: attempts > 1 shows the reply.
    rows = [
        row("py_a", 1, completion_tokens=100, reasoning_tokens=40),
        row("py_b", 0, completion_tokens=0, reasoning_tokens=None, attempts=2, finish_reason="http_500"),
    ]
    (g,) = llm_bench.summarize(rows)[0]
    assert g["rt"] is None


def test_summarize_reasoning_tokens_ignore_trials_without_any_reply():
    rows = [
        row("py_a", 1, completion_tokens=100, reasoning_tokens=40, attempts=1),
        row("py_b", 0, completion_tokens=0, reasoning_tokens=None, attempts=1, finish_reason="http_500"),
    ]
    (g,) = llm_bench.summarize(rows)[0]
    assert g["rt"] == pytest.approx(40.0)


def test_summarize_throughput_uses_usage_seconds():
    rows = [
        row("py_a", 1, completion_tokens=100, seconds=40.0, usage_seconds=10.0),  # 30 s reply without usage
        row(
            "py_b", 0, completion_tokens=50, seconds=1805.0, usage_seconds=5.0, attempts=2, finish_reason="timeout"
        ),  # a measured reply, then a timeout
        row("py_c", 0, completion_tokens=0, seconds=2.0, usage_seconds=0.0, finish_reason="http_500"),
    ]
    (g,) = llm_bench.summarize(rows)[0]
    assert g["tps"] == pytest.approx(10.0)  # 150 tokens in 15 measured seconds


def test_summarize_throughput_mixes_old_rows_without_usage_seconds():
    rows = [
        row("py_a", 1, completion_tokens=100, seconds=10.0, usage_seconds=None),  # old row: falls back
        row("py_b", 1, completion_tokens=100, seconds=40.0, usage_seconds=10.0),
    ]
    (g,) = llm_bench.summarize(rows)[0]
    assert g["tps"] == pytest.approx(10.0)


def test_summarize_throughput_unknown_when_no_tokens_were_generated():
    (g,) = llm_bench.summarize([row("py_a", 0, completion_tokens=0, seconds=3.0, usage_seconds=3.0)])[0]
    assert g["tps"] is None


def test_summarize_replaces_sandbox_errors_like_request_errors():
    # A trial whose sandbox failed is rerun by --resume, and the rerun takes its place.
    error = row("py_a", 0, run_id=RUN1, finish_reason="sandbox_error", fail_stage="sandbox")
    (g,) = llm_bench.summarize([error, row("py_a", 1, run_id=RUN2)])[0]
    assert (g["pass"], g["trials"], g["retried"]) == (1.0, [1], 1)
    assert not llm_bench.is_finished(error)
