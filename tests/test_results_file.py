"""Reading, checking and upgrading results files."""

import csv
import re
from types import SimpleNamespace

import pytest
from conftest import read_csv

import llm_bench


def test_check_results_file(tmp_path):
    path = tmp_path / "results.csv"
    llm_bench.check_results_file(path)  # missing: fine
    path.write_text(",".join(llm_bench.FIELDS) + "\n")
    llm_bench.check_results_file(path)  # same columns: fine
    path.write_text("backend,model,task\n")
    with pytest.raises(SystemExit, match="different columns"):
        llm_bench.check_results_file(path)


def test_read_results_accepts_old_files(tmp_path):
    path = tmp_path / "old.csv"
    path.write_text(
        "backend,model,task,lang,passed,passed_on,attempts,prompt_tokens,completion_tokens,seconds,"
        "finish_reason\nollama,m,py_a,python,1,2,2,10,5,1.5,stop\n"
    )
    (r,) = llm_bench.read_results(path)
    assert (r["endpoint"], r["repeat"], r["passed_on"], r["seconds"], r["config"]) == ("ollama", 1, 2, 1.5, "")


def test_read_results_rejects_other_csv(tmp_path):
    path = tmp_path / "x.csv"
    path.write_text("a,b\n1,2\n")
    with pytest.raises(ValueError, match="not a results file"):
        llm_bench.read_results(path)


@pytest.mark.parametrize(
    ("cells", "message"),
    [
        ("2,1,1,1.0,", "line 2: passed is 2, not 0 or 1"),
        ("1,-1,1,1.0,", "line 2: passed_on is negative"),
        ("1,1,0,1.0,", "line 2: repeat is 0"),
        ("1,1,1,nan,", "line 2: seconds is nan"),
        ("1,1,1,inf,", "line 2: seconds is inf"),
        ("1,1,1,-1,", "line 2: seconds is -1.0"),
        ("1,1,1,1.0,-inf", "line 2: usage_seconds is -inf"),
    ],
)
def test_read_results_rejects_impossible_numbers(tmp_path, cells, message):
    # Values no run writes, which would otherwise crash the summary (math.sqrt of a negative variance) or skew it.
    path = tmp_path / "r.csv"
    path.write_text(
        f"endpoint,model,task,lang,passed,passed_on,repeat,seconds,usage_seconds\ne,m,py_a,python,{cells}\n"
    )
    with pytest.raises(ValueError, match=re.escape(message)):
        llm_bench.read_results(path)


def test_read_results_reasoning_tokens(tmp_path):
    path = tmp_path / "r.csv"
    path.write_text(
        "endpoint,model,task,lang,passed,passed_on,reasoning_tokens\ne,m,py_a,python,1,1,12\ne,m,py_b,python,1,1,\n"
    )
    assert [r["reasoning_tokens"] for r in llm_bench.read_results(path)] == [12, None]


def test_read_results_treats_absurd_token_counts_as_unknown(tmp_path):
    # Written before counts were capped: they would overflow the summary's float arithmetic.
    path = tmp_path / "r.csv"
    huge = "9" * 400
    path.write_text(
        "endpoint,model,task,lang,passed,passed_on,prompt_tokens,completion_tokens,reasoning_tokens\n"
        f"e,m,py_a,python,1,1,{huge},{huge},{huge}\ne,m,py_b,python,1,1,10,5,2\n"
    )
    rows = llm_bench.read_results(path)
    assert [(r["prompt_tokens"], r["completion_tokens"], r["reasoning_tokens"]) for r in rows] == [
        (0, 0, None),
        (10, 5, 2),
    ]
    llm_bench.summarize(rows)


def test_check_results_file_upgrades_older_columns(tmp_path, capsys):
    old = [f for f in llm_bench.FIELDS if f != "reasoning_tokens"]
    path = tmp_path / "results.csv"
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=old)
        w.writeheader()
        w.writerow(
            {k: "" for k in old}
            | {
                "endpoint": "e",
                "model": "m",
                "task": "py_a",
                "lang": "python",
                "passed": "1",
                "passed_on": "1",
                "completion_tokens": "5",
            }
        )
    llm_bench.check_results_file(path)
    assert path.read_text().splitlines()[0] == ",".join(llm_bench.FIELDS)
    (r,) = read_csv(path)
    assert (r["model"], r["completion_tokens"], r["reasoning_tokens"]) == ("m", "5", "")
    assert "upgraded" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [path]  # no temp file left behind


def test_check_results_file_refuses_unreadable_old_file(tmp_path):
    path = tmp_path / "results.csv"
    path.write_text("endpoint,model,task\ne,m,py_a\n")  # known columns, but not a results file
    with pytest.raises(SystemExit, match="cannot read"):
        llm_bench.check_results_file(path)
    assert path.read_text() == "endpoint,model,task\ne,m,py_a\n"


def write_old_results(path, header, *lines):
    path.write_text(",".join(header) + "\n" + "".join(line + "\n" for line in lines))


def test_check_results_file_refuses_duplicate_columns(tmp_path):
    path = tmp_path / "results.csv"
    write_old_results(
        path,
        ["endpoint", "model", "task", "lang", "passed", "passed_on", "seconds", "seconds"],
        "e,m,py_a,python,1,1,1.5,2.5",
    )
    before = path.read_text()
    with pytest.raises(SystemExit, match="different columns"):
        llm_bench.check_results_file(path)
    assert path.read_text() == before


def test_check_results_file_refuses_upgrade_of_rows_with_extra_cells(tmp_path):
    path = tmp_path / "results.csv"
    write_old_results(path, ["endpoint", "model", "task", "lang", "passed", "passed_on"], "e,m,py_a,python,1,1,extra")
    before = path.read_text()
    with pytest.raises(SystemExit, match=r"cannot read .*results\.csv: line 2 has more cells than the header$"):
        llm_bench.check_results_file(path)
    assert path.read_text() == before
    assert list(tmp_path.iterdir()) == [path]  # temp file removed


def test_upgrade_results_file_ignores_planted_temp_symlink(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    path = tmp_path / "results.csv"
    write_old_results(path, ["endpoint", "model", "task", "lang", "passed", "passed_on"], "e,m,py_a,python,1,1")
    (tmp_path / "results.csv.upgrade").symlink_to(victim)
    llm_bench.check_results_file(path)
    assert victim.read_text() == "keep me"
    assert path.read_text().splitlines()[0] == ",".join(llm_bench.FIELDS)


def test_upgrade_keeps_file_permissions(tmp_path):
    path = tmp_path / "results.csv"
    write_old_results(path, ["endpoint", "model", "task", "lang", "passed", "passed_on"], "e,m,py_a,python,1,1")
    path.chmod(0o644)
    llm_bench.check_results_file(path)
    assert path.read_text().splitlines()[0] == ",".join(llm_bench.FIELDS)
    assert path.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (",".join(llm_bench.FIELDS) + "\ne,m\n", "line 2 has fewer cells than the header"),  # current columns too
        ("model\n", "not a results file"),  # no rows, but its columns are a subset of FIELDS: no upgrade
    ],
)
def test_check_results_file_refuses_malformed_files(tmp_path, content, message):
    path = tmp_path / "results.csv"
    path.write_text(content)
    with pytest.raises(SystemExit, match=message):
        llm_bench.check_results_file(path)
    assert path.read_text() == content


def test_check_results_file_refuses_upgrade_of_short_rows(tmp_path):
    path = tmp_path / "results.csv"
    write_old_results(path, ["endpoint", "model", "task", "lang", "passed", "passed_on"], "e,m,py_a,python")
    before = path.read_text()
    with pytest.raises(SystemExit, match="fewer cells than the header"):
        llm_bench.check_results_file(path)
    assert path.read_text() == before
    assert list(tmp_path.iterdir()) == [path]


def test_read_results_usage_seconds_empty_in_old_rows(tmp_path):
    path = tmp_path / "r.csv"
    path.write_text(
        "endpoint,model,task,lang,passed,passed_on,usage_seconds\ne,m,py_a,python,1,1,2.5\ne,m,py_b,python,1,1,\n"
    )
    assert [r["usage_seconds"] for r in llm_bench.read_results(path)] == [2.5, None]


def write_results_without(path, missing, tags=("",)):
    """A results file written by an older version without the column missing, one row per tag (if it has tags)."""
    header = [f for f in llm_bench.FIELDS if f != missing]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
        w.writeheader()
        for tag in tags:
            w.writerow(
                {k: "" for k in header} | {"endpoint": "e", "model": "m", "task": "py_a", "lang": "python", "tag": tag}
            )


def test_check_results_file_gives_old_rows_the_runs_tag(tmp_path):
    path = tmp_path / "results_e_rocm.csv"
    write_results_without(path, "tag")
    llm_bench.check_results_file(path, "rocm")
    (r,) = read_csv(path)
    assert r["tag"] == "rocm"  # the file name came from the tag, so its rows belong to it


def test_output_paths_upgrades_old_results_with_the_runs_tag(tmp_path):
    write_results_without(tmp_path / "results_e_rocm.csv", "tag")
    ((path, _),) = llm_bench.output_paths(SimpleNamespace(output_dir=tmp_path, tag="rocm"), {"e": ["m"]}).values()
    assert path == tmp_path / "results_e_rocm.csv"
    assert [r["tag"] for r in read_csv(path)] == ["rocm"]


def test_check_results_file_keeps_recorded_tags(tmp_path):
    path = tmp_path / "results_e.csv"
    write_results_without(path, "reasoning_tokens", tags=("vulkan", ""))
    llm_bench.check_results_file(path, "other")  # the file already has a tag column: its tags stay as they are
    assert [r["tag"] for r in read_csv(path)] == ["vulkan", ""]
