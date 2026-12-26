"""Tests for reaching ACP through a proxy and a company CA.

Strategy: a local TLS gateway and a local CONNECT proxy on 127.0.0.1, run in
daemon threads. The gateway's certificate is a throwaway self-signed pair for
localhost, made with the openssl command at test time in a temp dir; nothing
certificate-like is kept in the repo. Tests that need it skip when openssl is
not installed; the rest always run.
"""

from __future__ import annotations

import base64
import contextlib
import http.server
import json
import os
import select
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from acp_hermes import net

TOKEN = "gsk_testslug_not-a-real-bearer-token"
SRC = Path(__file__).resolve().parent.parent / "src" / "acp_hermes"


@pytest.fixture(autouse=True)
def _no_ambient_proxy(monkeypatch):
    # Only the env dict and acp_dir given to build_opener may decide; this
    # machine's own proxy variables and system settings must not.
    for name in (
        "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
        "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy", "NODE_EXTRA_CA_CERTS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    getattr(net, "_reset_caches", lambda: None)()
    monkeypatch.setattr(net, "_system_https_proxy", lambda: None)


@pytest.fixture(scope="session")
def localhost_cert(tmp_path_factory):
    """(cert_path, key_path) of a throwaway self-signed pair for localhost. It protects nothing."""
    if shutil.which("openssl") is None:
        pytest.skip("the openssl command is not available, so the throwaway localhost certificate could not be made")
    d = tmp_path_factory.mktemp("localhost-cert")
    cert, key = d / "cert.pem", d / "key.pem"
    base = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
            "-days", "1", "-keyout", str(key), "-out", str(cert)]
    san = ["-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"]
    # Python 3.13+ verifies strictly and wants a key usage on a CA certificate.
    usage = ["-addext", "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign"]
    # Older openssl builds have no -addext; the name is then checked against the CN.
    for args in (base + san + usage, base + san, base):
        try:
            subprocess.run(args, check=True, capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            continue
        if cert.is_file() and key.is_file():
            return cert, key
    # openssl is installed, so this is a real failure, not a reason to skip.
    pytest.fail("openssl is installed but could not make the throwaway localhost certificate")


# ── stubs ───────────────────────────────────────────────────────────────


class _GatewayHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 — http.server naming
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.server.seen.append(
            {"path": self.path, "headers": dict(self.headers), "body": body,
             "client_port": self.client_address[1]}
        )
        status = getattr(self.server, "status", 200)
        out = json.dumps({"decision": "allow"} if status == 200 else {"error": "no"}).encode()
        if getattr(self.server, "reply_body", None) is not None:
            out = self.server.reply_body
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args) -> None:
        pass


class _ConnectProxyHandler(http.server.BaseHTTPRequestHandler):
    def do_CONNECT(self) -> None:  # noqa: N802 — http.server naming
        srv = self.server
        srv.connects.append(
            {"target": self.path, "proxy_auth": self.headers.get("Proxy-Authorization")}
        )
        status = 407 if srv.answer_407 else getattr(srv, "answer_status", None)
        if status:
            self.send_response(status)
            self.send_header("Proxy-Authenticate", 'Basic realm="test"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        host, _, port = self.path.rpartition(":")
        if host not in ("localhost", "127.0.0.1") or not port.isdigit():
            self.send_error(403)
            return
        try:
            upstream = socket.create_connection(("127.0.0.1", int(port)), timeout=5)
        except OSError:
            self.send_error(502)
            return
        time.sleep(getattr(srv, "connect_delay", 0))
        srv.upstream_ports = getattr(srv, "upstream_ports", []) + [upstream.getsockname()[1]]
        self.send_response(200, "Connection Established")
        self.end_headers()
        _relay(self.connection, upstream)

    def log_message(self, *args) -> None:
        pass


def _relay(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            ready, _, _ = select.select([a, b], [], [], 5)
            if not ready:
                return
            for s in ready:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except OSError:
        return
    finally:
        b.close()


@contextlib.contextmanager
def _serve(server: http.server.ThreadingHTTPServer):
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def gateway(localhost_cert):
    cert, key = localhost_cert
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _GatewayHandler)
    server.seen = []
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    with _serve(server):
        yield server


@pytest.fixture
def proxy():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ConnectProxyHandler)
    server.connects = []
    server.answer_407 = False
    with _serve(server):
        yield server


def _port(server) -> int:
    return server.server_address[1]


def _acp_dir(tmp_path: Path, **network) -> Path:
    d = tmp_path / "acp"
    d.mkdir(exist_ok=True)
    if network:
        (d / "network.json").write_text(json.dumps(network))
    return d


def _request(gateway) -> urllib.request.Request:
    return urllib.request.Request(
        f"https://localhost:{_port(gateway)}/govern/tool-use",
        data=json.dumps({"tool_name": "terminal"}).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )


def _proxy_handlers(opener) -> list:
    return [h for h in opener.handlers if isinstance(h, net._SavedProxyHandler)]


# ── 1-7: proxy and CA ───────────────────────────────────────────────────


def test_saved_proxy_and_ca_file_reach_the_gateway(tmp_path, gateway, proxy, localhost_cert):
    cert, _ = localhost_cert
    acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}", caFile=str(cert))
    opener = net.build_opener({}, acp)
    assert opener is not None

    with opener.open(_request(gateway), timeout=5) as resp:
        assert resp.status == 200
        assert json.loads(resp.read())["decision"] == "allow"

    assert [c["target"] for c in proxy.connects] == [f"localhost:{_port(gateway)}"]
    assert len(gateway.seen) == 1
    seen = gateway.seen[0]
    assert seen["path"] == "/govern/tool-use"
    assert seen["headers"].get("Authorization") == f"Bearer {TOKEN}"
    assert json.loads(seen["body"]) == {"tool_name": "terminal"}


def test_proxy_credentials_go_to_the_proxy_only(tmp_path, gateway, proxy, localhost_cert):
    cert, _ = localhost_cert
    acp = _acp_dir(
        tmp_path, proxy=f"http://user:pass@127.0.0.1:{_port(proxy)}", caFile=str(cert)
    )
    opener = net.build_opener({}, acp)

    with opener.open(_request(gateway), timeout=5) as resp:
        assert resp.status == 200

    expected = "Basic " + base64.b64encode(b"user:pass").decode("ascii")
    assert [c["proxy_auth"] for c in proxy.connects] == [expected]
    # The gateway never sees the proxy's credentials.
    assert "Proxy-Authorization" not in gateway.seen[0]["headers"]


def test_no_proxy_goes_direct(tmp_path, gateway, proxy, localhost_cert):
    cert, _ = localhost_cert
    acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}", caFile=str(cert))
    opener = net.build_opener({"NO_PROXY": "localhost"}, acp)

    with opener.open(_request(gateway), timeout=5) as resp:
        assert resp.status == 200

    assert proxy.connects == []
    assert len(gateway.seen) == 1


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "https_proxy"])
def test_environment_proxy_wins_over_saved_proxy(tmp_path, name):
    acp = _acp_dir(tmp_path, proxy="http://proxy.example.internal:3128", caFile=None)
    # The environment proxy is used as urllib would; the saved one is not.
    opener = net.build_opener({name: "http://127.0.0.1:1"}, acp)
    assert _proxy_handlers(opener) == []
    assert [h.proxies for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)] == [
        {"https": "http://127.0.0.1:1"}
    ]
    # Without it, the saved proxy is used.
    opener = net.build_opener({}, acp)
    assert opener is not None
    assert len(_proxy_handlers(opener)) == 1


def test_system_proxy_wins_over_saved_proxy(tmp_path, monkeypatch):
    acp = _acp_dir(tmp_path, proxy="http://proxy.example.internal:3128", caFile=None)
    monkeypatch.setattr(net, "_system_https_proxy", lambda: "http://system.example.internal:8080")
    opener = net.build_opener({}, acp)
    assert _proxy_handlers(opener) == []
    assert [h.proxies for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)] == [
        {"https": "http://system.example.internal:8080"}
    ]


@pytest.mark.parametrize("name", ["HTTP_PROXY", "all_proxy", "NO_PROXY"])
def test_saved_proxy_used_when_env_hides_system_proxy(tmp_path, monkeypatch, name):
    # Any *_proxy variable makes urllib read proxies from the environment only,
    # so the system https proxy is not used and the saved one must be.
    acp = _acp_dir(tmp_path, proxy="http://proxy.example.internal:3128", caFile=None)
    monkeypatch.setattr(net, "_system_https_proxy", lambda: "http://system.example.internal:8080")
    opener = net.build_opener({name: "http://127.0.0.1:1"}, acp)
    assert opener is not None
    assert len(_proxy_handlers(opener)) == 1


def test_proxy_credentials_need_user_and_password():
    target = "https://api.agenticcontrolplane.com/govern/tool-use"

    req = urllib.request.Request(target)
    handler = net._SavedProxyHandler("http://user@proxy.example.internal:3128", None)
    handler.proxy_open(req, "http://user@proxy.example.internal:3128", "https")
    assert req.get_header("Proxy-authorization") is None
    assert req.host == "proxy.example.internal:3128"

    req = urllib.request.Request(target)
    url = "http://user:p%2Fss@proxy.example.internal:3128"
    net._SavedProxyHandler(url, None).proxy_open(req, url, "https")
    expected = "Basic " + base64.b64encode(b"user:p/ss").decode("ascii")
    assert req.get_header("Proxy-authorization") == expected


def test_bad_proxy_port_is_a_url_error_without_credentials():
    url = "http://user:s3cretpass@proxy.example.internal:notaport"
    req = urllib.request.Request("https://api.agenticcontrolplane.com/govern/tool-use")
    with pytest.raises(urllib.error.URLError) as info:
        net._SavedProxyHandler(url, None).proxy_open(req, url, "https")
    assert "s3cretpass" not in str(info.value)
    assert "proxy.example.internal" in str(info.value)


def test_proxy_407_does_not_leak_secrets(tmp_path, gateway, proxy, localhost_cert):
    cert, _ = localhost_cert
    proxy.answer_407 = True
    acp = _acp_dir(
        tmp_path, proxy=f"http://user:s3cretpass@127.0.0.1:{_port(proxy)}", caFile=str(cert)
    )
    opener = net.build_opener({}, acp)

    with pytest.raises((urllib.error.URLError, OSError)) as info:
        opener.open(_request(gateway), timeout=5)

    text = str(info.value)
    assert TOKEN not in text
    assert "s3cretpass" not in text
    assert gateway.seen == []


def test_untrusted_certificate_is_refused(tmp_path, gateway, proxy):
    acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}", caFile=None)
    opener = net.build_opener({}, acp)
    assert opener is not None

    with pytest.raises((urllib.error.URLError, OSError)) as info:
        opener.open(_request(gateway), timeout=5)

    reason = getattr(info.value, "reason", info.value)
    assert isinstance(reason, ssl.SSLCertVerificationError), repr(info.value)
    assert len(proxy.connects) == 1
    assert gateway.seen == []


def test_node_extra_ca_certs_is_trusted(tmp_path, gateway, localhost_cert):
    cert, _ = localhost_cert
    acp = _acp_dir(tmp_path)
    opener = net.build_opener({"NODE_EXTRA_CA_CERTS": str(cert)}, acp)
    assert opener is not None
    assert _proxy_handlers(opener) == []

    with opener.open(_request(gateway), timeout=5) as resp:
        assert resp.status == 200
        assert json.loads(resp.read())["decision"] == "allow"
    assert len(gateway.seen) == 1


def test_unloadable_ca_files_add_no_handler(tmp_path):
    bad = tmp_path / "not-a-ca.txt"
    bad.write_text("this is not a certificate")
    acp = _acp_dir(tmp_path, proxy=None, caFile=str(tmp_path / "missing.crt"))
    assert net.build_opener({"NODE_EXTRA_CA_CERTS": str(bad)}, acp) is None


# ── 8: nothing configured is today's path ───────────────────────────────


def test_nothing_configured_is_the_plain_urlopen_call(tmp_path, monkeypatch):
    acp = _acp_dir(tmp_path)
    assert net.build_opener({}, acp) is None

    calls = []
    sentinel = object()

    def _recorder(*args, **kwargs):
        calls.append((args, kwargs))
        return sentinel

    monkeypatch.setattr(urllib.request, "urlopen", _recorder)
    monkeypatch.setattr(net, "build_opener", lambda *a, **k: None)
    req = urllib.request.Request("https://api.agenticcontrolplane.com/govern/health")

    assert net.urlopen(req, timeout=3) is sentinel
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == (req,) and args[0] is req
    assert kwargs == {"timeout": 3}


def test_failure_building_the_opener_falls_back_to_plain_urlopen(monkeypatch):
    calls = []

    def _boom(*a, **k):
        raise RuntimeError("cannot build")

    monkeypatch.setattr(net, "build_opener", _boom)
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: calls.append((req, timeout)))
    req = urllib.request.Request("https://api.agenticcontrolplane.com/govern/health")
    net.urlopen(req, timeout=4)
    assert calls == [(req, 4)]


# ── 9: read_network_file ────────────────────────────────────────────────


def test_read_network_file_valid(tmp_path):
    acp = _acp_dir(
        tmp_path, proxy="http://proxy.corp:3128", caFile="/etc/corp/ca.pem",
        source="test", writtenAt="2026-01-01T00:00:00Z",
    )
    assert net.read_network_file(acp) == {"proxy": "http://proxy.corp:3128", "ca_file": "/etc/corp/ca.pem"}


def test_read_network_file_missing(tmp_path):
    assert net.read_network_file(_acp_dir(tmp_path)) == {"proxy": None, "ca_file": None}


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '"text"', "null", ""])
def test_read_network_file_bad_content(tmp_path, content):
    acp = _acp_dir(tmp_path)
    (acp / "network.json").write_text(content)
    assert net.read_network_file(acp) == {"proxy": None, "ca_file": None}


def test_read_network_file_symlink_is_ignored(tmp_path):
    real = tmp_path / "elsewhere.json"
    real.write_text(json.dumps({"proxy": "http://proxy.corp:3128", "caFile": "/etc/corp/ca.pem"}))
    acp = _acp_dir(tmp_path)
    os.symlink(real, acp / "network.json")
    assert net.read_network_file(acp) == {"proxy": None, "ca_file": None}


def test_read_network_file_directory_is_ignored(tmp_path):
    acp = _acp_dir(tmp_path)
    (acp / "network.json").mkdir()
    assert net.read_network_file(acp) == {"proxy": None, "ca_file": None}


def test_read_network_file_relative_ca_file(tmp_path):
    acp = _acp_dir(tmp_path, proxy="http://proxy.corp:3128", caFile="certs/ca.pem")
    assert net.read_network_file(acp) == {"proxy": "http://proxy.corp:3128", "ca_file": None}


def test_read_network_file_fifo_does_not_block(tmp_path):
    if not hasattr(os, "mkfifo"):
        pytest.skip("this platform has no named pipes")
    acp = _acp_dir(tmp_path)
    os.mkfifo(acp / "network.json")
    assert net.read_network_file(acp) == {"proxy": None, "ca_file": None}


@pytest.mark.parametrize(
    "value",
    ["http://proxy.corp:3128/", "http://user:p%2Fss@proxy.corp:3128", "http://proxy.corp"],
)
def test_read_network_file_accepts_proxy(tmp_path, value):
    acp = _acp_dir(tmp_path, proxy=value, caFile=None)
    assert net.read_network_file(acp) == {"proxy": value, "ca_file": None}


@pytest.mark.parametrize(
    "value",
    [
        "https://proxy.corp:3128", "", "proxy.corp:3128", 3128, "http://",
        # A bad port would raise on every request.
        "http://proxy.corp:abc", "http://proxy.corp:99999", "http://proxy.corp:0",
        # An unencoded "/", "#" or "?" in a password moves the host.
        "http://user:p/ss@proxy.corp:8080", "http://user:1/ss@proxy.corp:8080",
        "http://user:p#ss@proxy.corp:8080", "http://user:p?ss@proxy.corp:8080",
    ],
)
def test_read_network_file_bad_proxy(tmp_path, value):
    acp = _acp_dir(tmp_path, proxy=value, caFile="/etc/corp/ca.pem")
    assert net.read_network_file(acp) == {"proxy": None, "ca_file": "/etc/corp/ca.pem"}


# ── 10: no_proxy_match ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("host", "port", "no_proxy", "expected"),
    [
        ("govern.agenticcontrolplane.com", 443, ".agenticcontrolplane.com", True),
        ("govern.agenticcontrolplane.com", 443, "agenticcontrolplane.com:8443", False),
        ("govern.agenticcontrolplane.com", 443, "*", True),
        ("notagenticcontrolplane.com", 443, "agenticcontrolplane.com", False),
        ("govern.agenticcontrolplane.com", 443, None, False),
        ("api.agenticcontrolplane.com", 443, "*.agenticcontrolplane.com", True),
        ("agenticcontrolplane.com", 443, "agenticcontrolplane.com", True),
        ("API.AgenticControlPlane.com", 443, "agenticcontrolplane.COM", True),
        ("api.agenticcontrolplane.com", 8443, "agenticcontrolplane.com:8443", True),
        ("api.agenticcontrolplane.com", 443, "example.com, agenticcontrolplane.com", True),
        ("api.agenticcontrolplane.com", 443, "", False),
        ("localhost", 443, "localhost", True),
    ],
)
def test_no_proxy_match(host, port, no_proxy, expected):
    assert net.no_proxy_match(host, port, no_proxy) is expected


# ── 11: every call site goes through net.urlopen ────────────────────────


@pytest.mark.parametrize("name", ["__init__.py", "cli.py"])
def test_call_sites_use_net_urlopen(name):
    text = (SRC / name).read_text(encoding="utf-8")
    assert "urllib.request.urlopen" not in text
    assert "net.urlopen(" in text
