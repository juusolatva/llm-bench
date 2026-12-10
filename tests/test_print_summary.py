"""Printing the summary as a terminal table, Markdown or CSV, and its notes."""

import csv

from conftest import RUN1, RUN2, row

import llm_bench


def table_lines(out):
    """The summary table's lines (header first) from print_summary's output, after the endpoint line above it."""
    return out[out.index("\nmodel") :].strip().splitlines()


def test_print_summary(capsys):
    rows = [
        {
            "endpoint": "a-long-endpoint-name",
            "model": "m1",
            "task": "py_x",
            "lang": "python",
            "passed": 1,
            "passed_on": 1,
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "seconds": 1.0,
        },
        {
            "endpoint": "a-long-endpoint-name",
            "model": "m1",
            "task": "go_x",
            "lang": "go",
            "passed": 0,
            "passed_on": 0,
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "seconds": 1.0,
        },
    ]
    llm_bench.print_summary(rows)
    out = capsys.readouterr().out
    for column in ("pass@1", "passed", "python", "go"):
        assert column in out
    head, line = table_lines(out)
    assert "c" not in head.split()  # only languages that were run get a column
    # With one endpoint it's named once above the table instead of in a column.
    assert out.startswith("\nendpoint: a-long-endpoint-name\n\nmodel ")
    assert line.split()[0] == "m1"


def test_print_summary_shows_an_endpoint_column_for_several_endpoints(capsys):
    rows = [row("py_a", 1, endpoint="gpu-box"), row("py_a", 1, endpoint="localhost", context="short:4000")]
    llm_bench.print_summary(rows, per_task=True)
    out = capsys.readouterr().out
    assert "endpoint:" not in out
    head, *body = out.strip().splitlines()[:3]
    assert head.split()[:2] == ["endpoint", "model"]
    assert sorted(line.split()[0] for line in body) == ["gpu-box", "localhost"]
    assert "results may be cut off: localhost/m (short:4000)" in out  # notes and per-task headers name it too
    assert out[out.index("\ntask") :].strip().splitlines()[0].split() == ["task", "gpu-box/m", "localhost/m"]


def test_print_summary_notes_left_out_request_errors(capsys):
    llm_bench.print_summary([row("py_a", 0, run_id=RUN1, finish_reason="disconnected"), row("py_a", 1, run_id=RUN2)])
    out = capsys.readouterr().out
    assert "1 row(s) of trials that ended in a request error or were skipped were left out" in out
    assert "rounds" not in out


def test_print_summary_with_repeats(capsys):
    llm_bench.print_summary([row("py_a", 1), row("py_a", 0), row("py_b", 1), row("py_b", 1)])
    out = capsys.readouterr().out
    assert "1.5±0.7/2" in out
    assert "rounds" in out
    assert "mean passes per round" in out


def test_print_summary_warns_about_different_task_sets(capsys):
    llm_bench.print_summary(
        [
            row("py_a", 1, model="a"),
            row("py_b", 1, model="a"),
            row("py_a", 1, model="b"),
            row("py_c", 1, model="c"),
            row("py_a", 1, model="d", settings="s2"),
        ]
    )
    out = capsys.readouterr().out
    assert (
        "warning: models with the same settings were scored on different tasks, so their scores aren't "
        "comparable: a [s1] (missing py_c), b [s1] (missing py_b, py_c), c [s1] (missing py_a, py_b)"
    ) in out


def test_print_summary_warnings_name_the_settings_when_they_differ(capsys):
    llm_bench.print_summary(
        [row("py_a", 1), row("py_a", 1, settings="s2", context="short:4000"), row("py_b", 1, settings="s2", model="n")]
    )
    out = capsys.readouterr().out
    assert "comparable: m [s2] (missing py_b), n [s2] (missing py_a)" in out
    assert "results may be cut off: m [s2] (short:4000)" in out


def test_print_summary_no_task_set_warning_when_tasks_match(capsys):
    llm_bench.print_summary([row("py_a", 1, model="a"), row("py_a", 0, model="b")])
    assert "different tasks" not in capsys.readouterr().out


def test_print_summary_table_shows_no_seconds_per_pass_without_passes(capsys):
    llm_bench.print_summary([row("py_a", 0, completion_tokens=100, seconds=4.0)])
    head, line = table_lines(capsys.readouterr().out)
    assert line.split()[head.split().index("s/pass")] == "-"
    assert line.split()[head.split().index("pass_sec")] == "-"


def test_print_summary_table_shows_seconds_per_passing_trial(capsys):
    llm_bench.print_summary([row("py_a", 1, seconds=4.0), row("py_b", 0, finish_reason="timeout", seconds=60.0)])
    head, line = table_lines(capsys.readouterr().out)
    cells = dict(zip(head.split(), line.split(), strict=True))
    assert (cells["s/pass"], cells["pass_sec"]) == ("64.0", "4.0")  # the timed-out trial counts only in s/pass


def test_print_summary_table_shows_throughput(capsys):
    llm_bench.print_summary([row("py_a", 1, completion_tokens=100, seconds=4.0)])
    head, line = table_lines(capsys.readouterr().out)
    assert "tok/s" in head.split()
    assert "reason_tok" not in head  # no row reports reasoning tokens
    assert line.split()[-5:] == ["4.0", "4.0", "4.0", "25.0", "2.0"]  # sec, s/pass, pass_sec, tok/s, load


def test_print_summary_table_shows_reasoning_tokens_when_reported(capsys):
    llm_bench.print_summary([row("py_a", 1, model="a", reasoning_tokens=40), row("py_a", 1, model="b")])
    lines = table_lines(capsys.readouterr().out)
    cells = {line.split()[0]: line.split() for line in lines[1:3]}
    reason = lines[0].split().index("reason_tok")
    assert (cells["a"][reason], cells["b"][reason]) == ("40", "-")


def test_print_summary_markdown(capsys):
    llm_bench.print_summary([row("py_a", 1, config="old"), row("py_a", 1)], fmt="markdown")
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[:2] == ["endpoint: e", ""]  # a paragraph before the table
    assert lines[2].startswith("| model | pass@1 | passed | python |")
    assert lines[3].startswith("| --- | ---: | ---: | ---: |")
    assert lines[4].startswith("| m | 1/1 | 1/1 | 1/1 |")
    assert "row(s) from older versions" in lines[-1]  # notes follow the table as paragraphs
    assert lines[5] == ""


def test_print_summary_markdown_escapes_pipes(capsys):
    llm_bench.print_summary([row("py_a", 1, model="org|model", endpoint="gpu|box")], fmt="markdown")
    out = capsys.readouterr().out
    assert "| org\\|model |" in out
    assert "endpoint: gpu\\|box\n" in out


def test_print_summary_markdown_renders_names_as_written(capsys):
    # A model name from a results file can't add links, images or HTML to a summary pasted into a README.
    name = "![x](https://e.invalid/p.png)<img src=x>[link](u)"
    llm_bench.print_summary(
        [row("py_a", 1, model=name, context="short:4000"), row("py_b", 1, model="other")], fmt="markdown"
    )
    out = capsys.readouterr().out
    escaped = "\\!\\[x\\]\\(https://e.invalid/p.png\\)\\<img src=x\\>\\[link\\]\\(u\\)"
    assert any(line.startswith(f"| {escaped} |") for line in out.splitlines())
    assert f"comparable: {escaped} (missing py_b)" in out  # the notes too
    assert "](" not in out.replace("\\](", "")


def test_print_summary_table_escapes_and_caps_names(capsys):
    # Terminal control sequences are shown, not run, and one huge name doesn't widen every row.
    llm_bench.print_summary([row("py_a", 1, model="evil\x1b[2J" + "x" * 5000), row("py_a", 1, model="m2")])
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "evil\\x1b[2J" in out
    assert max(len(line) for line in out.splitlines()) < 200
    assert "…" in out


def test_print_summary_csv_keeps_formulas_as_text(capsys):
    llm_bench.print_summary([row("py_a", 1, model="=HYPERLINK(1)"), row("py_a", 1, model="@m")], fmt="csv")
    models = [r["model"] for r in csv.DictReader(capsys.readouterr().out.splitlines())]
    assert sorted(models) == ["'=HYPERLINK(1)", "'@m"]


def test_print_summary_csv_keeps_every_text_cell_and_header_as_text(capsys):
    rows = [row("=1+1", 1, settings="=x", lang="=py")]  # all from a supplied results file
    llm_bench.print_summary(rows, fmt="csv")
    header, record = list(csv.reader(capsys.readouterr().out.splitlines()))
    assert {"'=py", "'=py_tasks"} <= set(header)
    assert dict(zip(header, record, strict=True))["settings"] == "'=x"
    llm_bench.print_summary(rows, fmt="csv", per_task=True)
    (record,) = csv.DictReader(capsys.readouterr().out.splitlines())
    assert (record["settings"], record["task"]) == ("'=x", "'=1+1")


def test_print_summary_csv(capsys):
    rows = [
        row("go_b", 0, lang="go", completion_tokens=900, seconds=2.0, config="old"),  # left out
        row("py_a", 1, completion_tokens=100, seconds=4.0, reasoning_tokens=30),
        row("py_a", 0, completion_tokens=100, seconds=4.0, reasoning_tokens=10),
        row("go_b", 1, lang="go", completion_tokens=100, seconds=2.0, reasoning_tokens=6),
    ]
    llm_bench.print_summary(rows, fmt="csv")
    out, err = capsys.readouterr()
    (rec,) = csv.DictReader(out.splitlines())
    assert rec == {
        "endpoint": "e",
        "tag": "",
        "model": "m",
        "settings": "s1",
        "tasks": "2",
        "rounds_min": "1",
        "rounds_max": "2",
        "pass1": "1.5",
        "pass1_sd": "",  # go_b has one trial: the spread is unknown
        "passed": "1.5",
        "passed_sd": "",
        "python": "0.5",
        "python_tasks": "1",
        "go": "1.0",
        "go_tasks": "1",
        "prompt_tokens": "20.0",
        "completion_tokens": "200.0",
        "reasoning_tokens": "26.0",
        "seconds": "6.0",
        "prompt_seconds": "",  # not streamed
        "seconds_per_pass": "4.0",
        "pass_seconds": "2.67",  # passed trials' time per round (4/2 + 2) over passes per round (1.5)
        "tok_per_s": "30.0",
        "gen_tok_per_s": "",
        "pp_tok_per_s": "",  # no context check speed
        "load_seconds": "2.0",
    }
    assert "row(s) from older versions" in err  # notes go to stderr, so stdout stays a CSV file


def test_print_summary_csv_single_round_has_no_spread(capsys):
    llm_bench.print_summary([row("py_a", 0, completion_tokens=0, finish_reason="timeout")], fmt="csv")
    (rec,) = csv.DictReader(capsys.readouterr().out.splitlines())
    assert (rec["pass1_sd"], rec["passed_sd"], rec["reasoning_tokens"], rec["tok_per_s"]) == ("", "", "", "")
    assert rec["seconds_per_pass"] == rec["pass_seconds"] == ""  # no passes


def test_print_summary_no_spread_where_a_task_has_one_trial(capsys):
    rows = [row("py_a", 1, model="multi"), row("py_a", 0, model="multi"), row("py_b", 1, model="multi")]
    rows += [row("py_a", 1, model="multi"), row("py_b", 0, model="multi")]  # 3 + 2 trials: spread known
    rows += [row("py_a", 1, model="one"), row("py_b", 0, model="one")]  # one round alongside the repeated model
    rows += [row("py_a", 1, model="mixed"), row("py_a", 1, model="mixed"), row("py_b", 1, model="mixed")]
    llm_bench.print_summary(rows)
    out = capsys.readouterr().out
    lines = {line.split()[0]: line.split() for line in table_lines(out)[1:4]}
    assert lines["multi"][1:4] == ["2-3", "1.2±0.9/2", "1.2±0.9/2"]
    assert lines["one"][1:4] == ["1", "1.0/2", "1.0/2"]  # no ±0.0: one trial says nothing about the spread
    assert lines["mixed"][1:4] == ["1-2", "2.0/2", "2.0/2"]  # py_b's single trial would count as zero variance
    assert "no ± for mixed, one: some tasks have only one trial" in out  # in summary order
    llm_bench.print_summary(rows, fmt="csv")
    recs = {r["model"]: r for r in csv.DictReader(capsys.readouterr().out.splitlines())}
    assert (recs["multi"]["pass1_sd"], recs["multi"]["passed_sd"]) == ("0.913", "0.913")  # sqrt(1/3 + 1/2)
    assert [(r["pass1_sd"], r["passed_sd"]) for m, r in recs.items() if m != "multi"] == [("", ""), ("", "")]


def test_print_summary_per_task_table(capsys):
    llm_bench.print_summary(PER_TASK_ROWS, per_task=True)
    out = capsys.readouterr().out
    lines = out[out.index("\ntask") :].strip().splitlines()
    assert lines[0].split() == ["task", "a", "b"]  # models in the summary's order
    assert lines[1].split() == ["py_a", "1/2", "1/1"]  # tasks in language order
    assert lines[2].split() == ["go_b", "1/1", "-"]


def test_print_summary_per_task_markdown(capsys):
    llm_bench.print_summary(PER_TASK_ROWS, fmt="markdown", per_task=True)
    out = capsys.readouterr().out
    assert "| task | a | b |\n| --- | ---: | ---: |\n| py_a | 1/2 | 1/1 |\n| go_b | 1/1 | - |" in out


def test_print_summary_per_task_csv(capsys):
    llm_bench.print_summary(PER_TASK_ROWS, fmt="csv", per_task=True)
    recs = list(csv.DictReader(capsys.readouterr().out.splitlines()))
    assert [(r["model"], r["task"], r["lang"], r["trials"], r["passed"], r["passed_on_first"]) for r in recs] == [
        ("a", "py_a", "python", "2", "1", "1"),
        ("a", "go_b", "go", "1", "1", "0"),
        ("b", "py_a", "python", "1", "1", "1"),
    ]
    assert list(recs[0]) == [
        "endpoint",
        "tag",
        "model",
        "settings",
        "task",
        "lang",
        "trials",
        "passed",
        "passed_on_first",
    ]


def test_print_summary_no_results_csv(capsys):
    llm_bench.print_summary([], fmt="csv")
    out, err = capsys.readouterr()
    assert (out, err.strip()) == ("", "no results")


PER_TASK_ROWS = [
    row("py_a", 1, model="a"),
    row("py_a", 0, model="a"),
    row("go_b", 2, lang="go", model="a"),
    row("py_a", 1, model="b"),
]


def test_print_summary_separates_tags(capsys):
    rows = [
        row("py_a", 1, tag="vulkan", seconds=1.0),
        row("py_a", 0, tag="rocm", seconds=3.0),
        row("py_a", 1, seconds=2.0),  # written without --tag, or before rows recorded it
    ]
    llm_bench.print_summary(rows)
    out = capsys.readouterr().out
    lines = out[out.index("\ntag") :].strip().splitlines()
    assert lines[0].split()[:2] == ["tag", "model"]
    assert {line.split()[0]: line.split()[2] for line in lines[1:4]} == {"vulkan": "1/1", "-": "1/1", "rocm": "0/1"}
    llm_bench.print_summary(rows, fmt="csv", per_task=True)
    recs = list(csv.DictReader(capsys.readouterr().out.splitlines()))
    assert sorted((r["tag"], r["passed"]) for r in recs) == [("", "1"), ("rocm", "0"), ("vulkan", "1")]


def test_print_summary_names_tags_in_model_labels(capsys):
    rows = [row("py_a", 1, tag="vulkan"), row("py_b", 0, tag="vulkan"), row("py_a", 1, tag="rocm")]
    llm_bench.print_summary(rows, per_task=True)
    out = capsys.readouterr().out
    assert "scores aren't comparable: m (rocm) (missing py_b)" in out
    assert "task m (rocm) m (vulkan)" in out  # the per-task table's header


def test_print_summary_without_several_tags_has_no_tag_column(capsys):
    llm_bench.print_summary([row("py_a", 1, tag="vulkan"), row("py_b", 1, tag="vulkan")])
    assert table_lines(capsys.readouterr().out)[0].split()[0] == "model"
