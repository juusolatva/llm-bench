"""The HTTP client: API keys, size caps, redirects, deadlines, proxies, and listing models."""

import contextlib
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest
from conftest import Reply, free_port

import llm_bench


@pytest.mark.parametrize(
    ("model", "keep"),
    [
        ("qwen3-coder:30b", True),
        ("nomic-embed-text", False),
        ("text-embedding-3-small", False),
        ("qwen2.5-vl-7b", False),
        ("Qwen/Qwen2.5-VL-7B", False),
        ("devlin-7b", True),
    ],
)
def test_default_model_filter(model, keep):
    assert llm_bench.default_model_filter(model) is keep


def test_http_json_sends_api_key(mock_server):
    s = mock_server(api_key="sekrit")
    assert llm_bench.list_models("m", s.url, "sekrit") == ["test/model"]
    assert llm_bench.list_models("m", s.url, "wrong") == []  # 401 is reported and skipped


def test_http_json_enforces_size_cap(mock_server, monkeypatch):
    s = mock_server(models=["x" * 1000])
    monkeypatch.setattr(llm_bench, "MAX_RESPONSE_BYTES", 100)
    with pytest.raises(ValueError, match="exceeds"):
        llm_bench.http_json(f"{s.url}/models")


@pytest.mark.parametrize(
    ("status", "location", "target"),
    [
        (302, "http://127.0.0.1:9/v1/models", "redirect to 'http://127.0.0.1:9/v1/models'"),
        (308, "https://example.com/v1/models", "redirect to 'https://example.com/v1/models'"),
        (302, "file:///etc/passwd", "redirect to 'file:///etc/passwd'"),  # urllib refuses this one itself
        (302, None, "redirect"),
        (300, "/v1/models/a", "redirect to '{base}/v1/models/a'"),  # urllib has no handler for 300
        (301, "http://[bad", "redirect to 'http://[bad'"),  # urljoin() can't parse it
    ],
)
def test_http_json_refuses_redirects(mock_server, status, location, target):
    # urllib's default handler would read the whole redirect body (no size cap; here it would wait for the
    # rest until the timeout) and send the API key to the new location. The error has an empty body.
    s = mock_server(
        api_key="sekrit",
        models_reply=Reply(
            status=status,
            body=b"<html>Moved</html>",
            length=10**9,
            hold=10,
            headers={"Location": location} if location else {},
        ),
    )
    t0 = time.monotonic()
    with pytest.raises(urllib.error.HTTPError) as e:
        llm_bench.http_json(f"{s.url}/models", timeout=5, api_key="sekrit")
    assert time.monotonic() - t0 < 3
    assert e.value.code == status
    assert f"; {target.format(base=s.url.removesuffix('/v1'))} not followed (use the final URL" in e.value.reason
    assert e.value.read() == b""
    assert s.gets == ["/v1/models"]


def harness_drip_server(head, body_bytes, delay):
    """A one-request HTTP server that sends head at once, then body_bytes bytes of "x" one every delay seconds."""
    srv = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = srv.accept()
        with conn, contextlib.suppress(OSError):
            conn.recv(65536)
            conn.sendall(head)
            for _ in range(body_bytes):
                time.sleep(delay)
                conn.sendall(b"x")

    threading.Thread(target=serve, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.getsockname()[1]}/v1/models"


@pytest.mark.parametrize(
    "head",
    [
        b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n",  # the body trickles in
        b"HTTP/1.1 200 OK\r\nX-Slow: ",  # a header trickles in
    ],
)
def test_http_json_stops_a_trickling_reply_at_its_timeout(head):
    # Each byte comes well within the socket timeout, so only the overall deadline ends the request.
    srv, url = harness_drip_server(head, 100, 0.1)
    with srv:
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            llm_bench.http_json(url, timeout=1)
        assert time.monotonic() - start < 3


def test_connection_stops_a_trickling_proxy_reply_at_its_timeout():
    # Opening an HTTPS tunnel through a proxy reads the proxy's CONNECT reply inside connect(): it's bounded too.
    srv, _ = harness_drip_server(b"HTTP/1.1 200 Connection established\r\nX-Slow: ", 100, 0.1)
    with srv:
        conn = llm_bench.DeadlineHTTPConnection("127.0.0.1", srv.getsockname()[1], timeout=1)
        conn.set_tunnel("api.example.invalid", 443)
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            conn.connect()
        assert time.monotonic() - start < 3
        conn.close()


def test_deadline_socket_stops_sending_at_the_deadline():
    # Like an SSL socket, whose sendall loops over send() with a fresh timeout for each piece: a server that takes a
    # little at a time, each well within the socket timeout, is stopped only by the deadline.
    class Sock:
        timeout = 5

        def gettimeout(self):
            return self.timeout

        def settimeout(self, timeout):
            self.timeout = timeout

        def send(self, data):
            time.sleep(0.05)
            return 100

    sock = Sock()
    data = b"x" * 1_000_000
    start = time.monotonic()
    deadline_sock = llm_bench.DeadlineSocket(sock, start + 0.5)
    with pytest.raises(TimeoutError):
        deadline_sock.sendall(data)
    assert time.monotonic() - start < 1
    assert sock.timeout == 5  # restored for the reads that follow


def test_deadline_socket_send_of_nothing_fails_at_once():
    class Sock:
        def gettimeout(self):
            return 5

        def settimeout(self, timeout):
            pass

        def send(self, data):
            return 0

    start = time.monotonic()
    deadline_sock = llm_bench.DeadlineSocket(Sock(), start + 5)
    with pytest.raises(OSError, match="connection closed while sending the request"):
        deadline_sock.sendall(b"x")
    assert time.monotonic() - start < 1


def test_deadline_create_connection_gives_all_addresses_one_deadline(monkeypatch):
    # Two addresses that never answer: together they take the deadline, not the timeout each.
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.1", 80))] * 2
    monkeypatch.setattr(llm_bench.socket, "getaddrinfo", lambda *args: addresses)
    attempts = []

    class Socket:
        def __init__(self, *args):
            self.timeout = None

        def settimeout(self, timeout):
            self.timeout = timeout

        def connect(self, address):
            attempts.append(self.timeout)
            time.sleep(self.timeout)
            raise TimeoutError("timed out")

        def close(self):
            pass

    monkeypatch.setattr(llm_bench.socket, "socket", Socket)
    start = time.monotonic()
    deadline = start + 0.5
    with pytest.raises(TimeoutError):
        llm_bench.deadline_create_connection(("gpu-box", 80), deadline, 10)
    assert time.monotonic() - start < 1
    assert attempts[0] == pytest.approx(0.5, abs=0.05)
    assert len(attempts) <= 2


def test_deadline_create_connection_tries_the_next_address(monkeypatch):
    srv = socket.create_server(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    addresses = [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", free_port())),  # refused
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port)),
    ]
    monkeypatch.setattr(llm_bench.socket, "getaddrinfo", lambda *args: addresses)
    with srv, llm_bench.deadline_create_connection(("gpu-box", port), time.monotonic() + 5, 2) as sock:
        assert sock.getpeername()[1] == port
        assert sock.gettimeout() == 2


@pytest.mark.parametrize(
    ("host", "local"),
    [
        ("localhost", True),
        ("127.0.0.1", True),
        ("::1", True),
        ("192.168.1.20", True),
        ("10.0.0.5", True),
        ("fe80::1", True),
        ("100.64.0.1", True),  # shared address space: carrier-grade NAT, mesh VPNs
        ("100.127.255.254", True),
        ("::ffff:100.100.1.2", True),
        ("100.128.0.1", False),
        ("100.63.255.255", False),
        ("gpu-box", True),
        ("gpu-box.lan", True),
        ("gpu-box.local.", True),
        ("api.example.com", False),
        ("8.8.8.8", False),
        ("2001:4860::8888", False),
    ],
)
def test_is_local_host(host, local):
    assert llm_bench.is_local_host(host) is local


def test_http_json_skips_proxies_only_for_local_hosts(mock_server, monkeypatch):
    # A proxy from the environment (here a dead one) mustn't break requests to this machine or the LAN.
    dead_proxy = urllib.request.ProxyHandler({"http": f"http://127.0.0.1:{free_port()}"})  # nothing listens there
    monkeypatch.setattr(llm_bench, "HTTP_OPENER", urllib.request.build_opener(dead_proxy, *llm_bench.HTTP_HANDLERS))
    s = mock_server()
    assert llm_bench.list_models("m", s.url, None) == ["test/model"]
    with pytest.raises(urllib.error.URLError, match="Connection refused"):  # went to the proxy, not to DNS
        llm_bench.http_json("http://api.example.invalid/v1/models", timeout=5)


def test_warn_plaintext_api_key(capsys):
    endpoints = {
        "lan": "http://192.168.1.20:1234/v1",
        "remote": "http://api.example.com/v1",
        "tls": "https://api.example.com/v1",
    }
    llm_bench.warn_plaintext_api_key(endpoints, None)
    assert capsys.readouterr().err == ""
    llm_bench.warn_plaintext_api_key(endpoints, "sekrit")
    err = capsys.readouterr().err
    assert err == (
        "warning: remote: the API key is sent to api.example.com over plain HTTP, readable on the network path; "
        "use https:// or a tunnel\n"
    )


def test_list_models_reports_redirect(mock_server, capsys):
    s = mock_server(models_reply=Reply(status=301, body=b"", headers={"Location": "/v2/models"}))
    assert llm_bench.list_models("m", s.url, None) == []
    err = capsys.readouterr().err
    assert f"HTTP Error 301: Moved Permanently; redirect to '{s.url.removesuffix('/v1')}/v2/models' not followed" in err
    assert s.gets == ["/v1/models"]


def test_list_models_unreachable(capsys):
    assert llm_bench.list_models("dead", "http://127.0.0.1:9/v1", None) == []
    assert "dead: skipping" in capsys.readouterr().err


def test_list_models_drops_duplicates_and_invalid_ids(mock_server, capsys):
    ids = ["a", 7, "b", "a", None, "x" * (llm_bench.MAX_MODEL_ID_CHARS + 1), "bad\nname", "\ud800", "", "b", "c d"]
    s = mock_server(models_reply=Reply(body=json.dumps({"data": [{"id": m} for m in ids]}).encode()))
    assert llm_bench.list_models("m", s.url, None) == ["a", "b", "c d"]  # in order, each once
    assert (
        "m: ignoring 6 model ID(s) that aren't printable strings of at most 1000 characters" in capsys.readouterr().err
    )


def test_list_models_skips_a_deeply_nested_reply(mock_server, monkeypatch, capsys):
    # json.loads raises RecursionError, which isn't a ValueError: it must not escape and end the whole run. Whether
    # it runs out of stack depends on the machine, so the parse failure is simulated.
    real = llm_bench.json.loads

    def loads(data, *args, **kwargs):
        if data[:3] == b"[[[":
            raise RecursionError("maximum recursion depth exceeded")
        return real(data, *args, **kwargs)

    monkeypatch.setattr(llm_bench.json, "loads", loads)
    s = mock_server(models_reply=Reply(body=b"[" * 100000))
    assert llm_bench.list_models("m", s.url, None) == []
    assert "nested too deeply" in capsys.readouterr().err


def test_read_capped_reads_in_pieces():
    class Body:
        def __init__(self, data):
            self.data, self.reads = data, []

        def read(self, n):
            self.reads.append(n)
            piece, self.data = self.data[:n], self.data[n:]
            return piece

    body = Body(b"x" * 200_000)
    assert llm_bench.read_capped(body, 150_001) == b"x" * 150_001
    piece = llm_bench.HTTP_READ_PIECE_BYTES
    assert body.reads == [piece, piece, 150_001 - 2 * piece]  # never more than one piece per read
    body = Body(b"short")
    assert llm_bench.read_capped(body, 100) == b"short"
    assert body.reads == [100, 95]  # stops at the end of the body


def test_http_json_reads_a_chunked_reply(monkeypatch):
    # One byte per chunk: read in pieces, so http.client never holds the whole capped body as separate chunks.
    monkeypatch.setattr(llm_bench, "MAX_RESPONSE_BYTES", 1000)
    srv = socket.create_server(("127.0.0.1", 0))

    def serve(data):
        conn, _ = srv.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
            conn.sendall(b"".join(b"1\r\n%c\r\n" % c for c in data) + b"0\r\n\r\n")

    with srv:
        url = f"http://127.0.0.1:{srv.getsockname()[1]}/v1/models"
        for data, want in ((b'{"data": []}', {"data": []}), (b"[" + b"1," * 600 + b"1]", None)):
            t = threading.Thread(target=serve, args=(data,))
            t.start()
            if want is None:
                with pytest.raises(ValueError, match="exceeds 1000 bytes"):
                    llm_bench.http_json(url, timeout=5)
            else:
                assert llm_bench.http_json(url, timeout=5) == want
            t.join()


def test_list_models_retries_when_rate_limited(mock_server, capsys):
    limited = Reply(status=429, body=b'{"error": "rate limit"}', headers={"Retry-After": "0"})
    s = mock_server(models_reply=[limited, None])
    assert llm_bench.list_models("m", s.url, None) == ["test/model"]
    assert s.gets == ["/v1/models"] * 2
    assert "m: rate limited; retrying in 0s" in capsys.readouterr().err


def test_list_models_gives_up_when_still_rate_limited(mock_server, monkeypatch, capsys):
    monkeypatch.setattr(llm_bench, "RATE_LIMIT_RETRY_DELAYS_S", (0, 0))
    s = mock_server(models_reply=Reply(status=429, body=b'{"error": "rate limit"}'))
    assert llm_bench.list_models("m", s.url, None) == []
    assert s.gets == ["/v1/models"] * 3  # the first request and 2 retries
    err = capsys.readouterr().err
    assert "m: rate limited; giving up after 2 retries" in err
    assert "m: skipping, cannot list models" in err
    assert "HTTP Error 429" in err


@pytest.mark.parametrize(("status", "reachable"), [(429, True), (500, False), (401, False)])
def test_server_reachable_counts_a_rate_limited_server_as_up(mock_server, status, reachable):
    s = mock_server(models_reply=Reply(status=status, body=b"{}"))
    assert llm_bench.server_reachable(s.url, None) is reachable


def test_plan_models_keeps_every_listed_model(mock_server):
    # Trials need every model the endpoint lists, not just the selected ones, to recognize a reply from another one.
    s = mock_server(models=["a", "b", "text-embedding-x"])
    plan = llm_bench.plan_models(SimpleNamespace(model=["a"], api_key=None), {"m": s.url})
    assert plan == {"m": (["a"], frozenset({"a", "b", "text-embedding-x"}))}
