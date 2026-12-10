"""The command line: parsing, validation and the modes that need no endpoint."""

import sys

import pytest
from conftest import BUILTIN_TASKS, make_task

import llm_bench


def run_main(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["llm_bench.py", *argv])
    llm_bench.main()


def test_cli_requires_endpoint(monkeypatch, capsys):
    monkeypatch.delenv("LLM_BENCH_ENDPOINTS", raising=False)
    with pytest.raises(SystemExit) as exc:
        run_main(monkeypatch)
    assert exc.value.code == 2
    assert "no endpoint given" in capsys.readouterr().err


def test_cli_list_tasks(monkeypatch, capsys):
    run_main(monkeypatch, "--list-tasks", "--task", "rust_*")
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    assert all(line.startswith("rust_") for line in lines)


def test_cli_tasks_dir(monkeypatch, capsys, tmp_path):
    make_task(tmp_path, "python", "mine")
    run_main(monkeypatch, "--list-tasks", "--tasks-dir", str(tmp_path))
    assert capsys.readouterr().out.split() == ["py_mine", "python"]
    run_main(monkeypatch, "--list-tasks", "--tasks-dir", str(tmp_path), "--tasks-dir", str(llm_bench.DEFAULT_TASKS_DIR))
    assert len(capsys.readouterr().out.splitlines()) == 1 + len(BUILTIN_TASKS)


def test_cli_bad_tasks_dir(monkeypatch, tmp_path):
    with pytest.raises(SystemExit, match="cannot load tasks"):
        run_main(monkeypatch, "--list-tasks", "--tasks-dir", str(tmp_path / "nope"))


def test_cli_rejects_duplicate_endpoint_names(monkeypatch):
    with pytest.raises(SystemExit, match="duplicate"):
        run_main(monkeypatch, "a=h1:1", "a=h2:2")


@pytest.mark.parametrize("arg", ["--attempts=0", "--timeout=-1", "--max-tokens=x"])
def test_cli_rejects_bad_numbers(monkeypatch, arg):
    with pytest.raises(SystemExit) as exc:
        run_main(monkeypatch, "localhost:1", arg)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("spec", "want"),
    [
        ("top_p=0.9", ("top_p", 0.9)),
        ("seed=1", ("seed", 1)),
        ('stop=["END"]', ("stop", ["END"])),
        ("reasoning_effort=low", ("reasoning_effort", "low")),
        ("x=", ("x", "")),
    ],
)
def test_parse_param(spec, want):
    assert llm_bench.parse_param(spec) == want


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        (1, 1.0, True),
        (0, False, False),
        (1, True, False),
        ("a", "a", True),
        ([1, [2.0, {"k": 0}]], [1.0, [2, {"k": 0.0}]], True),
        ([0], [False], False),
        ([1, [True]], [1, [1]], False),
        ({"a": 1}, {"a": True}, False),
        ({"a": {"b": [0]}}, {"a": {"b": [False]}}, False),
        ([1], [1, 2], False),
        ({"a": 1}, {"b": 1}, False),
        ([1], {"0": 1}, False),
    ],
)
def test_same_json_value(a, b, same):
    assert llm_bench.same_json_value(a, b) is same


@pytest.mark.parametrize(("temperature", "param"), [("0.5", "0.5"), ("1", "1")])  # 1 and 1.0: the same number
def test_cli_accepts_a_matching_temperature_param(monkeypatch, temperature, param):
    monkeypatch.setattr(
        sys, "argv", ["llm_bench.py", "localhost:1", "--temperature", temperature, "--param", f"temperature={param}"]
    )
    assert llm_bench.parse_args().params == {"temperature": float(temperature)}


@pytest.mark.parametrize(
    "args",
    [
        ["--param", "noequals"],
        ["--param", "max_tokens=5"],
        ["--param", "model=x"],
        ["--param", "stream=false"],  # use --no-stream
        ["--param", 'stream_options={"include_usage": false}'],
        ["--temperature", "0.2", "--param", "temperature=0.5"],
        ["--temperature", "0", "--param", "temperature=false"],  # False == 0 in Python, not in JSON
        ["--temperature", "1", "--param", "temperature=true"],
        ["--temperature", "nan"],  # not JSON: the request would be invalid
        ["--temperature", "inf"],
        ["--param", "x=NaN"],
        ["--param", "x=[1, -Infinity]"],
        ["--param", "temperature=1e400"],  # overflows to infinity
        ["--param", 'x={"a": [-1e999]}'],
        ["--param", "seed=1", "--param", "seed=2"],
        ["--param", "x=0", "--param", "x=false"],
        ["--param", "x=[0]", "--param", "x=[false]"],
    ],
)
def test_cli_rejects_bad_params(monkeypatch, args):
    with pytest.raises(SystemExit) as exc:
        run_main(monkeypatch, "localhost:1", *args)
    assert exc.value.code == 2


def test_cli_before_model_is_split_like_a_shell_command(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["llm_bench.py", "localhost:1", "--before-model", "sh -c 'a && b' \"x y\""])
    assert llm_bench.parse_args().before_model == ["sh", "-c", "a && b", "x y"]
    monkeypatch.setattr(sys, "argv", ["llm_bench.py", "localhost:1"])
    assert llm_bench.parse_args().before_model is None


@pytest.mark.parametrize(
    ("cmd", "message"),
    [
        ("", "empty command"),
        ("   ", "empty command"),
        ("sh -c 'unbalanced", "No closing quotation"),
        ("llm-bench-no-such-program --all", "program not found: llm-bench-no-such-program"),
    ],
)
def test_cli_rejects_bad_before_model(monkeypatch, capsys, cmd, message):
    with pytest.raises(SystemExit) as exc:
        run_main(monkeypatch, "localhost:1", "--before-model", cmd)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_cli_summary_mode(monkeypatch, capsys, tmp_path):
    path = tmp_path / "r.csv"
    path.write_text("endpoint,model,task,lang,passed,passed_on\ne,m,py_a,python,1,1\ne,m,py_b,python,0,0\n")
    monkeypatch.delenv("LLM_BENCH_ENDPOINTS", raising=False)
    run_main(monkeypatch, "--summary", str(path))
    assert "1/2" in capsys.readouterr().out


def test_cli_summary_bad_file(monkeypatch, tmp_path):
    with pytest.raises(SystemExit, match=r"cannot read .*missing\.csv"):
        run_main(monkeypatch, "--summary", str(tmp_path / "missing.csv"))
    other = tmp_path / "other.csv"
    other.write_text("foo,bar\n")  # header only: still not a results file
    with pytest.raises(SystemExit, match=r"cannot read .*other\.csv: not a results file"):
        run_main(monkeypatch, "--summary", str(other))


def test_cli_summary_formats(monkeypatch, capsys, tmp_path):
    path = tmp_path / "r.csv"
    path.write_text("endpoint,model,task,lang,passed,passed_on\ne,m,py_a,python,1,1\ne,m,py_b,python,0,0\n")
    run_main(monkeypatch, "--summary", str(path), "--format", "markdown")
    lines = capsys.readouterr().out.splitlines()
    assert lines[1] == "endpoint: e"
    assert any(line.startswith("| m | 1/2 |") for line in lines)
    run_main(monkeypatch, "--summary", str(path), "--format", "csv", "--per-task")
    assert capsys.readouterr().out.splitlines()[1:] == ["e,,m,,py_a,python,1,1,1", "e,,m,,py_b,python,1,0,0"]


@pytest.mark.parametrize("args", [["--format", "csv"], ["--format", "table"], ["--per-task"]])
def test_cli_summary_options_need_summary(monkeypatch, capsys, args):
    with pytest.raises(SystemExit) as exc:
        run_main(monkeypatch, "http://localhost:1/v1", *args)
    assert exc.value.code == 2
    assert "only with --summary" in capsys.readouterr().err


def test_cli_summary_takes_no_endpoints(monkeypatch, capsys, tmp_path):
    with pytest.raises(SystemExit) as exc:
        run_main(monkeypatch, "http://localhost:1/v1", "--summary", str(tmp_path / "r.csv"))
    assert exc.value.code == 2
    assert "--summary takes no endpoints: http://localhost:1/v1" in capsys.readouterr().err


def test_cli_summary_ignores_endpoints_from_the_environment(monkeypatch, capsys, tmp_path):
    path = tmp_path / "r.csv"
    path.write_text("endpoint,model,task,lang,passed,passed_on\ne,m,py_a,python,1,1\n")
    monkeypatch.setenv("LLM_BENCH_ENDPOINTS", "http://localhost:1/v1")
    run_main(monkeypatch, "--summary", str(path))
    assert "1/1" in capsys.readouterr().out


def test_cli_accepts_a_repeated_identical_param(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["llm_bench.py", "localhost:1", "--param", "seed=1", "--param", "seed=1"])
    assert llm_bench.parse_args().params == {"seed": 1}


def test_cli_streams_unless_no_stream(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["llm_bench.py", "localhost:1"])
    assert llm_bench.parse_args().stream is True
    monkeypatch.setattr(sys, "argv", ["llm_bench.py", "localhost:1", "--no-stream"])
    assert llm_bench.parse_args().stream is False


def test_cli_rejects_unknown_format(monkeypatch, tmp_path):
    with pytest.raises(SystemExit) as exc:
        run_main(monkeypatch, "--summary", str(tmp_path / "r.csv"), "--format", "html")
    assert exc.value.code == 2
