"""Toolchain checks: the tools each language needs, the Rust sysroot, Node and TypeScript, and gcc's target."""

import json
import os
import re
from types import SimpleNamespace

import pytest

import llm_bench


def test_check_toolchains_checks_the_tools_of_selected_languages(monkeypatch):
    """A language's "tools" are checked like its commands, and only for the selected tasks' languages."""
    monkeypatch.setattr(
        llm_bench.shutil, "which", lambda name, path=None: None if name in ("gawk", "go") else f"/usr/bin/{name}"
    )
    with pytest.raises(SystemExit, match=r"missing toolchains on PATH: gawk\n"):
        llm_bench.check_toolchains([{"lang": "term"}, {"lang": "bash"}])
    llm_bench.check_toolchains([{"lang": "bash"}, {"lang": "python"}])  # gawk and go aren't needed
    monkeypatch.setattr(
        llm_bench.shutil, "which", lambda name, path=None: None if name == "cmp" else f"/usr/bin/{name}"
    )
    with pytest.raises(SystemExit, match=r"missing toolchains on PATH: cmp\n"):  # the Bash harnesses use it
        llm_bench.check_toolchains([{"lang": "bash"}])


def test_check_toolchains_ignores_tools_outside_the_sandbox_path(monkeypatch, tmp_path):
    """A tool found only in a PATH entry the sandbox doesn't expose (a home directory, here tmp_path) is missing:
    the sandbox couldn't run it."""
    tool = tmp_path / "llm-bench-test-tool"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setitem(llm_bench.LANGS["term"], "tools", (tool.name,))
    assert llm_bench.shutil.which(tool.name) == str(tool)  # found on the host PATH
    with pytest.raises(SystemExit, match=r"missing toolchains on PATH: llm-bench-test-tool\n"):
        llm_bench.check_toolchains([{"lang": "term"}])


def test_sandbox_path_dirs_keeps_only_entries_under_usr(monkeypatch):
    monkeypatch.setenv(
        "PATH", os.pathsep.join(["/home/someone/bin", "relative/bin", "/usr/llm-bench-test/bin", "/opt/x"])
    )
    assert llm_bench.sandbox_path_dirs() == ["/usr/llm-bench-test/bin", "/usr/bin", "/bin"]


def test_sandbox_path_dirs_skips_links_into_usr_and_duplicates(monkeypatch, tmp_path):
    # A home-directory link to /usr/bin would put a host path the sandbox doesn't mount on its PATH.
    (tmp_path / "bin-link").symlink_to("/usr/bin")
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "bin-link"), "/usr/bin", "/usr/local/bin", "/usr/bin"]))
    assert llm_bench.sandbox_path_dirs() == ["/usr/bin", "/usr/local/bin", "/bin"]


def rustc_sysroot(monkeypatch, sysroot):
    monkeypatch.setattr(llm_bench.shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    monkeypatch.setattr(llm_bench.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=f"{sysroot}\n"))
    monkeypatch.setattr(llm_bench, "RUST_SYSROOT", None)


def test_check_toolchains_resolves_the_rust_sysroot(monkeypatch, tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/rustc").touch()
    rustc_sysroot(monkeypatch, tmp_path)
    llm_bench.check_toolchains([{"lang": "rust"}])
    assert tmp_path.resolve() == llm_bench.RUST_SYSROOT


def test_check_toolchains_rejects_a_sysroot_without_rustc(monkeypatch, tmp_path):
    rustc_sysroot(monkeypatch, tmp_path)
    with pytest.raises(SystemExit, match="does not contain bin/rustc"):
        llm_bench.check_toolchains([{"lang": "rust"}])


def fake_ts_toolchain(
    monkeypatch, tmp_path, ts_version="6.0.3", node_version="24.22.1", name="typescript", node_stdout=None
):
    """tmp_path/install/{bin/node, lib/node_modules/typescript}; tsc on PATH is tmp_path/shims/tsc, a symlink to
    install/bin/tsc, itself a relative symlink into the package (as with fnm). Returns (node, package)."""
    install = tmp_path / "install"
    pkg = install / "lib/node_modules/typescript"
    (pkg / "bin").mkdir(parents=True)
    (pkg / "bin/tsc").write_text("#!/usr/bin/env node\n")
    (pkg / "package.json").write_text(json.dumps({"name": name, "version": ts_version}))
    (install / "bin").mkdir()
    (install / "bin/node").write_text("")
    (install / "bin/tsc").symlink_to("../lib/node_modules/typescript/bin/tsc")
    (tmp_path / "shims").mkdir()
    (tmp_path / "shims/tsc").symlink_to(install / "bin/tsc")
    stdout = node_stdout if node_stdout is not None else json.dumps([str(install / "bin/node"), node_version]) + "\n"
    paths = {"tsc": str(tmp_path / "shims/tsc"), "node": "/home/someone/.fnm/node"}
    monkeypatch.setattr(llm_bench.shutil, "which", lambda name, path=None: paths.get(name, f"/usr/bin/{name}"))
    monkeypatch.setattr(llm_bench.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=stdout))
    monkeypatch.setattr(llm_bench, "NODE_BIN", None)
    monkeypatch.setattr(llm_bench, "TS_PACKAGE", None)
    return (install / "bin/node").resolve(), pkg.resolve()


def test_check_toolchains_resolves_node_and_typescript(monkeypatch, tmp_path):
    node, pkg = fake_ts_toolchain(monkeypatch, tmp_path)
    llm_bench.check_toolchains([{"lang": "ts"}])
    assert (node, pkg) == (llm_bench.NODE_BIN, llm_bench.TS_PACKAGE)


def test_check_toolchains_ignores_node_noise(monkeypatch, tmp_path):
    """Lines before node's answer (e.g. warnings caused by NODE_OPTIONS) are ignored."""
    install = tmp_path / "install"
    noise = "(node:1) Warning: something\n\n" + json.dumps([str(install / "bin/node"), "22.0.0"]) + "\n"
    node, _ = fake_ts_toolchain(monkeypatch, tmp_path, node_stdout=noise)
    llm_bench.check_toolchains([{"lang": "ts"}])
    assert node == llm_bench.NODE_BIN


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"ts_version": "5.4.5"}, r"TypeScript 5\.4\.5 at .* is too old \(need 5\.5\+\)"),
        ({"node_version": "21.7.3"}, r"Node 21\.7\.3 at .* is too old \(need 22\+\)"),
        ({"name": "not-typescript"}, r"tsc at .* isn't inside a typescript package; .*pnpm"),
        ({"ts_version": "7.0.2"}, r"TypeScript 7\.0\.2 at .* isn't supported \(need 5\.5 to 6\.x.*typescript@6"),
        ({"node_stdout": "not json\n"}, r"cannot use the TypeScript toolchain"),
    ],
)
def test_check_toolchains_rejects_unusable_ts_toolchains(monkeypatch, tmp_path, kwargs, message):
    fake_ts_toolchain(monkeypatch, tmp_path, **kwargs)
    with pytest.raises(SystemExit, match=message):
        llm_bench.check_toolchains([{"lang": "ts"}])


@pytest.mark.parametrize(
    "kwargs",
    [{"ts_version": "5.5.0"}, {"ts_version": "5.5.0-beta"}, {"ts_version": "6.9.9"}, {"node_version": "22.0.0"}],
)
def test_check_toolchains_accepts_the_minimum_versions(monkeypatch, tmp_path, kwargs):
    fake_ts_toolchain(monkeypatch, tmp_path, **kwargs)
    llm_bench.check_toolchains([{"lang": "ts"}])


def test_check_toolchains_reports_missing_node_and_tsc(monkeypatch):
    monkeypatch.setattr(
        llm_bench.shutil, "which", lambda name, path=None: None if name in ("node", "tsc") else f"/usr/bin/{name}"
    )
    with pytest.raises(SystemExit, match=r"missing toolchains on PATH: node, tsc\n"):
        llm_bench.check_toolchains([{"lang": "ts"}])


def test_check_toolchains_leaves_node_alone_without_ts_tasks(monkeypatch):
    monkeypatch.setattr(
        llm_bench.shutil, "which", lambda name, path=None: None if name in ("node", "tsc") else f"/usr/bin/{name}"
    )
    monkeypatch.setattr(llm_bench.subprocess, "run", lambda *a, **kw: pytest.fail("must not run node"))
    llm_bench.check_toolchains([{"lang": "python"}, {"lang": "c"}])


def test_check_toolchains_resolves_rust_and_ts_together(monkeypatch, tmp_path):
    """Neither language's resolution ends the check before the other's."""
    node, pkg = fake_ts_toolchain(monkeypatch, tmp_path)
    sysroot = tmp_path / "rust"
    (sysroot / "bin").mkdir(parents=True)
    (sysroot / "bin/rustc").touch()
    answers = {"rustc": f"{sysroot}\n"}
    ts_answer = json.dumps([str(node), "24.22.1"]) + "\n"
    monkeypatch.setattr(
        llm_bench.subprocess, "run", lambda cmd, **kw: SimpleNamespace(stdout=answers.get(cmd[0], ts_answer))
    )
    monkeypatch.setattr(llm_bench, "RUST_SYSROOT", None)
    llm_bench.check_toolchains([{"lang": "rust"}, {"lang": "ts"}])
    assert (sysroot.resolve(), node, pkg) == (llm_bench.RUST_SYSROOT, llm_bench.NODE_BIN, llm_bench.TS_PACKAGE)


@pytest.mark.parametrize(
    ("text", "want"), [("24.22.1", (24, 22, 1)), ("5.5.0-beta", (5, 5, 0)), ("v22.0.0", (22, 0, 0))]
)
def test_version_tuple(text, want):
    assert llm_bench.version_tuple(text) == want


def test_check_ts_sandbox_runs_tsc_in_the_sandbox(monkeypatch):
    """tsc must start inside the sandbox, so a toolchain the mounts can't carry (e.g. a compiler that needs files
    outside the typescript package) fails at startup instead of failing every solution's build."""
    calls = []
    monkeypatch.setattr(
        llm_bench, "run_cmd", lambda cmd, cwd: calls.append(cmd) or llm_bench.CmdResult(0, "Version 6.0.3\n", False)
    )
    llm_bench.check_ts_sandbox([{"lang": "ts"}])
    assert calls == [["tsc", "--version"]]


def test_check_ts_sandbox_exits_when_tsc_fails(monkeypatch):
    monkeypatch.setattr(
        llm_bench,
        "run_cmd",
        lambda cmd, cwd: llm_bench.CmdResult(1, "Error: Cannot find module '@typescript/native'", False),
    )
    with pytest.raises(SystemExit, match=r"(?s)tsc doesn't run inside the sandbox.*Cannot find module"):
        llm_bench.check_ts_sandbox([{"lang": "ts"}])


def test_check_ts_sandbox_skips_without_ts_tasks(monkeypatch):
    monkeypatch.setattr(llm_bench, "run_cmd", lambda cmd, cwd: pytest.fail("must not run the sandbox"))
    llm_bench.check_ts_sandbox([{"lang": "python"}])


def fake_gcc_target(monkeypatch, answer):
    """Every tool exists; `gcc -dumpmachine` answers `answer` (a string, or an exception to raise)."""
    monkeypatch.setattr(llm_bench.shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(stdout=answer)

    monkeypatch.setattr(llm_bench.subprocess, "run", run)
    return calls


def test_check_toolchains_accepts_an_x86_64_gcc(monkeypatch):
    calls = fake_gcc_target(monkeypatch, "x86_64-redhat-linux\n")
    llm_bench.check_toolchains([{"lang": "asm"}])
    assert calls == [["/usr/bin/gcc", "-dumpmachine"]]


def make_tool(path, target=None):
    """An executable at `path`, or a symlink at `path` to a new executable at `target`."""
    real = target or path
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_text("#!/bin/sh\n")
    real.chmod(0o755)
    if target:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)


def fake_sandbox_dirs(monkeypatch, tmp_path):
    """tmp_path/usr stands in for the directories the sandbox mounts, tmp_path/usr/bin for its PATH."""
    monkeypatch.setattr(llm_bench, "SANDBOX_SYSTEM_DIRS", (str(tmp_path / "usr"),))
    monkeypatch.setattr(llm_bench, "sandbox_path_dirs", lambda: [str(tmp_path / "usr/bin")])
    return tmp_path / "usr/bin"


def test_sandbox_tool_rejects_links_out_of_the_mounts(monkeypatch, tmp_path):
    """A tool on the sandbox's PATH that links outside the mounted directories (a /usr/bin/go linked into /opt) would
    be a dangling link inside the sandbox; links within them are fine."""
    bin_dir = fake_sandbox_dirs(monkeypatch, tmp_path)
    make_tool(bin_dir / "go", tmp_path / "opt/go/bin/go")
    make_tool(bin_dir / "gcc", tmp_path / "usr/libexec/gcc-15")
    make_tool(bin_dir / "nm")
    assert llm_bench.sandbox_tool("gcc") == (str(bin_dir / "gcc"), "")
    assert llm_bench.sandbox_tool("nm") == (str(bin_dir / "nm"), "")
    assert llm_bench.sandbox_tool("rustfmt") == (None, "")
    path, note = llm_bench.sandbox_tool("go")
    assert path is None
    assert note == f"{bin_dir / 'go'} resolves to {tmp_path / 'opt/go/bin/go'}, which the sandbox doesn't mount"


def test_check_toolchains_explains_tools_linked_out_of_the_mounts(monkeypatch, tmp_path):
    bin_dir = fake_sandbox_dirs(monkeypatch, tmp_path)
    make_tool(bin_dir / "go", tmp_path / "opt/go/bin/go")
    make_tool(bin_dir / "timeout")
    with pytest.raises(SystemExit, match=r"missing toolchains on PATH: go\ngo: .* resolves to .*opt/go/bin/go, which"):
        llm_bench.check_toolchains([{"lang": "go"}])


def test_check_asm_target_asks_the_sandbox_gcc(monkeypatch, tmp_path):
    """The target check asks the gcc that builds the solutions, not a different one earlier on the host PATH."""
    bin_dir = fake_sandbox_dirs(monkeypatch, tmp_path)
    make_tool(bin_dir / "gcc")
    make_tool(tmp_path / "home/bin/gcc")
    monkeypatch.setenv("PATH", f"{tmp_path / 'home/bin'}{os.pathsep}{bin_dir}")
    calls = []
    monkeypatch.setattr(
        llm_bench.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(stdout="x86_64-linux-gnu\n")
    )
    llm_bench.check_asm_target({"asm"})
    assert calls == [[str(bin_dir / "gcc"), "-dumpmachine"]]


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ("aarch64-linux-gnu\n", "gcc targets aarch64-linux-gnu, not x86-64"),
        ("x86_64-linux-gnux32\n", "gcc targets x86_64-linux-gnux32, not x86-64"),
        ("\n", r"gcc targets \(nothing\), not x86-64"),
        (llm_bench.subprocess.CalledProcessError(1, ["gcc"]), "cannot ask gcc for its target"),
        (llm_bench.subprocess.TimeoutExpired(["gcc"], 10), "cannot ask gcc for its target"),
        (FileNotFoundError("gcc"), "cannot ask gcc for its target"),
    ],
)
def test_check_toolchains_rejects_other_gcc_targets(monkeypatch, answer, message):
    """Outside x86-64 the run stops with the --task flags that skip the assembly tasks: every other language."""
    fake_gcc_target(monkeypatch, answer)
    with pytest.raises(SystemExit) as exc:
        llm_bench.check_toolchains([{"lang": "python"}, {"lang": "asm"}])
    text = str(exc.value)
    assert re.search(message, text)
    others = [spec["prefix"] for lang, spec in llm_bench.LANGS.items() if lang != "asm"]
    assert text.endswith("skip them with " + " ".join(f"--task '{p}_*'" for p in others))
    assert "'asm_*'" not in text


def test_check_toolchains_asks_gcc_only_for_asm_tasks(monkeypatch):
    fake_gcc_target(monkeypatch, AssertionError("must not run gcc"))
    llm_bench.check_toolchains([{"lang": "c"}, {"lang": "bash"}])


def test_check_toolchains_reports_a_missing_nm(monkeypatch):
    monkeypatch.setattr(llm_bench.shutil, "which", lambda name, path=None: None if name == "nm" else f"/usr/bin/{name}")
    with pytest.raises(SystemExit, match=r"missing toolchains on PATH: nm\n"):
        llm_bench.check_toolchains([{"lang": "asm"}])


def fake_go_version(monkeypatch, answer):
    """Every tool exists; `go env GOVERSION` answers `answer` (a string, or an exception to raise)."""
    monkeypatch.setattr(llm_bench.shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw.get("env", {}).get("GOTOOLCHAIN")))
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(stdout=answer)

    monkeypatch.setattr(llm_bench.subprocess, "run", run)
    return calls


@pytest.mark.parametrize(
    "answer", ["go1.23.0\n", "go1.23\n", "go1.27.4-X:nodwarf5\n", "devel go1.28-abcdef Mon Jan 1 00:00:00 2027 +0000\n"]
)
def test_check_toolchains_accepts_go_from_the_minimum_version(monkeypatch, answer):
    """The version check asks the sandbox's go with GOTOOLCHAIN=local, as the sandbox runs it, so it never
    downloads a toolchain."""
    calls = fake_go_version(monkeypatch, answer)
    llm_bench.check_toolchains([{"lang": "go"}])
    assert calls == [(["/usr/bin/go", "env", "GOVERSION"], "local")]


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ("go1.22.12\n", r"/usr/bin/go is go1\.22\.12, older than Go 1\.23"),
        ("\n", "cannot ask go for its version: unrecognized version ''"),
        (llm_bench.subprocess.CalledProcessError(1, ["go"]), "cannot ask go for its version"),
        (llm_bench.subprocess.TimeoutExpired(["go"], 10), "cannot ask go for its version"),
        (FileNotFoundError("go"), "cannot ask go for its version"),
    ],
)
def test_check_toolchains_rejects_old_go(monkeypatch, answer, message):
    """With an older go every Go attempt would fail (its vet has no stdversion check), so the run stops with the
    --task flags that skip the Go tasks."""
    fake_go_version(monkeypatch, answer)
    with pytest.raises(SystemExit) as exc:
        llm_bench.check_toolchains([{"lang": "python"}, {"lang": "go"}])
    text = str(exc.value)
    assert re.search(message, text)
    assert "the Go tasks need Go 1.23 or later" in text
    others = [spec["prefix"] for lang, spec in llm_bench.LANGS.items() if lang != "go"]
    assert text.endswith("skip them with " + " ".join(f"--task '{p}_*'" for p in others))


def test_check_toolchains_asks_go_only_for_go_tasks(monkeypatch):
    fake_go_version(monkeypatch, AssertionError("must not run go"))
    llm_bench.check_toolchains([{"lang": "c"}, {"lang": "bash"}])


def test_go_vet_checks_the_standard_library_version():
    """go test runs the same vet checks with every supported go, including stdversion, which rejects
    standard-library APIs newer than go.mod's version; the default set has it only from Go 1.27."""
    cmd = llm_bench.LANGS["go"]["cmds"][-1]
    assert cmd[:2] == ["go", "test"]
    vet = [arg.removeprefix("-vet=") for arg in cmd if arg.startswith("-vet=")]
    assert len(vet) == 1
    assert "stdversion" in vet[0].split(",")
    assert llm_bench.GO_MIN >= (1, 23)  # the first go whose vet has stdversion


def test_needed_tools_include_timeout():
    """echoing_script runs every language's test command under timeout."""
    assert "timeout" in llm_bench.needed_tools({"python"})
    assert llm_bench.needed_tools(set()) == set()
