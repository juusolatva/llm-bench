#!/usr/bin/env python3
"""Benchmark LLMs served over an OpenAI-compatible API on Python, C, C++, Rust, Go, TypeScript, x86-64 assembly,
Bash and terminal tasks.

Works with any server exposing /v1/models and /v1/chat/completions (Ollama, LM Studio,
llama.cpp server, vLLM, ...). Generated code is built and run against a hidden test harness per task.
Tasks are loaded from tasks/<lang>/<task>/ next to this script (see load_tasks).
Output: results_<endpoint>.csv (one row per trial: one model on one task) and
runs/<endpoint>/<model>/<task>/<config>/repeat_<r>/attempt_<n>/ (response.md = raw model reply,
reasoning.md = reasoning returned beside it, log.txt = build/test output).
Requires Linux, bubblewrap, a user systemd manager with cgroup v2 limits, and
toolchains on PATH: python3, gcc, g++, rustc, go, node + tsc, bash (+ coreutils/findutils; GNU diffutils, grep, sed
and gawk for terminal tasks; binutils nm and an x86-64 gcc for assembly tasks).
Run with --help for usage.
"""

import argparse
import bisect
import contextlib
import csv
import email.utils
import hashlib
import http.client
import io
import ipaddress
import json
import math
import os
import random
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import NamedTuple

# --- CONFIGURATION ---
# Part of every row's config hash: bump it whenever a change can change results (prompting, feedback,
# code extraction, build/test handling), so rows from different versions are never mixed.
BENCH_VERSION = "0.9.0"
# Defaults for the command-line options (see --help).
DEFAULT_TIMEOUT_S = 1800  # per request: ~max tokens / slowest model's tok/s (at long context) + load time
# The largest that fits a 32k context: with DEFAULT_ATTEMPTS, context_needed() is 32768 (a ~9k-token worst-case prompt
# with feedback + max tokens).
DEFAULT_MAX_TOKENS = 23768
DEFAULT_ATTEMPTS = 3  # 1 = no feedback; N = initial attempt + N-1 attempts with build/test feedback
MAX_MODEL_ERRORS = 3  # skip the rest of a model after this many request errors in a row
SERVER_RETRY_DELAYS_S = (10, 30, 60)  # waits before retrying while the server is unreachable, then give up
# Waits before resending a request refused with HTTP 429 (rate limited) that has no Retry-After header, then
# give up. They span more than a minute, the usual window of per-minute limits.
RATE_LIMIT_RETRY_DELAYS_S = (5, 15, 30, 60, 120)
MAX_RETRY_AFTER_S = 300  # a longer Retry-After means a spent quota, not a burst: the request fails without waiting
BEFORE_MODEL_TIMEOUT_S = 300  # --before-model command (e.g. unloading the previous model)
BEFORE_MODEL_OUTPUT_BYTES = 2000  # end of a failed --before-model command's output shown in the log
BEFORE_MODEL_OUTPUT_GRACE_S = 1  # read the rest of its output for at most this long after it exits
# Context check: a trial needs roughly BASE + (attempts - 1) * PER_RETRY + max tokens of context
# (system + task prompt; each retry adds the previous reply and the clipped build/test output).
# PER_RETRY is a typical retry, not the worst case: a failing reply that isn't cut off can be up to max tokens
# long (minus its stripped reasoning), so long failing replies can still overflow a context that passed.
CONTEXT_BASE_TOKENS = 1000
CONTEXT_PER_RETRY_TOKENS = 4000
CONTEXT_CALIBRATION_WORDS = 2000  # filler words used to measure the tokenizer's tokens per word
# Plausible tokens per filler word (common English words): outside this range the server's counts are wrong,
# and the lower bound also caps the size of the filler prompt built from them.
CONTEXT_TOKENS_PER_WORD = (0.5, 10)
CONTEXT_TOLERANCE = 0.95  # reported prompt tokens below this share of the expected count = truncated
# The full-size prompt stays this share below the need, and leaves room for the probe's completion token, so a context
# that just holds the need isn't refused when the calibration (a different, shorter random sample of filler words)
# underestimates the tokens per word. Well inside CONTEXT_TOLERANCE, so truncation is still told apart.
CONTEXT_CHECK_MARGIN = 0.02
FEEDBACK_CHARS = 6000  # max characters of failing build/test output sent back to the model
MAX_QUOTED_CHARS = 200  # longest part of a solution line that quote_source adds to the output
CMD_TIMEOUT_S = 60
# The test command gets a signal (SIGABRT, or its language's "soft_signal") this long before CMD_TIMEOUT_S (see
# echoing_script), so a program that hangs can still say where it was: a Python traceback (PYTHONFAULTHANDLER), a
# sanitizer stack (ASAN_OPTIONS) or a Go goroutine dump. It gets 2 s more to exit before SIGKILL.
SOFT_LIMIT_MARGIN_S = 5
SOFT_LIMIT_NOTE = "[stopped: still running {margin} s before the {limit} s time limit for building and testing]"
SANDBOX_MEMORY_BYTES = 2 * 1024**3
KILLED_NOTE = (
    "[the sandbox was killed before this command finished, most likely because it used more than the "
    f"{SANDBOX_MEMORY_BYTES // 1024**3} GiB memory limit: look for a loop or data that grows without bound]"
)
SANDBOX_TASKS = 128
SANDBOX_TMP_BYTES = 512 * 1024**2
SANDBOX_FILE_BYTES = 64 * 1024**2
MAX_OUTPUT_BYTES = 1024**2
MAX_RESPONSE_BYTES = 8 * 1024**2  # API reply body cap, enforced before JSON parsing; also per streamed event
# Cap on a streamed reply's bytes in total. Each token comes in an event of a few hundred bytes, so a stream is many
# times longer than the same reply in one body; only the text is kept, so this bounds the work, not memory.
MAX_STREAM_BYTES = 64 * 1024**2
# Longest model ID and finish reason accepted from a server: far longer than real ones, far below the CSV reader's
# 128 KiB field limit (csv.field_size_limit), so a results file stays readable.
MAX_MODEL_ID_CHARS = 1000
MAX_FINISH_REASON_CHARS = 100
# Largest token count accepted from a server, per reply: larger ones are treated as not reported, so sums and
# means stay within float range.
MAX_TOKEN_COUNT = 10**9
MAX_ROW_TOKEN_COUNT = 10**15  # per results row (all attempts); larger counts in a results file are read as unknown
MAX_CONTENT_CHARS = 1024**2  # completion text cap, enforced before anything is written under runs/
# Only the resolved Rust toolchain is exposed, never ~/.cargo or all of ~/.rustup.
RUST_SYSROOT = None
# Likewise only the resolved Node binary and TypeScript package (set by check_toolchains for TypeScript tasks),
# never the rest of a Node installation (global packages) or the home directory around it.
NODE_BIN = None
TS_PACKAGE = None
NODE_MIN = (22, 0)  # oldest supported Node (major, minor)
TS_MIN = (5, 5)  # oldest TypeScript that accepts "target": "es2023"
TS_MAX_MAJOR = 6  # TypeScript 7 runs a native compiler from separate platform packages the sandbox doesn't mount
# The Go tasks' language version, go.mod's go line, which also sets the standard-library API level. The Go prompts
# state it. go_kv_http's ServeMux patterns ("PUT /kv/{key}") need at least 1.22.
GO_VERSION = "1.22"
# The vet checks `go test` runs on Go tasks: Go 1.27's default set, which added stdversion. stdversion rejects
# standard-library APIs newer than GO_VERSION, which the compiler accepts; without it, a solution that uses one
# (slices.Sorted, sync.WaitGroup.Go) would pass with Go 1.23 to 1.26 and fail with 1.27.
GO_VET = "atomic,bools,buildtag,directive,errorsas,ifaceassert,nilfunc,printf,slog,stdversion,stringintconv,tests"
GO_MIN = (1, 23)  # the oldest go supported: its vet has stdversion (the sandbox sets GOTOOLCHAIN=local)
BASH = "/bin/bash"
LD_SO_CACHE = "/etc/ld.so.cache"
GO_CACHE_MOUNT = "/opt/go-cache"  # where sandboxes see the Go build cache
# Host directory with a pre-built Go build cache (race-instrumented standard library), shown to each sandbox
# through a throwaway overlay so attempts can't change it for each other. None: every sandbox starts empty.
GO_CACHE = None
GO_CACHE_WARM_TIMEOUT_S = 900  # warming compiles the whole standard library once, with -race

SYSTEM = (
    "You are an expert programmer. Reply with exactly one fenced code block containing the complete "
    "contents of the requested file. Do not include tests, example usage, or a main function."
)

SAN = ["-fsanitize=address,undefined", "-fno-sanitize-recover=all"]
# The line a harness prints after its last check. A run passes only if the last command exits with status 0 and
# printed it, so a solution that ends the process early with status 0 (sys.exit(0) at import, exit(0) in C)
# fails instead of skipping the remaining checks.
HARNESS_FINAL_LINE = "harness: all checks passed"
SH_HARNESS = "test.sh"  # the harness file of the Bash and terminal tasks
# Per language: task name prefix, solution file, harness file, code block language tags (preferred by
# extract_code), extra files, build/test commands, other tools the tasks rely on ("tools", checked by
# check_toolchains like the commands), and "final_line": text the last command must print after its
# last check (see finished()). Go harnesses print HARNESS_FINAL_LINE from TestMain, and `go test` runs in local
# directory mode (no package argument) because package mode hides a passing test binary's output. A Rust harness
# is its own crate that uses the solution's public API, and libtest's summary line is its final line.
# TypeScript compiles solution and harness with a fixed tsconfig.json (strict, ES2023 + DOM libraries, no @types)
# and runs the output on Node; "strip_ansi" removes the color codes of tsc's "pretty" output, which also shows
# the failing source line. "quote_lines" is a pattern for the solution's line numbers in the output of tools that
# don't show the source line themselves (see quote_source).
TS_CONFIG = """\
{
  "compilerOptions": {
    "strict": true,
    "target": "es2023",
    "lib": ["es2023", "dom"],
    "module": "nodenext",
    "types": [],
    "outDir": "out",
    "pretty": true
  },
  "files": ["solution.ts", "test.ts"]
}
"""
# Assembly tasks: solution.s must not switch to another instruction set with .arch (it would override -march=generic64
# and make results depend on the CPU), must reference no outside symbol (no libc) and must export exactly one global
# symbol. The .arch check reads the source the way gas does on x86-64: it skips "#" comments, "/" comments at the
# start of a statement, /* */ comments (also over several lines), strings and character constants ('c, 'c'), and finds
# the directive in any case at the start of a statement (after labels, also quoted ones like "x":, or a ";"). It
# catches ordinary use, not a directive name built by macro expansion (.irp, \()). The harness's reference to the task
# function pins that symbol's name at link time, so a solution can't replace libc, ASan or harness functions (a global
# `exit` would make a failing harness exit 0). Runs inside the sandbox with LC_ALL=C, as a separate build step so its
# message reaches the model as build feedback. Arguments: solution.s solution.o.
# After the checks it replaces solution.o with the same code plus line numbers (-g) and a type and size for the
# function, which ASan needs to name the solution line in a crash report. The "# 1" line names the file for the debug
# information. If that doesn't assemble (e.g. a function outside .text, whose size can't be computed there), the first
# solution.o stays, so this never decides whether a solution builds.
ASM_ARCH_FLAG = "-Wa,-march=generic64+ibt"
ASM_SOLUTION_CHECK = (
    """\
set -u
arch=$(awk '
BEGIN { quote = sprintf("%c", 39); block = 0 }
{
    out = ""; n = length($0); i = 1; first = 1
    while (i <= n) {
        c = substr($0, i, 1)
        if (block) {
            if (c == "*" && substr($0, i + 1, 1) == "/") { block = 0; i++; out = out " " }
        } else if (c == "/" && substr($0, i + 1, 1) == "*") {
            block = 1; i++
        } else if (c == "#" || (c == "/" && first)) {
            break
        } else if (c == "\\"") {
            for (i++; i <= n && substr($0, i, 1) != "\\""; i++) if (substr($0, i, 1) == "\\\\") i++
            out = out "\\"\\""; first = 0
        } else if (c == quote) {
            i += substr($0, i + 1, 1) == "\\\\" ? 2 : 1
            if (substr($0, i + 1, 1) == quote) i++
            out = out "0"; first = 0
        } else {
            out = out c
            if (c == ";") first = 1
            else if (c != " " && c != "\\t") first = 0
        }
        i++
    }
    count = split(out, statements, ";")
    for (k = 1; k <= count; k++) {
        s = statements[k]
        while (match(s, /^[ \\t]*([A-Za-z0-9_.$]+|"")[ \\t]*:/)) s = substr(s, RLENGTH + 1)
        if (tolower(s) ~ /^[ \\t]*[.]arch([ \\t]|$)/) { print "line " NR ":" $0; break }
    }
}
' "$1")
if [ -n "$arch" ]; then
    printf 'solution.s must not change the instruction set with .arch (only baseline x86-64 is allowed):\\n%s\\n' "$arch"
    exit 1
fi
undefined=$(nm -u "$2") || exit 1
if [ -n "$undefined" ]; then
    printf 'solution.s must not reference symbols defined outside it (no libc or other external functions).\\n'
    printf 'Undefined symbols:\\n%s\\n' "$undefined"
    exit 1
fi
globals=$(nm -g --defined-only --format=just-symbols "$2") || exit 1
count=$(printf '%s\\n' "$globals" | grep -c '^.')
if [ "$count" -ne 1 ]; then
    printf 'solution.s must export exactly one global symbol, the requested function; it exports %s:\\n%s\\n' \\
        "$count" "${globals:-(none)}"
    exit 1
fi
if [[ $globals =~ ^[A-Za-z0-9_.]+$ ]] && {
    printf '# 1 "solution.s"\\n'
    cat "$1"
    printf '\\n.text\\n.type %s,@function\\n.size %s,.-%s\\n' "$globals" "$globals" "$globals"
} | gcc -c -g """
    + ASM_ARCH_FLAG
    + """ -x assembler - -o debug.o 2> /dev/null; then
    mv debug.o "$2"
fi
exit 0
"""
)
LANGS = {
    "python": {
        "prefix": "py",
        "sol": "solution.py",
        "test": "test_solution.py",
        "tags": ("python", "py", "python3"),
        "cmds": [["python3", "test_solution.py"]],
        "final_line": HARNESS_FINAL_LINE,
        # Fedora's abrt hook prints this on every uncaught exception, because the sandbox hides /etc: noise.
        "drop_lines": r"(?m)^Can't open '/etc/abrt/plugins/python3\.conf': No such file or directory\n",
    },
    "c": {
        "prefix": "c",
        "sol": "solution.c",
        "test": "test.c",
        "tags": ("c", "h"),
        "cmds": [["gcc", "-std=gnu17", "-O1", "-g", "-Wall", *SAN, "solution.c", "test.c", "-o", "t", "-lm"], ["./t"]],
        "final_line": HARNESS_FINAL_LINE,
    },
    "cpp": {
        "prefix": "cpp",
        "sol": "solution.hpp",
        "test": "test.cpp",
        "tags": ("cpp", "c++", "cxx", "cc", "hpp", "h++"),
        "cmds": [["g++", "-std=c++17", "-O1", "-g", "-Wall", *SAN, "-pthread", "test.cpp", "-o", "t"], ["./t"]],
        "final_line": HARNESS_FINAL_LINE,
    },
    "rust": {
        "prefix": "rust",
        "sol": "lib.rs",
        "test": "test.rs",
        "tags": ("rust", "rs"),
        "cmds": [
            [
                "rustc",
                "--edition",
                "2021",
                "--crate-type",
                "rlib",
                "--crate-name",
                "solution",
                "-O",
                "-C",
                "overflow-checks=on",
                "-o",
                "libsolution.rlib",
                "lib.rs",
            ],
            [
                "rustc",
                "--edition",
                "2021",
                "--test",
                "-O",
                "-C",
                "overflow-checks=on",
                "--extern",
                "solution=libsolution.rlib",
                "-o",
                "t",
                "test.rs",
            ],
            ["./t", "--test-threads=1"],  # so a hang's output names the running test
        ],
        "final_line": "test result: ok.",
    },
    "go": {
        "prefix": "go",
        "sol": "solution.go",
        "test": "solution_test.go",
        "tags": ("go", "golang"),
        "extra": {"go.mod": f"module solution\n\ngo {GO_VERSION}\n"},
        # -timeout: a hang or deadlock fails with Go's own timeout panic, which names the running test and dumps
        # the goroutines (the blocked solution line), well before the sandbox's 60 s limit kills it silently.
        # -vet: the same checks with every supported go (see GO_VET).
        "cmds": [["go", "test", "-race", "-count=1", "-timeout=40s", f"-vet={GO_VET}"]],
        # The go command ignores SIGQUIT and leaves it to the test binary, which dumps its goroutines; on SIGABRT
        # both would dump theirs at once (see echoing_script).
        "soft_signal": "QUIT",
        "final_line": HARNESS_FINAL_LINE,
    },
    "ts": {
        "prefix": "ts",
        "sol": "solution.ts",
        "test": "test.ts",
        "tags": ("typescript", "ts"),
        "extra": {"package.json": '{"type": "module"}\n', "tsconfig.json": TS_CONFIG},
        "cmds": [["tsc", "--project", "tsconfig.json"], ["node", "out/test.js"]],
        "final_line": HARNESS_FINAL_LINE,
        "strip_ansi": True,
    },
    # x86-64 assembly (GNU as) called from a C harness. -march=generic64+ibt allows baseline x86-64 (up to SSE2)
    # plus endbr64, so results don't depend on the host CPU. -no-pie accepts absolute symbol references, and
    # -z noexecstack makes a .note.GNU-stack section unnecessary.
    "asm": {
        "prefix": "asm",
        "sol": "solution.s",
        "test": "test.c",
        "tags": ("asm", "assembly", "gas", "s", "x86asm", "x86", "x86_64", "x86-64", "gnu-as"),
        "extra": {"check_solution.sh": ASM_SOLUTION_CHECK},
        "cmds": [
            ["gcc", "-c", ASM_ARCH_FLAG, "solution.s", "-o", "solution.o"],
            ["bash", "check_solution.sh", "solution.s", "solution.o"],
            [
                "gcc",
                "-std=gnu17",
                "-O1",
                "-g",
                "-Wall",
                *SAN,
                "-no-pie",
                "-Wl,-z,noexecstack",
                "solution.o",
                "test.c",
                "-o",
                "t",
            ],
            ["./t"],
        ],
        "final_line": HARNESS_FINAL_LINE,
        "tools": ("nm", "grep", "awk"),
        "quote_lines": r"\bsolution\.s:(\d+)",
    },
    "bash": {
        "prefix": "bash",
        "sol": "solution.sh",
        "test": SH_HARNESS,
        "tags": ("bash", "sh", "shell"),
        "cmds": [["bash", SH_HARNESS]],
        "final_line": HARNESS_FINAL_LINE,
        # used by the harnesses and reference solutions
        "tools": ("awk", "grep", "find", "sort", "touch", "diff", "cmp"),
    },
    # Terminal tasks: commands with everyday tools (grep, sed, awk, find, sort, ...) run in a prepared directory.
    "term": {
        "prefix": "term",
        "sol": "solution.sh",
        "test": SH_HARNESS,
        "tags": ("bash", "sh", "shell"),
        "cmds": [["bash", SH_HARNESS]],
        "final_line": HARNESS_FINAL_LINE,
        "tools": ("gawk", "grep", "sed", "find", "xargs", "sort", "comm", "diff", "cmp", "stat"),
    },
}

# --------------------------------------------------------------------------------------------
# Tasks
# --------------------------------------------------------------------------------------------
# A task is a directory tasks/<lang>/<task>/ containing prompt.md (sent to the model verbatim, surrounding
# whitespace trimmed) and the hidden test harness named LANGS[lang]["test"]. Other files are ignored.
# The task name is "<prefix>_<task>": tasks/python/parse_duration is py_parse_duration.

DEFAULT_TASKS_DIR = Path(__file__).resolve().parent / "tasks"
TASK_DIR_RE = re.compile(r"[a-z0-9][a-z0-9_]*")


def _visible_dirs(path):
    """The subdirectories of path that aren't hidden ("." or "_" prefix), sorted by name."""
    return sorted(p for p in path.iterdir() if p.is_dir() and p.name[0] not in "._")


def _check_lang_dirs(root):
    """Raise ValueError if root is missing or has a visible subdirectory that isn't a LANGS key."""
    if not root.is_dir():
        raise ValueError(f"task directory not found: {root}")
    for entry in _visible_dirs(root):
        if entry.name not in LANGS:
            raise ValueError(f"{entry}: unknown language directory (known: {', '.join(LANGS)})")


def _load_task(taskdir, lang, seen):
    """Read one task directory into a task dict and record its name in seen (name -> directory).
    Raises ValueError for a bad directory name, missing or empty files, or a duplicate task name."""
    spec = LANGS[lang]
    prompt_file, test_file = _task_files(taskdir, spec)
    name = f"{spec['prefix']}_{taskdir.name}"
    if name in seen:
        raise ValueError(f"duplicate task {name}: {seen[name]} and {taskdir}")
    seen[name] = taskdir
    prompt = prompt_file.read_text(encoding="utf-8").strip()
    if not prompt:
        raise ValueError(f"{prompt_file}: empty prompt")
    return {"name": name, "lang": lang, "prompt": prompt, "test": test_file.read_text(encoding="utf-8")}


def _task_files(taskdir, spec):
    """The prompt and harness files of a task directory of the language spec. Raises ValueError for a bad directory
    name or a missing file."""
    if not TASK_DIR_RE.fullmatch(taskdir.name):
        raise ValueError(f"{taskdir}: task directory names may contain only a-z, 0-9 and _")
    files = taskdir / "prompt.md", taskdir / spec["test"]
    missing = next((f for f in files if not f.is_file()), None)
    if missing:
        raise ValueError(f"{taskdir}: missing {missing.name}")
    return files


def load_tasks(roots):
    """Load the tasks under each root directory. Tasks are ordered by language (LANGS order), then by
    root, then by directory name. Raises ValueError for malformed layouts or duplicate task names."""
    tasks, seen = [], {}
    for root in map(Path, roots):
        _check_lang_dirs(root)
        for lang in LANGS:
            langdir = root / lang
            if langdir.is_dir():
                tasks.extend(_load_task(taskdir, lang, seen) for taskdir in _visible_dirs(langdir))
    order = list(LANGS)
    return sorted(tasks, key=lambda t: order.index(t["lang"]))  # stable: keeps root and name order


# --------------------------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------------------------

FIELDS = [
    "run_id",
    "endpoint",
    "tag",
    "model",
    "task",
    "lang",
    "repeat",
    "passed",
    "passed_on",
    "attempts",
    "prompt_tokens",
    "completion_tokens",
    "reasoning_tokens",
    "seconds",
    "usage_seconds",
    "prompt_seconds",
    "load_seconds",
    "pp_tok_per_s",
    "finish_reason",
    "fail_stage",
    "context",
    "params",
    "settings",
    "config",
]
RESERVED_PARAMS = {"model", "messages", "max_tokens", "stream", "stream_options", "n"}
THINK_CLOSE = "</think>"
THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
# Other reasoning tags some chat templates put into the content ([THINK]...[/THINK]), read as <think> tags. Each has
# the length of the tag it stands for, so replacing them keeps every position in the reply.
OTHER_THINK_TAGS = {"[THINK]": "<think>", "[/THINK]": "</think>"}
OTHER_THINK_RE = re.compile("|".join(re.escape(tag) for tag in OTHER_THINK_TAGS))
# Fenced code blocks are found by a left-to-right scan (_code_blocks), so a fence is never used twice. An
# opening fence is a run of 3+ backticks either at the start of a line with an optional info string (it
# starts with the language tag: "python", "python:solution.py", "c++ title=x") or mid-line directly followed
# by a (required) tag and the end of the line ("Here: ```python"). Possessive quantifiers (*+, ++) and the
# lookbehind keep matching linear on degenerate replies such as long runs of backticks or spaces. "(?<![^\n])"
# is the start of a line (like "^" with re.MULTILINE, without an anchor in only one alternative).
FENCE_OPEN_RE = re.compile(r"(?<![^\n])[ \t]*+(`{3,}+)[ \t]*+([\w+.-]*+)[^\n`]*+\n|(?<!`)(`{3,}+)([\w+.-]++)[ \t]*+\n")
# A closing fence: a run of 3+ backticks followed only by whitespace up to the end of the line.
FENCE_CLOSE_RE = re.compile(r"(?<!`)(`{3,}+)[ \t]*+$", re.MULTILINE)
FENCE_RUN_RE = re.compile(r"[ \t]*+(`++)")  # the backticks of an opening fence, from where FENCE_OPEN_RE matched
VL_RE = re.compile(r"(?<![a-z0-9])vl(?![a-z0-9])")
UNSAFE_NAME_RE = re.compile(r"[^\w.-]")
# Lines a stop at the soft time limit adds that say nothing about the solution: timeout's note on the core dump and
# the C stack (addresses in libpython) that Python 3.14's fault handler prints after the Python traceback.
SOFT_STOP_NOISE_RE = re.compile(
    r"timeout: the monitored command dumped core\n|^Current thread's C stack trace \(most recent call first\):\n"
    r"(?:  Binary file [^\n]*\n)*",
    re.MULTILINE,
)
# An error line of gcc or g++: "FILE:LINE:COLUMN: error: ...".
COMPILER_ERROR_RE = re.compile(r"^[^\n:]++:\d++:(?:\d++:)? (?:fatal )?error: ", re.MULTILINE)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")  # terminal color/style sequences (CSI)


def safe_name(name):
    """A single path component derived from a model, endpoint or tag name: unsafe characters become "_",
    and a leading dot too, so the result is never "", "." or ".." (or a hidden file)."""
    return re.sub(r"^\.", "_", UNSAFE_NAME_RE.sub("_", name)) or "_"


MODEL_DIR_BYTES = 200  # longest transcript directory name before "-2", "-3", ...: file systems allow 255 bytes


def model_dirs(models):
    """Transcript directory names for model IDs, so no model can delete or overwrite another model's transcripts,
    including models benchmarked in other runs. An ID that is already a safe name of at most MODEL_DIR_BYTES bytes
    keeps it; any other ID gets safe_name(ID), cut to fit, plus "~" and the first 16 hex digits of its SHA-256 ("a/b"
    becomes "a_b~<hash>"). The name doesn't depend on which other models are selected, and "~" never occurs in a safe
    name, so a hashed name never equals a plain one. Two IDs share a name only if their 64-bit hashes collide, which
    practically never happens; within one call the later one then gets "-2", "-3", ... appended."""
    names, taken = {}, set()
    for m in dict.fromkeys(models):
        name = safe_name(m)
        if name != m or len(name.encode()) > MODEL_DIR_BYTES:
            prefix = name.encode()[: MODEL_DIR_BYTES - 17].decode(errors="ignore")  # \w also matches non-ASCII
            name = f"{prefix}~{hashlib.sha256(m.encode()).hexdigest()[:16]}"
        candidate, k = name, 2
        while name in taken:
            name, k = f"{candidate}-{k}", k + 1
        names[m] = name
        taken.add(name)
    return names


PRINT_LOCK = threading.Lock()


def printable(text, keep="\n\t"):
    """text with each character that isn't printable (control characters such as terminal escape sequences,
    invisible or direction-changing ones, lone surrogates) shown as a Python escape (\\x1b, \\u202e), apart from
    those in keep. Server text (model IDs, error replies) goes through it before reaching the terminal."""
    if "".join(c for c in text if c not in keep).isprintable():
        return text
    return "".join(c if c.isprintable() or c in keep else repr(c)[1:-1] for c in text)


def log(msg, err=False):
    """Thread-safe line output (one write per line, so lines from different endpoints never interleave). Characters
    that aren't printable, apart from newlines and tabs, are escaped (printable)."""
    with PRINT_LOCK:
        f = sys.stderr if err else sys.stdout
        f.write(printable(msg) + "\n")
        f.flush()


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """Replaces urllib's redirect handler, which follows redirects: it reads the whole redirect body, without
    the MAX_RESPONSE_BYTES cap, and sends the Authorization header on to the new location, even on another
    host (and a redirected POST arrives as a GET without its body anyway). Declining here, before any of
    that, leaves every 3xx to urllib's default error handler, which raises it as an HTTPError."""

    def http_error_302(self, *_):  # (req, fp, code, msg, headers): decline every redirect
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


TIMED_OUT = "timed out"  # the message of the TimeoutError a socket raises for a wait that takes too long
HTTP_SEND_PIECE_BYTES = 64 * 1024  # DeadlineSocket.sendall checks the deadline before each piece


class DeadlineSocketIO(socket.SocketIO):
    """A socket reader that stops at a deadline: each read waits at most until then (and at most the socket's own
    timeout), so a server that keeps sending a little at a time can't stretch a request past its timeout, which
    the socket timeout alone limits only per wait."""

    def __init__(self, sock, deadline):
        super().__init__(sock, "rb")
        self._deadline, self._wait = deadline, sock.gettimeout()

    def readinto(self, b):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(TIMED_OUT)
        self._sock.settimeout(min(remaining, self._wait) if self._wait else remaining)
        return super().readinto(b)


class DeadlineSocket:
    """A connected socket whose binary reader (what http.client reads the status line, headers and body from) is a
    DeadlineSocketIO and whose sendall (the request) also stops at the deadline; everything else goes to the socket
    itself."""

    def __init__(self, sock, deadline):
        self._sock, self._deadline = sock, deadline

    def __getattr__(self, name):
        return getattr(self._sock, name)

    def sendall(self, data):
        """Send data in pieces, each wait bounded by the socket timeout and the deadline, so a server that accepts the
        request a little at a time can't stretch it past the deadline."""
        view, wait = memoryview(data).cast("B"), self._sock.gettimeout()
        try:
            while view:
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(TIMED_OUT)
                self._sock.settimeout(min(remaining, wait) if wait else remaining)
                sent = self._sock.send(view[:HTTP_SEND_PIECE_BYTES])
                if not sent:  # would otherwise spin until the deadline
                    raise OSError("connection closed while sending the request")
                view = view[sent:]
        finally:
            self._sock.settimeout(wait)

    def makefile(self, mode="r", buffering=None, **kwargs):
        if mode != "rb":
            return self._sock.makefile(mode, buffering, **kwargs)
        self._sock._io_refs += 1  # as socket.makefile does; the reader's close() releases it
        return io.BufferedReader(DeadlineSocketIO(self._sock, self._deadline), io.DEFAULT_BUFFER_SIZE)


def deadline_create_connection(address, deadline, timeout, source_address=None):
    """socket.create_connection, but trying the host's addresses only until the deadline: create_connection gives each
    address the whole timeout, so a name with several unreachable addresses could take a multiple of it. The
    connected socket gets the per-wait timeout."""
    host, port = address
    error = None
    for family, kind, proto, _, sockaddr in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(TIMED_OUT)
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(min(remaining, timeout))
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
        except OSError as e:
            sock.close()
            error = e
            continue
        sock.settimeout(timeout)
        return sock
    raise error or OSError(f"no addresses found for {host}")


class DeadlineConnection:
    """Mixin for http.client connections: the request's timeout is also one deadline from the start of the
    connection to the end of the response (status line, headers and body, also of an HTTP error). Connecting tries
    the host's addresses only until the deadline (deadline_create_connection); while a proxy's CONNECT reply and a
    TLS handshake are read (in many small waits), a timer shuts the socket down at the deadline; afterwards
    DeadlineSocket bounds sending the request and every read."""

    def connect(self):
        timeout = self.timeout if isinstance(self.timeout, int | float) else None
        if not timeout:
            super().connect()
            return
        deadline = time.monotonic() + timeout
        self._create_connection = lambda address, timeout, source: deadline_create_connection(
            address, deadline, timeout, source
        )
        expired = threading.Event()

        def expire():
            expired.set()
            with contextlib.suppress(OSError, AttributeError):  # no socket yet (None), or already closed
                self.sock.shutdown(socket.SHUT_RDWR)

        timer = threading.Timer(timeout, expire)
        timer.daemon = True
        timer.start()
        try:
            super().connect()
        except OSError:
            if expired.is_set():
                raise TimeoutError(TIMED_OUT) from None
            raise
        finally:
            timer.cancel()
        if expired.is_set():  # it fired just as the connection was made: the socket is shut down
            raise TimeoutError(TIMED_OUT)
        self.sock = DeadlineSocket(self.sock, deadline)


class DeadlineHTTPConnection(DeadlineConnection, http.client.HTTPConnection):
    pass


class DeadlineHTTPSConnection(DeadlineConnection, http.client.HTTPSConnection):
    pass


class DeadlineHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(DeadlineHTTPConnection, req)


class DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(DeadlineHTTPSConnection, req, context=self._context)


HTTP_HANDLERS = (NoRedirects, DeadlineHTTPHandler, DeadlineHTTPSHandler)
HTTP_OPENER = urllib.request.build_opener(*HTTP_HANDLERS)  # uses proxies from the environment (HTTP_PROXY, ...)
LOCAL_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), *HTTP_HANDLERS)  # no proxy
# Host name endings of the local network, whose servers a proxy usually can't reach.
LOCAL_DOMAINS = (".localhost", ".local", ".lan", ".internal", ".home.arpa")


# RFC 6598 shared address space: carrier-grade NAT, and the addresses of mesh VPNs (Tailscale, Headscale, NetBird),
# whose peers a proxy can't reach either. ipaddress counts it as neither private nor global.
SHARED_ADDRESS_SPACE = ipaddress.ip_network("100.64.0.0/10")


def is_local_host(host):
    """Whether host is this machine or on the local network: a loopback, private, link-local or shared
    (SHARED_ADDRESS_SPACE) address, localhost, a name without a dot (gpu-box) or one under LOCAL_DOMAINS.
    Requests to these skip proxies."""
    host = (host or "").lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return is_local_name(host)
    return is_local_address(ip)


def is_local_name(host):
    """is_local_host for a lowercase host name without a trailing dot."""
    return "." not in host or host == "localhost" or host.endswith(LOCAL_DOMAINS)


def is_local_address(ip):
    """is_local_host for an IP address; an IPv4-mapped IPv6 address counts as its IPv4 address."""
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_private or ip.is_link_local or ip in SHARED_ADDRESS_SPACE


HTTP_READ_PIECE_BYTES = 64 * 1024


def read_capped(r, limit):
    """Up to limit bytes of the response body r, read in pieces: http.client keeps each chunk of a chunked body as
    a separate bytes object until one read() returns, so a single read of 8 MiB sent in 1-byte chunks would hold
    millions of them (several hundred MiB) at once."""
    body = bytearray()
    while len(body) < limit and (piece := r.read(min(HTTP_READ_PIECE_BYTES, limit - len(body)))):
        body += piece
    return bytes(body)


def http_json(url, payload=None, timeout=60, api_key=None):
    """GET url (or POST payload as JSON) and return the decoded JSON reply. Raises ValueError if the reply
    exceeds MAX_RESPONSE_BYTES or isn't JSON, and http_open's errors."""
    with http_open(url, payload, timeout, api_key) as r:
        # Read one byte past the cap so oversized bodies are caught regardless of Content-Length.
        body = read_capped(r, MAX_RESPONSE_BYTES + 1)
    return decode_json(url, body)


def http_open(url, payload=None, timeout=60, api_key=None):
    """GET url (or POST payload as JSON) and return the open response once its headers have arrived. Raises
    TimeoutError if the reply isn't complete within timeout seconds of connecting (DeadlineConnection, also while
    the caller reads the body), and urllib/http.client errors on HTTP or connection failures
    (urllib.error.HTTPError for a redirect, which is never followed). Requests to local hosts (is_local_host) skip
    proxies set in the environment."""
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        opener = LOCAL_HTTP_OPENER if is_local_host(urllib.parse.urlsplit(url).hostname) else HTTP_OPENER
        return opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if not 300 <= e.code < 400:
            raise
        raise redirect_error(url, e) from None


def redirect_error(url, e):
    """The HTTPError to raise for the redirect e from url, which is never followed. It's raised without the server's
    body (often a short HTML page), which would replace the reason in chat()'s log, and a stalled one would hold it
    until the timeout."""
    e.close()
    location = e.headers.get("Location")
    if location:
        with contextlib.suppress(ValueError):  # malformed (e.g. "http://[bad"): report it as sent
            location = urllib.parse.urljoin(url, location)
    target = f"redirect to {location[:200]!r}" if location else "redirect"
    return urllib.error.HTTPError(
        url, e.code, f"{e.reason}; {target} not followed (use the final URL as the endpoint)", e.headers, None
    )


def decode_json(url, body):
    """The decoded JSON reply body from url. Raises ValueError if it exceeds MAX_RESPONSE_BYTES or isn't JSON."""
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError(f"response from {url} exceeds {MAX_RESPONSE_BYTES} bytes")
    try:
        return json.loads(body)
    except RecursionError:  # not a ValueError, so it would escape every caller's bad-response handling
        raise ValueError(f"response from {url} is nested too deeply") from None


def valid_label(value, max_chars):
    """Whether a value from the server (a model ID, a finish reason) is a printable string of 1 to max_chars
    characters: no control characters or lone surrogates (which can't be written as UTF-8)."""
    return isinstance(value, str) and 0 < len(value) <= max_chars and value.isprintable()


def list_models(name, base, api_key):
    """The model IDs the endpoint serves, in order and without duplicates, or [] (with a message) if they can't be
    listed. IDs that aren't printable strings of at most MAX_MODEL_ID_CHARS characters are left out (with a
    message): they would break transcript paths, the results file or the summary."""
    try:
        ids = [m["id"] for m in get_models(name, base, api_key)["data"]]
    except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError) as e:
        log(f"{name}: skipping, cannot list models at {base}/models: {e}", err=True)
        return []
    valid = [m for m in ids if valid_label(m, MAX_MODEL_ID_CHARS)]
    if len(valid) < len(ids):
        log(
            f"{name}: ignoring {len(ids) - len(valid)} model ID(s) that aren't printable strings of at most "
            f"{MAX_MODEL_ID_CHARS} characters",
            err=True,
        )
    return list(dict.fromkeys(valid))


def get_models(label, base, api_key):
    """The decoded reply to GET base/models (http_json), sent again after a wait (rate_limit_wait) while the server
    refuses it with HTTP 429, like a chat request. Raises http_json's errors, the last HTTP 429 included. It runs
    before the run starts, so nothing but Ctrl-C (KeyboardInterrupt) interrupts the waits."""
    for delay in (*RATE_LIMIT_RETRY_DELAYS_S, None):
        try:
            return http_json(f"{base}/models", timeout=10, api_key=api_key)
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            e.close()
            if not rate_limit_wait(label, threading.Event(), retry_after_seconds(e.headers), delay):
                raise
    raise AssertionError("unreachable")


def default_model_filter(model_id):
    """Skip embedding models and dedicated vision-language variants ("vl" as a separate name token)."""
    lower = model_id.lower()
    return "embed" not in lower and not VL_RE.search(lower)


def parse_endpoint(spec):
    """'[NAME=]URL' -> (name, base URL). A missing scheme becomes http://, a missing path /v1. The text before the
    first "=" is a NAME only if it has no ":" or "?" (so an "=" in a URL's query doesn't make one)."""
    name, sep, url = spec.partition("=")
    if not sep or re.search(r"[:?]", name):
        name, url = "", spec
    parts = endpoint_url_parts(spec, url)
    path = parts.path.rstrip("/") or "/v1"
    base = urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    if not name:
        name = parts.hostname if parts.port is None else f"{parts.hostname}_{parts.port}"
    return safe_name(name), base


def endpoint_url_parts(spec, url):
    """The parts (urlsplit) of the URL of the endpoint argument spec, http:// added without a scheme. Raises
    ValueError for a URL that isn't http(s) with a host and a valid port, or that holds credentials."""
    if "://" not in url:
        url = "http://" + url
    parts = urllib.parse.urlsplit(url)
    if not is_http_url(parts):
        raise ValueError(f"invalid endpoint {spec!r}: expected [NAME=]http(s)://HOST[:PORT][/PATH]")
    if parts.username is not None or parts.password is not None:  # the message leaves them out too
        raise ValueError(
            f"invalid endpoint for {parts.hostname}: credentials in the URL (USER:PASSWORD@) would appear in the log "
            "and the output files; give an API key with LLM_BENCH_API_KEY or --api-key instead"
        )
    return parts


def is_http_url(parts):
    """Whether URL parts (urlsplit) are an http(s) URL with a host and, if it has one, a valid port."""
    try:
        parts.port  # noqa: B018 -- raises ValueError for a port that isn't a number from 0 to 65535
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def _code_blocks(text):
    """Fenced blocks as (start, end, tag, code), in reply order. A block ends at the first closing fence after
    it: a run of at least as many backticks as its opening fence followed only by whitespace up to the end of
    the line, either on its own line or glued to the end of the code. A glued fence ends the block only if no
    closing fence on its own line comes before the next opening fence (as in CommonMark, where only a fence on
    its own line closes a block): otherwise it's a code line that ends in backticks. Scanning stops at an
    unclosed block. The closing fences are found in one pass and each is looked at a bounded number of times,
    so this stays linear in the reply length."""
    closes = _closing_fences(text)
    starts = [c[0] for c in closes]
    longest_after = [0] * (len(closes) + 1)  # longest closing fence at or after each index
    for i in range(len(closes) - 1, -1, -1):
        longest_after[i] = max(closes[i][2], longest_after[i + 1])
    blocks, pos = [], 0
    while opening := FENCE_OPEN_RE.search(text, pos):
        fence, tag = (opening.group(1), opening.group(2)) if opening.group(1) else (opening.group(3), opening.group(4))
        i = bisect.bisect_left(starts, opening.end())
        if longest_after[i] < len(fence):
            break
        code_end, end, _, _ = closes[_block_close(text, closes, i, len(fence))]
        blocks.append((opening.start(), end, tag, text[opening.end() : _code_end(text, opening.end(), code_end)]))
        pos = end
    return blocks


def _closing_fences(text):
    """The closing fences (FENCE_CLOSE_RE) as (start, end, length, on its own line), in reply order."""
    closes = []
    for m in FENCE_CLOSE_RE.finditer(text):
        own = not text[text.rfind("\n", 0, m.start()) + 1 : m.start()].strip()
        closes.append((m.start(), m.end(), len(m.group(1)), own))
    return closes


def _block_close(text, closes, i, fence):
    """The index of the closing fence that ends a block whose opening fence is fence backticks long, when closes[i] is
    the first closing fence after the opening one and one at least that long follows."""
    while closes[i][2] < fence:  # shorter fences inside the block are code
        i += 1
    return i if closes[i][3] else _own_line_close(text, closes, i, fence)


def _code_end(text, code_start, close_start):
    """Where a block's code ends: at its closing fence, or before the fence's line if the fence is on its own
    (possibly indented) line."""
    line_start = text.rfind("\n", 0, close_start) + 1
    if line_start >= code_start and not text[line_start:close_start].strip():
        return line_start
    return close_start


def _own_line_close(text, closes, i, fence):
    """For a block whose first closing fence closes[i] is glued to a code line: the index of the first closing fence
    on its own line, at least fence backticks long, that comes before the next opening fence (counting a bare fence
    line, which could open or close, as a close), or i if there is none."""
    after = FENCE_OPEN_RE.search(text, closes[i][1])
    limit = after.end() if after else len(text) + 1
    for j in range(i + 1, len(closes)):
        if closes[j][0] >= limit:
            break
        if closes[j][3] and closes[j][2] >= fence:
            return j
    return i


def _outside_code(blocks, positions):
    """The positions that aren't inside one of the blocks (from _code_blocks)."""
    starts = [b[0] for b in blocks]
    keep = []
    for pos in positions:
        i = bisect.bisect_right(starts, pos) - 1
        if i < 0 or pos >= blocks[i][1]:
            keep.append(pos)
    return keep


def _closes_open_fence(text, blocks, pos):
    """Whether the </think> at pos is inside a block (from _code_blocks) only because the reasoning before it left
    a fence open: the fence that closes that block, read without the text up to pos, closes a block that opens
    after pos with a fence at least as long as the block's own. A </think> in real code fails this: the fence
    closing its block then opens one instead, and a shorter fence inside the block is part of the code."""
    i = bisect.bisect_right([b[0] for b in blocks], pos) - 1
    if i < 0 or pos >= blocks[i][1]:
        return False
    after = pos + len(THINK_CLOSE)
    fence = len(FENCE_RUN_RE.match(text, blocks[i][0]).group(1))
    return any(
        after + b[1] == blocks[i][1] and len(FENCE_RUN_RE.match(text, after + b[0]).group(1)) >= fence
        for b in _code_blocks(text[after:])
    )


def _as_think_tags(text):
    """text with the OTHER_THINK_TAGS outside fenced code replaced by the <think> tags they stand for."""
    others = [m.start() for m in OTHER_THINK_RE.finditer(text)]
    if not others:
        return text
    chars = list(text)
    for pos in _outside_code(_code_blocks(text), others):
        tag = OTHER_THINK_RE.match(text, pos).group()
        chars[pos : pos + len(tag)] = OTHER_THINK_TAGS[tag]
    return "".join(chars)


def strip_think(text):
    """Remove reasoning and return the rest of the reply:
    - <think>...</think> blocks;
    - for servers that drop the opening tag, everything up to the last unpaired </think> that is followed
      by a code block (if the reply has no code block, up to the first one; if code blocks exist but none
      follows a </think>, nothing, so a tag mentioned after the answer can't erase it), also when the
      reasoning left a fence open that would otherwise pair with the answer's closing fence (_closes_open_fence);
    - a reply that starts with a <think> that never closes (reasoning cut off by max_tokens) becomes "".
    Tags inside fenced code blocks are part of the code, and an unpaired <think> later in the reply is text.
    [THINK] and [/THINK] outside code count as <think> and </think> (OTHER_THINK_TAGS).
    CRLF line endings become LF first (the fence patterns and the build tools, bash especially, expect LF)."""
    text = _without_think_pairs(_as_think_tags(text.replace("\r\n", "\n")))
    text = text[_answer_start(text) :]
    return "" if text.lstrip().startswith("<think>") else text


def _without_think_pairs(text):
    """text without its <think>...</think> pairs outside fenced code."""
    # Search only up to the last </think>: an unclosed <think> after it would make each match attempt scan
    # to the end of the reply (quadratic in replies full of <think>).
    last_close = text.rfind(THINK_CLOSE)
    pairs = list(THINK_RE.finditer(text, 0, last_close + len(THINK_CLOSE))) if last_close >= 0 else []
    outside = set(_outside_code(_code_blocks(text), [m.start() for m in pairs]))
    pieces, end = [], 0
    for m in pairs:
        if m.start() in outside:  # pairs inside code stay in place
            pieces.append(text[end : m.start()])
            end = m.end()
    return "".join(pieces) + text[end:]


def _answer_start(text):
    """Where the answer starts in a reply without <think> pairs: after the unpaired </think> that ends reasoning
    whose opening tag the server dropped (see strip_think), or 0."""
    blocks = _code_blocks(text)
    closes = _outside_code(blocks, [m.start() for m in re.finditer(THINK_CLOSE, text)])
    end = _close_in_open_fence(text, blocks, closes)
    if end is None:
        end = _reasoning_close(blocks, closes)
    return 0 if end is None else end + len(THINK_CLOSE)


def _reasoning_close(blocks, closes):
    """Of the </think> outside code (closes), the one that ends reasoning: the last one followed by a code block, or
    the first one in a reply without code blocks; None if there is none."""
    followed = [c for c in closes if blocks and blocks[-1][0] > c]
    if followed:
        return followed[-1]
    return closes[0] if closes and not blocks else None


def _close_in_open_fence(text, blocks, closes):
    """The position of the reply's last </think> if it's inside a block only because the reasoning before it left a
    fence open (_closes_open_fence), else None. closes are the </think> outside code."""
    last = text.rfind(THINK_CLOSE)
    if last < 0 or last in closes:
        return None
    return last if _closes_open_fence(text, blocks, last) else None


def extract_code(text, lang=None):
    """The solution in a reply. Candidates are the fenced blocks tagged with one of the language's tags (all
    blocks if none is tagged so). The last candidate wins, which is the fixed version when a reply quotes the
    original code first, unless it's less than a third as long as the longest one: then it's a usage example or
    a snippet after the full file, and the longest (the last of equally long ones) wins. A reply without a
    fenced block is taken as code, from after its opening fence if it has one that never closes (_unclosed_block).
    A tag can be a file name (```solution.c), whose extension counts, and a block loses the indentation of its
    opening fence (a fence indented inside a list), as in CommonMark."""
    text = strip_think(text)
    blocks = _code_blocks(text)
    tags = LANGS[lang]["tags"] if lang else ()
    if not blocks:
        return _unclosed_block(text, tags)
    tagged_codes = [(tag.lower(), _dedented(text, start, code)) for start, _, tag, code in blocks]
    candidates = [code for tag, code in tagged_codes if _tag_matches(tag, tags)] or [c for _, c in tagged_codes]
    longest = max(reversed(candidates), key=lambda code: len(code.strip()))
    last = candidates[-1]
    return last if 3 * len(last.strip()) >= len(longest.strip()) else longest


def _unclosed_block(text, tags):
    """The code of a reply without a complete fenced block: what follows the first opening fence that starts the reply
    or whose tag is one of tags (in CommonMark a block that never closes runs to the end), else all of text."""
    reply_start = len(text) - len(text.lstrip())
    for opening in FENCE_OPEN_RE.finditer(text):
        tag = (opening.group(2) or opening.group(4) or "").lower()
        if opening.start() <= reply_start or _tag_matches(tag, tags):
            return _dedented(text, opening.start(), text[opening.end() :])
    return text


def _tag_matches(tag, tags):
    """Whether a block's lowercase tag is one of tags, or a file name whose extension is."""
    return tag in tags or tag.rpartition(".")[2] in tags


def _dedented(text, start, code):
    """code (a block starting at start in text) without up to as many columns of leading whitespace on each line as
    its opening fence is indented, as in CommonMark (tab stops every 4 columns; a tab that reaches past them leaves
    the rest as spaces)."""
    fence = FENCE_RUN_RE.match(text, start)
    width = _indent_columns(text[start : fence.start(1)], len(text))[0]
    if not width:
        return code
    return "".join(_strip_columns(line, width) for line in code.splitlines(keepends=True))


def _indent_columns(indent, limit):
    """(column after the leading spaces and tabs of indent, their length), with columns counted up to limit."""
    column = length = 0
    for char in indent:
        if char not in " \t" or column >= limit:
            break
        column = column + 1 if char == " " else column + 4 - column % 4
        length += 1
    return column, length


def _strip_columns(line, width):
    """line without its leading spaces and tabs up to column width."""
    column, length = _indent_columns(line, width)
    return " " * max(0, column - width) + line[length:]


# This trusted launcher runs before bwrap, outside its hidden /sys. Verify that
# systemd actually applied aggregate limits; unsupported controllers must fail closed.
CGROUP_GUARD = """
import os, sys
from pathlib import Path
cgroup = [s.split("::", 1)[1] for s in Path("/proc/self/cgroup").read_text().splitlines() if s.startswith("0::")]
if not cgroup:
    raise SystemExit("sandbox cgroup limits can't be checked: no cgroup v2 entry in /proc/self/cgroup")
group = Path("/sys/fs/cgroup") / cgroup[0].lstrip("/")
def limit(name):
    try:
        return (group / name).read_text().split()
    except OSError as e:
        raise SystemExit(f"sandbox cgroup limits can't be checked: can't read {group / name} ({e.strerror}); is the "
                         f"{name.split('.')[0]} controller (and, for memory.swap.max, swap accounting) available to "
                         "systemd user services?") from None
memory, tasks, swap, cpu = limit("memory.max")[0], limit("pids.max")[0], limit("memory.swap.max")[0], limit("cpu.max")
problems = []
if memory == "max" or not 0 < int(memory) <= int(sys.argv[1]):
    problems.append(f"memory.max is {memory}")
if tasks == "max" or not 0 < int(tasks) <= int(sys.argv[2]):
    problems.append(f"pids.max is {tasks}")
if swap != "0":
    problems.append(f"memory.swap.max is {swap}")
if cpu[0] == "max" or int(cpu[0]) > 2 * int(cpu[1]):
    problems.append(f"cpu.max is {' '.join(cpu)}")
if problems:
    raise SystemExit("sandbox cgroup limits are not enforced: " + ", ".join(problems))
os.execv(sys.argv[3], sys.argv[3:])
"""


class CmdResult(NamedTuple):
    rc: int
    out: str
    timed_out: bool  # killed at the CMD_TIMEOUT_S time limit


TIME_LIMIT_MARKER = "[killed: exceeded the {limit} s time limit for building and testing]"
ACTIVE_UNITS = set()  # systemd units of running sandboxes, stopped on interrupt
ACTIVE_UNITS_LOCK = threading.Lock()
SANDBOXES_STOPPED = threading.Event()  # set on Ctrl-C: run_cmd starts no new sandbox
STOP_UNITS_TIMEOUT_S = 10  # how long stop_active_units keeps stopping units that are still starting


SYSTEMCTL_NOT_LOADED = 5  # systemctl's exit status for a unit that is already gone (--collect removes it on exit)


def stop_unit(unit, systemctl="systemctl"):
    """Stop a sandbox's transient systemd unit, which kills everything left in it. A stop that fails (other than
    for a unit that is already gone) or takes over 5 s is logged, not raised: the unit's RuntimeMaxSec still ends
    it."""
    try:
        done = subprocess.run(
            [systemctl, "--user", "stop", unit],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log(f"warning: could not stop sandbox unit {unit}: {e}", err=True)
        return
    if done.returncode not in (0, SYSTEMCTL_NOT_LOADED):
        detail = done.stderr.decode(errors="replace").strip()[:500]
        log(f"warning: could not stop sandbox unit {unit}: exit status {done.returncode}: {detail}", err=True)


def stop_active_units():
    """On Ctrl-C: let no new sandbox start, then stop the transient systemd units of the running ones until each
    run_cmd has seen its unit end. A unit whose systemd-run was just starting may not exist yet when the first stop
    reaches it ("not loaded"), so the stop repeats until the unit is gone or STOP_UNITS_TIMEOUT_S passes."""
    with ACTIVE_UNITS_LOCK:
        SANDBOXES_STOPPED.set()
    deadline = time.monotonic() + STOP_UNITS_TIMEOUT_S
    while True:
        with ACTIVE_UNITS_LOCK:
            units = list(ACTIVE_UNITS)
        if not units:
            return
        if time.monotonic() > deadline:
            log(f"warning: {len(units)} sandbox unit(s) still running; their time limit will end them", err=True)
            return
        for unit in units:
            stop_unit(unit)
        time.sleep(0.2)


# Host directories every sandbox sees read-only (bwrap_command), so the only places a system tool may live.
SANDBOX_SYSTEM_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/alternatives")


def sandbox_path_dirs():
    """The sandbox's PATH, apart from the Rust toolchain (/opt/rust/bin, mounted from RUST_SYSROOT) and Node with
    tsc (/opt/node/bin, from NODE_BIN and TS_PACKAGE): the host PATH entries under /usr, such as /usr/local/go/bin,
    then /usr/bin and /bin. Home, project and relative entries are left out because the sandbox doesn't expose
    them, and so are entries that only reach /usr through a symlink (the sandbox would see the link's own path, which
    it doesn't mount) and entries under /usr that resolve to a directory the sandbox doesn't mount. No duplicates."""
    system_path = [
        path
        for path in os.get_exec_path()
        if Path(path).is_absolute()
        and Path(path).is_relative_to("/usr")
        and any(Path(path).resolve().is_relative_to(d) for d in SANDBOX_SYSTEM_DIRS)
    ]
    return list(dict.fromkeys([*system_path, "/usr/bin", "/bin"]))


# bwrap options that isolate the sandbox: new namespaces (no network), no capabilities, an empty environment.
BWRAP_ISOLATION = (
    "--unshare-all",
    "--unshare-user",
    "--disable-userns",
    "--die-with-parent",
    "--new-session",
    "--cap-drop",
    "ALL",
    "--clearenv",
)


def bwrap_command(bwrap, cmd, cwd, go_cache_rw):
    """The bwrap command line (bwrap is its path) that runs cmd in an isolated sandbox, with a private copy of cwd as
    its working directory (see run_cmd)."""
    go_cache = go_cache_mount(go_cache_rw)
    return [
        bwrap,
        *BWRAP_ISOLATION,
        *system_mounts(),
        *toolchain_mounts(),
        *work_mounts(cwd),
        *go_cache,
        *(arg for key, value in sandbox_env(bool(go_cache)).items() for arg in ("--setenv", key, value)),
        # Copy inputs into private tmpfs. Generated files never reach parent reports,
        # including symlinks named response.md/log.txt or compiler-created artifacts.
        "--",
        BASH,
        "-ec",
        'cp -a /input/. /work/\nexec "$@"',
        "sandbox",
        *cmd,
    ]


def system_mounts():
    """Read-only mounts of the runtime and system toolchain files, not all of /etc, /home, /run or the host root."""
    mounts = []
    for path in SANDBOX_SYSTEM_DIRS:
        if Path(path).exists():
            mounts += ["--ro-bind", path, path]
    if Path(LD_SO_CACHE).is_file():
        mounts += ["--ro-bind", LD_SO_CACHE, LD_SO_CACHE]
    return mounts


def toolchain_mounts():
    """Read-only mounts of the toolchains outside the system directories that check_toolchains resolved: the Rust
    sysroot, and for Node and TypeScript the binary and the package only, with tsc next to node."""
    mounts = []
    if RUST_SYSROOT is not None:
        mounts += ["--ro-bind", str(RUST_SYSROOT), "/opt/rust"]
    if NODE_BIN is not None:
        mounts += ["--ro-bind", str(NODE_BIN), "/opt/node/bin/node"]
    if TS_PACKAGE is not None:
        mounts += [
            "--ro-bind",
            str(TS_PACKAGE),
            "/opt/typescript",
            "--symlink",
            "/opt/typescript/bin/tsc",
            "/opt/node/bin/tsc",
        ]
    return mounts


def work_mounts(cwd):
    """/proc, /dev, private tmpfs at /tmp and /work, and cwd read-only at /input; the sandbox starts in /work."""
    return [
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        str(SANDBOX_TMP_BYTES),
        "--tmpfs",
        "/tmp",
        "--size",
        str(SANDBOX_TMP_BYTES),
        "--tmpfs",
        "/work",
        "--ro-bind",
        str(Path(cwd).resolve()),
        "/input",
        "--chdir",
        "/work",
    ]


def go_cache_mount(go_cache_rw):
    """The Go build cache mount: go_cache_rw writable (for warming it), else GO_CACHE as an overlay whose writes go to
    a private tmpfs, else none."""
    if go_cache_rw is not None:
        return ["--bind", str(go_cache_rw), GO_CACHE_MOUNT]
    if GO_CACHE is not None:
        return ["--overlay-src", str(GO_CACHE), "--tmp-overlay", GO_CACHE_MOUNT]
    return []


def sandbox_env(go_cache_mounted):
    """The sandbox's environment variables."""
    return {
        "PATH": ":".join(["/opt/rust/bin", "/opt/node/bin", *sandbox_path_dirs()]),
        "HOME": "/tmp",
        "TMPDIR": "/tmp",
        "LC_ALL": "C",
        "GOCACHE": GO_CACHE_MOUNT if go_cache_mounted else "/tmp/go-cache",
        "GOPATH": "/tmp/go",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "GOTOOLCHAIN": "local",
        "GOMAXPROCS": "2",
        # A program stopped at the soft time limit (SIGABRT, see echoing_script) prints where it was.
        "PYTHONFAULTHANDLER": "1",
        "ASAN_OPTIONS": "handle_abort=1:dump_registers=0",
    }


def sandbox_command(systemd_run, unit, timeout, sandbox):
    """The command line that runs the sandbox command line (bwrap_command) inside the bounded systemd unit `unit`,
    which systemd ends after timeout seconds (see run_cmd). systemd_run is the path of systemd-run."""
    return [
        systemd_run,
        "--user",
        "--quiet",
        "--wait",
        "--pipe",
        "--collect",
        f"--unit={unit}",
        f"--property=MemoryMax={SANDBOX_MEMORY_BYTES}",
        "--property=MemorySwapMax=0",
        f"--property=TasksMax={SANDBOX_TASKS}",
        "--property=CPUQuota=200%",
        f"--property=RuntimeMaxSec={timeout}s",
        "--property=TimeoutStopSec=2s",
        "--property=KillMode=control-group",
        "--property=OOMPolicy=kill",
        "--property=NoNewPrivileges=yes",
        "--property=LimitCORE=0",
        f"--property=LimitFSIZE={SANDBOX_FILE_BYTES}",
        sys.executable,
        "-c",
        CGROUP_GUARD,
        str(SANDBOX_MEMORY_BYTES),
        str(SANDBOX_TASKS),
        *sandbox,
    ]


class OutputReader:
    """Reads a pipe to its end in a thread, keeping its first `keep` bytes and dropping the rest, so the writer never
    blocks on a full pipe and the parent never holds more than `keep` bytes. on_full, if given, is called once (in
    the reading thread) when the kept bytes reach `keep`."""

    def __init__(self, pipe, keep, on_full=None):
        self.pipe, self.fd, self.keep, self.data, self.error = pipe, pipe.fileno(), keep, bytearray(), None
        self.on_full = on_full
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        try:
            while chunk := os.read(self.fd, 65536):
                if len(self.data) < self.keep:
                    self.data += chunk[: self.keep - len(self.data)]
                    if len(self.data) == self.keep and self.on_full:
                        self.on_full()
        except OSError as e:
            self.error = e

    def result(self, timeout):
        """The kept bytes once the pipe has ended (or after timeout s: what was read by then). Raises OSError if
        reading failed."""
        self.thread.join(timeout)
        if self.error:
            raise OSError(f"reading the sandbox's output failed: {self.error}")
        if not self.thread.is_alive():
            self.pipe.close()
        return bytes(self.data)


def run_unit(command, timeout, systemctl, unit):
    """Start the sandbox command, wait for it, stop its unit and collect its output (stdout and stderr). Returns
    (exit status, seconds until it exited, the first MAX_OUTPUT_BYTES + 1 bytes of output); the time is taken
    before the unit is stopped, so a slow stop can't turn a normal exit into a time-limit kill. The output comes
    through a pipe the parent alone reads: the sandbox holds only its write end, so nothing it does to its stdout
    (file status flags such as O_DIRECT or O_NONBLOCK) affects the parent's reads. Raises OSError if it can't start
    or its output can't be read, and subprocess.TimeoutExpired if it doesn't exit within timeout + 10 s (systemd
    should end it at timeout). Output beyond MAX_OUTPUT_BYTES stops the unit at once: the command has failed, and
    a loop that prints would otherwise run until the time limit."""
    t0 = time.monotonic()
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def output_limit_reached():
        stop_unit(unit, systemctl)
        with contextlib.suppress(OSError):
            process.kill()

    reader = OutputReader(process.stdout, MAX_OUTPUT_BYTES + 1, output_limit_reached)
    try:
        rc = process.wait(timeout=timeout + 10)
        elapsed = time.monotonic() - t0
    finally:
        stop_unit(unit, systemctl)  # also kills detached descendants after a normal exit or an interruption
        if process.poll() is None:
            process.kill()
            # A process that doesn't die (uninterruptible sleep) must not replace the exception being raised.
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
    return rc, elapsed, reader.result(timeout=5)  # stopping the unit ended every writer of the pipe


def run_cmd(cmd, cwd, timeout=None, go_cache_rw=None):
    """Run only inside a mandatory namespace sandbox and bounded systemd unit.
    timeout: run time limit (default CMD_TIMEOUT_S). go_cache_rw: host directory mounted writable as the Go
    build cache, used only to warm GO_CACHE with trusted code; otherwise GO_CACHE (if set) is mounted as an
    overlay whose writes go to a private tmpfs."""
    timeout = CMD_TIMEOUT_S if timeout is None else timeout
    tools = {name: shutil.which(name) for name in ("bwrap", "systemd-run", "systemctl")}
    if not all(tools.values()):
        return CmdResult(-1, "sandbox requires bwrap, systemd-run and systemctl; refusing host execution", False)
    unit = f"llm-bench-{uuid.uuid4().hex}.service"
    command = sandbox_command(tools["systemd-run"], unit, timeout, bwrap_command(tools["bwrap"], cmd, cwd, go_cache_rw))
    with ACTIVE_UNITS_LOCK:  # the same lock as stop_active_units: no sandbox starts after it began
        if SANDBOXES_STOPPED.is_set():
            return CmdResult(-1, "interrupted: no new sandbox starts", False)
        ACTIVE_UNITS.add(unit)
    try:
        rc, elapsed, data = run_unit(command, timeout, tools["systemctl"], unit)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CmdResult(-1, f"sandbox failed: {exc}", isinstance(exc, subprocess.TimeoutExpired))
    finally:
        with ACTIVE_UNITS_LOCK:  # also when the unit never started (Popen failed)
            ACTIVE_UNITS.discard(unit)
    # systemd kills the unit at RuntimeMaxSec; the exit status alone doesn't say so.
    timed_out = rc != 0 and elapsed >= timeout
    text = data[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
    if len(data) > MAX_OUTPUT_BYTES:
        text += "\n[output limit exceeded]"
        rc = -1
    if timed_out:
        text += "\n" + TIME_LIMIT_MARKER.format(limit=timeout)
    return CmdResult(rc, text, timed_out)


def sandbox_problem():
    """None if a trivial command runs in the sandbox (namespaces and resource limits work), else its output."""
    with tempfile.TemporaryDirectory(prefix="llm-sandbox-check-") as directory:
        rc, out, _ = run_cmd(["/usr/bin/true"], Path(directory))
    return None if rc == 0 else out


class SandboxUnavailable(Exception):
    """The sandbox stopped working during the run: the endpoint stops, leaving the trials it didn't run without rows."""


def check_sandbox():
    """Fail before contacting endpoints if namespaces or resource limits do not work."""
    problem = sandbox_problem()
    if problem is not None:
        sys.exit(f"sandbox unavailable; refusing to run generated code:\n{problem}")


def check_ts_sandbox(tasks):
    """With TypeScript tasks, check that tsc starts inside the sandbox, so a toolchain the two mounts can't carry
    (a compiler that needs files outside the typescript package) stops the run instead of failing every build."""
    if not any(t["lang"] == "ts" for t in tasks):
        return
    with tempfile.TemporaryDirectory(prefix="llm-sandbox-check-") as directory:
        rc, out, _ = run_cmd(["tsc", "--version"], Path(directory))
    if rc != 0:
        sys.exit(
            "tsc doesn't run inside the sandbox, which sees only the Node binary and the typescript package "
            f"(TypeScript builds that need other files aren't supported):\n{out}"
        )


# The warm-up's test package imports the standard packages the Go harnesses and references use, plus common ones
# solutions add, so the cache also holds their vet facts (GO_VET): attempts can't keep their own cache writes.
GO_WARM_TEST = """package solution

import (
	_ "bufio"
	_ "bytes"
	_ "context"
	_ "errors"
	_ "fmt"
	_ "io"
	_ "maps"
	_ "net/http"
	_ "net/http/httptest"
	_ "os"
	_ "reflect"
	_ "slices"
	_ "sort"
	_ "strconv"
	_ "strings"
	_ "sync"
	_ "sync/atomic"
	"testing"
	_ "testing/iotest"
	_ "time"
	_ "unicode"
	_ "unicode/utf8"
)

func TestWarm(t *testing.T) {}
"""


def prepare_go_cache(directory):
    """Warm a Go build cache in `directory` and enable it for all sandboxes (sets GO_CACHE).
    Only trusted code runs while the cache is writable: `go build -race std` and a test package that only imports
    standard packages (GO_WARM_TEST).
    Exits if warming or the overlay doesn't work: without the cache every Go attempt compiles the race-instrumented
    standard library, which takes most of the time limit, so correct solutions could fail with time_limit."""
    global GO_CACHE
    directory = Path(directory)
    work = directory / "warm-src"
    cache = directory / "cache"
    work.mkdir()
    cache.mkdir()
    for name, content in LANGS["go"].get("extra", {}).items():
        (work / name).write_text(content, encoding="utf-8")
    (work / "solution_test.go").write_text(GO_WARM_TEST, encoding="utf-8")
    log("go: warming the build cache (race-instrumented standard library), this takes a minute...", err=True)
    t0 = time.monotonic()
    warm = run_cmd(
        [BASH, "-ec", "go build -race std\n" + shlex.join(LANGS["go"]["cmds"][-1])],
        work,
        timeout=GO_CACHE_WARM_TIMEOUT_S,
        go_cache_rw=cache,
    )
    if warm.rc != 0:
        go_cache_exit(f"warming the build cache failed:\n{clip(warm.out)}")
    GO_CACHE = cache
    probe = run_cmd(
        [BASH, "-ec", f"touch {GO_CACHE_MOUNT}/llm-bench-probe\n" + shlex.join(LANGS["go"]["cmds"][-1])], work
    )
    if probe.rc != 0 or (cache / "llm-bench-probe").exists():
        GO_CACHE = None
        go_cache_exit(
            "the warmed build cache can't be mounted as a private overlay (needs bubblewrap 0.11+ and overlayfs "
            f"in user namespaces):\n{clip(probe.out)}"
        )
    log(f"go: build cache ready in {time.monotonic() - t0:.0f}s", err=True)


def go_cache_exit(problem):
    """Exit because the Go build cache can't be used (`problem`), with how to skip the Go tasks."""
    sys.exit(
        f"go: {problem}\nwithout the cache each Go attempt compiles the race-instrumented standard library from "
        f"scratch, which takes most of the {CMD_TIMEOUT_S} s limit, so correct solutions could fail\n"
        f"skip the Go tasks with {skip_hint('go')}"
    )


def feedback(stage, cmd, out):
    """The follow-up message sent to the model after a failed attempt."""
    if stage == "no_code":
        return (
            "Your reply did not contain any code. Reply with exactly one fenced code block containing the "
            "complete file."
        )
    if stage == "time_limit":
        head = (
            f"Your solution was stopped because building and testing it took too long (the time limit is "
            f"{CMD_TIMEOUT_S} s). Output of `{cmd}` before it was stopped:"
        )
    else:
        head = f"Your solution failed. Output of `{cmd}`:"
    return (
        f"{head}\n```\n{clip(out)}\n```\n"
        "Fix the problem. Reply with exactly one fenced code block containing the complete corrected file."
    )


EARLY_EXIT_NOTE = (
    '[the test harness exited with status 0 before it finished: its final line "{final_line}" was never '
    "printed. Does your code end the process, e.g. with exit(), sys.exit(), os.Exit() or "
    "std::process::exit()?]"
)


def finished(out, last_cmd, final_line):
    """Whether a line of `out` after the last "$ <last_cmd>" line contains `final_line`: the harness got through all
    its checks instead of the process ending early. Anywhere in the line, not only at its start: the solution shares
    the harness's output, so its own unterminated output (print("x", end="")) can come first on the same line."""
    lines = out.splitlines()
    start = max((i for i, line in enumerate(lines) if line == f"$ {last_cmd}"), default=None)
    return start is not None and any(final_line in line for line in lines[start + 1 :])


def run_task(task, code, workdir):
    """Write solution + harness into workdir, build and test in one sandbox.
    Returns (passed, log, fail_stage, failing command, its output); the last three are None on success.
    Passing needs exit status 0 and the language's final line from the last command (see finished()).
    fail_stage is "build" (a command before the last failed), "test" (the last command failed, or exited with
    status 0 without the final line), "time_limit" (the last command was stopped at the soft time limit, or the
    sandbox was killed at CMD_TIMEOUT_S) or "sandbox" (the sandbox failed before the script printed its first
    "$ cmd" line, so before any of the solution's code ran: not the solution's failure; the failing command is None
    and the output is the sandbox's)."""
    lang = LANGS[task["lang"]]
    write_fresh_dir(workdir, {lang["sol"]: code, lang["test"]: task["test"], **lang.get("extra", {})})
    rendered = [shlex.join(cmd) for cmd in lang["cmds"]]
    # Build and execute in one sandbox so private compiler outputs persist only
    # for this attempt. Parent-owned source/transcript files are read-only inputs.
    soft = soft_stop(lang)
    (rc, out, timed_out), killed = run_script(rendered, soft, workdir)
    if f"$ {rendered[0]}" not in out.splitlines():  # the solution can't remove a line already written to the pipe
        return False, f"{out}\n[exit {rc}]", "sandbox", None, out
    out, soft_stopped = cleaned_output(lang, out, soft)
    if rc == 0:
        if finished(out, rendered[-1], lang["final_line"]):
            return True, f"{out}\n[exit {rc}]", None, None, None
        out += "\n" + EARLY_EXIT_NOTE.format(final_line=lang["final_line"])
        return False, f"{out}\n[exit {rc}]", "test", rendered[-1], command_output(out, rendered[-1])
    stage, index = failed_step(out, rendered, timed_out or soft_stopped)
    out = explained_output(lang, out, code, killed and not soft_stopped)
    return False, f"{out}\n[exit {rc}]", stage, rendered[index], command_output(out, rendered[index])


def run_script(rendered, soft, workdir):
    """Run echoing_script(rendered, soft) in the sandbox: (its CmdResult, whether the sandbox was killed under it).
    The script prints an end marker, unique per attempt and removed here, however its commands fail. Without it (and
    without a time or output limit, or a failure of run_cmd itself), the script was killed too: at the memory limit
    the sandbox's OOMPolicy kills everything in it at once."""
    end = f"[script end {uuid.uuid4().hex}]"
    rc, out, timed_out = run_cmd([BASH, "-ec", echoing_script(rendered, soft, end)], workdir)
    killed = rc > 0 and not timed_out and end not in out
    return CmdResult(rc, out.replace(f"{end}\n", ""), timed_out), killed


def cleaned_output(lang, out, soft):
    """(out without the noise language spec lang drops, whether the SoftStop soft stopped the test command). After a
    soft stop, its marker is replaced by soft_limit_note() and the stop's own noise (SOFT_STOP_NOISE_RE) dropped."""
    if lang.get("strip_ansi"):
        out = ANSI_RE.sub("", out)
    if lang.get("drop_lines"):
        out = re.sub(lang["drop_lines"], "", out)
    soft_stopped = soft is not None and soft.marker in out
    if soft_stopped:
        out = SOFT_STOP_NOISE_RE.sub("", out.replace(soft.marker, soft_limit_note()))
    return out, soft_stopped


def explained_output(lang, out, code, killed):
    """A failed run's output with what the tools leave out: that the sandbox was killed, and the solution's lines they
    name only by number (language spec lang's "quote_lines")."""
    if killed:
        out += ("" if out.endswith("\n") else "\n") + KILLED_NOTE
    return quote_source(out, code, lang["quote_lines"]) if lang.get("quote_lines") else out


def quote_source(out, code, pattern):
    """out with the source line added below the first mention of each line number of code (group 1 of pattern): the
    model gets no line numbers with its own reply, so it would have to count lines to find the one meant."""
    source, seen, quoted = code.split("\n"), set(), []
    for line in out.splitlines(keepends=True):
        quoted.append(line)
        match = re.search(pattern, line)
        number = int(match.group(1)[:9]) if match else 0
        if 0 < number <= len(source) and number not in seen:
            seen.add(number)
            newline = "" if line.endswith("\n") else "\n"
            quoted.append(f"{newline}{number:>5} | {source[number - 1].rstrip()[:MAX_QUOTED_CHARS]}\n")
    return "".join(quoted)


def write_fresh_dir(directory, files):
    """Replace directory (and everything in it) with a new one holding files (name -> text)."""
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    for name, content in files.items():
        (directory / name).write_text(content, encoding="utf-8")


class SoftStop(NamedTuple):
    """How echoing_script stops the test command before the hard time limit: the signal's name (ABRT), the deadline
    in microseconds since the epoch, and the marker the script prints after stopping it. run_task makes the marker
    unique per attempt, so a solution can't print it."""

    signal: str
    deadline_us: int
    marker: str


def soft_stop(lang):
    """A SoftStop for an attempt in language spec lang starting now: SOFT_LIMIT_MARGIN_S before the sandbox's time
    limit, which starts after this. None if the limit is too short for one."""
    if CMD_TIMEOUT_S - SOFT_LIMIT_MARGIN_S < 1:
        return None
    deadline_us = int((time.time() + CMD_TIMEOUT_S - SOFT_LIMIT_MARGIN_S) * 1_000_000)
    return SoftStop(lang.get("soft_signal", "ABRT"), deadline_us, f"[soft stop {uuid.uuid4().hex}]")


def echoing_script(rendered, soft=None, end=None):
    """A bash script that runs the rendered commands in order, printing "$ <command>" before each one. With a
    SoftStop soft, the last one runs under `timeout`, which sends its process group SIG<soft.signal> at
    soft.deadline_us (at least 1 s after it starts) and SIGKILL 2 s later, so it can print where it was before the
    sandbox kills it; the script then prints soft.marker. The wall clock is the host's (EPOCHREALTIME, with either
    decimal separator), so the sandbox's start-up time counts too. With end, the script prints that
    line when it exits, also after a failed command, but not when it's killed."""
    *first, last = rendered
    lines = [line for r in first for line in (echo_line(r), r)]
    if end is not None:
        lines.insert(0, f"trap {shlex.quote(f'echo {shlex.quote(end)}')} EXIT")
    if soft is None:
        return "\n".join([*lines, echo_line(last), last])
    # No "${...}": systemd-run expands those in the command line (and --expand-environment=no needs systemd 254).
    now = 'IFS=., read -r s us <<< "$EPOCHREALTIME"; now=$((s * 1000000 + 10#$us))'
    stopped = f'{{ [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; }} && [ "$now" -ge {soft.deadline_us} ]'
    return "\n".join(
        [
            *lines,
            echo_line(last),
            f'{now}; ms=$((({soft.deadline_us} - now) / 1000)); [ "$ms" -ge 1000 ] || ms=1000',
            f'rc=0; timeout -s {soft.signal} -k 2 "$((ms / 1000)).$(printf %03d $((ms % 1000)))" {last} || rc=$?',
            f"{now}; if {stopped}; then printf '\\n%s\\n' {shlex.quote(soft.marker)}; fi",
            'exit "$rc"',
        ]
    )


def echo_line(rendered):
    """The script line that prints the "$ <command>" marker for the rendered command."""
    return "printf '%s\\n' " + shlex.quote(f"$ {rendered}")


def soft_limit_note():
    """The note that replaces a SoftStop's marker in the output (see run_task)."""
    return SOFT_LIMIT_NOTE.format(margin=SOFT_LIMIT_MARGIN_S, limit=CMD_TIMEOUT_S)


def failed_step(out, rendered, timed_out):
    """(fail stage, index of the failing command in rendered) for a failed run with output out (see run_task). The
    failing command is the last one whose "$ cmd" marker appears in the output."""
    markers = {f"$ {r}": i for i, r in enumerate(rendered)}
    index = max((markers[line] for line in out.splitlines() if line in markers), default=0)
    if timed_out:
        return "time_limit", index
    return ("test" if index == len(rendered) - 1 else "build"), index


def command_output(out, command):
    """The part of out from the last "$ command" marker on: the feedback shows the failing command's output, not
    the warnings of the build steps before it, which would take up the head that clip() keeps."""
    lines = out.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == f"$ {command}"]  # as splitlines() does
    return "".join(lines[starts[-1] :]) if starts else out


def clip(text, limit=FEEDBACK_CHARS):
    """Keep the head (first errors) and tail (summary) of long output. If the compiler's first error line comes later
    than the head (g++ prints the template instantiations that led to it first), most of the head's share goes to the
    text around that line, whose preceding lines name the place in the solution."""
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail_start = len(text) - (limit - head)
    parts = [text[:head]]
    first = head // 4  # the head's share when the error comes later, and the length of the text shown before the error
    error = COMPILER_ERROR_RE.search(text)
    if error and head <= error.start() < tail_start + first:
        start = max(text.rfind("\n", 0, error.start() - first) + 1, error.start() - 2 * first)  # lines can be long
        end = start + head - first
        if end >= tail_start:  # the window reaches the tail: one piece
            return "\n[... truncated ...]\n".join([text[:first], text[first - limit :]])
        parts = [text[:first], text[start:end]]
    return "\n[... truncated ...]\n".join([*parts, text[tail_start:]])


def version_tuple(text):
    """The numeric parts of a version string: "24.22.1" -> (24, 22, 1), "5.5.0-beta" -> (5, 5, 0), "v22.0.0" ->
    (22, 0, 0). Raises ValueError without a numeric major and minor version."""
    parts = []
    for part in text.strip().removeprefix("v").split("."):
        match = re.match(r"\d+", part)
        if not match:
            break
        parts.append(int(match.group()))
        if match.end() < len(part):  # a pre-release or build suffix ends the version
            break
    if len(parts) < 2:
        raise ValueError(f"unrecognized version {text!r}")
    return tuple(parts)


def resolve_rust_sysroot():
    """The resolved Rust toolchain directory. rustc may be a rustup proxy under ~/.cargo, so the sandbox gets the
    actual compiler installation instead of the proxy, user home or rustup configuration."""
    result = subprocess.run(["rustc", "--print", "sysroot"], check=True, capture_output=True, text=True, timeout=10)
    sysroot = Path(result.stdout.strip()).resolve(strict=True)
    if not (sysroot / "bin/rustc").is_file():
        raise ValueError("Rust sysroot does not contain bin/rustc")
    return sysroot


def resolve_node_bin():
    """The resolved binary of the `node` on the host PATH, asked from node itself, so version manager shims that
    dispatch to the real binary work too. Only the last non-empty output line counts: NODE_OPTIONS can make node
    print warnings first."""
    result = subprocess.run(
        ["node", "-e", "console.log(JSON.stringify([process.execPath, process.versions.node]))"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    try:
        exec_path, version = json.loads(lines[-1])
    except (IndexError, ValueError, TypeError) as exc:
        raise ValueError(f"unexpected output from node: {result.stdout[-200:]!r}") from exc
    node = Path(exec_path).resolve(strict=True)
    if not node.is_file():
        raise ValueError(f"node binary {node} is not a file")
    if version_tuple(version)[:2] < NODE_MIN:
        raise ValueError(f"Node {version} at {node} is too old (need {NODE_MIN[0]}+)")
    return node


def resolve_ts_package():
    """The directory of the typescript package whose bin/tsc is the `tsc` on the host PATH (symlinks followed)."""
    tsc = Path(shutil.which("tsc")).resolve(strict=True)
    package = tsc.parent.parent
    meta = package_meta(package)
    in_bin = tsc.name == "tsc" and tsc.parent.name == "bin"
    if not in_bin or meta.get("name") != "typescript":
        raise ValueError(
            f"tsc at {tsc} isn't inside a typescript package; put a real tsc first on PATH "
            "(wrappers such as Volta, asdf or pnpm shims aren't supported)"
        )
    check_ts_version(str(meta.get("version", "")), package)
    return package


def package_meta(package):
    """The package.json object of an npm package directory, or {} if it can't be read or isn't an object."""
    try:
        meta = json.loads((package / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def check_ts_version(version, package):
    """Raise ValueError unless version (of the typescript package at package) is from TS_MIN to TS_MAX_MAJOR.x."""
    parsed = version_tuple(version)
    if parsed[:2] < TS_MIN:
        raise ValueError(f"TypeScript {version} at {package} is too old (need {TS_MIN[0]}.{TS_MIN[1]}+)")
    if parsed[0] > TS_MAX_MAJOR:
        raise ValueError(
            f"TypeScript {version} at {package} isn't supported (need {TS_MIN[0]}.{TS_MIN[1]} to "
            f"{TS_MAX_MAJOR}.x; its native compiler lives outside the typescript package): "
            f"npm install -g typescript@{TS_MAX_MAJOR}"
        )


def check_asm_target(langs):
    """Exit unless gcc emits x86-64 code (not x32) when assembly tasks are selected (`langs`): they are x86-64 only.
    Checks the compiler's target, not the kernel's architecture."""
    if "asm" not in langs:
        return
    gcc = sandbox_tool("gcc")[0] or "gcc"  # the gcc that builds the solutions, not one earlier on the host PATH
    try:
        result = subprocess.run([gcc, "-dumpmachine"], check=True, capture_output=True, text=True, timeout=10)
        target = result.stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        target, error = None, f"cannot ask gcc for its target: {exc}"
    if target is not None:
        if target.startswith("x86_64-") and not target.endswith("x32"):
            return
        error = f"gcc targets {target or '(nothing)'}, not x86-64"
    sys.exit(f"{error}; the assembly tasks need an x86-64 Linux host and gcc\nskip them with {skip_hint('asm')}")


def check_go_version(langs):
    """Exit unless the sandbox's go is GO_MIN or newer when Go tasks are selected (`langs`). With an older go every
    Go attempt would fail with an error the model can't act on: its vet has no stdversion check (GO_VET), and go
    1.21 and older can't build the module (the sandbox sets GOTOOLCHAIN=local)."""
    if "go" not in langs:
        return
    go = sandbox_tool("go")[0] or "go"  # the go that builds the solutions, not one earlier on the host PATH
    env = {**os.environ, "GOTOOLCHAIN": "local"}  # never download a newer toolchain to answer
    try:
        result = subprocess.run(
            [go, "env", "GOVERSION"], check=True, capture_output=True, text=True, timeout=10, cwd="/", env=env
        )
        version = result.stdout.strip()
        match = re.search(r"\bgo(\d+\.\d+)", version)  # "go1.27.4-X:nodwarf5", "devel go1.28-abcdef ..."
        too_old = version_tuple(match.group(1) if match else version)[:2] < GO_MIN
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        error = f"cannot ask go for its version: {exc}"
    else:
        if not too_old:
            return
        error = f"{go} is {version}, older than Go {GO_MIN[0]}.{GO_MIN[1]}"
    sys.exit(f"{error}; the Go tasks need Go {GO_MIN[0]}.{GO_MIN[1]} or later\nskip them with {skip_hint('go')}")


def skip_hint(skipped):
    """The --task options that select every language's tasks except those of the language `skipped`."""
    return " ".join(f"--task '{spec['prefix']}_*'" for lang, spec in LANGS.items() if lang != skipped)


def sandbox_tool(name):
    """The path of the `name` a sandbox runs, the first on its PATH (sandbox_path_dirs()), and a note: (path, "") if
    it's usable, (None, "") if there is none, and (None, note) if it resolves through symlinks to a file outside
    SANDBOX_SYSTEM_DIRS, which the sandbox would see as a dangling link (a /usr/bin/go linked into /opt, say)."""
    found = shutil.which(name, path=os.pathsep.join(sandbox_path_dirs()))
    if found is None:
        return None, ""
    real = Path(found).resolve()
    if any(real.is_relative_to(d) for d in SANDBOX_SYSTEM_DIRS):
        return found, ""
    return None, f"{found} resolves to {real}, which the sandbox doesn't mount"


# Commands looked up on the host PATH, not only the sandbox's: they may live under a home directory (rustup, fnm,
# nvm), and check_toolchains resolves the parts the sandbox mounts.
HOST_RESOLVED = {"rustc", "node", "tsc"}


def check_tools_found(needed):
    """Exit if a command or tool in `needed` isn't there for the sandbox. Sandboxes only see sandbox_path_dirs() and
    SANDBOX_SYSTEM_DIRS, so a tool found only in a home directory, or linked to one, doesn't count, except for
    HOST_RESOLVED commands: check_toolchains resolves their toolchains for the sandbox."""
    found = {name: (shutil.which(name), "") if name in HOST_RESOLVED else sandbox_tool(name) for name in needed}
    missing = sorted(name for name, (tool, _) in found.items() if tool is None)
    if missing:
        notes = "".join(f"{name}: {found[name][1]}\n" for name in missing if found[name][1])
        path = os.pathsep.join(sandbox_path_dirs())
        sys.exit(
            f"missing toolchains on PATH: {', '.join(missing)}\n{notes}"
            f"install them under /usr (the sandbox's PATH has only {path}, the Rust toolchain, Node and "
            f"TypeScript) or skip their tasks with --task (e.g. --task 'py_*' --task 'c_*')"
        )


def needed_tools(langs):
    """The commands the languages' builds and tests run (not the ./programs they build) and the tools they use."""
    needed = {cmd[0] for lang in langs for cmd in LANGS[lang]["cmds"] if not cmd[0].startswith("./")}
    needed |= {"timeout"} if langs else set()  # echoing_script runs the test command under it
    return needed | {tool for lang in langs for tool in LANGS[lang].get("tools", ())}


def resolved_or_exit(resolve, failure):
    """resolve()'s result; exits with failure and the error if it raises OSError, ValueError or SubprocessError."""
    try:
        return resolve()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"{failure}: {exc}")


def check_toolchains(tasks):
    """Verify the toolchains needed by the selected tasks only."""
    global RUST_SYSROOT, NODE_BIN, TS_PACKAGE
    langs = {t["lang"] for t in tasks}
    check_tools_found(needed_tools(langs))
    check_asm_target(langs)
    check_go_version(langs)
    if "rust" in langs:
        RUST_SYSROOT = resolved_or_exit(resolve_rust_sysroot, "cannot resolve isolated Rust toolchain")
    if "ts" in langs:
        NODE_BIN, TS_PACKAGE = resolved_or_exit(
            lambda: (resolve_node_bin(), resolve_ts_package()), "cannot use the TypeScript toolchain"
        )


class ServerDown(Exception):
    """The endpoint stayed unreachable after all retries."""


class Interrupted(Exception):
    """The run was interrupted (Ctrl-C) while waiting."""


class RateLimited(Exception):
    """The server refused a chat request with HTTP 429: result is chat()'s result for that reply, retry_after the
    wait in seconds its Retry-After header asks for (None without a valid one)."""

    def __init__(self, result, retry_after):
        super().__init__("rate limited")
        self.result = result
        self.retry_after = retry_after


def server_reachable(base, api_key):
    """Whether the endpoint answers its /models request (used to tell a dead server from a failed request)."""
    try:
        http_json(f"{base}/models", timeout=10, api_key=api_key)
        return True
    except urllib.error.HTTPError as e:  # an OSError too
        e.close()
        return e.code == 429  # rate limited: it answers, just not now
    except (OSError, ValueError, http.client.HTTPException):
        return False


def valid_count(value):
    """Whether a token count from the server is usable: an int (not a bool) from 0 to MAX_TOKEN_COUNT."""
    return type(value) is int and 0 <= value <= MAX_TOKEN_COUNT


def valid_counts(usage):
    """usage without prompt_tokens and completion_tokens values that aren't valid counts (valid_count): a server
    that reports something else (a string, a fraction, a bool, an absurd number) reports no count, and callers can
    rely on the rest."""
    return {k: v for k, v in usage.items() if k not in ("prompt_tokens", "completion_tokens") or valid_count(v)}


def http_error_detail(e):
    """The start of an HTTP error's body, or "" if it can't be read."""
    try:
        return e.read(500).decode("utf-8", errors="replace").strip()
    except (OSError, http.client.HTTPException):
        return ""


def retry_after_seconds(headers):
    """The wait in seconds (rounded up, at least 0) that a Retry-After header asks for, as seconds or an HTTP date,
    or None without a valid one. headers is an HTTP error's headers, possibly None."""
    value = (headers.get("Retry-After") or "").strip() if headers is not None else ""
    if re.fullmatch(r"\d{1,9}(?:\.\d{1,9})?", value, re.ASCII):  # seconds; decimals aren't standard but common
        return math.ceil(float(value))
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:  # "-0000": UTC with no claim about local time
        when = when.replace(tzinfo=UTC)
    return max(0, math.ceil((when - datetime.now(UTC)).total_seconds()))


def rate_limit_wait(label, stop, retry_after, delay):
    """Wait before resending a request the server refused with HTTP 429: retry_after seconds (its Retry-After) if
    given, else delay. Returns False without waiting if no retry is left (delay is None) or the server asks for more
    than MAX_RETRY_AFTER_S; raises Interrupted if the stop event (Ctrl-C) is set while waiting."""
    if delay is None:
        log(f"{label}: rate limited; giving up after {len(RATE_LIMIT_RETRY_DELAYS_S)} retries", err=True)
        return False
    wait = delay if retry_after is None else retry_after
    if wait > MAX_RETRY_AFTER_S:
        log(f"{label}: rate limited for {wait}s (Retry-After), over {MAX_RETRY_AFTER_S}s; giving up", err=True)
        return False
    log(f"{label}: rate limited; retrying in {wait}s", err=True)
    if stop.wait(wait):
        raise Interrupted from None
    return True


class ModelClient(NamedTuple):
    """Where one model's requests go and how: the label its log lines start with, the endpoint's base URL, the
    model ID, the run options (timeout, API key, request parameters, ...), the event Ctrl-C sets and the model IDs
    the endpoint lists (to recognize a reply from another of them, see other_model)."""

    label: str
    base: str
    model: str
    opts: object
    stop: threading.Event
    served: frozenset = frozenset()


def connection_lost(client, e, delay):
    """Handle a refused, reset or dropped connection. Returns True if the server still answers (so the model
    process, not the server, died); otherwise waits delay seconds for the server to come back and returns False.
    Raises ServerDown when no retry is left (delay is None), Interrupted if the run is interrupted while waiting."""
    if server_reachable(client.base, client.opts.api_key):
        log(f"{client.label}: connection lost ({e}), server still reachable", err=True)
        return True
    if delay is None:
        raise ServerDown(str(e)) from e
    log(f"{client.label}: server unreachable ({e}); retrying in {delay}s", err=True)
    if client.stop.wait(delay):
        raise Interrupted from None
    return False


def checked_type(value, kind, name):
    """value, after raising TypeError (naming it name) if it isn't an instance of kind."""
    if not isinstance(value, kind):
        raise TypeError(f"{name} is {type(value).__name__}")
    return value


# Message fields that carry the reasoning a server returns beside the content (which one depends on the server).
REASONING_FIELDS = ("reasoning_content", "reasoning")
# What may follow the requested model ID in a reply's model name from the same model: nothing, or the date of a
# snapshot the alias points to (gpt-4o -> gpt-4o-2024-08-06, claude-sonnet-4-5 -> claude-sonnet-4-5-20250929). Only a
# full date: shorter numbers are often other models (qwen3-4b -> qwen3-4b-2507). ASCII digits only (re.ASCII).
SAME_MODEL_SUFFIX = re.compile(r"(?:-\d{4}-\d{2}-\d{2}|-\d{8})?", re.ASCII)


class ChatResult(NamedTuple):
    """chat()'s result: the reply's text, finish reason and usage, the error (None for a usable reply), the request
    time in seconds, the reasoning returned beside the text ("" if none) and the time to the first token in seconds
    (None unless the reply was streamed and had a first token)."""

    text: str
    finish: str | None
    usage: dict
    error: str | None
    seconds: float
    reasoning: str
    first_token: float | None = None


def request_failed(error, seconds):
    """chat()'s result for a request that failed with error (its finish reason) after seconds."""
    return ChatResult("", None, {}, error, seconds, "")


def reply_reasoning(message):
    """The reasoning a reply's message returns beside its content (REASONING_FIELDS), or "". It's only saved in the
    transcript, so a field that isn't a string is ignored instead of failing the reply."""
    for field in REASONING_FIELDS:
        value = message.get(field)
        if isinstance(value, str) and value:
            return value
    return ""


def reply_fields(resp):
    """The text, finish reason, usage and reasoning of a decoded chat completion reply. Raises KeyError, IndexError,
    TypeError or AttributeError if it doesn't have the expected shape."""
    choice = resp["choices"][0]
    message = choice["message"]
    text = checked_type(message.get("content") or "", str, "content")
    usage = checked_type(resp.get("usage") or {}, dict, "usage")
    return text, checked_finish(choice), valid_counts(usage), reply_reasoning(message)


def checked_finish(choice):
    """A reply choice's finish reason (None if it has none). Raises TypeError unless it's a printable string of at most
    MAX_FINISH_REASON_CHARS characters."""
    finish = choice.get("finish_reason")
    if finish is not None and not valid_label(finish, MAX_FINISH_REASON_CHARS):
        raise TypeError(f"finish_reason isn't a printable string of at most {MAX_FINISH_REASON_CHARS} characters")
    return finish


def other_model(client, resp):
    """The model a decoded reply names if that is another model the endpoint lists (client.served), not the
    requested one or a dated snapshot of it; otherwise None. Some servers answer a request for a model they no
    longer have with whichever model is loaded. Other names (a provider's internal ID, or none) aren't checked:
    hosted APIs often answer with a name of their own."""
    named = resp.get("model")
    if not isinstance(named, str) or named not in client.served:
        return None
    if named.startswith(client.model) and SAME_MODEL_SUFFIX.fullmatch(named[len(client.model) :]):
        return None
    return named


def utf8_safe(text):
    """text with lone surrogates (which JSON can carry as "\\ud800") replaced: they can't be written to a file."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def parse_reply(client, resp, seconds):
    """chat()'s result for a decoded chat completion reply: its text, finish reason, usage and reasoning,
    "bad_response" if it doesn't have the expected shape, or "wrong_model" if another model answered."""
    try:
        text, finish, usage, reasoning = reply_fields(resp)
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        log(f"{client.label}: bad response: {type(e).__name__}: {e}: {json.dumps(resp)[:300]}", err=True)
        return request_failed("bad_response", seconds)
    if answered_by_other_model(client, resp):
        return request_failed("wrong_model", seconds)
    return ChatResult(utf8_safe(text), finish, usage, None, seconds, utf8_safe(reasoning))


def answered_by_other_model(client, resp):
    """Whether a decoded reply (or streamed chunk) names another model the endpoint lists (other_model), with a
    message if so."""
    other = other_model(client, resp)
    if other:
        log(f"{client.label}: the server answered with another model, {other}", err=True)
    return bool(other)


SSE_DONE = b"[DONE]"  # the data of the event that ends an OpenAI-style stream


def sse_lines(r, stop):
    """The lines of the server-sent event stream r without their line endings. Raises check_sse_line's errors, and
    http.client.IncompleteRead for a body that ends before its Content-Length."""
    total = 0
    while line := r.readline(MAX_RESPONSE_BYTES + 1):
        total += len(line)
        check_sse_line(line, total, stop)
        yield line.removesuffix(b"\n").removesuffix(b"\r")
    if getattr(r, "length", None):  # http.client raises this for a short chunked body, but not for a short readline()
        raise http.client.IncompleteRead(b"", r.length)


def check_sse_line(line, total, stop):
    """Check a line just read from a stream, after total bytes of it. Raises Interrupted as soon as the stop event
    (Ctrl-C) is set, ValueError for a line over MAX_RESPONSE_BYTES or a stream over MAX_STREAM_BYTES."""
    if stop.is_set():
        raise Interrupted
    if total > MAX_STREAM_BYTES:
        raise ValueError(f"streamed reply exceeds {MAX_STREAM_BYTES} bytes")
    if len(line) > MAX_RESPONSE_BYTES:  # cut off by the limit: the rest of the line would be read as a new one
        raise ValueError(f"streamed event exceeds {MAX_RESPONSE_BYTES} bytes")


def sse_events(r, stop):
    """The data of each server-sent event in the response r, as bytes (several data lines of one event joined by
    newlines). Other fields (event:, id:, retry:) and comments are ignored. Raises sse_lines' errors, and ValueError
    for an event over MAX_RESPONSE_BYTES."""
    data, size = [], 0
    for line in sse_lines(r, stop):
        if line.startswith(b"data:"):
            value = line[5:].removeprefix(b" ")
            size = event_size(size, value)
            data.append(value)
        elif not line:  # a blank line ends the event
            yield from joined_event(data)
            data, size = [], 0
    yield from joined_event(data)  # the stream may end without the event's blank line


def event_size(size, value):
    """The size of an event of size bytes so far after adding the data line value. Raises ValueError over
    MAX_RESPONSE_BYTES."""
    size += len(value) + 1
    if size > MAX_RESPONSE_BYTES:
        raise ValueError(f"streamed event exceeds {MAX_RESPONSE_BYTES} bytes")
    return size


def joined_event(data):
    """The event made of the data lines, as a list of its data (empty without data lines)."""
    return [b"\n".join(data)] if data else []


def chunk_delta(chunk):
    """The text, reasoning and finish reason of a decoded streamed chunk's first choice ("", "", None for a chunk
    without choices, such as the usage chunk). Raises ValueError for an error chunk and KeyError, IndexError,
    TypeError or AttributeError if it doesn't have the expected shape."""
    checked_type(chunk, dict, "chunk")
    if chunk.get("error") is not None:
        raise ValueError(f"error in the stream: {json.dumps(chunk['error'])[:300]}")
    choices = checked_type(chunk.get("choices") or [], list, "choices")
    if not choices:
        return "", "", None
    choice = checked_type(choices[0], dict, "choice")
    delta = checked_type(choice.get("delta") or {}, dict, "delta")
    finish = checked_finish(choice) if choice.get("finish_reason") != "" else None  # some servers send "", not null
    return checked_type(delta.get("content") or "", str, "content"), reply_reasoning(delta), finish


class StreamedReply:
    """The parts of a streamed chat completion received so far: text and reasoning (each kept up to just over
    MAX_CONTENT_CHARS), finish reason, usage (from the last chunk that has it) and the time to the first token."""

    def __init__(self):
        self.text, self.text_chars = [], 0
        self.reasoning, self.reasoning_chars = [], 0
        self.finish, self.usage, self.first_token = None, {}, None

    def add(self, chunk, seconds):
        """Add a decoded chunk that arrived seconds after the request started. Raises chunk_delta's errors."""
        text, reasoning, finish = chunk_delta(chunk)
        if chunk.get("usage") is not None:
            self.usage = valid_counts(checked_type(chunk["usage"], dict, "usage"))
        # The first chunk with output (or the end of an empty reply), not a first chunk with only the role.
        if self.first_token is None and any((text, reasoning, finish is not None)):
            self.first_token = seconds
        self.finish = finish or self.finish
        if text:
            self.text.append(text)
            self.text_chars += len(text)
        if reasoning and self.reasoning_chars <= MAX_CONTENT_CHARS:  # save_reasoning cuts it anyway
            self.reasoning.append(reasoning)
            self.reasoning_chars += len(reasoning)

    def result(self, seconds):
        """chat()'s result for the reply, which took seconds. A reply whose usage reports reasoning tokens that the
        stream didn't carry (hidden reasoning) has no time to the first token: that came only after the reasoning."""
        text, reasoning = utf8_safe("".join(self.text)), utf8_safe("".join(self.reasoning))
        hidden_reasoning = not self.reasoning and (reasoning_tokens(self.usage) or 0) > 0
        first_token = None if hidden_reasoning else self.first_token
        return ChatResult(text, self.finish, self.usage, None, seconds, reasoning, first_token)


def read_stream(client, r, t0):
    """chat()'s result for the streamed reply r to a request sent at time t0 (time.monotonic). Reading stops early
    once the text exceeds MAX_CONTENT_CHARS (the caller rejects the reply) or another model answers. Raises
    ValueError for an error chunk, malformed JSON, an oversized event or stream, or a stream without a finish reason:
    unlike a whole JSON reply, a stream can be cut short (also by an intermediary that still sends the end event),
    and a cut-off reply mustn't be scored as the model's. Raises Interrupted when the run is interrupted."""
    reply = StreamedReply()
    for data in stream_data(r, client.stop):
        error = add_chunk(client, reply, decode_json("the stream", data), time.monotonic() - t0)
        if error:
            return request_failed(error, time.monotonic() - t0)
        if reply.text_chars > MAX_CONTENT_CHARS:
            return reply.result(time.monotonic() - t0)
    if reply.finish is None:
        raise ValueError("the stream ended without a finish reason")
    return reply.result(time.monotonic() - t0)


def stream_data(r, stop):
    """The data of the stream r's events up to its end event ([DONE]); empty events (keep-alives) are left out. Raises
    sse_events' errors."""
    for data in map(bytes.strip, sse_events(r, stop)):
        if data == SSE_DONE:
            return
        if data:
            yield data


def add_chunk(client, reply, chunk, seconds):
    """Add a decoded chunk that arrived seconds after the request started to reply (a StreamedReply). Returns the
    error that ends the request ("bad_response" for a malformed chunk, "wrong_model"), or None. Raises ValueError for
    an error chunk."""
    try:
        reply.add(chunk, seconds)
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        log(f"{client.label}: bad response: {type(e).__name__}: {e}: {json.dumps(chunk)[:300]}", err=True)
        return "bad_response"
    if answered_by_other_model(client, chunk):  # a dict: add() checked it
        return "wrong_model"
    return None


def post_chat(client, payload, t0):
    """POST a chat completion request sent at time t0 (time.monotonic). Returns chat()'s result for a streamed
    reply, otherwise the decoded JSON reply (also when the server answers a streaming request with a plain one).
    Raises http_json's and read_stream's errors."""
    url, opts = f"{client.base}/chat/completions", client.opts
    if not payload.get("stream"):
        return http_json(url, payload, timeout=opts.timeout, api_key=opts.api_key)
    with http_open(url, payload, timeout=opts.timeout, api_key=opts.api_key) as r:
        if r.headers.get_content_type() == "text/event-stream":
            return read_stream(client, r, t0)
        body = read_capped(r, MAX_RESPONSE_BYTES + 1)
    return decode_json(url, body)


def chat(client, payload):
    """POST one chat completion for client (a ModelClient), streamed if the payload asks for it (post_chat). Returns
    a ChatResult; its seconds are the duration of the last HTTP request alone, without the waits for an unreachable
    or rate-limiting server. Its error is None for a usable reply; otherwise it is the row's finish_reason for a
    failure that is the model's (or its loader's) problem rather than the server's: "timeout", "http_<code>",
    "bad_response", "disconnected" or "wrong_model" (the reply came from another model the endpoint lists). A request
    refused with HTTP 429 is sent again after a wait (rate_limit_wait), up to len(RATE_LIMIT_RETRY_DELAYS_S) times,
    before it fails as "http_429". If the server itself is unreachable, wait and retry the same request; raise
    ServerDown when it stays down, Interrupted if the run is interrupted while waiting or during the request:
    Ctrl-C may also have stopped a server started from the same terminal, so an error then says nothing about
    the model, and a row written after Ctrl-C could land after the summary."""
    result = send_chat(client, payload)
    if client.stop.is_set():
        raise Interrupted
    return result


def send_chat(client, payload):
    """chat() without the final check for Ctrl-C."""
    for delay in (*RATE_LIMIT_RETRY_DELAYS_S, None):
        try:
            return request_chat(client, payload)
        except RateLimited as e:
            if not rate_limit_wait(client.label, client.stop, e.retry_after, delay):
                return e.result
    raise AssertionError("unreachable")


def http_error_result(label, e, seconds):
    """chat()'s result for the HTTP error reply e, which took seconds; raises RateLimited for HTTP 429."""
    with e:  # closes the connection whatever happens to the exception
        log(f"{label}: HTTP {e.code}: {http_error_detail(e) or e.reason}", err=True)
    result = request_failed(f"http_{e.code}", seconds)
    if e.code == 429:
        raise RateLimited(result, retry_after_seconds(e.headers))
    return result


def request_chat(client, payload):
    """send_chat() without the retries of rate-limited requests: raises RateLimited for an HTTP 429 reply."""
    label, opts = client.label, client.opts
    for delay in (*SERVER_RETRY_DELAYS_S, None):
        t0 = time.monotonic()
        try:
            resp = post_chat(client, payload, t0)
        except urllib.error.HTTPError as e:  # the server answered: model failed to load, crashed, prompt too long
            return http_error_result(label, e, time.monotonic() - t0)
        except TimeoutError:  # raised directly only while waiting for the reply: the model was too slow
            log(f"{label}: no reply within {opts.timeout}s", err=True)
            return request_failed("timeout", time.monotonic() - t0)
        except (OSError, http.client.HTTPException) as e:
            if connection_lost(client, e, delay):
                return request_failed("disconnected", time.monotonic() - t0)
            continue
        except ValueError as e:  # invalid JSON, truncated body, oversized reply or an error in the stream
            log(f"{label}: bad response: {e}", err=True)
            return request_failed("bad_response", time.monotonic() - t0)
        return resp if isinstance(resp, ChatResult) else parse_reply(client, resp, time.monotonic() - t0)
    raise AssertionError("unreachable")


# Request-level failures that count towards MAX_MODEL_ERRORS.
MODEL_ERRORS = ("bad_response", "disconnected", "wrong_model")


def reasoning_tokens(usage):
    """usage.completion_tokens_details.reasoning_tokens, or None when the server doesn't report it (or reports
    something other than a count)."""
    details = usage.get("completion_tokens_details")
    count = details.get("reasoning_tokens") if isinstance(details, dict) else None
    return count if valid_count(count) else None


def is_model_error(finish):
    """Whether a finish reason means the model or server failed the request (counts toward MAX_MODEL_ERRORS)."""
    return finish in MODEL_ERRORS or (finish or "").startswith("http_")


def add_usage(result, usage, request_seconds, reasoning_complete):
    """Add one reply's token counts (and, if it reports them, its request time) to the trial's result fields.
    Returns whether every reply so far reported its reasoning tokens."""
    result["prompt_tokens"] += usage.get("prompt_tokens") or 0
    result["completion_tokens"] += usage.get("completion_tokens") or 0
    if usage.get("completion_tokens") is not None:  # reported, even if 0: a measurement
        # Throughput's time base: the requests of the replies that report their tokens, no server waits.
        result["usage_seconds"] += request_seconds
    # The trial's reasoning tokens are known only if every reply reported them: a partial sum would sit next to
    # the completion tokens of all replies, on another scale. None is an empty cell.
    reasoning = reasoning_tokens(usage)
    reasoning_complete = reasoning_complete and reasoning is not None
    result["reasoning_tokens"] = (result["reasoning_tokens"] or 0) + reasoning if reasoning_complete else None
    return reasoning_complete


def add_prompt_time(result, usage, first_token, prompt_complete):
    """Add one reply's time to the first token to the trial's prompt_seconds. Returns whether every reply so far
    reported its completion tokens and had a first token (was streamed): only then is prompt_seconds known, and its
    replies are the ones usage_seconds covers, so the two together give the generation speed. None is an empty cell."""
    prompt_complete = prompt_complete and first_token is not None and usage.get("completion_tokens") is not None
    result["prompt_seconds"] = (result["prompt_seconds"] or 0) + first_token if prompt_complete else None
    return prompt_complete


def check_reply(task, text, adir):
    """Extract the code from a reply, build and test it in adir, and save the reply and the log there.
    Returns (passed, stage, fail_cmd, fail_out) as run_task does."""
    code = extract_code(text, task["lang"])
    if code.strip():
        passed, run_log, stage, fail_cmd, fail_out = run_task(task, code, adir)
    else:
        adir.mkdir(parents=True)
        passed, run_log, stage, fail_cmd, fail_out = False, "[no code in reply]", "no_code", None, None
    (adir / "response.md").write_text(text, encoding="utf-8")
    (adir / "log.txt").write_text(run_log, encoding="utf-8")
    return passed, stage, fail_cmd, fail_out


REASONING_CUT_MARKER = "\n\n[reasoning cut at {limit} characters]\n"


def save_reasoning(adir, reasoning):
    """Save the reasoning a reply returned beside its content as adir/reasoning.md, cut to MAX_CONTENT_CHARS. It
    only documents the attempt (e.g. whether a reply cut off at --max-tokens was looping) and never affects it."""
    if not reasoning:
        return
    if len(reasoning) > MAX_CONTENT_CHARS:
        reasoning = reasoning[:MAX_CONTENT_CHARS] + REASONING_CUT_MARKER.format(limit=MAX_CONTENT_CHARS)
    (adir / "reasoning.md").write_text(reasoning, encoding="utf-8")


class Trial:
    """One trial: all attempts of one task for the model of client (a ModelClient), transcripts under taskdir."""

    def __init__(self, client, task, taskdir):
        self.client, self.task, self.taskdir = client, task, taskdir
        self.messages = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": task["prompt"]},
        ]
        self.result = skipped_result(None, None)
        self.reasoning_complete = True  # every reply so far reported its reasoning tokens (add_usage)
        self.prompt_complete = True  # every reply so far had a time to its first token (add_prompt_time)

    def run(self):
        """Run the attempts the trial needs. Returns the result fields of its CSV row."""
        if self.taskdir.exists():
            shutil.rmtree(self.taskdir)
        for attempt in range(1, self.client.opts.attempts + 1):
            if not self.attempt(attempt):
                break
        result = self.result
        result["seconds"] = round(result["seconds"], 2)
        result["usage_seconds"] = round(result["usage_seconds"], 4)  # 0.1 ms: fast replies don't round to 0
        if result["prompt_seconds"] is not None:
            result["prompt_seconds"] = round(result["prompt_seconds"], 4)
        return result

    def attempt(self, attempt):
        """Send the conversation so far, then build and test the code in the reply. Returns whether another attempt
        follows, with the failure as feedback."""
        reply = self.request(attempt)
        if reply is None:
            return False
        text, reasoning = reply
        adir = self.taskdir / f"attempt_{attempt}"
        passed, stage, fail_cmd, fail_out = check_reply(self.task, text, adir)
        save_reasoning(adir, reasoning)
        if self.client.stop.is_set():  # Ctrl-C may have stopped its sandbox: the result says nothing about the solution
            raise Interrupted
        self.result["fail_stage"] = stage
        if stage == "sandbox":  # nor does a sandbox that failed: no feedback, and --resume runs the trial again
            log(f"{self.client.label}: the sandbox failed, not the solution:\n{clip(fail_out, 2000)}", err=True)
            self.result["finish_reason"] = "sandbox_error"
            return False
        if passed:
            self.result["passed"], self.result["passed_on"] = 1, attempt
            return False
        if self.result["finish_reason"] == "length":  # hit max tokens: counted as failure, no retry
            return False
        self.messages = self.messages + [
            {"role": "assistant", "content": strip_think(text).strip()},
            {"role": "user", "content": feedback(stage, fail_cmd, fail_out)},
        ]
        return True

    def request(self, attempt):
        """Send the conversation so far and add the reply's finish reason, usage and time to the result. Returns the
        reply's (text, reasoning), or None if the request failed or the reply is too long: either ends the trial."""
        client, opts, result = self.client, self.client.opts, self.result
        if client.stop.is_set():
            raise Interrupted
        payload = {**opts.params, "model": client.model, "max_tokens": opts.max_tokens, "messages": self.messages}
        if opts.stream:
            payload |= {"stream": True, "stream_options": {"include_usage": True}}
        log(f"{client.label}: attempt {attempt}/{opts.attempts}, waiting for response...", err=True)
        t0 = time.monotonic()
        try:
            text, finish, usage, error, request_seconds, reasoning, first_token = chat(client, payload)
        finally:
            result["seconds"] += time.monotonic() - t0  # all waiting, including for an unreachable server
        result["attempts"] = attempt
        if error:
            result["finish_reason"], result["fail_stage"] = error, "request"
            return None
        result["finish_reason"] = finish
        self.reasoning_complete = add_usage(result, usage, request_seconds, self.reasoning_complete)
        self.prompt_complete = add_prompt_time(result, usage, first_token, self.prompt_complete)
        if len(text) > MAX_CONTENT_CHARS:  # counted as failure, nothing written to disk
            log(f"{client.label}: response exceeds {MAX_CONTENT_CHARS} chars", err=True)
            result["finish_reason"], result["fail_stage"] = "oversized", "request"
            return None
        return text, reasoning


def context_needed(opts):
    """Tokens of context the longest request needs: the prompt, feedback for each retry and max_tokens."""
    return CONTEXT_BASE_TOKENS + (opts.attempts - 1) * CONTEXT_PER_RETRY_TOKENS + opts.max_tokens


FILLER_WORDS = (  # noqa: SIM905 -- easier to read than a list literal
    "time year people way day man thing woman life child world school state family student group country "
    "problem hand part place case week company system program question work number night point home water "
    "room mother area money story fact month lot right study book eye job word business issue side kind head "
    "house service friend father power hour game line end member law car city community name team minute idea "
    "body information back parent face level office door health person art history party result change "
    "morning reason research girl moment air teacher force education"
).split()


def filler(words):
    """A deterministic prompt of `words` common English words, for the context check."""
    rng = random.Random(words)
    return " ".join(rng.choice(FILLER_WORDS) for _ in range(words))


def probe(client, content):
    """Send a one-token request (warm-up and context check); returns chat()'s result."""
    payload = {
        **client.opts.params,
        "model": client.model,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": content}],
    }
    return chat(client, payload)


CONTEXT_CHECK_PREFIX = "Reply with OK. Ignore the following text.\n\n"


def check_context(client, base_tokens):
    """Check that the model's context holds context_needed(opts) tokens. Tokenizers differ, so first
    measure tokens per filler word, then send a prompt of the needed size and compare the prompt tokens
    the server reports. Returns (status, prompt tokens per second of the full-size prompt or None, see
    prompt_speed); status is "ok", "short:<reported tokens>", "rejected:<error>" or "unchecked"."""
    if base_tokens and base_tokens >= context_needed(client.opts):  # the short prompt alone took that much context
        return "ok", None
    per_word, status = tokens_per_word(client, base_tokens)
    if status:
        return status, None
    return check_full_context(client, base_tokens, per_word)


def tokens_per_word(client, base_tokens):
    """The first step of check_context: (tokens per filler word, None), measured with a prompt of
    CONTEXT_CALIBRATION_WORDS filler words, or (None, check_context's result) if that can't be measured."""
    label, need = client.label, context_needed(client.opts)
    usage, error = probe(client, CONTEXT_CHECK_PREFIX + filler(CONTEXT_CALIBRATION_WORDS))[2:4]
    sample_tokens = usage.get("prompt_tokens")
    if error and error.startswith("http_"):  # even the short calibration prompt doesn't fit
        log(
            f"{label}: warning: the server rejected a ~{CONTEXT_CALIBRATION_WORDS}-word prompt ({error}); the "
            f"context is far below the {need} tokens needed",
            err=True,
        )
        return None, f"rejected:{error}"
    if error or not counts_grew(base_tokens, sample_tokens):
        log(
            f"{label}: warning: can't check the context size ({error or 'the server reports no token usage'})", err=True
        )
        return None, "unchecked"
    per_word = (sample_tokens - base_tokens) / CONTEXT_CALIBRATION_WORDS
    counts = (
        f"the server reports {base_tokens} prompt tokens for a short prompt and {sample_tokens} with "
        f"{CONTEXT_CALIBRATION_WORDS} words added, {per_word:.3g} tokens per word"
    )
    low, high = CONTEXT_TOKENS_PER_WORD
    if per_word < low:  # even the calibration prompt was cut off (or the counts are wrong)
        log(
            f"{label}: warning: the context holds only about {sample_tokens} of the {need} tokens needed ({counts}); "
            f"long replies and retries will be cut off. Raise the server's context length",
            err=True,
        )
        return None, f"short:{sample_tokens}"
    if per_word > high:
        log(f"{label}: warning: can't check the context size ({counts})", err=True)
        return None, "unchecked"
    return per_word, None


def counts_grew(base_tokens, sample_tokens):
    """Whether the server reported prompt tokens for both the short and the calibration prompt, more for the latter."""
    return bool(base_tokens and sample_tokens and sample_tokens > base_tokens)


def check_full_context(client, base_tokens, per_word):
    """The second step of check_context: send a prompt of the needed size and compare the prompt tokens the server
    reports with the expected count. Returns check_context's result."""
    label, need = client.label, context_needed(client.opts)
    target = need * (1 - CONTEXT_CHECK_MARGIN) - 1  # prompt tokens; the probe's reply takes one more
    words = max(1, math.floor((target - base_tokens) / per_word))
    expected = base_tokens + per_word * words
    log(f"{label}: checking that the context holds {need} tokens...", err=True)
    # A fresh marker after the fixed prefix, so a server can't answer from a prompt cache that still holds the same
    # prompt from an earlier run: its time then measures prompt processing.
    reply = probe(client, f"{CONTEXT_CHECK_PREFIX}{uuid.uuid4().hex[:8]}\n\n{filler(words)}")
    status = full_context_status(client, reply, expected)
    return status, prompt_speed(client, reply) if status == "ok" else None


def prompt_speed(client, reply):
    """Prompt tokens per second of the full-size context check probe's reply (a ChatResult), or None if the server
    reports no prompt tokens: its time is almost all prompt processing (the prompt holds nearly the whole context,
    the reply one token). Tokens the server reports as cached (usage.prompt_tokens_details.cached_tokens) don't
    count."""
    tokens = reply.usage.get("prompt_tokens")
    details = reply.usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if valid_count(cached) and tokens is not None:
        tokens = max(0, tokens - cached)
    if not tokens or reply.seconds <= 0:
        return None
    speed = tokens / reply.seconds
    log(f"{client.label}: processed the {tokens}-token prompt at {speed:.0f} tokens/s", err=True)
    return round(speed, 1)


def full_context_status(client, reply, expected):
    """check_full_context's status for the full-size probe's reply (a ChatResult) and the expected prompt tokens."""
    label, need = client.label, context_needed(client.opts)
    usage, error = reply.usage, reply.error
    if error and not error.startswith("http_"):  # no answer to judge (timeout, dropped connection, bad reply)
        log(f"{label}: warning: can't check the context size (the {need}-token prompt failed: {error})", err=True)
        return "unchecked"
    if error:
        log(
            f"{label}: warning: the server rejected a {need}-token prompt ({error}); the context is probably "
            f"smaller. Raise the server's context length or lower --max-tokens / --attempts",
            err=True,
        )
        return f"rejected:{error}"
    got = usage.get("prompt_tokens")
    if got is None:  # no valid count this time: truncation can't be told apart from a working context
        log(
            f"{label}: warning: can't check the context size (the server reports no token usage for the "
            f"{need}-token prompt)",
            err=True,
        )
        return "unchecked"
    if got < CONTEXT_TOLERANCE * expected:
        log(
            f"{label}: warning: the context holds only about {got} of the {need} tokens needed; long replies and "
            f"retries will be cut off. Raise the server's context length or lower --max-tokens / --attempts",
            err=True,
        )
        return f"short:{got}"
    return "ok"


def prepare_model(client):
    """Load the model with a tiny request, so load time isn't counted against its first task, and check its
    context size unless disabled. Returns (model_info, error): model_info holds the model's columns of every row
    (load_seconds, context, pp_tok_per_s), error the warm-up's error (None if it worked)."""
    log(f"{client.label}: loading...", err=True)
    t0 = time.monotonic()
    usage, error = probe(client, "Reply with OK.")[2:4]
    info = {"load_seconds": round(time.monotonic() - t0, 2), "context": "unchecked", "pp_tok_per_s": None}
    if error:
        return info, error
    log(f"{client.label}: first reply after {info['load_seconds']:.1f}s", err=True)
    if client.opts.context_check:
        info["context"], info["pp_tok_per_s"] = check_context(client, usage.get("prompt_tokens"))
    return info, None


class BeforeModelFailed(Exception):
    """The --before-model command failed: the endpoint stops, leaving the trials it didn't run without rows."""


ACTIVE_HOOKS = set()  # running --before-model commands (Popen objects), guarded by ACTIVE_HOOKS_LOCK
ACTIVE_HOOKS_LOCK = threading.Lock()


def kill_process_group(proc):
    """Kill a --before-model command and every process it started: it runs in its own process group."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def stop_active_hooks():
    """Kill the --before-model commands that are still running (on Ctrl-C, after the stop event is set). They run
    in their own process groups, so the terminal's SIGINT doesn't reach them."""
    with ACTIVE_HOOKS_LOCK:
        hooks = list(ACTIVE_HOOKS)
    for proc in hooks:
        kill_process_group(proc)


def start_hook(label, cmd, env, stop):
    """Start the --before-model command in its own process group and register it for stop_active_hooks().
    Starting and registering happen under the lock, after checking the stop event, so a Ctrl-C can't slip
    between them: either the command is never started or stop_active_hooks() sees it."""
    with ACTIVE_HOOKS_LOCK:
        if stop.is_set():
            raise Interrupted()
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env={**os.environ, **env},
                process_group=0,
            )
        except OSError as e:
            raise BeforeModelFailed(f"{label}: --before-model failed ({e})") from e
        ACTIVE_HOOKS.add(proc)
    return proc


def hook_exited(proc):
    """Whether the command has exited, without reaping it: until it's reaped, its process group id can't be
    reused, so killing the group can't hit an unrelated process."""
    return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def read_some(fd, tail, timeout):
    """Wait up to timeout for output on fd and append it to the bytearray tail, keeping only its last
    BEFORE_MODEL_OUTPUT_BYTES. Returns False at EOF."""
    poller = select.poll()  # not select.select, which fails for descriptors above 1023
    poller.register(fd, select.POLLIN)
    if not poller.poll(timeout * 1000):
        return True
    chunk = os.read(fd, 65536)
    tail += chunk
    del tail[:-BEFORE_MODEL_OUTPUT_BYTES]
    return bool(chunk)


def wait_hook(proc):
    """Collect the end of the command's output until it exits or times out. Then kill whatever is left in its
    process group (background children, or everything on a timeout or Ctrl-C), reap it and close its output.
    Returns (output tail, what went wrong or None if it exited with status 0)."""
    fd, tail = proc.stdout.fileno(), bytearray()
    is_open, timed_out = True, False
    try:
        is_open, timed_out = read_until_exit(proc, fd, tail)
    finally:  # also after an unexpected error: nothing the command started may keep running
        kill_process_group(proc)
        with ACTIVE_HOOKS_LOCK:
            ACTIVE_HOOKS.discard(proc)
        status = proc.wait()
        try:
            read_rest(fd, tail, is_open)
        finally:
            proc.stdout.close()
    if timed_out:
        return tail, f"timed out after {BEFORE_MODEL_TIMEOUT_S}s"
    if status < 0:
        return tail, f"killed by signal {-status}"
    return tail, f"exit status {status}" if status else None


def read_until_exit(proc, fd, tail):
    """Read the command's output from fd into tail (read_some) until it exits or BEFORE_MODEL_TIMEOUT_S pass.
    Returns (whether the output is still open, whether the command timed out)."""
    deadline = time.monotonic() + BEFORE_MODEL_TIMEOUT_S
    is_open = True
    while not hook_exited(proc):
        if time.monotonic() > deadline:
            return is_open, True
        if is_open:
            is_open = read_some(fd, tail, 0.1)
        else:
            time.sleep(0.1)
    return is_open, False


def read_rest(fd, tail, is_open):
    """Read the rest of an exited command's output into tail, unless a process that left its group keeps it open:
    then for at most BEFORE_MODEL_OUTPUT_GRACE_S."""
    grace = time.monotonic() + BEFORE_MODEL_OUTPUT_GRACE_S
    while is_open and time.monotonic() < grace:
        is_open = read_some(fd, tail, max(0.0, grace - time.monotonic()))


def run_before_model(label, cmd, env, stop):
    """Run the --before-model command (an argv list) and wait for it. It's the user's own command, such as one
    that unloads the previous model, not model output, so it runs on the host, outside the sandbox. It runs in
    its own process group, which is killed once the command exits or times out, or on Ctrl-C, so nothing it
    started outlives it. Only the end of its output is kept. Raises Interrupted after Ctrl-C, and
    BeforeModelFailed on a missing program, a timeout, a signal or a non-zero exit status."""
    t0 = time.monotonic()
    proc = start_hook(label, cmd, env, stop)
    tail, problem = wait_hook(proc)
    if stop.is_set():
        raise Interrupted()
    if problem is None:
        log(f"{label}: --before-model finished in {time.monotonic() - t0:.1f}s", err=True)
        return
    output = bytes(tail).decode(errors="replace").rstrip()
    raise BeforeModelFailed(
        f"{label}: --before-model failed ({problem})" + (f"; its output:\n{output}" if output else "")
    )


def settings_fingerprint(opts):
    """Everything besides the task itself that can change a result."""
    return {
        "version": BENCH_VERSION,
        "system": SYSTEM,
        "max_tokens": opts.max_tokens,
        "attempts": opts.attempts,
        "params": opts.params,
        "timeout": opts.timeout,
        "cmd_timeout": CMD_TIMEOUT_S,
        "feedback_chars": FEEDBACK_CHARS,
        "sandbox": [SANDBOX_MEMORY_BYTES, SANDBOX_TASKS, SANDBOX_TMP_BYTES, SANDBOX_FILE_BYTES],
    }


def settings_hash(settings):
    """Short hash of the settings alone: rows of one model with equal hashes can be summarized together."""
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:12]


def config_hash(settings, task):
    """Short hash of the settings plus this task's prompt, harness and language spec: rows with equal hashes
    were produced under the same conditions."""
    data = {
        "settings": settings,
        "task": {k: task[k] for k in ("name", "lang", "prompt", "test")},
        "lang": LANGS[task["lang"]],
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:12]


def skipped_result(finish_reason, fail_stage):
    """The result fields of a trial that was skipped without sending a request (also a trial's starting point)."""
    return {
        "passed": 0,
        "passed_on": 0,
        "attempts": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": None,
        "seconds": 0.0,
        "usage_seconds": 0.0,
        "prompt_seconds": None,
        "finish_reason": finish_reason,
        "fail_stage": fail_stage,
    }


INT_FIELDS = ("repeat", "passed", "passed_on", "attempts")
INT_DEFAULTS = {"repeat": 1}  # values of empty or missing INT_FIELDS cells other than 0: rows of one round
# Token count columns and their value when empty: a missing reasoning count is unknown (None), not zero.
TOKEN_FIELDS = {"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": None}
FLOAT_FIELDS = ("seconds", "load_seconds")
# Number columns that are empty when unknown, also in rows from before the column existed.
OPTIONAL_FLOAT_FIELDS = ("usage_seconds", "prompt_seconds", "pp_tok_per_s")
# Trials with these finish reasons failed for reasons outside the model's reply (sandbox_error: the sandbox failed);
# --resume runs them again (apart from trials skipped by --max-length-finishes, see is_finished).
RETRY_FINISHES = ("bad_response", "disconnected", "wrong_model", "skipped", "sandbox_error")


def token_count(cell, empty):
    """A token count cell of a results file as an int, or empty for an empty cell or a count above
    MAX_ROW_TOKEN_COUNT: files written before server counts were capped can hold any number, which would overflow
    the summary's float arithmetic."""
    count = int(cell) if cell else None
    return count if count is not None and count <= MAX_ROW_TOKEN_COUNT else empty


# Columns every version of the results file has (an old "backend" column counts as "endpoint").
RESULT_COLUMNS = {"endpoint", "model", "task", "lang", "passed", "passed_on"}


def check_columns(fieldnames):
    """Raise ValueError unless a results CSV header has RESULT_COLUMNS: also a file without rows must be one."""
    columns = set(fieldnames or ())
    if "backend" in columns:
        columns.add("endpoint")
    missing = RESULT_COLUMNS - columns
    if missing:
        raise ValueError(f"not a results file (missing columns: {', '.join(sorted(missing))})")


def results_row(raw, where):
    """One results CSV record (from csv.DictReader) as a row: numeric fields converted, defaults for columns of
    newer versions, and an old "backend" column renamed to "endpoint". Raises ValueError for a record with more or
    fewer cells than the header (where names it in the message)."""
    if None in raw:  # DictReader's key for cells beyond the header
        raise ValueError(f"{where} has more cells than the header")
    if None in raw.values():  # DictReader's value for missing cells
        raise ValueError(f"{where} has fewer cells than the header")
    row = dict(raw)
    if "endpoint" not in row and "backend" in row:
        row["endpoint"] = row.pop("backend")
    convert_cells(row)
    check_row_values(row, where)
    return row


def convert_cells(row):
    """Convert a results row's numeric cells in place, filling in the defaults of columns it doesn't have."""
    for k in INT_FIELDS:
        row[k] = int(row.get(k) or INT_DEFAULTS.get(k, 0))
    for k in FLOAT_FIELDS:
        row[k] = float(row.get(k) or 0)
    fill_missing_cells(row)
    for k, empty in TOKEN_FIELDS.items():
        row[k] = token_count(row[k], empty)
    # usage_seconds is empty in rows from before the column existed; summarize falls back to an estimate for them.
    row |= {k: optional_float(row[k]) for k in OPTIONAL_FLOAT_FIELDS}


def fill_missing_cells(row):
    """Give a results row an empty cell for each column of FIELDS it doesn't have."""
    for k in FIELDS:
        if row.get(k) is None:
            row[k] = ""


def optional_float(cell):
    """A number cell that may be empty, as a float or None."""
    return float(cell) if cell else None


def check_row_values(row, where):
    """Raise ValueError (naming where) for numbers no run writes, which would break the summary's arithmetic later:
    passed other than 0 or 1, a negative count, or seconds (or a speed) that are negative, infinite or NaN."""
    check_row_counts(row, where)
    bad = next((k for k in (*FLOAT_FIELDS, *OPTIONAL_FLOAT_FIELDS) if not valid_seconds(row[k])), None)
    if bad:
        raise ValueError(f"{where}: {bad} is {row[bad]}, not a number from 0")


def check_row_counts(row, where):
    """check_row_values for the passed, passed_on, attempts and repeat columns."""
    if row["passed"] not in (0, 1):
        raise ValueError(f"{where}: passed is {row['passed']}, not 0 or 1")
    negative = next((k for k in ("passed_on", "attempts") if row[k] < 0), None)
    if negative:
        raise ValueError(f"{where}: {negative} is negative")
    if row["repeat"] < 1:
        raise ValueError(f"{where}: repeat is {row['repeat']}, not a round number from 1")


def valid_seconds(value):
    """Whether a seconds cell is empty (None) or a finite number from 0."""
    if value is None:
        return True
    return math.isfinite(value) and value >= 0


def read_results(path):
    """Rows of a results CSV, numeric fields converted. Files from older versions are accepted: missing
    columns get defaults (repeat 1, empty strings) and an old "backend" column is read as "endpoint". Raises
    ValueError for a file without RESULT_COLUMNS or with a record whose cell count doesn't match the header."""
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        check_columns(reader.fieldnames)
        return [results_row(raw, f"line {reader.line_num}") for raw in reader]


def is_finished(row):
    """Whether a results row is final; --resume runs trials that failed for reasons outside the model again. A
    trial skipped by --max-length-finishes is final: the model used up its budget, and another run would only
    give it a new one."""
    finish = row.get("finish_reason") or ""
    if finish == "skipped" and row.get("fail_stage") == "budget":
        return True
    return not (finish in RETRY_FINISHES or finish.startswith("http_"))


class Endpoint(NamedTuple):
    """One endpoint to benchmark: its name, base URL and the models to run, its results CSV and transcript directory,
    and every model ID it lists (ModelClient.served)."""

    name: str
    base: str
    models: list
    results: Path
    runs_dir: Path
    served: frozenset = frozenset()


class Run(NamedTuple):
    """What every endpoint's thread shares: the options, the tasks, the rows recorded so far and the event Ctrl-C
    sets."""

    opts: object
    tasks: list
    rows: list
    stop: threading.Event


class EndpointRun:
    """The state of one endpoint's trials: the results file writer, trial numbers and the rows recorded so far."""

    def __init__(self, endpoint, run, f, existing):
        self.endpoint, self.name, self.f = endpoint, endpoint.name, f
        self.opts, self.tasks, self.rows, self.stop = run.opts, run.tasks, run.rows, run.stop
        self.w = csv.DictWriter(f, fieldnames=FIELDS)
        # Trial numbers (the repeat column) continue after the rows already in the file, so transcripts are
        # never overwritten.
        self.numbered = Counter((r["model"], r["task"], r["config"]) for r in existing)
        self.finished = Counter((r["model"], r["task"], r["config"]) for r in existing if is_finished(r))
        self.params = json.dumps(self.opts.params, sort_keys=True, separators=(",", ":"))

    def record(self, model, task, result, model_info):
        """Number the trial, then append its row to the results file and to rows."""
        key = (model, task["name"], task["config"])
        self.numbered[key] += 1
        row = {
            "run_id": self.opts.run_id,
            "endpoint": self.name,
            "tag": self.opts.tag or "",
            "model": model,
            "task": task["name"],
            "lang": task["lang"],
            "repeat": self.numbered[key],
            **result,
            **model_info,
            "params": self.params,
            "settings": self.opts.settings_hash,
            "config": task["config"],
        }
        self.rows.append(row)
        self.w.writerow(row)
        self.f.flush()
        log(str(row))

    def skip_rest(self, model, todo, reason, model_info):
        """Record the model's remaining trials as skipped; reason is (why, finish reason, fail stage)."""
        why, finish_reason, fail_stage = reason
        log(f"{self.name}/{model}: {why}; skipping its remaining {len(todo)} trial(s)", err=True)
        for task in todo:
            self.record(model, task, skipped_result(finish_reason, fail_stage), model_info)

    def todo(self, model):
        """The model's trials to run, in round-major order: one round (a trial of every task) finishes before
        the next one starts. With --resume, trials already finished in the results file are left out."""
        opts = self.opts
        return [
            task
            for rep in range(opts.repeat)
            for task in self.tasks
            if not opts.resume or self.finished[(model, task["name"], task["config"])] <= rep
        ]

    def run_models(self):
        """Run every model's trials. A server that stays unreachable, a failed --before-model command, a sandbox that
        stopped working or Ctrl-C stops the endpoint."""
        dirs = model_dirs(self.endpoint.models)
        try:
            for model in self.endpoint.models:
                self.run_model(model, dirs[model])
        except ServerDown as e:
            log(f"{self.name}: server unreachable ({e}); stopping this endpoint", err=True)
        except BeforeModelFailed as e:
            log(
                f"{e}\n{self.name}: stopping this endpoint; the trials it didn't run have no rows, so --resume runs "
                "them once the command works",
                err=True,
            )
        except SandboxUnavailable as e:
            log(
                f"{self.name}: the sandbox stopped working:\n{clip(str(e), 2000)}\n{self.name}: stopping this "
                "endpoint; the trials it didn't run have no rows, so --resume runs them once the sandbox works",
                err=True,
            )
        except Interrupted:
            pass

    def run_model(self, model, model_dir):
        """Load the model and run its remaining trials."""
        name, opts = self.name, self.opts
        todo, total = self.todo(model), opts.repeat * len(self.tasks)
        if not todo:
            log(f"{name}/{model}: all {total} trial(s) already in {self.endpoint.results}; skipping", err=True)
            return
        if len(todo) < total:
            log(f"{name}/{model}: resuming, {len(todo)} of {total} trial(s) to go", err=True)
        client = ModelClient(f"{name}/{model}", self.endpoint.base, model, opts, self.stop, self.endpoint.served)
        if opts.before_model:
            env = {"LLM_BENCH_ENDPOINT": name, "LLM_BENCH_URL": client.base, "LLM_BENCH_MODEL": model}
            run_before_model(client.label, opts.before_model, env, self.stop)
        model_info, error = prepare_model(client)
        if error:
            self.skip_rest(model, todo, (f"loading failed ({error})", error, "load"), model_info)
            return
        self.run_trials(client, model_dir, todo, model_info)

    def run_trials(self, client, model_dir, todo, model_info):
        """Run the model's trials in todo, stopping early after too many request errors in a row or replies that hit
        --max-tokens (skip_reason)."""
        model_errors = 0  # consecutive trials that ended in a request error
        length_finishes = 0  # trials whose last reply hit --max-tokens
        finish = None  # the last trial's finish reason
        for i, task in enumerate(todo):
            reason = self.skip_reason(model_errors, length_finishes, finish)
            if reason:
                self.skip_rest(client.model, todo[i:], reason, model_info)
                return
            result = self.run_trial(client, model_dir, task)
            finish = result["finish_reason"]
            model_errors = model_errors + 1 if is_model_error(finish) else 0
            length_finishes += finish == "length"
            self.record(client.model, task, result, model_info)
            if finish == "sandbox_error":
                self.require_sandbox()

    def require_sandbox(self):
        """After a trial's sandbox failed: raise SandboxUnavailable unless a trivial command runs in the sandbox again
        (the failure was transient), so a broken sandbox doesn't cost a request for every trial left."""
        problem = sandbox_problem()
        if self.stop.is_set():  # Ctrl-C stops the check's sandbox too
            raise Interrupted
        if problem is not None:
            raise SandboxUnavailable(problem)

    def skip_reason(self, model_errors, length_finishes, finish):
        """Why to skip the model's remaining trials, as skip_rest's (why, finish reason, fail stage), or None.
        finish is the last trial's finish reason: after a reply from another model, the requested one is gone."""
        if finish == "wrong_model":
            return "the server answered with another model", "skipped", "request"
        if model_errors >= MAX_MODEL_ERRORS:
            return f"{model_errors} request errors in a row", "skipped", "request"
        limit = self.opts.max_length_finishes
        if limit and length_finishes >= limit:
            return f"{length_finishes} replies hit --max-tokens", "skipped", "budget"
        return None

    def run_trial(self, client, model_dir, task):
        """Run one trial of task, keeping its transcript under the trial's own directory."""
        repeat = self.numbered[(client.model, task["name"], task["config"])] + 1
        label = f"{client.label}/{task['name']}" + (f"#{repeat}" if self.opts.repeat > 1 else "")
        # Trial numbers restart for each config, so it's part of the path: no trial can replace the transcript
        # of another config's trial.
        taskdir = self.endpoint.runs_dir / model_dir / task["name"] / task["config"] / f"repeat_{repeat}"
        return Trial(client._replace(label=label), task, taskdir).run()


def nonempty_file(path):
    """Whether path exists and isn't empty."""
    return path.exists() and path.stat().st_size > 0


def run_endpoint(endpoint, run):
    """Run run.opts.repeat rounds of trials for each model of one endpoint (with --resume, only the trials not yet
    finished in its results file). Appends each row to the results file (and to run.rows) as it completes."""
    new_file = not nonempty_file(endpoint.results)
    existing = [] if new_file else [r for r in read_results(endpoint.results) if r["endpoint"] == endpoint.name]
    # Rows are written as they complete, so an aborted run keeps every finished trial.
    with open(endpoint.results, "a", newline="", encoding="utf-8") as f:
        endpoint_run = EndpointRun(endpoint, run, f, existing)
        if new_file:
            endpoint_run.w.writeheader()
            f.flush()
        endpoint_run.run_models()


def new_run_id(now=None):
    """UTC start time with milliseconds, e.g. 20261107T202918.123Z: sorts by time, and runs started in the same
    second still get different IDs (newest_configs orders task versions by it)."""
    now = now or datetime.now(UTC)
    return f"{now:%Y%m%dT%H%M%S}.{now.microsecond // 1000:03d}Z"


def run_order(row):
    """A row's run_id in a form that sorts by time ("" without one): older versions wrote whole seconds."""
    run_id = row.get("run_id") or ""
    if run_id.endswith("Z") and "." not in run_id:
        run_id = run_id[:-1] + ".000Z"
    return run_id


def newest_configs(rows):
    """{(settings, task): config of the task's newest version}: the config of its rows from the latest run_id
    (row order breaks ties, e.g. for old files without run_id)."""
    newest = {}
    for i, r in enumerate(rows):
        key = (r.get("settings") or "", r["task"])
        rank = (run_order(r), i)
        if key not in newest or rank > newest[key][0]:
            newest[key] = (rank, r.get("config"))
    return {key: config for key, (_, config) in newest.items()}


def ended_with_reply(row):
    """Whether a trial's last request got a reply: not a request error, a timeout or a skipped trial. Throughput
    only counts these, so time spent waiting for a reply that never came doesn't lower it."""
    finish = row.get("finish_reason") or ""
    return not (is_model_error(finish) or finish in ("timeout", "skipped"))


def newest_rows(rows):
    """{(endpoint, tag, model, settings): {task: rows}} of the rows of each task's newest version, and the number of
    rows of other versions that were dropped."""
    newest = newest_configs(rows)
    tasks_by_group = {}
    dropped = 0
    for r in rows:
        settings = r.get("settings") or ""
        if r.get("config") != newest[(settings, r["task"])]:
            dropped += 1
            continue
        group = tasks_by_group.setdefault((r["endpoint"], r.get("tag") or "", r["model"], settings), {})
        group.setdefault(r["task"], []).append(r)
    return tasks_by_group, dropped


def throughput(trials):
    """Completion tokens per second of the replies that reported them, or None without any (see summarize)."""
    measured = [(r["completion_tokens"], r["usage_seconds"]) for r in trials if r.get("usage_seconds") is not None]
    measured += [
        (r["completion_tokens"], r["seconds"])
        for r in trials
        if r.get("usage_seconds") is None and ended_with_reply(r) and r["completion_tokens"] > 0
    ]
    usage_seconds = sum(sec for _, sec in measured)
    tokens = sum(tokens for tokens, _ in measured)
    return tokens / usage_seconds if usage_seconds and tokens else None


def complete_mean(tasks, key):
    """A per-round mean of the column key (reasoning_tokens, prompt_seconds), summed over tasks ({task: rows}), or None
    unless every trial with a reply has a value (see summarize)."""
    with_replies = [r for task_rows in tasks.values() for r in task_rows if got_reply(r)]
    if not with_replies or any(r.get(key) is None for r in with_replies):
        return None
    return sum(row_mean(task_rows, key) for task_rows in tasks.values())


def generation_speed(trials):
    """Completion tokens per second after the first token, over the trials whose prompt_seconds is known (see
    summarize), or None without any."""
    measured = [
        (r["completion_tokens"], r["usage_seconds"] - r["prompt_seconds"])
        for r in trials
        if r.get("prompt_seconds") is not None and r.get("usage_seconds") is not None
    ]
    seconds = sum(sec for _, sec in measured)
    tokens = sum(tokens for tokens, _ in measured)
    return tokens / seconds if seconds > 0 and tokens else None


def prompt_processing_speed(trials):
    """The mean of the trials' pp_tok_per_s over their runs (each run measures it once per model), or None without
    any."""
    by_run = {r.get("run_id"): r["pp_tok_per_s"] for r in trials if r.get("pp_tok_per_s") is not None}
    return sum(by_run.values()) / len(by_run) if by_run else None


def got_reply(row):
    """Whether a trial got at least one reply, including one that got replies and then a request error (a request
    error ends a trial, so every attempt before the last got a reply): its completion tokens count, so its unknown
    reasoning tokens can't count as zero."""
    return ended_with_reply(row) or (row.get("attempts") or 0) > 1


def row_mean(rows, key):
    """The mean of a numeric column over rows, an empty cell (None) counting as 0."""
    return sum(r.get(key) or 0 for r in rows) / len(rows)


def add_task_scores(g, task, task_rows):
    """Add one task's trials (rows from different rounds) to the group's scores, means and per-task counts."""
    n = len(task_rows)
    passed_first = sum(r["passed_on"] == 1 for r in task_rows)
    passed = sum(r["passed"] for r in task_rows)
    p1, p = passed_first / n, passed / n
    g["p1"] += p1
    g["pass"] += p
    g["var1"] += pass_variance(p1, n)
    g["var"] += pass_variance(p, n)
    g["pt"] += row_mean(task_rows, "prompt_tokens")
    g["ct"] += row_mean(task_rows, "completion_tokens")
    g["s"] += row_mean(task_rows, "seconds")
    g["ps"] += sum(r.get("seconds") or 0 for r in task_rows if r["passed"]) / n
    lang = task_rows[0]["lang"]
    g["per_task"][task] = {"lang": lang, "trials": n, "passed": passed, "passed_on_first": passed_first}
    g["load"] = max(g["load"], *(r.get("load_seconds") or 0.0 for r in task_rows))
    g["langs"][lang][0] += p
    g["langs"][lang][1] += 1
    g["trials"].append(n)


def pass_variance(p, n):
    """The variance of one round's pass of a task (a Bernoulli variable) from n trials with pass rate p: an unbiased
    estimate, 0 for a single trial. A round's score is the sum of these variables."""
    return p * (1 - p) * (n / (n - 1) if n > 1 else 0.0)


def scored_trials(task_rows):
    """The trials a task is scored on. A row of a trial that failed for reasons outside the model's reply (a request
    error, a skipped trial: the ones --resume runs again) is left out when a later run has a trial of the task to
    take its place, as --resume's retry does; each later trial replaces one such row, the oldest first. Otherwise
    it counts, as failed: within one run, or with nothing to replace it, it's a round the model didn't pass."""
    by_run = defaultdict(list)
    for r in task_rows:
        by_run[run_order(r)].append(r)
    unfinished, replaced = [], set()
    for run in sorted(by_run):
        run_rows = by_run[run]
        replaced.update(id(r) for r, _ in zip(unfinished, run_rows, strict=False))
        unfinished = unfinished[len(run_rows) :] + [r for r in run_rows if not is_finished(r)]
    return [r for r in task_rows if id(r) not in replaced]


def context_status(trials):
    """A group's context check result: a failed check if any of its scored trials ran under one (the last such
    result), otherwise "ok" if a check passed, otherwise "unchecked"."""
    statuses = [r["context"] for r in trials if r.get("context")]
    failed = [s for s in statuses if s not in ("ok", "unchecked")]
    if failed:
        return failed[-1]
    return "ok" if "ok" in statuses else "unchecked"


def summarize(rows):
    """Aggregate rows per (endpoint, tag, model, settings): tags separate runs that differ in something the settings
    hash can't see (e.g. the server's runtime). Every model with the same settings is scored on the same
    (newest) version of each task: rows of other versions are dropped, so a model without trials of a task's
    newest version is scored without that task. Several rows of a task are trials in different rounds.
    Throughput ("tps") is completion tokens per second of the replies that reported them (usage_seconds); None
    without any. Rows from before usage_seconds existed count if they ended with a reply that reported usage
    (a reply has at least one token, so 0 means the server didn't say), with all their reply time.
    Reasoning tokens ("rt") are a mean per round like completion tokens, but only when every trial that got a reply
    reported them (otherwise None: a partial count would be on another scale than completion tokens). Prompt seconds
    ("prompt_s", the time to the first token of streamed replies) are a mean per round under the same rule.
    Generation speed ("gtps") is completion tokens per second after the first token, from the trials that have
    prompt_seconds (usage_seconds minus prompt_seconds); None without any. Prompt processing speed ("pp") is the
    context check's prompt tokens per second (pp_tok_per_s), averaged over runs; None without any.
    Rows of failed requests that a later run replaced are left out (scored_trials); "retried" counts them.
    Seconds per pass ("spp") is reply time divided by passes, both per round, so the time of failed trials counts
    and passing more tasks lowers it; None without passes. Seconds per passing trial ("pps") divides only the time
    of passed trials (per round, "ps") by the passes, so failed trials (timeouts, replies cut off at the token
    limit) don't count; None without passes.
    Returns (groups, dropped row count)."""
    tasks_by_group, dropped = newest_rows(rows)
    groups = []
    for (endpoint, tag, model, settings), all_tasks in tasks_by_group.items():
        tasks = {task: scored_trials(task_rows) for task, task_rows in all_tasks.items()}
        trials = [r for task_rows in tasks.values() for r in task_rows]
        g = {
            "endpoint": endpoint,
            "tag": tag,
            "model": model,
            "settings": settings,
            "n": len(tasks),
            "p1": 0.0,
            "pass": 0.0,
            "var1": 0.0,
            "var": 0.0,
            "pt": 0.0,
            "ct": 0.0,
            "s": 0.0,
            "ps": 0.0,
            "load": 0.0,
            "langs": defaultdict(lambda: [0.0, 0]),
            "trials": [],
            "tasks": set(tasks),
            "context": context_status(trials),
            "retried": sum(len(task_rows) for task_rows in all_tasks.values()) - len(trials),
            "per_task": {},
            "tps": throughput(trials),
            "rt": complete_mean(tasks, "reasoning_tokens"),
            "prompt_s": complete_mean(tasks, "prompt_seconds"),
            "gtps": generation_speed(trials),
            "pp": prompt_processing_speed(trials),
        }
        for task, task_rows in tasks.items():
            add_task_scores(g, task, task_rows)
        g["spp"] = g["s"] / g["pass"] if g["pass"] else None
        g["pps"] = g["ps"] / g["pass"] if g["pass"] else None
        groups.append(g)
    return groups, dropped


def task_set_gaps(groups):
    """[(group, sorted missing tasks)] for models scored on fewer tasks than others with the same settings."""
    by_settings = defaultdict(set)
    for g in groups:
        by_settings[g["settings"]] |= g["tasks"]
    return [
        (g, sorted(by_settings[g["settings"]] - g["tasks"])) for g in groups if by_settings[g["settings"]] - g["tasks"]
    ]


def lang_order(lang):
    """Sort key for language names: LANGS order, unknown languages last."""
    return list(LANGS).index(lang) if lang in LANGS else len(LANGS)


def summary_layout(groups):
    """What the summary tables show: whether there are several rounds, an endpoint column (with one endpoint, it's
    printed above the table instead), a tag column, a settings column (each only with several values), reasoning
    tokens, the times of streamed replies (prompt seconds and generation speed), throughput (only when some model
    has no generation speed: for the others, prompt seconds, completion tokens and generation speed already give
    it, but in a mixed table it's the speed every model has), and the languages that were run. The prompt
    processing speed is only in the summary CSV: one synthetic near-full-context prompt per model and run, unlike
    the task replies' prompt_s."""
    return {
        "repeated": any(n > 1 for g in groups for n in g["trials"]),
        "show_endpoint": several(groups, "endpoint"),
        "show_tag": several(groups, "tag"),
        "show_settings": several(groups, "settings"),
        "reasoning": any_known(groups, "rt"),
        "streamed": any_known(groups, "prompt_s", "gtps"),
        "throughput": not all_known(groups, "gtps"),
        "langs": sorted({lang for g in groups for lang in g["langs"]}, key=lang_order),
    }


def several(groups, key):
    """Whether the groups have more than one value of key."""
    return len({g[key] for g in groups}) > 1


def all_known(groups, key):
    """Whether every group has a value (not None) for key."""
    return all(g[key] is not None for g in groups)


def any_known(groups, *keys):
    """Whether any group has a value (not None) for any of the keys."""
    return any(g[k] is not None for g in groups for k in keys)


MAX_LABEL_CHARS = 60  # longest endpoint or model name shown in summary tables and notes; longer ones end in "…"
# Characters Markdown would read as markup in a table cell: links, images, HTML, code, emphasis (an "_" only at a word
# boundary, since GFM ignores it inside words), strikethrough, entities and the cell separator.
MARKDOWN_SPECIAL_RE = re.compile(r"[\\`*\[\]<>()!|~&]|(?<![0-9A-Za-z])_|_(?![0-9A-Za-z])")


def display_label(text):
    """An endpoint or model name for the summary: characters that aren't printable escaped (printable) and cut to
    MAX_LABEL_CHARS, so names from results files can't change the terminal or blow up every row's width."""
    text = printable(text, keep="")
    return text if len(text) <= MAX_LABEL_CHARS else text[: MAX_LABEL_CHARS - 1] + "…"


def markdown_escape(text):
    """text with each character Markdown would read as markup backslash-escaped, so it renders as written."""
    return MARKDOWN_SPECIAL_RE.sub(lambda m: "\\" + m.group(), text)


def spreadsheet_safe(text):
    """A text cell or header for the summary CSV: a leading "'" when it starts with a character spreadsheets read as
    the start of a formula (=, +, -, @, tab, carriage return), so they show it as text."""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def group_label(g, layout):
    """A model in notes and column headers: endpoint/model (just the model when the table has no endpoint column),
    plus (tag) and [settings] when the table has those columns; a run without a tag shows as (-)."""
    label = display_label(g["model"])
    label = f"{display_label(g['endpoint'])}/{label}" if layout["show_endpoint"] else label
    label += f" ({display_label(g['tag']) or '-'})" if layout["show_tag"] else ""
    return label + (f" [{display_label(g['settings'])}]" if layout["show_settings"] else "")


def has_spread(g):
    """Whether the group's spread can be estimated: every task needs at least two trials (one trial of a task says
    nothing about its variance, so counting it as zero would make the spread look smaller than it is)."""
    return min(g["trials"]) > 1


SCORE_VARIANCE = {"p1": "var1", "pass": "var"}  # the group key of each pass count's variance


def score_cell(g, key, repeated):
    """The group's pass count g[key] ("p1" or "pass"): mean±sd/n with several rounds (mean/n when the spread can't
    be estimated), otherwise count/n."""
    value, n = g[key], g["n"]
    if not repeated:
        return f"{round(value)}/{n}"
    return f"{value:.1f}±{math.sqrt(g[SCORE_VARIANCE[key]]):.1f}/{n}" if has_spread(g) else f"{value:.1f}/{n}"


def lang_cell(lang_counts, repeated):
    """A per-language pass count: the mean with several rounds, otherwise the count, out of n."""
    value, n = lang_counts
    return f"{value:.1f}/{n}" if repeated else f"{round(value)}/{n}"


def label_cells(g, layout):
    """The text cells that start a model's row of the summary table: [endpoint], [tag], model, [settings]."""
    cells = [display_label(g["endpoint"])] if layout["show_endpoint"] else []
    cells += [display_label(g["tag"]) or "-"] if layout["show_tag"] else []
    cells.append(display_label(g["model"]))
    return cells + ([display_label(g["settings"])] if layout["show_settings"] else [])


def summary_row(g, layout):
    """One model's row of the summary table as display strings."""
    repeated = layout["repeated"]
    cells = label_cells(g, layout)
    if repeated:
        lo, hi = min(g["trials"]), max(g["trials"])
        cells.append(str(lo) if lo == hi else f"{lo}-{hi}")
    cells += [score_cell(g, "p1", repeated), score_cell(g, "pass", repeated)]
    cells += [lang_cell(g["langs"][lang], repeated) if lang in g["langs"] else "-" for lang in layout["langs"]]
    cells += [f"{g['pt']:.0f}", f"{g['ct']:.0f}"]
    if layout["reasoning"]:
        cells.append("-" if g["rt"] is None else f"{g['rt']:.0f}")
    cells.append(f"{g['s']:.1f}")
    if layout["streamed"]:
        cells.append(optional_cell(g["prompt_s"]))
    cells += [optional_cell(g["spp"]), optional_cell(g["pps"])]
    if layout["throughput"]:
        cells.append(optional_cell(g["tps"]))
    if layout["streamed"]:
        cells.append(optional_cell(g["gtps"]))
    cells.append(f"{g['load']:.1f}")
    return cells


def optional_cell(value):
    """A summary number with one decimal, or "-" when it's unknown (None)."""
    return "-" if value is None else f"{value:.1f}"


def summary_cells(groups, layout):
    """The summary as display strings: (header, rows, number of leading text columns)."""
    text = (["endpoint"] if layout["show_endpoint"] else []) + (["tag"] if layout["show_tag"] else []) + ["model"]
    text += ["settings"] if layout["show_settings"] else []
    header = (
        text
        + (["rounds"] if layout["repeated"] else [])
        + ["pass@1", "passed", *map(display_label, layout["langs"]), "prompt_tok", "compl_tok"]
        + (["reason_tok"] if layout["reasoning"] else [])
        + ["sec"]
        + (["prompt_s"] if layout["streamed"] else [])
        + ["s/pass", "pass_sec"]
        + (["tok/s"] if layout["throughput"] else [])
        + (["gen_tok/s"] if layout["streamed"] else [])
        + ["load"]
    )
    return header, [summary_row(g, layout) for g in groups], len(text)


def summary_records(groups, layout):
    """The summary as CSV records: plain numbers, empty where a value is unknown (the spread, too, unless every
    task has several trials)."""

    def num(value, digits):
        return "" if value is None else round(value, digits)

    records = []
    for g in groups:
        spread = has_spread(g)
        rec = {
            "endpoint": spreadsheet_safe(g["endpoint"]),
            "tag": spreadsheet_safe(g["tag"]),
            "model": spreadsheet_safe(g["model"]),
            "settings": spreadsheet_safe(g["settings"]),
            "tasks": g["n"],
            "rounds_min": min(g["trials"]),
            "rounds_max": max(g["trials"]),
            "pass1": num(g["p1"], 3),
            "pass1_sd": round(math.sqrt(g["var1"]), 3) if spread else "",
            "passed": num(g["pass"], 3),
            "passed_sd": round(math.sqrt(g["var"]), 3) if spread else "",
        }
        for lang in layout["langs"]:
            passed, n = g["langs"].get(lang, (None, 0))  # .get: langs is a defaultdict
            rec[spreadsheet_safe(lang)], rec[spreadsheet_safe(f"{lang}_tasks")] = num(passed, 3), n
        rec |= {
            "prompt_tokens": num(g["pt"], 1),
            "completion_tokens": num(g["ct"], 1),
            "reasoning_tokens": num(g["rt"], 1),
            "seconds": num(g["s"], 2),
            "prompt_seconds": num(g["prompt_s"], 2),
            "seconds_per_pass": num(g["spp"], 2),
            "pass_seconds": num(g["pps"], 2),
            "tok_per_s": num(g["tps"], 1),
            "gen_tok_per_s": num(g["gtps"], 1),
            "pp_tok_per_s": num(g["pp"], 1),
            "load_seconds": num(g["load"], 2),
        }
        records.append(rec)
    return records


def task_order(groups):
    """Every task of the groups, in language order, then by name."""
    tasks = {task: info["lang"] for g in groups for task, info in g["per_task"].items()}
    return sorted(tasks, key=lambda task: (lang_order(tasks[task]), task))


def per_task_cells(groups, layout):
    """The task x model table as display strings: passes/trials per task and model, "-" without trials."""
    header = ["task"] + [group_label(g, layout) for g in groups]
    body = [
        [display_label(task)]
        + [
            f"{g['per_task'][task]['passed']}/{g['per_task'][task]['trials']}" if task in g["per_task"] else "-"
            for g in groups
        ]
        for task in task_order(groups)
    ]
    return header, body, 1


def per_task_records(groups):
    """The task x model table as CSV records in long form: one per model and task."""
    return [
        {
            "endpoint": spreadsheet_safe(g["endpoint"]),
            "tag": spreadsheet_safe(g["tag"]),
            "model": spreadsheet_safe(g["model"]),
            "settings": spreadsheet_safe(g["settings"]),
            "task": spreadsheet_safe(task),
            **g["per_task"][task],
        }
        for g in groups
        for task in task_order([g])
    ]


def summary_notes(groups, dropped, layout, escape=str):
    """Explanations and warnings to print under the summary; escape is applied to the model labels in them (for
    Markdown)."""
    return [
        *round_notes(groups, layout, escape),
        *left_out_notes(groups, dropped),
        *comparability_warnings(groups, layout, escape),
    ]


def round_notes(groups, layout, escape):
    """summary_notes on what the cells mean with several rounds."""
    if not layout["repeated"]:
        return []
    notes = [
        "with several rounds: mean passes per round ± the standard deviation of one round's score; "
        "tokens and seconds are means per round"
    ]
    unspread = [escape(group_label(g, layout)) for g in groups if not has_spread(g)]
    if unspread:
        notes.append(f"no ± for {', '.join(unspread)}: some tasks have only one trial, so the spread is unknown")
    return notes


def left_out_notes(groups, dropped):
    """summary_notes on rows that weren't scored: dropped is the number from older versions of a task."""
    notes = []
    if dropped:
        notes.append(
            f"{dropped} row(s) from older versions of a task were left out: models with the same settings "
            "are scored on each task's newest version"
        )
    retried = sum(g["retried"] for g in groups)
    if retried:
        notes.append(
            f"{retried} row(s) of trials that ended in a request error or were skipped were left out: a later run "
            "(e.g. --resume) ran those trials again"
        )
    return notes


def comparability_warnings(groups, layout, escape):
    """summary_notes warning about scores that aren't comparable or may be cut off."""
    notes = []
    missing = [f"{escape(group_label(g, layout))} (missing {', '.join(tasks)})" for g, tasks in task_set_gaps(groups)]
    if missing:
        notes.append(
            "warning: models with the same settings were scored on different tasks, so their scores "
            f"aren't comparable: {', '.join(missing)}"
        )
    failed = [
        f"{escape(group_label(g, layout))} ({g['context']})" for g in groups if g["context"] not in ("ok", "unchecked")
    ]
    if failed:
        notes.append(f"warning: context check failed, results may be cut off: {', '.join(failed)}")
    return notes


def text_table(header, body, text_columns):
    """A terminal table: text columns left-aligned, the rest right-aligned."""
    widths = [max(len(cells[i]) for cells in (header, *body)) for i in range(len(header))]

    def line(cells):
        return " ".join(
            c.ljust(w) if i < text_columns else c.rjust(w) for i, (c, w) in enumerate(zip(cells, widths, strict=True))
        ).rstrip()

    return "\n".join(line(cells) for cells in (header, *body))


def markdown_table(header, body, text_columns):
    """A Markdown (GFM) pipe table: text columns left-aligned, the rest right-aligned. The header and the text
    columns are escaped (markdown_escape), so names render as written; the numbers need no escaping."""

    def line(cells, text):
        return "| " + " | ".join(markdown_escape(c) if i < text else c for i, c in enumerate(cells)) + " |"

    rule = ["---" if i < text_columns else "---:" for i in range(len(header))]
    return "\n".join([line(header, len(header)), line(rule, 0), *(line(cells, text_columns) for cells in body)])


def print_summary(rows, fmt="table", per_task=False):
    """Print the per-endpoint and per-model pass table for result rows (means and spread over rounds) as a terminal
    table ("table"), Markdown or CSV. With one endpoint, the tables leave it out and it's printed above them (CSV
    keeps the column). per_task adds a task x model table; in CSV it's printed instead of the summary (one CSV per
    output), and notes go to stderr so stdout stays a valid CSV file."""
    if not rows:
        print("\nno results", file=sys.stderr if fmt == "csv" else sys.stdout)
        return
    groups, dropped = summarize(rows)
    groups.sort(key=lambda g: (-g["pass"], -g["p1"], g["ct"]))
    layout = summary_layout(groups)
    escape = markdown_escape if fmt == "markdown" else str
    notes = summary_notes(groups, dropped, layout, escape)
    if fmt == "csv":
        records = per_task_records(groups) if per_task else summary_records(groups, layout)
        w = csv.DictWriter(sys.stdout, fieldnames=list(records[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(records)
        for note in notes:
            print(note, file=sys.stderr)
        return
    render = markdown_table if fmt == "markdown" else text_table
    if not layout["show_endpoint"]:
        print(f"\nendpoint: {escape(display_label(groups[0]['endpoint']))}")
    print("\n" + render(*summary_cells(groups, layout)))
    for note in notes:
        print(f"\n{note}")
    if per_task:
        print("\n" + render(*per_task_cells(groups, layout)))


def finite_float(value):
    """argparse type: a finite float (JSON has no NaN or infinity)."""
    number = float(value)
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError(f"must be a finite number, got {value!r}")
    return number


def same_json_value(a, b):
    """Whether two request parameter values are the same JSON value: False and 0 (or True and 1) aren't, also
    inside lists and objects, where Python's == would treat them as equal."""
    if is_json_number(a) and is_json_number(b):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list | dict):
        return same_json_items(a, b)
    return a == b


def same_json_items(a, b):
    """same_json_value for two lists or two dicts: the same items (or keys), with the same JSON values."""
    if isinstance(a, list):
        return len(a) == len(b) and all(map(same_json_value, a, b))
    return a.keys() == b.keys() and all(same_json_value(a[key], b[key]) for key in a)


def is_json_number(value):
    """Whether value is an int or a float, not a bool."""
    return type(value) in (int, float)


def reject_constant(name):
    """json.loads parse_constant hook: NaN and Infinity aren't JSON, and a server can't parse them."""
    raise argparse.ArgumentTypeError(f"{name} isn't valid JSON (use a finite number or a string)")


def finite_json_float(text):
    """json.loads parse_float hook: a number too large for a float (1e400) would be sent as Infinity."""
    number = float(text)
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError(f"{text} is too large (use a finite number or a string)")
    return number


def parse_param(spec):
    """KEY=VALUE -> (key, value); VALUE is parsed as JSON if possible (numbers, true/false, lists), else a string.
    NaN, Infinity and numbers that overflow to it are refused: they would make the request invalid JSON."""
    key, sep, value = spec.partition("=")
    if not sep or not key:
        raise argparse.ArgumentTypeError(f"expected KEY=VALUE, got {spec!r}")
    try:
        return key, json.loads(value, parse_constant=reject_constant, parse_float=finite_json_float)
    except json.JSONDecodeError:
        return key, value


def parse_command(spec):
    """argparse type for --before-model: split CMD like a POSIX shell would (no shell runs it) and check that
    the program exists, so a typo fails before the run starts."""
    try:
        argv = shlex.split(spec)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"{e}: {spec!r}") from e
    if not argv:
        raise argparse.ArgumentTypeError("empty command")
    if shutil.which(argv[0]) is None:
        raise argparse.ArgumentTypeError(f"program not found: {argv[0]}")
    return argv


def positive_int(value):
    """argparse type: an integer >= 1."""
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {n}")
    return n


EPILOG = """\
examples:
  %(prog)s http://localhost:11434/v1                       # Ollama
  %(prog)s localhost:1234                                  # LM Studio (/v1 is added)
  %(prog)s box1=gpu-box-1:11434 box2=gpu-box-2:1234        # two servers in parallel
  %(prog)s localhost:8080 -m 'qwen*' --task 'py_*' --task 'rust_*'
  %(prog)s localhost:11434 --tasks-dir ~/my-tasks           # private tasks instead of the built-in ones
  %(prog)s --list-tasks

Endpoints can also be given in the LLM_BENCH_ENDPOINTS environment variable (space-separated).
The API key is read from --api-key, LLM_BENCH_API_KEY or OPENAI_API_KEY, in that order.
"""


def parse_args():
    """Parse and validate the command line (endpoints may also come from LLM_BENCH_ENDPOINTS)."""
    ap = argument_parser()
    args = ap.parse_args()
    try:
        complete_args(args)
    except ValueError as e:
        ap.error(str(e))
    return args


def argument_parser():
    """The command-line parser."""
    ap = argparse.ArgumentParser(
        description="Benchmark LLMs served over an OpenAI-compatible API on Python, C, C++, Rust, Go, TypeScript, "
        "x86-64 assembly, Bash and terminal tasks. Generated code is built and tested in a sandbox.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    for add_args in (add_selection_args, add_request_args, add_trial_args, add_summary_args, add_run_args):
        add_args(ap)
    return ap


def add_selection_args(ap):
    """Add the endpoint, model and task selection options to the argument parser ap."""
    ap.add_argument(
        "endpoints",
        nargs="*",
        metavar="[NAME=]URL",
        help="OpenAI-compatible base URL(s), e.g. http://localhost:11434/v1. NAME labels the "
        "endpoint in output (default: HOST_PORT). Multiple endpoints run in parallel",
    )
    ap.add_argument(
        "-m",
        "--model",
        action="append",
        default=[],
        metavar="PATTERN",
        help="run only models whose ID matches PATTERN: an exact ID or a shell glob such as "
        "'google/gemma-4-12b*' (quote it). Repeatable. Default: all models except "
        'embedding and vision-language ("vl") models',
    )
    ap.add_argument(
        "--task",
        action="append",
        default=[],
        metavar="PATTERN",
        help="run only tasks whose name matches PATTERN (shell glob, e.g. 'py_*'). Repeatable",
    )
    ap.add_argument("--list-tasks", action="store_true", help="list task names and exit")
    ap.add_argument(
        "--tasks-dir",
        action="append",
        type=Path,
        default=[],
        metavar="DIR",
        help="load tasks from DIR (same layout as the built-in tasks/ directory) instead of the "
        "built-in tasks. Repeatable; also pass the built-in directory to combine them",
    )


def add_request_args(ap):
    """Add the options for the API key and what each request sends to the argument parser ap."""
    ap.add_argument(
        "--api-key",
        help="bearer token sent to every endpoint; other local users can see command-line arguments, so prefer "
        "LLM_BENCH_API_KEY",
    )
    ap.add_argument(
        "--timeout",
        type=positive_int,
        default=DEFAULT_TIMEOUT_S,
        metavar="SEC",
        help="per-request timeout; must cover model load time plus generating max tokens "
        "on the slowest model (default: %(default)s)",
    )
    ap.add_argument(
        "--max-tokens",
        type=positive_int,
        default=DEFAULT_MAX_TOKENS,
        metavar="N",
        help="completion token limit per request; prompt (up to ~9k tokens with feedback) + N "
        "must fit in the model's context window (default: %(default)s)",
    )
    ap.add_argument(
        "--attempts",
        type=positive_int,
        default=DEFAULT_ATTEMPTS,
        metavar="N",
        help="1 = no feedback; N = first attempt + N-1 retries with build/test output as "
        "feedback (default: %(default)s)",
    )
    ap.add_argument(
        "--temperature",
        type=finite_float,
        metavar="T",
        help="sampling temperature (default: the server's/model's default); same as --param temperature=T",
    )
    ap.add_argument(
        "--param",
        action="append",
        type=parse_param,
        default=[],
        metavar="KEY=VALUE",
        help="extra request parameter, e.g. top_p=0.9 or seed=1 (VALUE is parsed as JSON when "
        "possible). Repeatable. Recorded in the results",
    )
    ap.add_argument(
        "--no-stream",
        dest="stream",
        action="store_false",
        help="don't stream replies (for servers that stream without reporting token usage); without streaming, "
        "the time to the first token (prompt_seconds) isn't measured",
    )


def add_trial_args(ap):
    """Add the options for which trials run to the argument parser ap."""
    ap.add_argument(
        "--repeat",
        type=positive_int,
        default=1,
        metavar="K",
        help="run K rounds: K trials of every task per model, to measure how much results vary (default: 1)",
    )
    ap.add_argument(
        "--resume",
        action="store_true",
        help="skip trials that already have a finished row with the same settings and task version in "
        "the results file; trials that failed on request errors are run again",
    )
    ap.add_argument(
        "--max-length-finishes",
        type=positive_int,
        metavar="K",
        help="skip a model's remaining trials after K of its trials ended with a reply cut off at "
        "--max-tokens (default: never)",
    )


def add_summary_args(ap):
    """Add the --summary mode options to the argument parser ap."""
    ap.add_argument(
        "--summary",
        nargs="+",
        type=Path,
        metavar="CSV",
        help="print the summary table of existing results files and exit (no endpoint needed)",
    )
    ap.add_argument(
        "--format",
        choices=("table", "markdown", "csv"),
        help="with --summary: print the summary as a terminal table (default), Markdown or CSV",
    )
    ap.add_argument(
        "--per-task",
        action="store_true",
        help="with --summary: also print a task x model table of passes per trial (with --format csv: "
        "instead of the summary, one row per model and task)",
    )


def add_run_args(ap):
    """Add the model preparation and output options to the argument parser ap."""
    ap.add_argument(
        "--no-context-check",
        dest="context_check",
        action="store_false",
        help="skip checking that each model's context holds a worst-case trial (saves one long prompt per model)",
    )
    ap.add_argument(
        "--before-model",
        type=parse_command,
        metavar="CMD",
        help="run CMD on this machine before each model is loaded and wait for it, e.g. "
        "'lms unload --all --host gpu-box' so the previous model is out of memory. Split like a shell "
        "command but run without a shell; gets LLM_BENCH_ENDPOINT, LLM_BENCH_URL and LLM_BENCH_MODEL in its "
        "environment; with several endpoints it must act only on that endpoint's server. A failure stops the "
        "endpoint",
    )
    ap.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=Path("."),
        metavar="DIR",
        help="where results_<endpoint>.csv and runs/ are written (default: current directory)",
    )
    ap.add_argument("-t", "--tag", help="write results_<endpoint>_<TAG>.csv instead of results_<endpoint>.csv")


def complete_args(args):
    """Check the parsed command line and fill in what the environment supplies (LLM_BENCH_ENDPOINTS, the API key)
    and the derived values (the safe tag, the request parameters). Raises ValueError for a usage error."""
    check_summary_args(args)
    args.format = args.format or "table"
    args.endpoints = args.endpoints or os.environ.get("LLM_BENCH_ENDPOINTS", "").split()
    needs_endpoint = not (args.list_tasks or args.summary)
    if needs_endpoint and not args.endpoints:
        raise ValueError(
            "no endpoint given (e.g. http://localhost:11434/v1 for Ollama, http://localhost:1234/v1 for LM Studio)"
        )
    args.api_key = api_key(args.api_key)
    if args.tag:
        args.tag = safe_name(args.tag)
    args.params = request_params(args.param, args.temperature)


def api_key(option):
    """The API key: the --api-key option, else LLM_BENCH_API_KEY, else OPENAI_API_KEY; None without one."""
    return option or os.environ.get("LLM_BENCH_API_KEY") or os.environ.get("OPENAI_API_KEY")


def check_summary_args(args):
    """Raise ValueError for options that work only with --summary, or endpoints given with it."""
    if not args.summary:
        if args.format or args.per_task:  # no default, so an explicit table is caught too
            raise ValueError("--format and --per-task work only with --summary")
    elif args.endpoints:  # checked before LLM_BENCH_ENDPOINTS fills them in
        raise ValueError(f"--summary takes no endpoints: {' '.join(args.endpoints)}")


def request_params(param, temperature):
    """The extra request parameters from --param (KEY, VALUE) pairs and --temperature. Raises ValueError for
    conflicting values or parameters the benchmark sets itself."""
    params = {}
    for key, value in param:
        set_param(params, key, value, f"--param {key}=... is given twice with different values")
    if temperature is not None:
        set_param(params, "temperature", temperature, "--temperature conflicts with --param temperature=...")
    reserved = sorted(RESERVED_PARAMS & params.keys())
    if reserved:
        raise ValueError(f"--param can't set {', '.join(reserved)}")
    return params


def set_param(params, key, value, conflict):
    """Set params[key] to value; raise ValueError(conflict) if it already holds a different JSON value."""
    if key in params and not same_json_value(params[key], value):
        raise ValueError(conflict)
    params[key] = value


def check_results_file(path, tag=""):
    """Results are appended; refuse to mix rows into a file written with different columns. A file written by an
    older version whose columns are all still in FIELDS is upgraded: rewritten with empty cells in the new ones,
    except the tag (see upgrade_results_file)."""
    if not nonempty_file(path):
        return
    with open(path, newline="", encoding="utf-8") as f:
        header = next(csv.reader(f), [])
    if not upgradable_header(header):
        sys.exit(
            f"{path} has different columns (written by another version?); "
            f"move it away or use another --tag or --output-dir"
        )
    try:
        read_results(path)
    except (ValueError, csv.Error) as e:  # UnicodeDecodeError is a ValueError
        sys.exit(f"cannot read {path}: {e}")
    if header != FIELDS:
        try:
            upgrade_results_file(path, tag)
        except (OSError, ValueError, csv.Error) as e:
            sys.exit(f"cannot upgrade {path} to the current columns: {e}")


def upgradable_header(header):
    """Whether a results file's header has distinct columns that are all in FIELDS (as the current header does)."""
    return len(set(header)) == len(header) and set(header) <= set(FIELDS)


def upgrade_results_file(path, tag=""):
    """Rewrite a results file with the current columns, keeping every cell; columns it lacks stay empty, except a
    missing tag column: the file's name comes from the run's --tag, so its rows get that tag. The new file (a fresh
    temp file, never an existing path) replaces the old one only once it's complete; on any error the old file is
    left as it was."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".upgrade")
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as dst, open(path, newline="", encoding="utf-8") as src:
            w = csv.DictWriter(dst, fieldnames=FIELDS, restval="")
            w.writeheader()
            reader = csv.DictReader(src)  # check_results_file read it first: every row fits the header
            fill = {"tag": tag} if "tag" not in (reader.fieldnames or ()) else {}
            w.writerows(raw | fill for raw in reader)
        shutil.copymode(path, tmp)  # mkstemp creates the file readable by its owner only
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    log(f"upgraded {path} to the current columns (new ones are empty in its existing rows)", err=True)


def show_summary(paths, fmt, per_task):
    """--summary mode: print the summary of the given results files."""
    rows = []
    for path in paths:
        try:
            rows += read_results(path)
        except (OSError, ValueError, csv.Error) as e:  # UnicodeDecodeError is a ValueError
            sys.exit(f"cannot read {path}: {e}")
    print_summary(rows, fmt, per_task)


def matches_any(name, patterns):
    """Whether name matches one of the shell glob patterns."""
    return any(fnmatchcase(name, p) for p in patterns)


def unmatched_patterns(patterns, names):
    """The shell glob patterns that match none of names."""
    return [p for p in patterns if not any(fnmatchcase(name, p) for name in names)]


def select_tasks(args):
    """Load the tasks and keep the ones matching --task; warn about patterns that match no task."""
    try:
        all_tasks = load_tasks(args.tasks_dir or [DEFAULT_TASKS_DIR])
    except (OSError, ValueError) as e:  # UnicodeDecodeError is a ValueError
        sys.exit(f"cannot load tasks: {e}")
    if not args.task:
        return all_tasks
    if not args.list_tasks:
        for p in unmatched_patterns(args.task, [t["name"] for t in all_tasks]):
            log(f"warning: task pattern {p!r} matched no task (see --list-tasks)", err=True)
    return [t for t in all_tasks if matches_any(t["name"], args.task)]


def warn_plaintext_api_key(endpoints, api_key):
    """Warn about each endpoint the API key would reach over plain HTTP outside the local network (is_local_host),
    where anyone on the network path can read it."""
    if not api_key:
        return
    for name, base in endpoints.items():
        parts = urllib.parse.urlsplit(base)
        if parts.scheme == "http" and not is_local_host(parts.hostname):
            log(
                f"warning: {name}: the API key is sent to {parts.hostname} over plain HTTP, readable on the "
                "network path; use https:// or a tunnel",
                err=True,
            )


def parse_endpoints(specs):
    """Map endpoint name -> base URL for the endpoint arguments; exit on a bad or duplicate one."""
    endpoints = {}
    for spec in specs:
        try:
            name, base = parse_endpoint(spec)
        except ValueError as e:
            sys.exit(str(e))
        if name in endpoints:
            sys.exit(f"duplicate endpoint name {name!r}; label them with NAME=URL")
        endpoints[name] = base
    return endpoints


def select_models(ids, patterns):
    """The model IDs matching any of the --model patterns, or passing the default filter without patterns."""
    if patterns:
        return [m for m in ids if matches_any(m, patterns)]
    return [m for m in ids if default_model_filter(m)]


def plan_models(args, endpoints):
    """Map endpoint name -> (models to benchmark (--model patterns, or the default filter), every model ID it lists);
    endpoints with no selected model are left out. Warns about --model patterns that match no model."""
    plan = {}
    for name, base in endpoints.items():
        served = list_models(name, base, args.api_key)
        models = select_models(served, args.model)
        if models:
            plan[name] = models, frozenset(served)
            log(f"{name} ({base}): {len(models)} model(s): {', '.join(models)}", err=True)
    for p in unmatched_patterns(args.model, [m for models, _ in plan.values() for m in models]):
        log(f"warning: pattern {p!r} matched no model", err=True)
    return plan


def make_private_dirs(path):
    """Create path and its missing parents readable only by their owner (mode 0o700). Directories that already exist
    keep their permissions, which may share them on purpose."""
    missing = []
    while not path.exists():
        missing.append(path)
        path = path.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)


def output_paths(args, plan):
    """Map endpoint name -> (results CSV, transcript directory), after checking each existing CSV. The output and
    transcript directories are created private (make_private_dirs): transcripts hold the harnesses, which may come
    from a private --tasks-dir, and the replies."""
    make_private_dirs(args.output_dir / "runs")
    suffix = f"_{args.tag}" if args.tag else ""
    outputs = {
        name: (args.output_dir / f"results_{name}{suffix}.csv", args.output_dir / "runs" / f"{name}{suffix}")
        for name in plan
    }
    for csv_path, _ in outputs.values():
        check_results_file(csv_path, args.tag or "")
    return outputs


def main():
    """Command-line entry point: print a summary of results files, list tasks, or run the benchmark."""
    args = parse_args()
    if args.summary:
        show_summary(args.summary, args.format, args.per_task)
        return
    tasks = select_tasks(args)
    if args.list_tasks:
        for t in tasks:
            print(f"{t['name']:24} {t['lang']}")
        return
    if not tasks:
        sys.exit("no tasks selected")
    run_benchmark(args, tasks)


def run_benchmark(args, tasks):
    """Check the toolchains and the sandbox, then run the tasks on every selected model of the endpoints."""
    endpoint_urls = parse_endpoints(args.endpoints)
    warn_plaintext_api_key(endpoint_urls, args.api_key)

    check_toolchains(tasks)
    check_sandbox()
    check_ts_sandbox(tasks)
    args.run_id = new_run_id()
    settings = settings_fingerprint(args)
    args.settings_hash = settings_hash(settings)
    tasks = [{**t, "config": config_hash(settings, t)} for t in tasks]

    endpoints = plan_endpoints(args, endpoint_urls)
    with go_build_cache(go_trials_left(args, endpoints, tasks)):
        run_all(args, endpoints, tasks)


def plan_endpoints(args, endpoint_urls):
    """The endpoints to run (Endpoint, from endpoint name -> base URL) with their selected models and output files;
    exit if no model is selected."""
    plan = plan_models(args, endpoint_urls)
    if not plan:
        sys.exit("no models selected")
    if args.before_model and len(plan) > 1:
        log(
            "note: --before-model runs for each endpoint's models while the other endpoints keep running, so it "
            "must act only on the server in LLM_BENCH_URL; a command with a fixed host unloads that host's model "
            "in the middle of its trials",
            err=True,
        )
    outputs = output_paths(args, plan)
    return [
        Endpoint(name, endpoint_urls[name], models, *outputs[name], served) for name, (models, served) in plan.items()
    ]


@contextlib.contextmanager
def go_build_cache(needed):
    """For the duration of the block: if needed (a Go trial will run), a warmed Go build cache (prepare_go_cache) in a
    temporary directory, removed afterwards."""
    global GO_CACHE
    go_tmp = None
    try:
        if needed:
            go_tmp = tempfile.TemporaryDirectory(prefix="llm-bench-go-")
            prepare_go_cache(go_tmp.name)
        yield
    finally:
        GO_CACHE = None  # it pointed into go_tmp
        if go_tmp is not None:
            go_tmp.cleanup()


def finished_trials(csv_path, endpoint):
    """Counter of the endpoint's finished trials in a results file per (model, task, config); empty without one."""
    if not nonempty_file(csv_path):
        return Counter()
    rows = read_results(csv_path)
    return Counter((r["model"], r["task"], r["config"]) for r in rows if r["endpoint"] == endpoint and is_finished(r))


def go_trials_left(args, endpoints, tasks):
    """Whether any Go trial will run: with --resume, one not yet finished in the results file (so a run with nothing
    left doesn't spend a minute warming the Go build cache)."""
    go_tasks = [t for t in tasks if t["lang"] == "go"]
    if not go_tasks or not args.resume:
        return bool(go_tasks)
    for endpoint in endpoints:
        finished = finished_trials(endpoint.results, endpoint.name)
        if any(finished[(m, t["name"], t["config"])] < args.repeat for m in endpoint.models for t in go_tasks):
            return True
    return False


def run_all(args, endpoints, tasks):
    """Run every endpoint in its own thread; print the summary at the end or on Ctrl-C."""
    run = Run(args, tasks, [], threading.Event())
    threads = []
    for endpoint in endpoints:
        # Daemon threads: on Ctrl-C the process exits without waiting for in-flight requests.
        t = threading.Thread(target=run_endpoint, name=endpoint.name, daemon=True, args=(endpoint, run))
        t.start()
        threads.append(t)
    try:
        for t in threads:
            while t.is_alive():
                t.join(0.5)
    except KeyboardInterrupt:
        run.stop.set()
        log("interrupted; results so far are in the CSV file(s)", err=True)
        stop_active_units()
        stop_active_hooks()
        print_summary(list(run.rows))
        sys.exit(130)
    if not args.resume:
        print_summary(run.rows)
        return
    # With --resume, show the complete picture, not just the trials added now.
    print_summary(
        [r for e in endpoints if e.results.exists() for r in read_results(e.results) if r["endpoint"] == e.name]
    )


if __name__ == "__main__":
    main()
