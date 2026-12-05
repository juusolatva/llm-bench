"""Endpoint arguments and the names derived from them: endpoint names, safe path names, transcript directories."""

import hashlib

import pytest

import llm_bench


@pytest.mark.parametrize(
    ("spec", "want"),
    [
        ("localhost:1234", ("localhost_1234", "http://localhost:1234/v1")),
        ("http://localhost:11434/v1/", ("localhost_11434", "http://localhost:11434/v1")),
        ("gpu-box", ("gpu-box", "http://gpu-box/v1")),
        ("x=https://api.example.com/openai/v1", ("x", "https://api.example.com/openai/v1")),
        ("my box=localhost:8080", ("my_box", "http://localhost:8080/v1")),
        ("http://[::1]:8080", ("__1_8080", "http://[::1]:8080/v1")),
        ("http://host:1/v1?a=b", ("host_1", "http://host:1/v1")),
        ("localhost:8080/v1?a=b", ("localhost_8080", "http://localhost:8080/v1")),  # "=" in the query: no NAME
    ],
)
def test_parse_endpoint(spec, want):
    assert llm_bench.parse_endpoint(spec) == want


@pytest.mark.parametrize(
    "spec", ["ftp://host", "http://", "x=", "file:///etc", "box=http://localhost:abc/v1", "localhost:99999"]
)
def test_parse_endpoint_rejects(spec):
    with pytest.raises(ValueError):
        llm_bench.parse_endpoint(spec)


@pytest.mark.parametrize("spec", ["http://alice@gpu-box:8080/v1", "box=https://alice@gpu-box", "alice:@gpu-box"])
def test_parse_endpoint_rejects_credentials(spec):
    # Any user info counts, with or without a password; the message names the host but not the user info.
    with pytest.raises(ValueError, match="credentials in the URL") as e:
        llm_bench.parse_endpoint(spec)
    assert "alice" not in str(e.value)
    assert "gpu-box" in str(e.value)


def test_parse_endpoint_name_is_path_safe():
    name, _ = llm_bench.parse_endpoint("../../etc=http://h:1")
    assert "/" not in name


@pytest.mark.parametrize(
    ("name", "want"),
    [
        ("qwen/qwen3:8b", "qwen_qwen3_8b"),
        ("..", "_."),
        (".", "_"),
        ("", "_"),
        (".hidden", "_hidden"),
        ("a..b", "a..b"),
        ("../../etc", "_._.._etc"),
    ],
)
def test_safe_name(name, want):
    assert llm_bench.safe_name(name) == want


def sha16(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def test_model_dirs_hash_unsafe_ids():
    dirs = llm_bench.model_dirs([".foo", "_foo", "a/b", "a_b", "llama3.1-8b", "qwen/qwen3:8b"])
    assert all(dirs[m] == m for m in ("_foo", "a_b", "llama3.1-8b"))  # already safe: unchanged
    assert dirs[".foo"] == "_foo~" + sha16(".foo")
    assert dirs["a/b"] == "a_b~" + sha16("a/b")
    assert dirs["qwen/qwen3:8b"] == "qwen_qwen3_8b~" + sha16("qwen/qwen3:8b")
    assert llm_bench.model_dirs(["x", "x"]) == {"x": "x"}


def test_model_dirs_dont_depend_on_the_selection():
    """Runs that select different models never share a directory: a/b alone and a_b alone (and an ID equal to
    another's hashed name) get different names, so a later run can't delete an earlier run's transcripts."""
    hashed = llm_bench.model_dirs(["a/b"])["a/b"]
    assert llm_bench.model_dirs(["a_b"]) == {"a_b": "a_b"}
    assert llm_bench.model_dirs([hashed])[hashed] not in {hashed, "a_b"}  # "~" isn't safe, so it's hashed too
    assert llm_bench.model_dirs(["a_b", "a/b", hashed])["a/b"] == hashed


def test_model_dirs_fit_the_file_name_limit():
    """Names stay within MODEL_DIR_BYTES (file systems allow 255 bytes per name), also for long safe IDs and for
    multi-byte characters, which are never cut in half."""
    limit = llm_bench.MODEL_DIR_BYTES
    unsafe, safe, wide = "a" * 240 + "/", "b" * (limit + 1), "é" * 150 + "/"
    dirs = llm_bench.model_dirs([unsafe, safe, wide, "c" * limit])
    assert dirs["c" * limit] == "c" * limit  # exactly at the limit: unchanged
    assert dirs[unsafe] == "a" * (limit - 17) + "~" + sha16(unsafe)
    assert dirs[safe] == "b" * (limit - 17) + "~" + sha16(safe)
    assert dirs[wide] == "é" * ((limit - 17) // 2) + "~" + sha16(wide)
    assert all(len(d.encode()) <= limit for d in dirs.values())


def test_model_dirs_number_hash_collisions(monkeypatch):
    class FakeHash:
        def hexdigest(self):
            return "0" * 64

    monkeypatch.setattr(llm_bench.hashlib, "sha256", lambda data: FakeHash())
    assert llm_bench.model_dirs(["a/b", "a:b", "a b"]) == {
        "a/b": "a_b~" + "0" * 16,
        "a:b": "a_b~" + "0" * 16 + "-2",
        "a b": "a_b~" + "0" * 16 + "-3",
    }
