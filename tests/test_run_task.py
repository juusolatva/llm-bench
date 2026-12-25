"""run_task's handling of the sandbox's result (the final line, failure stages, ANSI codes), with run_cmd stubbed."""

import json
import re
import subprocess
import time

import pytest

import llm_bench


def stub_run_cmd(monkeypatch, rc, out, timed_out=False):
    """Make run_cmd return out as if the script had printed it and then its end marker (see echoing_script)."""

    def run_cmd(cmd, cwd):
        end = re.search(r"\[script end [0-9a-f]{32}\]", cmd[-1]).group()
        return llm_bench.CmdResult(rc, f"{out}{end}\n", timed_out)

    monkeypatch.setattr(llm_bench, "run_cmd", run_cmd)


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
        ("$ 0\nerror\n", 1, False, "build", 0, "$ 0\nerror\n"),
        # Once the script started, output that looks like the sandbox's is the solution's.
        (
            "$ 0\nbwrap: Creating new namespace failed\n",
            1,
            False,
            "build",
            0,
            "$ 0\nbwrap: Creating new namespace failed\n",
        ),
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
    stub_run_cmd(monkeypatch, rc, out, timed_out)
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "stale").write_text("from an earlier attempt")
    ok, log, got_stage, cmd, fail_out = llm_bench.run_task({"lang": "c", "test": "harness"}, "code", tmp_path / "w")
    assert (ok, got_stage, cmd, fail_out) == (False, stage, rendered[index], expand(fed_back))
    assert log == f"{out}\n[exit {rc}]"
    assert not (tmp_path / "w" / "stale").exists()  # the work directory starts empty


@pytest.mark.parametrize(
    ("rc", "out", "timed_out"),
    [
        (1, "", False),
        (1, "Failed to start transient service unit: Unit llm-bench-x.service already exists.\n", False),
        (1, "bwrap: Creating new namespace failed: No space left on device\n", False),
        (-1, "sandbox failed: [Errno 11] Resource temporarily unavailable", False),  # run_cmd's own failures
        (-1, "sandbox failed: Command '...' timed out after 70 seconds", True),  # systemd didn't stop it
        (-1, "sandbox requires bwrap, systemd-run and systemctl; refusing host execution", False),
        # Only the exact line of the first command counts: the solution's code runs only after it.
        (1, "$ gcc -o t solution.c\n", False),
    ],
)
def test_run_task_reports_a_sandbox_that_never_started_the_script(monkeypatch, tmp_path, rc, out, timed_out):
    """Without the script's first "$ cmd" line none of the solution's code ran: the stage is "sandbox", not a
    failure of the solution (nor time_limit), with no failing command and the sandbox's output."""
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: llm_bench.CmdResult(rc, out, timed_out))
    ok, log, stage, cmd, fail_out = llm_bench.run_task({"lang": "c", "test": "harness"}, "code", tmp_path / "w")
    assert (ok, stage, cmd, fail_out) == (False, "sandbox", None, out)
    assert log == f"{out}\n[exit {rc}]"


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
    stub_run_cmd(monkeypatch, 0, out)
    ok, log, *_ = llm_bench.run_task({"lang": "ts", "test": "harness"}, "code", tmp_path / "w")
    assert ok
    assert "\x1b" not in log
    assert (tmp_path / "w" / "tsconfig.json").is_file()
    assert (tmp_path / "w" / "package.json").is_file()
    fail = f"$ {rendered[0]}\ntest.ts:2:7 - \x1b[91merror\x1b[0m TS2322\n"
    stub_run_cmd(monkeypatch, 2, fail)
    ok, _, stage, cmd, fail_out = llm_bench.run_task({"lang": "ts", "test": "harness"}, "code", tmp_path / "w")
    assert (ok, stage, cmd) == (False, "build", rendered[0])
    assert fail_out == f"$ {rendered[0]}\ntest.ts:2:7 - error TS2322\n"


def test_run_task_keeps_ansi_for_other_languages(monkeypatch, tmp_path):
    rendered = [llm_bench.shlex.join(c) for c in llm_bench.LANGS["c"]["cmds"]]
    out = f"$ {rendered[0]}\n$ {rendered[1]}\n\x1b[1mFAIL\x1b[0m\n"
    stub_run_cmd(monkeypatch, 1, out)
    assert (
        llm_bench.run_task({"lang": "c", "test": "h"}, "code", tmp_path / "w")[4]
        == f"$ {rendered[1]}\n\x1b[1mFAIL\x1b[0m\n"
    )


SOFT_NOTE = "[stopped: still running 5 s before the 60 s time limit for building and testing]"
MARKER = "[soft stop 0123abcd]"


@pytest.mark.parametrize(
    ("output", "rc", "stage", "fed_back"),
    [
        # Stopped at the soft time limit: the marker becomes the note, the stage is time_limit, and timeout's and
        # Python's noise is dropped.
        (
            "$ 1\nFatal Python error: Aborted\n\nCurrent thread's C stack trace (most recent call first):\n"
            '  Binary file "/lib64/libc.so.6", at +0x19fb0 [0x7f]\n'
            f"timeout: the monitored command dumped core\n\n{MARKER}\n",
            124,
            "time_limit",
            f"$ 1\nFatal Python error: Aborted\n\n\n{SOFT_NOTE}\n",
        ),
        # timeout's line can follow a line that the stopped test didn't finish (libtest's "test name ... ").
        (
            f"$ 1\ntest t ... timeout: the monitored command dumped core\n\n{MARKER}\n",
            124,
            "time_limit",
            f"$ 1\ntest t ... \n{SOFT_NOTE}\n",
        ),
        # A test that exits with timeout's status 124 on its own is an ordinary failure, and so is one that prints
        # the note: only the attempt's own marker counts.
        ("$ 1\ntimeout: the monitored command dumped core\nFAIL\n", 124, "test", None),
        (f"$ 1\n{SOFT_NOTE}\n[soft stop ffff]\n", 124, "test", None),
    ],
)
def test_run_task_soft_time_limit(monkeypatch, tmp_path, output, rc, stage, fed_back):
    rendered = [llm_bench.shlex.join(c) for c in llm_bench.LANGS["c"]["cmds"]]
    test_out = output.replace("$ 1", f"$ {rendered[1]}")
    out = f"$ {rendered[0]}\n{test_out}"
    monkeypatch.setattr(llm_bench, "soft_stop", lambda lang: llm_bench.SoftStop("ABRT", 0, MARKER))
    stub_run_cmd(monkeypatch, rc, out)
    ok, _, got_stage, cmd, fail_out = llm_bench.run_task({"lang": "c", "test": "harness"}, "code", tmp_path / "w")
    assert (ok, got_stage, cmd) == (False, stage, rendered[1])
    assert fail_out == (test_out if fed_back is None else fed_back.replace("$ 1", f"$ {rendered[1]}"))


def test_soft_limit_note_matches_the_constants():
    assert llm_bench.soft_limit_note() == SOFT_NOTE


@pytest.mark.parametrize(("lang", "signal"), [("python", "ABRT"), ("c", "ABRT"), ("go", "QUIT")])
def test_soft_stop_per_attempt(monkeypatch, lang, signal):
    """SOFT_LIMIT_MARGIN_S before the time limit counted from now, the language's signal, a fresh marker."""
    monkeypatch.setattr(llm_bench.time, "time", lambda: 1000.0)
    first, second = (llm_bench.soft_stop(llm_bench.LANGS[lang]) for _ in range(2))
    assert first.signal == signal
    assert first.deadline_us == (1000 + llm_bench.CMD_TIMEOUT_S - llm_bench.SOFT_LIMIT_MARGIN_S) * 1_000_000
    assert re.fullmatch(r"\[soft stop [0-9a-f]{32}\]", first.marker)
    assert first.marker != second.marker
    monkeypatch.setattr(llm_bench, "CMD_TIMEOUT_S", llm_bench.SOFT_LIMIT_MARGIN_S)  # no room for a soft stop
    assert llm_bench.soft_stop(llm_bench.LANGS[lang]) is None


def test_run_task_runs_the_test_command_under_timeout(monkeypatch, tmp_path):
    """The last command runs under timeout with the attempt's SoftStop; the build commands don't."""
    calls = []
    monkeypatch.setattr(llm_bench, "soft_stop", lambda lang: llm_bench.SoftStop("QUIT", 5, MARKER))
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: calls.append(cmd) or llm_bench.CmdResult(1, "", False))
    llm_bench.run_task({"lang": "c", "test": "harness"}, "code", tmp_path / "w")
    script = calls[0][-1]
    rendered = [llm_bench.shlex.join(c) for c in llm_bench.LANGS["c"]["cmds"]]
    assert f'timeout -s QUIT -k 2 "$((ms / 1000)).$(printf %03d $((ms % 1000)))" {rendered[-1]} || rc=$?' in script
    assert script.count("timeout -s") == 1
    assert MARKER in script
    assert "${" not in script  # systemd-run would expand it in the command line


def test_run_task_says_when_the_sandbox_was_killed(monkeypatch, tmp_path):
    """Output without the script's end marker means the whole sandbox was killed (out of memory): without a note the
    model would get an empty output, or one that stops in the middle of a line."""
    gcc, t = (llm_bench.shlex.join(c) for c in llm_bench.LANGS["c"]["cmds"])
    task = {"lang": "c", "test": "harness"}
    note = llm_bench.KILLED_NOTE
    assert "2 GiB memory limit" in note
    for output, stage, fed_back in [
        (f"$ {gcc}\n$ {t}\n", "test", f"$ {t}\n{note}"),
        (f"$ {gcc}\n$ {t}\ntest a ... ", "test", f"$ {t}\ntest a ... \n{note}"),
        (f"$ {gcc}\n", "build", f"$ {gcc}\n{note}"),
    ]:
        monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd, out=output: llm_bench.CmdResult(1, out, False))
        ok, log, got_stage, _, fail_out = llm_bench.run_task(task, "code", tmp_path / "w")
        assert (ok, got_stage, fail_out) == (False, stage, fed_back)
        assert note in log


@pytest.mark.parametrize(
    ("rc", "timed_out"),
    [(-1, False), (1, True)],  # stopped at the output limit; killed at the time limit
)
def test_run_task_gives_no_killed_note_for_other_limits(monkeypatch, tmp_path, rc, timed_out):
    rendered = [llm_bench.shlex.join(c) for c in llm_bench.LANGS["c"]["cmds"]]
    out = "".join(f"$ {r}\n" for r in rendered) + "x\n[output limit exceeded]"
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: llm_bench.CmdResult(rc, out, timed_out))
    result = llm_bench.run_task({"lang": "c", "test": "harness"}, "code", tmp_path / "w")
    assert llm_bench.KILLED_NOTE not in result[1]


def test_run_task_quotes_the_assembly_source(monkeypatch, tmp_path):
    """gas and ASan name only line numbers of solution.s; other languages' tools show the line themselves."""
    first = llm_bench.shlex.join(llm_bench.LANGS["asm"]["cmds"][0])
    out = f"$ {first}\nsolution.s: Assembler messages:\nsolution.s:2: Error: bad expression\n"
    stub_run_cmd(monkeypatch, 1, out)
    task = {"lang": "asm", "test": "harness"}
    fail_out = llm_bench.run_task(task, "f:\n  call *rbx\n  ret\n", tmp_path / "w")[4]
    assert fail_out == f"{out}    2 |   call *rbx\n"
    assert [lang for lang, spec in llm_bench.LANGS.items() if "quote_lines" in spec] == ["asm"]


def test_quote_source():
    pattern = llm_bench.LANGS["asm"]["quote_lines"]
    code = "one\n  two  \n" + "x" * 500
    out = (
        "solution.s:2: Error: a\nsolution.s:2: Error: b\nsolution.s:0: c\nsolution.s:9: d\n"
        "mysolution.s:1: e\n    #0 0x40 in f /work/solution.s:3"
    )
    assert llm_bench.quote_source(out, code, pattern) == (
        "solution.s:2: Error: a\n    2 |   two\nsolution.s:2: Error: b\nsolution.s:0: c\nsolution.s:9: d\n"
        f"mysolution.s:1: e\n    #0 0x40 in f /work/solution.s:3\n    3 | {'x' * llm_bench.MAX_QUOTED_CHARS}\n"
    )
    assert llm_bench.quote_source(f"solution.s:{'9' * 5000}: x\n", code, pattern).count("|") == 0


@pytest.mark.parametrize(
    ("command", "rc", "printed"),
    [("true", 0, True), ("exit 3", 3, True), ("false", 1, True), ("kill -9 $$", -9, False)],
)
def test_echoing_script_prints_the_end_marker_unless_killed(command, rc, printed):
    """Run by bash on the host (trusted commands only)."""
    for rendered in (["true", command], [command, "true"]):
        script = llm_bench.echoing_script(rendered, None, "[script end 1]")
        result = subprocess.run([llm_bench.BASH, "-ec", script], capture_output=True, text=True)
        assert result.returncode == rc
        assert result.stdout.endswith("[script end 1]\n") is printed


def test_echoing_script_without_a_soft_stop():
    assert llm_bench.echoing_script(["make", "./t"]) == "printf '%s\\n' '$ make'\nmake\nprintf '%s\\n' '$ ./t'\n./t"


def run_script(rendered, seconds):
    """echoing_script(rendered) with a soft stop in `seconds`, run by bash on the host (trusted commands only, in
    the host's locale): its exit status and standard output."""
    soft = llm_bench.SoftStop("ABRT", int((time.time() + seconds) * 1_000_000), MARKER)
    script = llm_bench.echoing_script(rendered, soft)
    result = llm_bench.subprocess.run(["bash", "-ec", script], capture_output=True, text=True, timeout=60)
    return result.returncode, result.stdout


@pytest.mark.parametrize(
    ("command", "rc"),
    [
        ("sleep 30", 124),  # stopped by SIGABRT
        ("bash -c \"trap '' ABRT; sleep 30\"", 137),  # ignores SIGABRT: SIGKILL 2 s later
    ],
)
def test_echoing_script_stops_the_test_command_at_the_soft_limit(command, rc):
    """The real script with a soft stop due now (it then waits the minimum 1 s): the command is stopped, and the
    marker printed."""
    got_rc, out = run_script(["true", command], 0)
    assert got_rc == rc
    assert out == f"$ true\n$ {command}\n\n{MARKER}\n"


def test_echoing_script_passes_the_exit_status_through():
    assert run_script(["true", "bash -c 'exit 124'"], 60) == (124, "$ true\n$ bash -c 'exit 124'\n")  # no marker
    assert run_script(["false", "true"], 60) == (1, "$ false\n")  # a failed build step ends the script (bash -e)


def test_run_task_drops_the_abrt_noise_for_python(monkeypatch, tmp_path):
    noise = "Can't open '/etc/abrt/plugins/python3.conf': No such file or directory\n"
    out = f"$ python3 test_solution.py\n{noise}Traceback (most recent call last):\nKeyError: 'x'\n"
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: llm_bench.CmdResult(1, out, False))
    _, log, _, _, fail_out = llm_bench.run_task({"lang": "python", "test": "harness"}, "code", tmp_path / "w")
    assert noise not in fail_out
    assert noise not in log
    assert "KeyError: 'x'" in fail_out
