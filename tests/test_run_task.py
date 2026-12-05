"""run_task's handling of the sandbox's result (the final line, failure stages, ANSI codes), with run_cmd stubbed."""

import json

import pytest

import llm_bench


@pytest.mark.parametrize(
    ("out", "want"),
    [
        ("$ ./t\nharness: all checks passed\n", True),
        ("$ gcc x.c\n$ ./t\nstuff\nharness: all checks passed (3 checks)\nmore\n", True),  # a prefix match
        ("$ ./t\n", False),  # ended early
        ("$ ./t\nall checks passed\n", False),
        ("$ ./t\nloadedharness: all checks passed\n", True),  # after the solution's unterminated output
        ("$ ./t\nall checks passed\nharness: all\n", False),
        ("harness: all checks passed\n$ ./t\n", False),  # only before the last command
        ("$ gcc x.c\nharness: all checks passed\n", False),  # the last command never started
        ("$ ./t\nharness: all checks passed\n$ ./t\n", False),  # the last "$ ./t" line counts
    ],
)
def test_finished(out, want):
    assert llm_bench.finished(out, "./t", llm_bench.HARNESS_FINAL_LINE) is want


def test_finished_rust_summary_line():
    out = "$ ./t\n\nrunning 3 tests\n...\ntest result: ok. 3 passed; 0 failed; 0 ignored\n"
    assert llm_bench.finished(out, "./t", llm_bench.LANGS["rust"]["final_line"])
    assert not llm_bench.finished("$ ./t\n\nrunning 3 tests\n", "./t", llm_bench.LANGS["rust"]["final_line"])


@pytest.mark.parametrize(
    ("lang", "output", "passed"),
    [
        ("python", "harness: all checks passed\n", True),
        ("python", "", False),
        ("rust", "running 3 tests\ntest result: ok. 3 passed\n", True),
        ("rust", "running 3 tests\n", False),
    ],
)
def test_run_task_needs_the_final_line(monkeypatch, tmp_path, lang, output, passed):
    """Exit status 0 passes only with the language's final line; without it the attempt fails at the test stage
    and the output explains why. (run_cmd is stubbed: this checks run_task's logic, not the sandbox.)"""
    spec = llm_bench.LANGS[lang]
    rendered = [llm_bench.shlex.join(c) for c in spec["cmds"]]
    out = "".join(f"$ {r}\n" for r in rendered) + output
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: llm_bench.CmdResult(0, out, False))
    task = {"lang": lang, "test": "the harness"}
    ok, log, stage, cmd, fail_out = llm_bench.run_task(task, "the solution", tmp_path / "w")
    assert ok is passed
    assert (tmp_path / "w" / spec["sol"]).read_text() == "the solution"  # written separately, also for Rust
    assert (tmp_path / "w" / spec["test"]).read_text() == "the harness"
    assert log.endswith("[exit 0]")
    if passed:
        assert (stage, cmd, fail_out) == (None, None, None)
    else:
        assert (stage, cmd) == ("test", rendered[-1])
        note = f'its final line "{spec["final_line"]}" was never printed'
        assert note in fail_out
        assert note in log
        assert "Your solution failed. Output of `" in llm_bench.feedback(stage, cmd, fail_out)


def test_command_output_finds_a_marker_with_crlf():
    assert llm_bench.command_output("$ a\r\nwarn\r\n$ b\r\nFAIL\r\n", "b") == "$ b\r\nFAIL\r\n"
    assert llm_bench.command_output("no markers\n", "b") == "no markers\n"


@pytest.mark.parametrize(
    ("output", "rc", "timed_out", "stage", "index", "fed_back"),
    [
        ("", 1, False, "build", 0, ""),  # no marker printed yet: the first command is blamed
        ("$ 0\nerror\n", 1, False, "build", 0, "$ 0\nerror\n"),
        # The feedback starts at the failing command: the build's warnings aren't part of it.
        ("$ 0\nwarning: unused\n$ 1\nFAIL\n", 1, False, "test", 1, "$ 1\nFAIL\n"),
        ("$ 0\n$ 1\n", -9, True, "time_limit", 1, "$ 1\n"),
    ],
)
def test_run_task_failure_stage(monkeypatch, tmp_path, output, rc, timed_out, stage, index, fed_back):
    spec = llm_bench.LANGS["c"]
    rendered = [llm_bench.shlex.join(c) for c in spec["cmds"]]
    assert len(rendered) == 2

    def expand(text):
        return text.replace("$ 0", f"$ {rendered[0]}").replace("$ 1", f"$ {rendered[1]}")

    out = expand(output)
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: llm_bench.CmdResult(rc, out, timed_out))
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "stale").write_text("from an earlier attempt")
    ok, log, got_stage, cmd, fail_out = llm_bench.run_task({"lang": "c", "test": "harness"}, "code", tmp_path / "w")
    assert (ok, got_stage, cmd, fail_out) == (False, stage, rendered[index], expand(fed_back))
    assert log == f"{out}\n[exit {rc}]"
    assert not (tmp_path / "w" / "stale").exists()  # the work directory starts empty


def test_ts_tsconfig_extra():
    cfg = json.loads(llm_bench.LANGS["ts"]["extra"]["tsconfig.json"])
    assert cfg["compilerOptions"] == {
        "strict": True,
        "target": "es2023",
        "lib": ["es2023", "dom"],
        "module": "nodenext",
        "types": [],
        "outDir": "out",
        "pretty": True,
    }
    assert cfg["files"] == ["solution.ts", "test.ts"]
    assert json.loads(llm_bench.LANGS["ts"]["extra"]["package.json"]) == {"type": "module"}


def test_run_task_strips_ansi_for_ts(monkeypatch, tmp_path):
    """tsc's pretty output is colored; the model gets it without escape sequences."""
    rendered = [llm_bench.shlex.join(c) for c in llm_bench.LANGS["ts"]["cmds"]]
    out = f"$ {rendered[0]}\n$ {rendered[1]}\n\x1b[96mok\x1b[0m\n\x1b[1m{llm_bench.HARNESS_FINAL_LINE}\x1b[0m\n"
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: llm_bench.CmdResult(0, out, False))
    ok, log, *_ = llm_bench.run_task({"lang": "ts", "test": "harness"}, "code", tmp_path / "w")
    assert ok
    assert "\x1b" not in log
    assert (tmp_path / "w" / "tsconfig.json").is_file()
    assert (tmp_path / "w" / "package.json").is_file()
    fail = f"$ {rendered[0]}\ntest.ts:2:7 - \x1b[91merror\x1b[0m TS2322\n"
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: llm_bench.CmdResult(2, fail, False))
    ok, _, stage, cmd, fail_out = llm_bench.run_task({"lang": "ts", "test": "harness"}, "code", tmp_path / "w")
    assert (ok, stage, cmd) == (False, "build", rendered[0])
    assert fail_out == f"$ {rendered[0]}\ntest.ts:2:7 - error TS2322\n"


def test_run_task_keeps_ansi_for_other_languages(monkeypatch, tmp_path):
    rendered = [llm_bench.shlex.join(c) for c in llm_bench.LANGS["c"]["cmds"]]
    out = f"$ {rendered[0]}\n$ {rendered[1]}\n\x1b[1mFAIL\x1b[0m\n"
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: llm_bench.CmdResult(1, out, False))
    assert (
        llm_bench.run_task({"lang": "c", "test": "h"}, "code", tmp_path / "w")[4]
        == f"$ {rendered[1]}\n\x1b[1mFAIL\x1b[0m\n"
    )
