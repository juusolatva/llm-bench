"""The --before-model command: when it runs, its output, time limit, process group and interruption."""

import pathlib
import re
import sys
import threading
import time

import pytest
from conftest import TASKS, endpoint, hook, hook_log, opts, python_cmd, read_csv, run_endpoint

import llm_bench


def test_before_model_runs_before_each_model_loads(mock_server, tmp_path, monkeypatch, capsys):
    s = mock_server(models=["a", "b"], replies=["", ""])
    loads, real_prepare = [], llm_bench.prepare_model

    def spy(model_client):  # what the hook had logged when each model started loading
        loads.append((model_client.label, hook_log(tmp_path)))
        return real_prepare(model_client)

    monkeypatch.setattr(llm_bench, "prepare_model", spy)
    rows = run_endpoint(s, tmp_path, models=["a", "b"], tasks=TASKS[:1], before_model=hook(tmp_path))
    assert [r["model"] for r in rows] == ["a", "b"]
    assert loads == [("m/a", [f"m {s.url} a"]), ("m/b", [f"m {s.url} a", f"m {s.url} b"])]
    assert re.search(r"m/a: --before-model finished in \d+\.\ds", capsys.readouterr().err)


def test_before_model_not_run_for_finished_models(mock_server, tmp_path):
    s = mock_server(replies=[""])
    run_endpoint(s, tmp_path, tasks=TASKS[:1])
    assert run_endpoint(s, tmp_path, tasks=TASKS[:1], resume=True, before_model=hook(tmp_path)) == []
    assert hook_log(tmp_path) == []


def test_before_model_failure_stops_endpoint_without_rows(mock_server, tmp_path, capsys):
    s = mock_server(models=["a", "b", "c"], replies=["", ""])
    rows = run_endpoint(s, tmp_path, models=["a", "b", "c"], tasks=TASKS[:1], before_model=hook(tmp_path, "b"))
    assert [r["model"] for r in rows] == ["a"]  # b and c are left for --resume
    assert [r["model"] for r in read_csv(tmp_path / "results.csv")] == ["a"]
    assert {p["model"] for p in s.probes} == {"a"}  # b was never loaded
    assert len(hook_log(tmp_path)) == 2
    err = capsys.readouterr().err
    assert "m/b: --before-model failed (exit status 3)" in err
    assert "unloading b" in err  # the command's output
    assert "stopping this endpoint" in err


@pytest.mark.parametrize(
    ("cmd", "message"),
    [
        (["/nonexistent/llm-bench-hook"], "No such file or directory"),
        ([sys.executable, "-c", "import time; time.sleep(30)"], "timed out after 0.5s"),
    ],
)
def test_before_model_missing_program_or_timeout(mock_server, tmp_path, capsys, monkeypatch, cmd, message):
    monkeypatch.setattr(llm_bench, "BEFORE_MODEL_TIMEOUT_S", 0.5)
    s = mock_server(replies=[""])
    assert run_endpoint(s, tmp_path, tasks=TASKS[:1], before_model=cmd) == []
    assert s.probes == []
    err = capsys.readouterr().err
    assert "m/test/model: --before-model failed" in err
    assert message in err


def test_before_model_timeout_kills_the_commands_children(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_bench, "BEFORE_MODEL_TIMEOUT_S", 0.5)
    marker = tmp_path / "child-survived"
    child = f"import pathlib, time; time.sleep(1.5); pathlib.Path({str(marker)!r}).write_text('x')"
    cmd = python_cmd(f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])")
    with pytest.raises(llm_bench.BeforeModelFailed, match=r"timed out after 0\.5s"):
        llm_bench.run_before_model("m/a", cmd, {}, threading.Event())
    time.sleep(2)
    assert not marker.exists()


def test_before_model_keeps_only_the_end_of_its_output():
    cmd = python_cmd("import sys; sys.stdout.write('x' * 100000 + 'END'); sys.exit(1)")
    with pytest.raises(llm_bench.BeforeModelFailed) as exc:
        llm_bench.run_before_model("m/a", cmd, {}, threading.Event())
    message = str(exc.value)
    assert message.endswith("END")
    assert len(message) < llm_bench.BEFORE_MODEL_OUTPUT_BYTES + 200


def process_gone(pid):
    """Whether process pid no longer runs: it has exited and been reaped, or it's a zombie."""
    try:
        stat = pathlib.Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):  # reaped before or while reading
        return True
    return stat.rsplit(")", 1)[1].split()[0] in ("Z", "X")  # the state follows the parenthesized command name


def test_before_model_kills_background_children_when_it_exits(tmp_path):
    pid_file = tmp_path / "child.pid"
    # The child inherits the output pipe and would keep it open for 30 s after the command exits. The command exits
    # only once the child has written its pid, so the child is running by then, however slow the host.
    child = (
        f"import os, time; open({str(pid_file)!r} + '.tmp', 'w').write(str(os.getpid())); "
        f"os.replace({str(pid_file)!r} + '.tmp', {str(pid_file)!r}); time.sleep(30)"
    )
    cmd = python_cmd(
        f"import os, subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        f"while not os.path.exists({str(pid_file)!r}): time.sleep(0.01)"
    )
    llm_bench.run_before_model("m/a", cmd, {}, threading.Event())
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 10  # SIGKILL takes effect at once; this only allows for a busy host
    while not process_gone(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert process_gone(pid)


def test_before_model_not_started_after_stop(tmp_path):
    marker = tmp_path / "ran"
    cmd = python_cmd(f"import pathlib; pathlib.Path({str(marker)!r}).write_text('x')")
    stop = threading.Event()
    stop.set()  # Ctrl-C came first: run_all sets stop before stop_active_hooks()
    with pytest.raises(llm_bench.Interrupted):
        llm_bench.run_before_model("m/a", cmd, {}, stop)
    assert not marker.exists()
    assert not llm_bench.ACTIVE_HOOKS


def test_stop_active_hooks_kills_a_running_command():
    errors = []

    def run():
        try:
            llm_bench.run_before_model("m/a", python_cmd("import time; time.sleep(30)"), {}, threading.Event())
        except llm_bench.BeforeModelFailed as e:
            errors.append(str(e))

    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + 10
    while not llm_bench.ACTIVE_HOOKS and time.monotonic() < deadline:
        time.sleep(0.05)
    llm_bench.stop_active_hooks()
    t.join(10)
    assert errors == ["m/a: --before-model failed (killed by signal 9)"]
    assert not llm_bench.ACTIVE_HOOKS


def test_before_model_cleans_up_after_an_unexpected_error(monkeypatch):
    # An error while waiting (e.g. from poll) must still kill the command's process group, reap it and close its output.
    procs = []

    def failing_read(fd, tail, timeout):
        procs.extend(llm_bench.ACTIVE_HOOKS)
        raise ValueError("boom")

    monkeypatch.setattr(llm_bench, "read_some", failing_read)
    cmd, stop = python_cmd("import time; time.sleep(30)"), threading.Event()
    with pytest.raises(ValueError, match="boom"):
        llm_bench.run_before_model("m/a", cmd, {}, stop)
    (proc,) = procs
    assert proc.returncode is not None  # killed and reaped, not left running
    assert proc.stdout.closed
    assert not llm_bench.ACTIVE_HOOKS


def test_interrupted_before_model_is_not_reported_as_failed(mock_server, tmp_path, capsys):
    s, stop = mock_server(replies=[""]), threading.Event()
    run = llm_bench.Run(opts(before_model=python_cmd("import time; time.sleep(30)")), TASKS[:1], [], stop)
    t = threading.Thread(target=llm_bench.run_endpoint, args=(endpoint(s, tmp_path, results="r.csv"), run))
    t.start()
    deadline = time.monotonic() + 10
    while not llm_bench.ACTIVE_HOOKS and time.monotonic() < deadline:
        time.sleep(0.05)
    stop.set()  # what run_all does on Ctrl-C
    llm_bench.stop_active_hooks()
    t.join(10)
    assert not t.is_alive()
    assert "--before-model failed" not in capsys.readouterr().err
    assert s.probes == []
