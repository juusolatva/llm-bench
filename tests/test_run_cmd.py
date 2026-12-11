"""run_cmd's process handling with a stand-in for the sandbox: output, limits, unit stops, interrupts, and the
Go build cache setup."""

import os
import re
import shlex
import subprocess
import sys
import time

import pytest
from conftest import SANDBOX_TOOLS

import llm_bench


@pytest.fixture
def fake_sandbox(monkeypatch, tmp_path):
    """Make run_cmd run `python3 -c CODE` instead of the sandbox; returns a function that sets CODE. A fake
    systemctl records its arguments in tmp_path/systemctl."""
    systemctl = tmp_path / "fake-systemctl"
    systemctl.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {shlex.quote(str(tmp_path / "systemctl"))}\n')
    systemctl.chmod(0o755)
    tools = {**SANDBOX_TOOLS, "systemctl": str(systemctl)}
    monkeypatch.setattr(llm_bench.shutil, "which", lambda name: tools.get(name))
    code = {"code": ""}
    monkeypatch.setattr(
        llm_bench,
        "sandbox_command",
        lambda systemd_run, unit, timeout, sandbox: [sys.executable, "-c", code["code"]],
    )

    def set_code(c):
        code["code"] = c

    return set_code


def test_run_cmd_returns_status_and_output(fake_sandbox, tmp_path):
    fake_sandbox("import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)")
    rc, out, timed_out = llm_bench.run_cmd(["x"], tmp_path)
    assert (rc, timed_out) == (3, False)
    assert set(out.split()) == {"out", "err"}
    (stop,) = (tmp_path / "systemctl").read_text().splitlines()  # the unit is stopped afterwards
    assert re.fullmatch(r"--user stop llm-bench-[0-9a-f]{32}\.service", stop)
    assert not llm_bench.ACTIVE_UNITS


def test_run_cmd_caps_output(fake_sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr(llm_bench, "MAX_OUTPUT_BYTES", 10)
    fake_sandbox("print('x' * 100)")
    rc, out, timed_out = llm_bench.run_cmd(["x"], tmp_path)
    assert (rc, timed_out) == (-1, False)
    assert out == "x" * 10 + "\n[output limit exceeded]"


def test_run_cmd_reports_the_time_limit(fake_sandbox, tmp_path):
    fake_sandbox("import time, sys; time.sleep(1.2); sys.exit(1)")  # like a unit killed at RuntimeMaxSec
    rc, out, timed_out = llm_bench.run_cmd(["x"], tmp_path, timeout=1)
    assert (rc, timed_out) == (1, True)
    assert llm_bench.TIME_LIMIT_MARKER.format(limit=1) in out


def test_run_cmd_time_limit_excludes_the_unit_stop(monkeypatch, fake_sandbox, tmp_path):
    # A test that fails just inside the limit isn't a time-limit kill because stopping the unit took a while.
    monkeypatch.setattr(llm_bench, "stop_unit", lambda unit, systemctl="systemctl": time.sleep(0.8))
    fake_sandbox("import time, sys; time.sleep(0.4); sys.exit(1)")
    rc, out, timed_out = llm_bench.run_cmd(["x"], tmp_path, timeout=1)
    assert (rc, timed_out) == (1, False)
    assert "killed" not in out


def test_run_cmd_survives_a_failed_unit_stop(monkeypatch, fake_sandbox, tmp_path, capsys):
    # A stop that times out is logged; the command's own result stands.
    def slow_stop(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(llm_bench.subprocess, "run", slow_stop)
    fake_sandbox("print('fine')")
    assert llm_bench.run_cmd(["x"], tmp_path) == (0, "fine\n", False)
    assert "warning: could not stop sandbox unit llm-bench-" in capsys.readouterr().err
    assert not llm_bench.ACTIVE_UNITS


@pytest.mark.parametrize(("status", "warned"), [(0, False), (5, False), (1, True)])
def test_stop_unit_reports_a_failed_stop(monkeypatch, capsys, status, warned):
    # 5: the unit is already gone (normal: --collect removes it once its command exits).
    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, status, b"", b"Failed to connect to bus")

    monkeypatch.setattr(llm_bench.subprocess, "run", run)
    llm_bench.stop_unit("u.service")
    err = capsys.readouterr().err
    assert ("could not stop sandbox unit u.service: exit status 1: Failed to connect to bus" in err) == warned


def test_run_cmd_keeps_the_timeout_when_the_killed_process_hangs(monkeypatch, tmp_path):
    # A sandbox launcher that outlives its limit and then doesn't die after kill() is still reported as a timeout.
    class Process:
        def __init__(self, *args, **kwargs):
            self.killed = False
            self.stdout = open(os.devnull, "rb")  # noqa: SIM115 -- run_unit's reader closes it

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("systemd-run", timeout)

        def poll(self):
            return None

        def kill(self):
            self.killed = True

    monkeypatch.setattr(llm_bench.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(llm_bench, "sandbox_command", lambda *args: ["x"])
    monkeypatch.setattr(llm_bench, "stop_unit", lambda unit, systemctl="systemctl": None)
    monkeypatch.setattr(llm_bench.subprocess, "Popen", Process)
    rc, out, timed_out = llm_bench.run_cmd(["x"], tmp_path, timeout=1)
    assert (rc, timed_out) == (-1, True)
    assert out == "sandbox failed: Command 'systemd-run' timed out after 11 seconds"
    assert not llm_bench.ACTIVE_UNITS


def test_stop_active_units_stops_every_unit_despite_failures(monkeypatch, capsys):
    stopped = []

    def run(cmd, **kwargs):  # a stopped unit ends, and its run_cmd removes it from ACTIVE_UNITS
        stopped.append(cmd[-1])
        if len(stopped) == 1:
            raise OSError("systemctl gone")
        llm_bench.ACTIVE_UNITS.discard(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(llm_bench.subprocess, "run", run)
    monkeypatch.setattr(llm_bench, "ACTIVE_UNITS", {"u1.service", "u2.service"})
    llm_bench.stop_active_units()
    assert sorted(stopped[:2]) == ["u1.service", "u2.service"]  # the failed one is stopped again in the next round
    assert not llm_bench.ACTIVE_UNITS
    assert "could not stop sandbox unit" in capsys.readouterr().err


def test_stop_active_units_repeats_for_a_unit_that_is_still_starting(monkeypatch):
    # The first stop reaches a unit before systemd-run created it ("not loaded"); a later one stops it.
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd[-1])
        if len(calls) >= 3:
            llm_bench.ACTIVE_UNITS.discard(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0 if len(calls) >= 3 else 5, b"", b"")

    monkeypatch.setattr(llm_bench.subprocess, "run", run)
    monkeypatch.setattr(llm_bench, "ACTIVE_UNITS", {"u.service"})
    llm_bench.stop_active_units()
    assert calls == ["u.service"] * 3
    assert llm_bench.SANDBOXES_STOPPED.is_set()


def test_stop_active_units_gives_up_after_its_timeout(monkeypatch, capsys):
    monkeypatch.setattr(llm_bench.subprocess, "run", lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 5))
    monkeypatch.setattr(llm_bench, "ACTIVE_UNITS", {"u.service"})
    monkeypatch.setattr(llm_bench, "STOP_UNITS_TIMEOUT_S", 0.3)
    llm_bench.stop_active_units()
    assert "1 sandbox unit(s) still running; their time limit will end them" in capsys.readouterr().err


def test_run_cmd_starts_no_sandbox_after_an_interrupt(monkeypatch, fake_sandbox, tmp_path):
    llm_bench.SANDBOXES_STOPPED.set()
    monkeypatch.setattr(llm_bench.subprocess, "Popen", lambda *a, **k: pytest.fail("must not start a sandbox"))
    assert llm_bench.run_cmd(["x"], tmp_path) == (-1, "interrupted: no new sandbox starts", False)
    assert not llm_bench.ACTIVE_UNITS


def test_run_cmd_output_is_unaffected_by_the_sandbox_changing_its_stdout_flags(fake_sandbox, tmp_path):
    # The sandbox shares only the pipe's write end: O_NONBLOCK or O_DIRECT on it don't reach the parent's reads.
    fake_sandbox(
        "import fcntl, os, sys\n"
        "flags = fcntl.fcntl(1, fcntl.F_GETFL)\n"
        "fcntl.fcntl(1, fcntl.F_SETFL, flags | os.O_DIRECT)\n"
        "os.write(1, b'x' * 3000)\n"
        "fcntl.fcntl(1, fcntl.F_SETFL, flags | os.O_NONBLOCK)\n"
        "os.write(1, b'y' * 3000)\n"
    )
    rc, out, timed_out = llm_bench.run_cmd(["x"], tmp_path)
    assert (rc, timed_out) == (0, False)
    assert out == "x" * 3000 + "y" * 3000


def test_run_cmd_drains_output_beyond_the_cap(fake_sandbox, tmp_path, monkeypatch):
    # Far more output than a pipe holds: it's read and dropped, so the command finishes instead of blocking.
    monkeypatch.setattr(llm_bench, "MAX_OUTPUT_BYTES", 100)
    fake_sandbox("import sys; sys.stdout.write('z' * 5_000_000)")
    start = time.monotonic()
    rc, out, timed_out = llm_bench.run_cmd(["x"], tmp_path, timeout=20)
    assert time.monotonic() - start < 10
    assert (rc, timed_out) == (-1, False)
    assert out == "z" * 100 + "\n[output limit exceeded]"


def test_run_cmd_stops_the_sandbox_at_the_output_limit(fake_sandbox, tmp_path, monkeypatch):
    # A loop that prints fails as soon as its output passes the limit, instead of running until the time limit.
    monkeypatch.setattr(llm_bench, "MAX_OUTPUT_BYTES", 100)
    fake_sandbox("import sys, time\nwhile True:\n    sys.stdout.write('z' * 1000)\n    sys.stdout.flush()\n")
    start = time.monotonic()
    rc, out, timed_out = llm_bench.run_cmd(["x"], tmp_path, timeout=20)
    assert time.monotonic() - start < 10
    assert (rc, timed_out) == (-1, False)
    assert out == "z" * 100 + "\n[output limit exceeded]"
    stops = (tmp_path / "systemctl").read_text().splitlines()
    assert len(stops) == 2  # at the limit, and again once it has ended
    assert stops[0] == stops[1]


def test_run_cmd_reports_the_time_limit_with_the_output_limit(fake_sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr(llm_bench, "MAX_OUTPUT_BYTES", 10)
    monkeypatch.setattr(llm_bench, "stop_unit", lambda unit, systemctl="systemctl": None)
    monkeypatch.setattr(llm_bench.subprocess.Popen, "kill", lambda self: None)  # as if the stop came too late
    fake_sandbox("import sys, time; print('x' * 100, flush=True); time.sleep(1.2); sys.exit(1)")
    rc, out, timed_out = llm_bench.run_cmd(["x"], tmp_path, timeout=1)
    assert (rc, timed_out) == (-1, True)
    assert out == "x" * 10 + "\n[output limit exceeded]\n" + llm_bench.TIME_LIMIT_MARKER.format(limit=1)


def test_output_reader_reports_a_read_failure(tmp_path):
    class Pipe:  # a directory: reading it fails with EISDIR, like a broken pipe read would fail
        def __init__(self):
            self.fd = os.open(tmp_path, os.O_RDONLY)

        def fileno(self):
            return self.fd

        def close(self):
            os.close(self.fd)

    pipe = Pipe()
    reader = llm_bench.OutputReader(pipe, 100)
    with pytest.raises(OSError, match=r"reading the sandbox's output failed: \[Errno 21\]"):
        reader.result(timeout=5)
    pipe.close()


def test_run_cmd_reports_an_output_read_failure(monkeypatch, fake_sandbox, tmp_path):
    # Only the reader fails (patching os.read itself would also break subprocess's own use of it).
    def failing_result(self, timeout):
        self.thread.join(timeout)
        raise OSError("reading the sandbox's output failed: [Errno 5] Input/output error")

    monkeypatch.setattr(llm_bench.OutputReader, "result", failing_result)
    fake_sandbox("print('x')")
    rc, out, timed_out = llm_bench.run_cmd(["x"], tmp_path)
    assert (rc, timed_out) == (-1, False)
    assert out == "sandbox failed: reading the sandbox's output failed: [Errno 5] Input/output error"


def test_run_cmd_reports_a_failed_start(monkeypatch, fake_sandbox, tmp_path):
    monkeypatch.setattr(llm_bench, "sandbox_command", lambda *args: [str(tmp_path / "missing")])
    rc, out, timed_out = llm_bench.run_cmd(["x"], tmp_path)
    assert (rc, timed_out) == (-1, False)
    assert out.startswith("sandbox failed: ")
    assert not llm_bench.ACTIVE_UNITS


def test_run_cmd_refuses_without_the_sandbox_tools(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_bench.shutil, "which", lambda name: None if name == "bwrap" else f"/usr/bin/{name}")
    monkeypatch.setattr(llm_bench, "sandbox_command", lambda *args: pytest.fail("must not build a command"))
    rc, out, _ = llm_bench.run_cmd(["x"], tmp_path)
    assert rc == -1
    assert "refusing host execution" in out


def test_check_sandbox_exits_when_the_sandbox_fails(monkeypatch):
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: llm_bench.CmdResult(1, "no user namespaces", False))
    with pytest.raises(SystemExit, match="refusing to run generated code:\nno user namespaces"):
        llm_bench.check_sandbox()


def test_sandbox_problem_is_none_when_the_sandbox_works(monkeypatch):
    calls = []
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: calls.append(cmd) or llm_bench.CmdResult(0, "", False))
    assert llm_bench.sandbox_problem() is None
    assert calls == [["/usr/bin/true"]]


def go_cache_run_cmd(results, cache_writes=False):
    """A run_cmd stub for prepare_go_cache: answers the warm-up and the probe from `results` in order, and records
    each call's command and writable cache."""
    calls = []

    def run_cmd(cmd, cwd, timeout=None, go_cache_rw=None):
        calls.append((cmd, go_cache_rw))
        if go_cache_rw is None and cache_writes:  # an overlay that doesn't work: the write reaches the cache
            (cwd.parent / "cache" / "llm-bench-probe").touch()
        return results[len(calls) - 1]

    return run_cmd, calls


def test_prepare_go_cache(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(llm_bench, "GO_CACHE", None)
    run_cmd, calls = go_cache_run_cmd([llm_bench.CmdResult(0, "", False)] * 2)
    monkeypatch.setattr(llm_bench, "run_cmd", run_cmd)
    llm_bench.prepare_go_cache(tmp_path)
    (warm, warm_rw), (probe, probe_rw) = calls
    assert (warm_rw, probe_rw) == (tmp_path / "cache", None)  # only the warm-up gets the writable cache
    go_test = llm_bench.shlex.join(llm_bench.LANGS["go"]["cmds"][-1])
    assert warm[-1] == f"go build -race std\n{go_test}"
    # The probe writes through the mount that attempts see and runs a Go test there; the write must not reach the
    # cache directory, which go_cache_run_cmd simulates for a broken overlay.
    assert probe[-1] == f"touch {llm_bench.GO_CACHE_MOUNT}/llm-bench-probe\n{go_test}"
    assert tmp_path / "cache" == llm_bench.GO_CACHE
    assert "build cache ready" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("results", "cache_writes", "message"),
    [
        ([llm_bench.CmdResult(1, "no space", False)], False, "warming the build cache failed:\nno space"),
        (
            [llm_bench.CmdResult(0, "", False), llm_bench.CmdResult(1, "no overlay", False)],
            False,
            "the warmed build cache can't be mounted as a private overlay (needs bubblewrap 0.11+ and overlayfs in "
            "user namespaces):\nno overlay",
        ),
        ([llm_bench.CmdResult(0, "", False)] * 2, True, "the warmed build cache can't be mounted as a private overlay"),
    ],
)
def test_prepare_go_cache_exits_without_a_usable_cache(monkeypatch, tmp_path, results, cache_writes, message):
    """Without the cache, Go attempts compile the race-instrumented standard library and can hit the time limit
    with a correct solution, so the run stops before the first trial and says how to skip the Go tasks."""
    monkeypatch.setattr(llm_bench, "GO_CACHE", None)
    run_cmd, calls = go_cache_run_cmd(results, cache_writes)
    monkeypatch.setattr(llm_bench, "run_cmd", run_cmd)
    with pytest.raises(SystemExit) as exc:
        llm_bench.prepare_go_cache(tmp_path)
    error = str(exc.value)
    assert error.startswith(f"go: {message}")
    assert f"most of the {llm_bench.CMD_TIMEOUT_S} s limit" in error
    assert error.endswith(f"skip the Go tasks with {llm_bench.skip_hint('go')}")
    assert calls[0][1] == tmp_path / "cache"
    assert llm_bench.GO_CACHE is None


def test_skip_hint_selects_every_other_language():
    options = llm_bench.skip_hint("go").split(" --task ")
    want = {f"'{spec['prefix']}_*'" for lang, spec in llm_bench.LANGS.items() if lang != "go"}
    assert options[0].startswith("--task ")
    got = {options[0].removeprefix("--task "), *options[1:]}
    assert got == want
    assert len(options) == len(want)
