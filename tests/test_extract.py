"""Code extraction from replies: fenced blocks, language tags and reasoning (<think>) tags."""

import gc
import time

import pytest

import llm_bench


def test_extract_code_strips_think():
    text = "<think>```python\nbad\n```</think>intro\n```python\nfirst\n```"
    assert llm_bench.extract_code(text, "python") == "first\n"


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("reasoning\n```python\nbad\n```\n</think>\n```python\ngood\n```", "good\n"),  # unpaired </think>
        ("<think>never finished\n```python\nbad\n```", ""),  # unclosed <think>
        ("  \n<think>\n```python\nbad\n```\n", ""),
        ("I removed the <think> tags.\n```python\ngood\n```", "good\n"),  # <think> in prose
        ("plan\n</think>\n```python\ngood\n```\nIt drops </think> tags.", "good\n"),  # </think> in prose
        ("```python\ngood\n```\nThe </think> tag is not used.", "good\n"),  # no reasoning at all
        ("plan ```python\nbad\n```\n</think>\nok:\n```python\ngood\n```", "good\n"),
        ("plan\n</think>\nx = 1\n", "\nx = 1\n"),  # no fence: after first
        # A fence left open in the reasoning must not pair with the answer's closing fence.
        ("draft:\n```python\nbad\n</think>\nFinal:\n```python\ngood\n```\n", "good\n"),
        ("draft ```python\nbad\n</think>\n```python\nx\n```\nand\n```python\ngood\n```", "good\n"),
    ],
)
def test_extract_code_partial_think(text, want):
    assert llm_bench.extract_code(text, "python") == want


def test_extract_code_prefers_matching_language_tag():
    text = "```bash\npip install nothing here at all\n```\n```py\ncode\n```\nUsage:\n```\nexample()\n```"
    assert llm_bench.extract_code(text, "python") == "code\n"
    assert llm_bench.extract_code(text, "rust") == "pip install nothing here at all\n"  # no rust block: longest


def test_extract_code_takes_last_unless_much_shorter():
    full = "func Solution() int {\n\treturn 42\n}\n"
    # A short usage example after the solution loses to the solution.
    assert llm_bench.extract_code(f"```go\n{full}```\n```go\nSolution()\n```", "go") == full
    # Original first, then a slightly shorter fix: the fix (last) wins.
    orig, fixed = "def f(rows, n=3, totals={}):\n    return totals\n", "def f(rows, n=3):\n    return {}\n"
    assert llm_bench.extract_code(f"Original:\n```python\n{orig}```\nFixed:\n```python\n{fixed}```", "python") == fixed
    # Equally long blocks: the last one; tags are case-insensitive.
    assert llm_bench.extract_code("```c\na\n```\n```C\nb\n```", "c") == "b\n"


def test_extract_code_takes_a_final_rewrite_over_a_third_of_the_longest():
    draft, rewrite = "# a long comment that thinks aloud\n" * 10, "x = 1\n" * 24  # 349 and 143 characters
    reply = f"```python\n{draft}```\nCleaner:\n```python\n{rewrite}```"
    assert llm_bench.extract_code(reply, "python") == rewrite
    snippet = "x = 1\n" * 15  # 89 characters: under a third
    assert llm_bench.extract_code(reply.replace(rewrite, snippet), "python") == draft


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("```python\nx = 1\n", "x = 1\n"),
        ("\n  ```\n  x = 1\n", "x = 1\n"),  # at the start of the reply any tag counts, and the indentation goes
        ("Here you go:\n```python\nx = 1", "x = 1"),
        ("Here you go: ```python\nx = 1", "x = 1"),
        ("````python\nx = 1\n```\n", "x = 1\n```\n"),  # the shorter fence doesn't close it
        ("Output:\n```\n3 the\n\nSolution:\n```python\nx = 1\n", "x = 1\n"),  # after an unclosed fence without a tag
        ("x = 1\n```bash\ny\n", "x = 1\n```bash\ny\n"),  # another language's tag after text: not a fence
        ("```python\nx = 1\n```\nAlso:\n```python\ny = 2\n", "x = 1\n"),  # a complete block wins
    ],
)
def test_extract_code_unclosed_fence(text, want):
    assert llm_bench.extract_code(text, "python") == want


def test_extract_code_tag_with_suffix():
    text = "```python:solution.py\ncode\n```\n```bash\npython3 solution.py --help\n```"
    assert llm_bench.extract_code(text, "python") == "code\n"
    assert llm_bench.extract_code("```c++ title=x\nint x;\n```", "cpp") == "int x;\n"


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("````python\nprint(1)\n````", "print(1)\n"),  # 4-backtick fence
        ("```python\nx = 1```", "x = 1"),  # closing fence glued to code
        ("Here: ```python\nx = 1\n```", "x = 1\n"),  # opening fence mid-line
    ],
)
def test_extract_code_loose_fallback(text, want):
    assert llm_bench.extract_code(text, "python") == want


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("Wrap code in ``` fences.\n```python\ngood\n```", "good\n"),  # prose mention isn't a fence
        ("Put it below ```\n```python\ngood\n```", "good\n"),  # untagged mid-line fence isn't either
        ("```python\nx = '``` inside'\n```", "x = '``` inside'\n"),  # backticks mid-line in code
        ("````markdown\n```python\nnested\n```\n````", "```python\nnested\n```\n"),  # longer outer fence
        ("```python\nx = 1\n```text\ny = 2\n```", "x = 1\n```text\ny = 2\n"),  # ```text doesn't close
        ('```python\nprint("```")\n```', 'print("```")\n'),  # nor a fence inside a string
    ],
)
def test_extract_code_fence_pairing(text, want):
    assert llm_bench.extract_code(text) == want


@pytest.mark.parametrize(
    ("text", "want"),
    [
        # A code line ending in backticks doesn't close the block when a fence on its own line follows.
        ("```python\nfence = 'x' # ends like ```\ny = 2\n```", "fence = 'x' # ends like ```\ny = 2\n"),
        ("```bash\ncat <<'EOF'\nrun ```\nEOF\n```\nDone.", "cat <<'EOF'\nrun ```\nEOF\n"),
        # It still closes the block when the next fence opens another block, or when no fence follows.
        ("```python\nx = 1```\nTest:\n```python\nassert x\n```", "assert x\n"),
        ("```python\nx = 1```\nThat's all.", "x = 1"),
        # A longer opening fence needs an own-line close at least as long.
        ("````python\na ````\nb\n````", "a ````\nb\n"),
    ],
)
def test_extract_code_glued_closing_fence(text, want):
    assert llm_bench.extract_code(text, "python") == want


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("[THINK]plan\n```python\nbad\n```\n[/THINK]\n```python\ngood\n```", "good\n"),
        ("draft\n```python\nbad\n```\n[/THINK]\n```python\ngood\n```", "good\n"),  # opening tag dropped
        ("[THINK]never finished\n```python\nbad\n```", ""),
        ('```python\nTAGS = ("[THINK]", "[/THINK]")\n```', 'TAGS = ("[THINK]", "[/THINK]")\n'),  # code stays
    ],
)
def test_extract_code_bracket_think_tags(text, want):
    assert llm_bench.extract_code(text, "python") == want


def test_extract_code_crlf_reply():
    text = "<think>\r\nplan\r\n</think>\r\nHere: ```bash\r\necho hi\r\n```\r\nDone.\r\n"
    assert llm_bench.extract_code(text, "bash") == "echo hi\n"
    assert llm_bench.extract_code("```python\r\nx = 1\r\n```\r\n", "python") == "x = 1\n"


def test_extract_code_mixes_loose_and_strict_blocks():
    solution = "def solve():\n    return 42\n"
    text = f"````python\n{solution}````\nUsage:\n```python\nsolve()\n```"
    assert llm_bench.extract_code(text, "python") == solution
    tagged = "Here: ```python\ns = '<think>x</think>'\n```"  # think tags inside a loose block stay
    assert llm_bench.extract_code(tagged, "python") == "s = '<think>x</think>'\n"


def test_extract_code_fence_details():
    # Info strings after the tag, indented fences and backticks inside the code.
    text = "  ```python title=solution.py\n  s = '```'\n  ```"
    assert llm_bench.extract_code(text, "python") == "s = '```'\n"  # without the fence's indentation
    assert llm_bench.extract_code("```cpp\n```", "cpp") == ""


def test_extract_code_without_fence_returns_text():
    assert llm_bench.extract_code("<think>x</think>plain", "python") == "plain"
    assert llm_bench.extract_code("plain") == "plain"


def test_extract_code_keeps_think_tags_inside_code():
    text = "<think>plan</think>\n```python\ndef render():\n    return '</think>' + '<think>x</think>'\n```"
    assert llm_bench.extract_code(text, "python") == "def render():\n    return '</think>' + '<think>x</think>'\n"
    # Without the opening tag, and with another block after the one holding the tag: the tag is still code.
    text = "```python\ns = '</think>'\nt = 1\n```\nUsage:\n```python\nprint(s)\n```"
    assert llm_bench.strip_think(text) == text
    # Nor does a shorter fence after the tag, inside a block with a longer fence, make it reasoning.
    text = '````python\ndef render():\n    return """</think>\n```text\nhello\n"""\n````'
    assert llm_bench.strip_think(text) == text


def test_strip_think_is_linear(monkeypatch):
    """Many tags inside code must not rescan the reply once per tag."""
    scans = []
    real = llm_bench._code_blocks
    monkeypatch.setattr(llm_bench, "_code_blocks", lambda text: scans.append(1) or real(text))
    reply = "```python\n" + "s = '<think></think>'\n" * 20000 + "```\n"
    assert llm_bench.strip_think(reply) == reply
    assert len(scans) <= 3  # a fixed number of scans, whatever the number of tags


def run_time(fn, arg):
    """CPU seconds fn(arg) takes on this thread, so time the scheduler gives other processes doesn't count, with the
    garbage collector off as timeit runs it."""
    gc_was_enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        start = time.thread_time()
        fn(arg)
        return time.thread_time() - start
    finally:
        if gc_was_enabled:
            gc.enable()


def noticeable_size(fn, make_input, n):
    """The first of n, 4n, 16n, ... at which fn(make_input(4 * n)) takes 20 ms, below which timer noise dominates,
    or else the last at which make_input(4 * n) still fits in a reply (MAX_CONTENT_CHARS)."""
    while len(make_input(16 * n)) <= llm_bench.MAX_CONTENT_CHARS and run_time(fn, make_input(4 * n)) < 0.02:
        n *= 4
    return n


def assert_linear(fn, make_input, n=1000):
    """fn's time grows about 4x from make_input(n) to make_input(4 * n) if it's linear and 16x if it's quadratic,
    on any host, where a time limit would depend on the host's speed and load. The inputs grow until the timing
    is above noise (noticeable_size); a run that stays under 20 ms on the largest reply passes. Interrupts and cold
    caches only ever add time, so the smaller input's time is the best of three runs and the larger input gets up
    to three tries."""
    n = noticeable_size(fn, make_input, n)
    small, big = make_input(n), make_input(4 * n)
    small_time = min(run_time(fn, small) for _ in range(3))
    big_times = []
    for _ in range(3):
        big_times.append(run_time(fn, big))
        if big_times[-1] < 0.02 or big_times[-1] < 10 * small_time:
            return
    raise AssertionError(f"time grows faster than linearly from n={n} ({small_time:.3f}s) to {4 * n}: {big_times}")


# Degenerate replies (runs of backticks, unclosed, glued and long fences, many tags) as functions of a size n.
DEGENERATE_REPLIES = [
    lambda n: "`" * (4 * n),
    lambda n: "```" + " " * (4 * n),
    lambda n: "```py\n" + "`" * (4 * n),
    lambda n: "x " * (2 * n) + "```" + "\t" * (2 * n) + "y",
    lambda n: "```py\na\n" * n,
    lambda n: "Here: ```python\nx ```\n" * n,
    lambda n: "````py\nx````\n" * n + "```\n" * n,
    lambda n: "```py\nx```\n" * n + "y\n" * n + "```\n",  # glued fences, one own-line fence at the end
    lambda n: "````py\n" + "x```\n" * n + "````\n",
    lambda n: "[THINK]" * n + "```py\nx\n```",
    lambda n: "```sh\nx\n" * n,  # never closed, and another language's tag
]


@pytest.mark.parametrize("make_reply", DEGENERATE_REPLIES, ids=range(len(DEGENERATE_REPLIES)))
def test_extract_code_degenerate_replies_are_linear(make_reply):
    assert_linear(lambda reply: llm_bench.extract_code(reply, "python"), make_reply)


def test_strip_think_many_unclosed_tags_is_linear():
    assert llm_bench.strip_think("<think>x " * 1000) == ""
    assert llm_bench.strip_think("<think>a</think>b " + "<think>x " * 1000).startswith("b ")
    assert_linear(llm_bench.strip_think, lambda n: "<think>x " * (2 * n))
    assert_linear(llm_bench.strip_think, lambda n: "<think>a</think>b " + "<think>x " * (2 * n))


def test_strip_think():
    assert llm_bench.strip_think("<think>a</think>b<think>c</think>d") == "bd"
    assert llm_bench.strip_think("no reasoning") == "no reasoning"


def test_clip_keeps_head_and_tail():
    text = "H" * 100 + "T" * 100
    out = llm_bench.clip(text, limit=30)
    assert out.startswith("H" * 20)
    assert out.endswith("T" * 10)
    assert "truncated" in out
    assert llm_bench.clip("short", limit=30) == "short"


def test_clip_shows_the_first_compiler_error():
    """g++ prints a template error's instantiations first; the line in the solution comes just before the error."""
    before = "/usr/include/x.h:1:2:   required from 'f'\n" * 200
    error = "solution.hpp:61:23:   required from 'put'\n/usr/include/y.h:191:11: error: no matching function\n"
    out = llm_bench.clip(before + error + "note\n" * 5000 + "end\n")
    assert error in out
    assert out.startswith(before[:900])
    assert out.endswith("end\n")
    assert out.count("[... truncated ...]") == 2
    assert len(out) <= llm_bench.FEEDBACK_CHARS + 2 * len("\n[... truncated ...]\n")
    # An error in the head or in the tail is shown anyway, and output without one keeps the plain head.
    for text in (error + "note\n" * 5000, "note\n" * 5000 + error, "error: x\n" * 5000):
        assert llm_bench.clip(text) == f"{text[:4000]}\n[... truncated ...]\n{text[-2000:]}"
    # A very long line before the error doesn't push it out of the window.
    assert error in llm_bench.clip("/usr/include/x.h:1:2: note: " + "x" * 9000 + "\n" + error + "note\n" * 5000)
    # Near the tail, the window and the tail become one piece: nothing is split, repeated or lost.
    for after in range(1700, 2300, 7):
        out = llm_bench.clip("note\n" * 5000 + error + "x" * after)
        assert out.count(error) == 1
        assert out.count("[... truncated ...]") == 1
        assert len(out) == llm_bench.FEEDBACK_CHARS + len("\n[... truncated ...]\n")


def test_clip_is_linear():
    assert_linear(llm_bench.clip, lambda n: "a" * 4 * n)
    assert_linear(llm_bench.clip, lambda n: "a:1:" * n)
    assert_linear(llm_bench.clip, lambda n: "a:1: \n" * n)


def test_extract_code_prefers_the_ts_block():
    reply = 'Input:\n```json\n{"name": "a"}\n```\nSolution:\n```ts\nexport const a = 1;\n```\n'
    assert llm_bench.extract_code(reply, "ts").strip() == "export const a = 1;"
    reply = "Run:\n```bash\nnode x\n```\n```typescript\nexport const b = 2;\n```\n"
    assert llm_bench.extract_code(reply, "ts").strip() == "export const b = 2;"


def test_extract_code_prefers_the_asm_block():
    reply = "The C side:\n```c\nuint64_t sum_above(const uint8_t *a, size_t n, uint8_t t);\n```\n"
    for tag in ("asm", "gas", "x86-64", "s"):
        assert llm_bench.extract_code(reply + f"```{tag}\n.globl sum_above\n```\n", "asm") == ".globl sum_above\n"


def test_extract_code_removes_the_fence_indentation():
    """A block fenced inside a list loses the indentation of its opening fence, as in CommonMark: lines indented
    further keep the rest, and lines indented less lose what they have."""
    text = "1. The fix:\n\n   ```python\n   def f():\n       return 1\n  x = 2\n   ```\n"
    assert llm_bench.extract_code(text, "python") == "def f():\n    return 1\nx = 2\n"
    tabbed = "-\t```c\n\tint x;\n\t```\n"  # the fence isn't at the start of the line: nothing to remove
    assert llm_bench.extract_code(tabbed, "c") == "\tint x;\n"
    glued = "Here: ```python\n  s = 1\n```"  # a fence after text on its line has no indentation
    assert llm_bench.extract_code(glued, "python") == "  s = 1\n"


@pytest.mark.parametrize(
    ("tag", "lang"),
    [("solution.c", "c"), ("solution.hpp", "cpp"), ("lib.rs", "rust"), ("solution.py", "python"), ("x.sh", "bash")],
)
def test_extract_code_accepts_a_file_name_tag(tag, lang):
    """A block tagged with a file name counts as tagged when its extension is one of the language's tags, so it
    beats a short block tagged with the language (a quoted prototype) in the same reply."""
    full = "int f(void) {\n    return 42;\n}\n" * 3
    text = f"```{tag}\n{full}```\nThe prototype:\n```{lang}\nint f(void);\n```\n"
    assert llm_bench.extract_code(text, lang) == full
    other = f"```notes.txt\n{full}```\n```{lang}\nint f(void);\n```\n"  # another extension doesn't count
    assert llm_bench.extract_code(other, lang) == "int f(void);\n"


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("  ```python\n\tx = 1\n    y = 2\n  ```", "  x = 1\n  y = 2\n"),  # a tab past the indent leaves spaces
        ("\t```python\n\t\tx = 1\n  y\n```", "\tx = 1\ny\n"),  # a tabbed fence is indented 4 columns
    ],
)
def test_extract_code_removes_the_fence_indentation_in_columns(text, want):
    """Indentation is counted in columns with tab stops every 4, as in CommonMark, not in characters."""
    assert llm_bench.extract_code(text, "python") == want


def test_extract_code_accepts_a_file_name_tag_after_text():
    full = "def f():\n    return 42\n" * 3
    text = f"Here: ```solution.py\n{full}```\n```python\nf()\n```"
    assert llm_bench.extract_code(text, "python") == full
