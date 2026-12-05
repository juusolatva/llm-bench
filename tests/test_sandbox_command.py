"""The sandbox's command line (bwrap_command, sandbox_command) and the cgroup guard, checked without bwrap or
systemd (the sandbox itself is checked by tests/test_e2e.py on a host that has them)."""

import os
import sys

import pytest
from conftest import SANDBOX_TOOLS

import llm_bench


def sandbox_args(tmp_path, go_cache_rw=None, timeout=60):
    bwrap = llm_bench.bwrap_command(SANDBOX_TOOLS["bwrap"], ["bash", "-ec", "echo hi"], tmp_path, go_cache_rw)
    command = llm_bench.sandbox_command(SANDBOX_TOOLS["systemd-run"], "llm-bench-x.service", timeout, bwrap)
    bwrap = command.index("/usr/bin/bwrap")
    return command[:bwrap], command[bwrap:]


def bwrap_options(args, name, nargs):
    """The values of every `name` option in bwrap args, as tuples of its nargs values."""
    return [tuple(args[i + 1 : i + 1 + nargs]) for i, a in enumerate(args[: args.index("--")]) if a == name]


def test_sandbox_command_isolates_the_command(monkeypatch, tmp_path):
    for name in ("GO_CACHE", "RUST_SYSROOT", "NODE_BIN", "TS_PACKAGE"):  # set by check_toolchains in earlier tests
        monkeypatch.setattr(llm_bench, name, None)
    _, bwrap = sandbox_args(tmp_path)
    for flag in (
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
    ):
        assert flag in bwrap
    assert bwrap_options(bwrap, "--cap-drop", 1) == [("ALL",)]
    assert "--share-net" not in bwrap
    assert not bwrap_options(bwrap, "--bind", 2)  # nothing on the host is writable
    allowed = {"/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/alternatives", llm_bench.LD_SO_CACHE}
    binds = bwrap_options(bwrap, "--ro-bind", 2)
    assert (str(tmp_path.resolve()), "/input") in binds
    assert {src for src, _ in binds} - {str(tmp_path.resolve())} <= allowed
    env = dict(bwrap_options(bwrap, "--setenv", 2))
    assert env["HOME"] == "/tmp"
    assert env["GOPROXY"] == "off"
    assert env["GOCACHE"] == "/tmp/go-cache"
    assert env["PATH"].split(":")[0] == "/opt/rust/bin"
    assert bwrap[-4:] == ["sandbox", "bash", "-ec", "echo hi"]  # cmd runs last, after the copy into /work


def test_sandbox_command_limits_the_unit(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_bench, "GO_CACHE", None)
    unit, bwrap = sandbox_args(tmp_path, timeout=7)
    assert unit[:2] == ["/usr/bin/systemd-run", "--user"]
    for prop in (
        f"MemoryMax={llm_bench.SANDBOX_MEMORY_BYTES}",
        "MemorySwapMax=0",
        f"TasksMax={llm_bench.SANDBOX_TASKS}",
        "RuntimeMaxSec=7s",
        "KillMode=control-group",
        "NoNewPrivileges=yes",
        f"LimitFSIZE={llm_bench.SANDBOX_FILE_BYTES}",
    ):
        assert f"--property={prop}" in unit
    assert "--unit=llm-bench-x.service" in unit
    # The cgroup guard runs first and checks the limits before exec'ing bwrap.
    assert unit[-5:] == [
        sys.executable,
        "-c",
        llm_bench.CGROUP_GUARD,
        str(llm_bench.SANDBOX_MEMORY_BYTES),
        str(llm_bench.SANDBOX_TASKS),
    ]


GUARD_GROUP = "/sys/fs/cgroup/user.slice/u.service"


GUARD_LIMITS = {"memory.max": "1000\n", "pids.max": "10\n", "memory.swap.max": "0\n", "cpu.max": "200000 100000\n"}


def run_cgroup_guard(monkeypatch, limits):
    """Run CGROUP_GUARD in-process against fake cgroup files (memory limit 1000, 10 tasks); returns the program it
    would exec, or raises its SystemExit."""
    files = {"/proc/self/cgroup": "0::/user.slice/u.service\n"} | {f"{GUARD_GROUP}/{k}": v for k, v in limits.items()}

    def read_text(path, *args, **kwargs):
        if str(path) not in files:
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return files[str(path)]

    execs = []
    monkeypatch.setattr(llm_bench.Path, "read_text", read_text)
    monkeypatch.setattr(os, "execv", lambda path, argv: execs.append(argv))
    monkeypatch.setattr(sys, "argv", ["-c", "1000", "10", "/usr/bin/bwrap", "--x"])
    exec(llm_bench.CGROUP_GUARD, {})  # the benchmark's own launcher code, not model output
    return execs


def test_cgroup_guard_execs_the_sandbox_when_the_limits_hold(monkeypatch):
    assert run_cgroup_guard(monkeypatch, GUARD_LIMITS) == [["/usr/bin/bwrap", "--x"]]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"memory.max": "max\n"}, "sandbox cgroup limits are not enforced: memory.max is max"),
        ({"memory.max": "2000\n", "pids.max": "max\n"}, "not enforced: memory.max is 2000, pids.max is max"),
        ({"memory.swap.max": "max\n"}, "not enforced: memory.swap.max is max"),
        ({"cpu.max": "max 100000\n"}, "not enforced: cpu.max is max 100000"),
        ({"memory.swap.max": None}, r"can't read /sys/fs/cgroup/user\.slice/u\.service/memory\.swap\.max \(No such"),
    ],
)
def test_cgroup_guard_names_what_is_wrong(monkeypatch, change, message):
    limits = {k: v for k, v in (GUARD_LIMITS | change).items() if v is not None}
    with pytest.raises(SystemExit, match=message):
        run_cgroup_guard(monkeypatch, limits)


def test_sandbox_command_go_cache(monkeypatch, tmp_path):
    mount = llm_bench.GO_CACHE_MOUNT
    monkeypatch.setattr(llm_bench, "GO_CACHE", tmp_path / "cache")
    _, bwrap = sandbox_args(tmp_path)  # a warmed cache is an overlay: writes go to a private tmpfs
    assert bwrap_options(bwrap, "--overlay-src", 1) == [(str(tmp_path / "cache"),)]
    assert bwrap_options(bwrap, "--tmp-overlay", 1) == [(mount,)]
    assert not bwrap_options(bwrap, "--bind", 2)
    assert dict(bwrap_options(bwrap, "--setenv", 2))["GOCACHE"] == mount
    _, bwrap = sandbox_args(tmp_path, go_cache_rw=tmp_path / "warm")  # only while warming it with trusted code
    assert bwrap_options(bwrap, "--bind", 2) == [(str(tmp_path / "warm"), mount)]
    assert not bwrap_options(bwrap, "--overlay-src", 1)


def test_sandbox_command_mounts_the_rust_sysroot(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_bench, "RUST_SYSROOT", tmp_path / "rust")
    _, bwrap = sandbox_args(tmp_path)
    assert (str(tmp_path / "rust"), "/opt/rust") in bwrap_options(bwrap, "--ro-bind", 2)


def test_sandbox_command_mounts_node_and_typescript(monkeypatch, tmp_path):
    """Only the Node binary and the typescript package are exposed, independently of each other (here a system
    Node and a tsc from an npm prefix), with tsc on the sandbox's PATH next to node."""
    monkeypatch.setattr(llm_bench, "NODE_BIN", tmp_path / "usr/bin/node-24")
    monkeypatch.setattr(llm_bench, "TS_PACKAGE", tmp_path / "prefix/lib/node_modules/typescript")
    _, bwrap = sandbox_args(tmp_path)
    binds = bwrap_options(bwrap, "--ro-bind", 2)
    assert (str(tmp_path / "usr/bin/node-24"), "/opt/node/bin/node") in binds
    assert (str(tmp_path / "prefix/lib/node_modules/typescript"), "/opt/typescript") in binds
    assert bwrap_options(bwrap, "--symlink", 2) == [("/opt/typescript/bin/tsc", "/opt/node/bin/tsc")]
    assert bwrap.index("--symlink") > bwrap.index("/opt/node/bin/node")  # after the bind that creates the dir
    assert dict(bwrap_options(bwrap, "--setenv", 2))["PATH"].startswith("/opt/rust/bin:/opt/node/bin:")


def test_sandbox_command_without_node(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_bench, "NODE_BIN", None)
    monkeypatch.setattr(llm_bench, "TS_PACKAGE", None)
    _, bwrap = sandbox_args(tmp_path)
    assert not any(
        dest.startswith(("/opt/node", "/opt/typescript")) for _, dest in bwrap_options(bwrap, "--ro-bind", 2)
    )
    assert not bwrap_options(bwrap, "--symlink", 2)
