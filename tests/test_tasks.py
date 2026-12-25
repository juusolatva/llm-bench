"""Task loading and the built-in task set's consistency (harness conventions, assembly rules)."""

import ast
import os
import re
from collections import Counter

import pytest
from conftest import BUILTIN_TASKS, make_task

import llm_bench


def test_builtin_tasks_are_consistent():
    names = [t["name"] for t in BUILTIN_TASKS]
    assert len(names) == len(set(names))
    for t in BUILTIN_TASKS:
        assert t["name"].startswith(llm_bench.LANGS[t["lang"]]["prefix"] + "_")
        assert t["prompt"]
        assert t["test"].strip()


def test_builtin_tasks_per_language():
    per_lang = Counter(t["lang"] for t in BUILTIN_TASKS)
    assert set(per_lang) == set(llm_bench.LANGS)
    assert all(n == 4 for n in per_lang.values())
    assert all(sum(t["lang"] == lang and "_fix_" in t["name"] for t in BUILTIN_TASKS) == 1 for lang in llm_bench.LANGS)


def test_ts_prompts_share_the_rules_block():
    # TypeScript prompts end with the same rules paragraph (no Node modules or globals, solution.ts, no tests).
    ts_rules = {t["prompt"].rsplit("\n\n", 1)[-1] for t in BUILTIN_TASKS if t["lang"] == "ts"}
    assert len(ts_rules) == 1
    assert next(iter(ts_rules)).startswith("Write the code in `solution.ts`.")


@pytest.mark.parametrize(
    ("lang", "level", "flag"),
    [
        ("c", "C17", "-std=gnu17"),
        ("cpp", "C++17", "-std=c++17"),
        ("rust", "edition 2021", "2021"),
        ("ts", "ES2023", None),
    ],
)
def test_prompts_state_the_language_level(lang, level, flag):
    """The build enforces a language level, so every prompt of the language names it; the flag in LANGS matches."""
    assert all(level in t["prompt"] for t in BUILTIN_TASKS if t["lang"] == lang)
    if flag:
        assert flag in llm_bench.LANGS[lang]["cmds"][0]


def test_go_prompts_state_the_module_version():
    """Go prompts end with the same paragraph, which states the go.mod version LANGS writes (it gates newer language
    features and standard-library APIs), so the prompts and go.mod can't drift apart."""
    rules = {t["prompt"].rsplit("\n\n", 1)[-1] for t in BUILTIN_TASKS if t["lang"] == "go"}
    assert len(rules) == 1
    go_mod = llm_bench.LANGS["go"]["extra"]["go.mod"]
    assert f"\ngo {llm_bench.GO_VERSION}\n" in go_mod
    assert next(iter(rules)).startswith(f"The module's `go.mod` says `go {llm_bench.GO_VERSION}`")


@pytest.mark.parametrize("task", BUILTIN_TASKS, ids=[t["name"] for t in BUILTIN_TASKS])
def test_builtin_harnesses_print_the_final_line(task):
    """Each harness prints its language's final line, which run_task requires (Rust: libtest prints it). Go
    harnesses print it from TestMain; Rust harnesses import the solution's public items by name, so a missing
    `pub` fails with rustc's "is private" error."""
    test, done = task["test"], llm_bench.LANGS[task["lang"]]["final_line"]
    if task["lang"] == "rust":
        assert done == "test result: ok."
        assert "super::" not in test
        assert "use solution::" in test
        assert "use solution::*" not in test
    else:
        assert done == llm_bench.HARNESS_FINAL_LINE
        assert test.count(done) == 1
    if task["lang"] == "go":
        assert "func TestMain(m *testing.M)" in test
        # Package-scope names share the solution's package: harness or Test (go test needs it) prefixes only.
        # Methods are scoped to their (prefixed) types; grouped declarations would need a closer look.
        names = re.findall(r"^(?:func|type|var|const) (\w+)", test, re.MULTILINE)
        assert not [n for n in names if not n.startswith(("harness", "Test"))], names
        assert not re.search(r"^(?:var|const|type) \(", test, re.MULTILINE)
    if task["lang"] == "ts":
        # Named imports from the compiled solution module only, so a missing export is a compile error naming it.
        assert re.search(r'^import \{[^}]+\} from "\./solution\.js";$', test, re.MULTILINE)
        assert "import *" not in test
        assert "node:" not in test
        # Module-scope declarations carry the harness_ prefix (AGENTS.md), even though imports are named.
        unprefixed = re.findall(
            r"^(?:const|let|var|function|class|type|interface|async function) (?!harness_)(\w+)", test, re.MULTILINE
        )
        assert not unprefixed, f"unprefixed harness declarations: {unprefixed}"
    if task["lang"] == "cpp":
        # The solution header comes first, so one that relies on the harness's includes doesn't compile.
        assert test.startswith('#include "solution.hpp"\n')


class _ModuleScopeNames(ast.NodeVisitor):
    """The names a Python module binds at module scope (function, lambda and comprehension scopes are skipped)."""

    def __init__(self):
        self.names = set()

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Store):
            self.names.add(node.id)

    def visit_ExceptHandler(self, node):
        if node.name:
            self.names.add(node.name)
        self.generic_visit(node)

    def _definition(self, node):
        self.names.add(node.name)
        for decorator in node.decorator_list:
            self.visit(decorator)

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _definition

    def visit_Lambda(self, node):
        pass

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_Lambda


@pytest.mark.parametrize("task", [t for t in BUILTIN_TASKS if t["lang"] == "python"], ids=lambda t: t["name"])
def test_python_harness_globals_are_prefixed(task):
    """Module-scope names carry the harness_ prefix (AGENTS.md); imports and dunder names are exempt."""
    visitor = _ModuleScopeNames()
    visitor.visit(ast.parse(task["test"]))
    unprefixed = {n for n in visitor.names if not n.startswith("harness_") and not n.startswith("__")}
    assert not unprefixed, f"unprefixed harness names: {sorted(unprefixed)}"


@pytest.mark.parametrize("task", BUILTIN_TASKS, ids=[t["name"] for t in BUILTIN_TASKS])
def test_builtin_prompts_name_the_target(task):
    """The prompt names the solution file, or for Go the package (fix_count_lengths shows it in its code)."""
    target = "package solution" if task["lang"] == "go" else llm_bench.LANGS[task["lang"]]["sol"]
    assert target in task["prompt"]


def test_load_tasks_layout_and_order(tmp_path):
    make_task(tmp_path, "bash", "b_task")
    make_task(tmp_path, "python", "zeta", prompt="\n  Do Z.\n\n")
    make_task(tmp_path, "python", "alpha")
    (make_task(tmp_path, "rust", "r") / "reference").mkdir()  # extra files/dirs are ignored
    (tmp_path / "python" / "__pycache__").mkdir()
    (tmp_path / "README.md").write_text("ignored")
    tasks = llm_bench.load_tasks([tmp_path])
    assert [(t["name"], t["lang"]) for t in tasks] == [
        ("py_alpha", "python"),
        ("py_zeta", "python"),
        ("rust_r", "rust"),
        ("bash_b_task", "bash"),
    ]
    assert tasks[1]["prompt"] == "Do Z."
    assert tasks[0]["test"] == "echo ok\n"


def test_load_tasks_multiple_roots(tmp_path):
    make_task(tmp_path / "a", "go", "one")
    make_task(tmp_path / "b", "python", "two")
    make_task(tmp_path / "b", "go", "three")
    names = [t["name"] for t in llm_bench.load_tasks([tmp_path / "a", tmp_path / "b"])]
    assert names == ["py_two", "go_one", "go_three"]


@pytest.mark.parametrize(
    ("setup", "error"),
    [
        (lambda r: make_task(r, "python", "x", prompt=None), "missing prompt.md"),
        (lambda r: make_task(r, "python", "x", test=None), "missing test_solution.py"),
        (lambda r: make_task(r, "python", "x", prompt=" \n"), "empty prompt"),
        (lambda r: make_task(r, "python", "Bad-Name"), "only a-z"),
        (lambda r: (r / "java" / "x").mkdir(parents=True), "unknown language"),
        (lambda r: None, "not found"),
    ],
)
def test_load_tasks_rejects(tmp_path, setup, error):
    root = tmp_path / "tasks"
    if error != "not found":
        root.mkdir()
    setup(root)
    with pytest.raises(ValueError, match=error):
        llm_bench.load_tasks([root])


def test_load_tasks_rejects_duplicates_across_roots(tmp_path):
    make_task(tmp_path / "a", "c", "same")
    make_task(tmp_path / "b", "c", "same")
    with pytest.raises(ValueError, match="duplicate task c_same"):
        llm_bench.load_tasks([tmp_path / "a", tmp_path / "b"])


ASM_HOST = llm_bench.shutil.which("gcc") and llm_bench.shutil.which("nm") and os.uname().machine == "x86_64"


@pytest.mark.skipif(not ASM_HOST, reason="needs gcc and nm on an x86-64 host")
@pytest.mark.parametrize(
    ("source", "ok", "message"),
    [
        (".text\n.globl f\nf:\n  ret\n", True, ""),
        (".text\n.globl f\nf:\n  call helper\nhelper:\n  ret\n", True, ""),  # local labels are fine
        (".text\n.globl f\nf:\n  call memmove\n  ret\n", False, r"(?s)outside it.*U memmove"),
        (".text\n.globl f\n.weak g\nf:\n  movq $g, %rax\n  ret\n", False, r"(?s)outside it.*w g"),
        (".text\n.globl f\n.globl g\nf:\ng:\n  ret\n", False, r"exports 2:\nf\ng\n"),
        (".text\n.globl f\nf:\n  ret\n.comm buf,16,8\n", False, r"exports 2:\nbuf\nf\n"),
        (".text\nf:\n  ret\n", False, r"exports 0:\n\(none\)\n"),
        (".text\n.globl f\nf:\n  ret  # no .arch needed\n", True, ""),
        (
            ".arch .popcnt\n.text\n.globl f\nf:\n  popcnt %rax, %rax\n  ret\n",
            False,
            r"\.arch.*\nline 1:\.arch \.popcnt\n",
        ),
        (".text\n.globl f\nf:\t.ARCH\t.sse4.2\n  ret\n", False, r"line 3:f:\t\.ARCH"),
        (".text\n.globl f\nf:\n  nop; .arch corei7\n  ret\n", False, r"line 4:  nop; \.arch corei7"),
        # Comments, strings and character constants are skipped the way gas reads them.
        ("/* ok */ .arch .popcnt\n.text\n.globl f\nf:\n  ret\n", False, r"line 1:/\* ok \*/ \.arch"),
        ('.data\n.ascii "#"; .arch .popcnt\n.text\n.globl f\nf:\n  ret\n', False, r'line 2:\.ascii "#"; \.arch'),
        (".data\n.byte '#'; .arch .popcnt\n.text\n.globl f\nf:\n  ret\n", False, r"line 2:\.byte '#'; \.arch"),
        ('.data\n.ascii "/*"; .arch .popcnt\n.text\n.globl f\nf:\n  ret\n', False, r"line 2:"),
        ("/*\n.arch is not used\n*/\n.text\n.globl f\nf:\n  ret\n", True, ""),
        ("/ .arch .popcnt\n.text\n.globl f\nf:\n  ret ; / .arch .popcnt\n", True, ""),
        ('.data\n.ascii ".arch x"\n.text\n.globl f\nf:\n  ret\n', True, ""),
        ('"local": .arch .popcnt\n.text\n.globl f\nf:\n  ret\n', False, r'line 1:"local": \.arch'),
        ('"a b": "c": .arch .popcnt\n.text\n.globl f\nf:\n  ret\n', False, r'line 1:"a b": "c": \.arch'),
    ],
)
def test_asm_symbol_check(tmp_path, source, ok, message):
    """check_solution.sh on objects assembled on the host from these trusted fixtures (no model output involved)."""
    (tmp_path / "check_solution.sh").write_text(llm_bench.ASM_SOLUTION_CHECK)
    (tmp_path / "solution.s").write_text(source)
    llm_bench.subprocess.run(["gcc", "-c", "solution.s", "-o", "solution.o"], cwd=tmp_path, check=True)
    result = llm_bench.subprocess.run(
        ["bash", "check_solution.sh", "solution.s", "solution.o"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    assert (result.returncode == 0) is ok, result.stdout
    assert re.search(message, result.stdout)


@pytest.mark.skipif(not ASM_HOST, reason="needs gcc and nm on an x86-64 host")
@pytest.mark.parametrize(
    ("source", "replaced"),
    [
        (".text\n.globl f\nf:\n  ret\n", True),
        (".intel_syntax noprefix\n.text\n.globl f\nf:\n  mov rax, 1\n  ret", True),  # no final newline
        ('.section .text.hot,"ax"\n.globl f\nf:\n  ret\n', False),  # .size can't be computed from .text
    ],
)
def test_asm_debug_object(tmp_path, source, replaced):
    """check_solution.sh replaces the object with one that has line numbers and the same code, if that assembles.
    Runs on the host with these trusted fixtures (no model output involved)."""

    def run(*cmd):
        return llm_bench.subprocess.run(cmd, cwd=tmp_path, check=True, capture_output=True, text=True).stdout

    def code():
        return run("objdump", "-d", "solution.o").split("Disassembly", 1)[1]

    (tmp_path / "check_solution.sh").write_text(llm_bench.ASM_SOLUTION_CHECK)
    (tmp_path / "solution.s").write_text(source)
    run("gcc", "-c", "solution.s", "-o", "solution.o")
    first, before = (tmp_path / "solution.o").read_bytes(), code()
    assert run("bash", "check_solution.sh", "solution.s", "solution.o") == ""
    assert ((tmp_path / "solution.o").read_bytes() != first) is replaced
    assert code() == before
    assert (".debug_line" in run("objdump", "-h", "solution.o")) is replaced


ASM_TASKS = [t for t in BUILTIN_TASKS if t["lang"] == "asm"]


def test_asm_prompts_share_the_rules_block():
    """Every assembly prompt ends with the same rules paragraph, apart from the exported function's name."""
    rules = {re.sub(r"Export only `\w+`", "Export only `NAME`", t["prompt"].rsplit("\n\n", 1)[-1]) for t in ASM_TASKS}
    assert len(rules) == 1
    assert next(iter(rules)).startswith("Rules:\n- Write GNU assembler (gas) source for x86-64 Linux")


@pytest.mark.skipif(not ASM_HOST, reason="needs gcc and nm on an x86-64 host")
@pytest.mark.parametrize("task", ASM_TASKS, ids=[t["name"] for t in ASM_TASKS])
def test_asm_harness_globals_are_prefixed(tmp_path, task):
    """The harness's global symbols (C and file-scope assembly) carry the harness_ prefix, apart from main, so the
    solution's one exported function can't collide with them. Compiles the trusted harness only, never runs it."""
    (tmp_path / "test.c").write_text(task["test"])
    llm_bench.subprocess.run(["gcc", "-std=gnu17", "-c", "test.c", "-o", "test.o"], cwd=tmp_path, check=True)
    nm = llm_bench.subprocess.run(
        ["nm", "-g", "--defined-only", "--format=just-symbols", "test.o"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    names = set(nm.stdout.split())
    assert "main" in names
    assert not {n for n in names - {"main"} if not n.startswith("harness_")}
