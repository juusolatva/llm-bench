import csv
import json
import socket
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

import llm_bench


@pytest.fixture(autouse=True)
def fresh_sandbox_stop(monkeypatch):
    """A test that interrupts a run (stop_active_units) mustn't keep later tests from starting sandboxes."""
    monkeypatch.setattr(llm_bench, "SANDBOXES_STOPPED", threading.Event())


# Transcript directory of MockServer's default model "test/model" ("/" isn't safe, so the name is hashed).
MODEL_DIR = llm_bench.model_dirs(["test/model"])["test/model"]


def free_port():
    """A local TCP port that nothing listens on (closed again right away)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class Reply:
    """A scripted chat reply other than a plain successful completion."""

    text: str = ""  # normal completion text (after an optional sleep)
    status: int = 200  # with body: raw HTTP status
    body: bytes | None = None  # raw response body instead of a completion
    length: int | None = None  # Content-Length to announce (larger than body = truncated reply)
    close: bool = False  # drop the connection without a response
    sleep: float = 0  # delay before answering
    headers: dict | None = None  # with body: extra response headers (e.g. Location for a redirect)
    hold: float = 0  # with body: keep the connection open this long after the body (a stalled reply)


class MockHandler(BaseHTTPRequestHandler):
    """MockServer's request handler: self.server.mock is the MockServer."""

    def log_message(self, format, *args):  # noqa: A002 -- keep the base signature
        pass

    def _send(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        api_key = self.server.mock.api_key
        if api_key and self.headers.get("Authorization") != f"Bearer {api_key}":
            self._send(401, {"error": "unauthorized"})
            return False
        return True

    def _send_reply(self, reply):
        """Answer with a scripted Reply; False if it's a plain completion text the caller must send."""
        if reply.sleep:
            time.sleep(reply.sleep)
        if reply.close:  # drop the connection without answering
            self.close_connection = True
            return True
        if reply.body is None:
            return False
        self.send_response(reply.status)
        for name, value in (reply.headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(reply.length or len(reply.body)))
        self.end_headers()
        self.wfile.write(reply.body)
        if reply.hold:
            self.wfile.flush()
            self.server.mock.stopping.wait(reply.hold)
        return True

    def do_GET(self):
        mock = self.server.mock
        mock.gets.append(self.path)
        if not self._authorized():
            return
        reply = mock.models_reply
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        if reply is not None:
            self._send_reply(reply)
        elif self.path == "/v1/models":
            self._send(200, {"data": [{"id": m} for m in mock.models]})
        else:
            self._send(404, {})

    def do_POST(self):
        if not self._authorized():
            return
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        reply = self._probe(req) if req.get("max_tokens") == 1 else self._next_reply(req)
        if reply is not None:
            self._answer(reply, req)

    def _next_reply(self, req):
        """The next scripted reply to a chat request ("" once they run out)."""
        mock = self.server.mock
        mock.requests.append(req)
        return mock.replies.pop(0) if mock.replies else ""

    def _probe(self, req):
        """The scripted answer to a probe request, or None after answering it with its token count."""
        mock = self.server.mock
        mock.probes.append(req)
        reply = mock.probe_reply
        if reply is None:
            self._send_probe_usage(req)
            return None
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        return reply

    def _send_probe_usage(self, req):
        """Answer a probe with one prompt token per word plus 10 (see MockServer's context and reject_over)."""
        mock = self.server.mock
        tokens = 10 + sum(len(m["content"].split()) for m in req["messages"])
        if mock.reject_over and tokens > mock.reject_over:
            self._send(400, {"error": "prompt exceeds context length"})
            return
        if mock.context:
            tokens = min(tokens, mock.context)
        self._send(
            200,
            {
                "choices": [{"message": {"content": "OK"}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": tokens, "completion_tokens": 1},
            },
        )

    def _answer(self, reply, req):
        """Answer a chat request or probe with reply: a Reply or a completion text, streamed if the request asks for
        it and the server streams (MockServer.streams)."""
        if isinstance(reply, Reply):
            if self._send_reply(reply):
                return
            reply = reply.text
        if req.get("stream") and self.server.mock.streams:
            self._stream(reply, req)
            return
        self._send(
            200,
            {
                "choices": [{"message": {"content": reply}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    def _stream(self, text, req):
        """Stream a completion text as server-sent events, the way OpenAI-compatible servers do: a chunk with only the
        role, the text in two pieces, the finish reason, the usage chunk if the request asks for it (and
        MockServer.stream_usage) and the end event. The connection's end delimits the body (HTTP/1.0)."""
        mid = len(text) // 2
        chunks = [{"role": "assistant", "content": ""}, {"content": text[:mid]}, {"content": text[mid:]}]
        events = [{"model": "test/model", "choices": [{"index": 0, "delta": d, "finish_reason": None}]} for d in chunks]
        events.append({"model": "test/model", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        options = req.get("stream_options") or {}
        if options.get("include_usage") and self.server.mock.stream_usage:
            events.append({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(sse_body(*events))


def sse_body(*events):
    """A server-sent event stream of the events (JSON objects, or raw data as bytes), ended by "data: [DONE]"."""
    data = [e if isinstance(e, bytes) else json.dumps(e).encode() for e in events]
    return b"".join(b"data: " + d + b"\n\n" for d in data) + b"data: [DONE]\n\n"


@dataclass(eq=False)
class MockServer:
    """Minimal OpenAI-compatible server. `replies` (str or Reply) is consumed one per chat request.

    Probe requests (max_tokens=1: the warm-up and context check) don't consume replies and are kept in
    `probes`. They report one prompt token per word plus 10; `context` caps the reported count (a server
    that truncates prompts), `reject_over` answers HTTP 400 above that many tokens, and `probe_reply`
    (a Reply) replaces the answer to every probe (e.g. a model that fails to load); a list of Replies answers
    the probes in order, the last one repeating. `models_reply` (a Reply) replaces the answer to GET /models;
    a list of Replies answers them in order, the last one repeating, and None in it means the normal list.
    The paths of GET requests are kept in `gets`. A completion text is streamed when the request asks for it, unless
    `streams` is False (a server that ignores "stream"); `stream_usage` False leaves out the usage chunk (a server
    that ignores "stream_options")."""

    models: tuple | list = ("test/model",)
    replies: tuple | list = ()
    api_key: str | None = None
    context: int | None = None
    reject_over: int | None = None
    probe_reply: Reply | list | None = None
    models_reply: Reply | list | None = None
    streams: bool = True
    stream_usage: bool = True

    def __post_init__(self):
        self.models = list(self.models)
        self.replies = list(self.replies)
        if isinstance(self.probe_reply, list):
            self.probe_reply = list(self.probe_reply)
        if isinstance(self.models_reply, list):
            self.models_reply = list(self.models_reply)
        self.gets = []
        self.requests = []
        self.probes = []
        self.stopping = threading.Event()  # ends held replies
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.httpd.mock = self
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stopping.set()
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def mock_server():
    servers = []

    def start(**kwargs):
        s = MockServer(**kwargs).__enter__()
        servers.append(s)
        return s

    yield start
    for s in servers:
        s.__exit__(None, None, None)


def _sandbox_available():
    with tempfile.TemporaryDirectory() as d:
        return llm_bench.run_cmd(["/usr/bin/true"], Path(d)).rc == 0


SANDBOX_OK = _sandbox_available()


def pytest_collection_modifyitems(config, items):
    if SANDBOX_OK:
        return
    skip = pytest.mark.skip(reason="bwrap + systemd user sandbox not available")
    for item in items:
        if "sandbox" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def go_cache():
    """Warm the Go build cache once, like a real run does, so Go tasks stay under the time limit."""
    try:
        tasks = llm_bench.load_tasks([llm_bench.DEFAULT_TASKS_DIR])
        llm_bench.check_toolchains([t for t in tasks if t["lang"] == "go"])
    except SystemExit as exc:
        pytest.skip(str(exc))
    with tempfile.TemporaryDirectory(prefix="llm-bench-test-go-") as d:
        # prepare_go_cache exits when the cache can't be used. A SystemExit escaping a session fixture breaks
        # pytest's fixture teardown, so later Go tests would fail with an internal AssertionError instead of this
        # message; pytest.fail reports it for every test that uses the fixture.
        try:
            llm_bench.prepare_go_cache(d)
        except SystemExit as exc:
            pytest.fail(str(exc))
        yield
        llm_bench.GO_CACHE = None


def opts(**kwargs):
    defaults = {
        "timeout": 30,
        "api_key": None,
        "attempts": 1,
        "max_tokens": 100,
        "params": {},
        "context_check": True,
        "run_id": "test-run",
        "settings_hash": "set",
        "repeat": 1,
        "resume": False,
        "max_length_finishes": None,
        "before_model": None,
        "stream": True,
        "tag": None,
    }
    return SimpleNamespace(**{**defaults, **kwargs})


TASKS = [{"name": f"py_t{i}", "lang": "python", "prompt": f"task {i}", "test": "", "config": "cfg"} for i in range(5)]


def run_endpoint(server, tmp_path, models=("test/model",), tasks=TASKS, **kwargs):
    rows = []
    llm_bench.run_endpoint(
        endpoint(server, tmp_path, models), llm_bench.Run(opts(**kwargs), tasks, rows, threading.Event())
    )
    return rows


def endpoint(server, tmp_path, models=("test/model",), results="results.csv"):
    """The Endpoint of server running models; it serves (lists) all of server.models."""
    return llm_bench.Endpoint(
        "m", server.url, list(models), tmp_path / results, tmp_path / "runs", frozenset(server.models)
    )


def read_csv(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


HOOK_CODE = """\
import os, sys
e = os.environ
with open(sys.argv[1], "a") as f:
    f.write(f"{e['LLM_BENCH_ENDPOINT']} {e['LLM_BENCH_URL']} {e['LLM_BENCH_MODEL']}\\n")
print("unloading", e["LLM_BENCH_MODEL"])
sys.exit(3 if e["LLM_BENCH_MODEL"] == sys.argv[2] else 0)
"""


def hook(tmp_path, fail_for=""):
    """A --before-model command that logs its environment to hook.log and fails for model fail_for."""
    return [sys.executable, "-c", HOOK_CODE, str(tmp_path / "hook.log"), fail_for]


def hook_log(tmp_path):
    path = tmp_path / "hook.log"
    return path.read_text().splitlines() if path.exists() else []


def python_cmd(code):
    return [sys.executable, "-c", code]


def row(task, passed_on, **extra):
    return {
        "endpoint": "e",
        "model": "m",
        "task": task,
        "lang": "python",
        "passed": int(passed_on > 0),
        "passed_on": passed_on,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "seconds": 1.0,
        "load_seconds": 2.0,
        "settings": "s1",
        "config": "c1",
        "context": "ok",
        **extra,
    }


RUN1, RUN2, RUN3 = "20261101T100000.000Z", "20261101T120000Z", "20261102T090000.000Z"  # RUN2: whole seconds


BUILTIN_TASKS = llm_bench.load_tasks([llm_bench.DEFAULT_TASKS_DIR])


def make_task(root, lang, name, prompt="Write it.", test="echo ok\n"):
    d = root / lang / name
    d.mkdir(parents=True)
    if prompt is not None:
        (d / "prompt.md").write_text(prompt)
    if test is not None:
        (d / llm_bench.LANGS[lang]["test"]).write_text(test)
    return d


# The sandbox's command line and run_cmd's process handling, checked without bwrap or systemd (the sandbox itself
# is checked by tests/test_e2e.py on a host that has them).
SANDBOX_TOOLS = {"bwrap": "/usr/bin/bwrap", "systemd-run": "/usr/bin/systemd-run", "systemctl": "/usr/bin/systemctl"}
