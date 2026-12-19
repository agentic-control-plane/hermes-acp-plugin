"""A proxy that refuses, answers garbage or cannot be reached: one direct try.

Local sockets only. The stubs and the throwaway localhost certificate come
from test_net.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import acp_hermes
from acp_hermes import net

from .test_net import (  # noqa: F401 — fixtures are used by name
    TOKEN,
    _acp_dir,
    _no_ambient_proxy,
    _port,
    _request,
    gateway,
    localhost_cert,
    proxy,
)

SECRET = "s3cretpass"


@contextlib.contextmanager
def _raw_server(reply: bytes | None):
    """A TCP server that sends `reply` to whatever it is sent and closes, or,
    with reply=None, accepts and never answers."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    srv.settimeout(0.1)
    stop = threading.Event()
    held: list[socket.socket] = []

    def run() -> None:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if reply is None:
                held.append(conn)
                continue
            try:
                conn.settimeout(2)
                conn.recv(65536)
                conn.sendall(reply)
            except OSError:
                pass
            finally:
                conn.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield srv.getsockname()[1]
    finally:
        stop.set()
        thread.join(2)
        srv.close()
        for c in held:
            c.close()


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _route_via(monkeypatch, acp: Path, env: dict | None = None) -> None:
    build = net.build_opener
    monkeypatch.setattr(net, "build_opener", lambda: build(dict(env or {}), acp))


def _assert_no_secrets(*texts: str) -> None:
    for text in texts:
        assert SECRET not in text
        assert TOKEN not in text


# ── net.urlopen: proxy failures go direct once ──────────────────────────


@pytest.mark.parametrize("status", [407, 403, 502])
def test_proxy_refusal_goes_direct_once(tmp_path, monkeypatch, gateway, proxy, localhost_cert, status):
    cert, _ = localhost_cert
    proxy.answer_status = status
    acp = _acp_dir(tmp_path, proxy=f"http://user:{SECRET}@127.0.0.1:{_port(proxy)}", caFile=str(cert))
    _route_via(monkeypatch, acp)

    with net.urlopen(_request(gateway), timeout=4) as resp:
        assert resp.status == 200
        assert json.loads(resp.read())["decision"] == "allow"

    assert len(proxy.connects) == 1
    assert len(gateway.seen) == 1
    headers = gateway.seen[0]["headers"]
    assert headers.get("Authorization") == f"Bearer {TOKEN}"
    assert not any(k.lower() == "proxy-authorization" for k in headers)


def test_closed_proxy_port_goes_direct(tmp_path, monkeypatch, gateway, localhost_cert):
    cert, _ = localhost_cert
    acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{_closed_port()}", caFile=str(cert))
    _route_via(monkeypatch, acp)

    started = time.monotonic()
    with net.urlopen(_request(gateway), timeout=4) as resp:
        assert resp.status == 200
    assert time.monotonic() - started < 1.0
    assert len(gateway.seen) == 1


def test_slow_but_healthy_proxy_is_used(tmp_path, monkeypatch, gateway, proxy, localhost_cert):
    cert, _ = localhost_cert
    proxy.connect_delay = 1.5
    acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}", caFile=str(cert))
    _route_via(monkeypatch, acp)

    started = time.monotonic()
    with net.urlopen(_request(gateway), timeout=4) as resp:
        assert resp.status == 200
    elapsed = time.monotonic() - started
    assert 1.4 <= elapsed < 3, elapsed
    # The one request came through the tunnel: no direct connection at all.
    assert len(gateway.seen) == 1
    assert [s["client_port"] for s in gateway.seen] == proxy.upstream_ports


def test_failed_proxy_is_skipped_for_a_while(tmp_path, monkeypatch, gateway, proxy, localhost_cert):
    cert, _ = localhost_cert
    now = [1000.0]
    monkeypatch.setattr(net, "_clock", lambda: now[0])
    proxy.answer_status = 407
    acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}", caFile=str(cert))
    _route_via(monkeypatch, acp)

    def call() -> None:
        with net.urlopen(_request(gateway), timeout=4) as resp:
            assert resp.status == 200

    call()
    assert len(proxy.connects) == 1
    now[0] += net.PROXY_DOWN_SECONDS - 1
    call()  # skipped: straight to ACP
    assert len(proxy.connects) == 1
    now[0] += 2
    call()  # the time is up: the proxy is tried again
    assert len(proxy.connects) == 2
    call()
    assert len(proxy.connects) == 2
    # A changed network.json gives the proxy a fresh chance.
    (acp / "network.json").write_text(
        json.dumps({"proxy": f"http://127.0.0.1:{_port(proxy)}/", "caFile": str(cert)})
    )
    call()
    assert len(proxy.connects) == 3
    assert len(gateway.seen) == 5


def _route_with_blockable_direct(monkeypatch, acp: Path, blocked: list) -> None:
    """Like _route_via, but while blocked[0] is true the direct attempt is
    refused, as on a network where only the proxy leads out."""
    build = net.build_opener

    class _Refused:
        def open(self, req, timeout=None):
            raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))

    def _build():
        opener = build({}, acp)
        if blocked[0] and opener is not None:
            opener.acp_direct = _Refused()
        return opener

    monkeypatch.setattr(net, "build_opener", _build)


def test_one_proxy_blip_with_direct_blocked_does_not_skip_the_proxy(
    tmp_path, monkeypatch, gateway, proxy, localhost_cert
):
    cert, _ = localhost_cert
    acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}", caFile=str(cert))
    _route_with_blockable_direct(monkeypatch, acp, [True])

    proxy.answer_status = 502
    with pytest.raises(urllib.error.URLError) as info:
        net.urlopen(_request(gateway), timeout=4)
    assert "direct connection also failed" in str(info.value)
    assert net._proxy_down == {}

    proxy.answer_status = None
    for expected in (2, 3):
        with net.urlopen(_request(gateway), timeout=4) as resp:
            assert resp.status == 200
        assert len(proxy.connects) == expected
    assert len(gateway.seen) == 2


@pytest.mark.parametrize("how", ["refused", "block page"])
def test_a_failed_direct_attempt_during_the_skip_ends_it(
    tmp_path, monkeypatch, gateway, proxy, localhost_cert, how
):
    cert, _ = localhost_cert
    blocked = [False]
    acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}", caFile=str(cert))
    _route_with_blockable_direct(monkeypatch, acp, blocked)

    proxy.answer_status = 407
    with net.urlopen(_request(gateway), timeout=4) as resp:  # ACP answers direct: skip
        assert resp.status == 200
    assert len(proxy.connects) == 1 and list(net._proxy_down)

    if how == "refused":
        blocked[0] = True
    else:
        gateway.status = 401
        gateway.reply_body = b"<html>blocked</html>"
    with pytest.raises(urllib.error.URLError) as info:
        net.urlopen(_request(gateway), timeout=4)  # during the skip: direct only
    assert not isinstance(info.value, urllib.error.HTTPError)
    assert len(proxy.connects) == 1
    assert net._proxy_down == {}

    blocked[0] = False
    gateway.status = 200
    gateway.reply_body = None
    proxy.answer_status = None
    with net.urlopen(_request(gateway), timeout=4) as resp:  # the proxy is tried again
        assert resp.status == 200
    assert len(proxy.connects) == 2


@pytest.mark.parametrize(
    "status, body, skips",
    [
        (200, None, True),
        (503, json.dumps({"ok": False, "reason": "overloaded"}).encode(), True),
        (503, b"<html>Service blocked</html>", False),
        (503, b"", False),
    ],
)
def test_only_an_acp_answer_on_the_direct_attempt_starts_the_skip(
    tmp_path, monkeypatch, gateway, proxy, localhost_cert, status, body, skips
):
    cert, _ = localhost_cert
    proxy.answer_status = 407
    gateway.status = status
    gateway.reply_body = body
    acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}", caFile=str(cert))
    _route_via(monkeypatch, acp)

    def call() -> None:
        try:
            net.urlopen(_request(gateway), timeout=4).close()
        except urllib.error.HTTPError as exc:
            # The answer itself is still handed on as an HTTP error.
            assert exc.code == status
            exc.close()

    call()
    assert bool(net._proxy_down) is skips
    call()
    assert len(proxy.connects) == (1 if skips else 2)


def test_silent_proxy_goes_direct_after_the_window(tmp_path, monkeypatch, gateway, localhost_cert):
    cert, _ = localhost_cert
    with _raw_server(None) as port:
        acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{port}", caFile=str(cert))
        _route_via(monkeypatch, acp)
        started = time.monotonic()
        with net.urlopen(_request(gateway), timeout=4) as resp:
            assert resp.status == 200
        elapsed = time.monotonic() - started
    assert len(gateway.seen) == 1
    # The proxy accepted, so it had half the budget to answer; then direct.
    assert 1.9 <= elapsed < 4, elapsed


def test_garbage_from_the_proxy_goes_direct(tmp_path, monkeypatch, gateway, localhost_cert):
    cert, _ = localhost_cert
    with _raw_server(b"this is not http\r\n\r\n") as port:
        acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{port}", caFile=str(cert))
        _route_via(monkeypatch, acp)
        with net.urlopen(_request(gateway), timeout=4) as resp:
            assert resp.status == 200
    assert len(gateway.seen) == 1


def test_environment_proxy_refusal_goes_direct_past_the_environment(
    tmp_path, monkeypatch, gateway, proxy, localhost_cert
):
    cert, _ = localhost_cert
    url = f"http://user:{SECRET}@127.0.0.1:{_port(proxy)}"
    monkeypatch.setenv("HTTPS_PROXY", url)
    acp = _acp_dir(tmp_path, caFile=str(cert))
    _route_via(monkeypatch, acp, {"HTTPS_PROXY": url})

    # Working: the request goes through the environment proxy.
    with net.urlopen(_request(gateway), timeout=4) as resp:
        assert resp.status == 200
    assert len(proxy.connects) == 1

    # Refused: one direct attempt, not through the environment proxy again.
    proxy.answer_status = 407
    with net.urlopen(_request(gateway), timeout=4) as resp:
        assert resp.status == 200
    assert len(proxy.connects) == 2
    assert len(gateway.seen) == 2


def test_refusal_and_direct_failure_stay_inside_the_budget(tmp_path, monkeypatch, localhost_cert):
    cert, _ = localhost_cert
    with _raw_server(None) as proxy_port, _raw_server(None) as gw_port:
        acp = _acp_dir(tmp_path, proxy=f"http://user:{SECRET}@127.0.0.1:{proxy_port}", caFile=str(cert))
        _route_via(monkeypatch, acp)
        req = urllib.request.Request(
            f"https://localhost:{gw_port}/govern/tool-use",
            data=b"{}",
            method="POST",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        started = time.monotonic()
        with pytest.raises(urllib.error.URLError) as info:
            net.urlopen(req, timeout=2)
        elapsed = time.monotonic() - started
    assert elapsed < 2.5, elapsed
    text = str(info.value)
    assert "direct connection also failed" in text
    assert f"127.0.0.1:{proxy_port}" in text
    _assert_no_secrets(text, repr(info.value))


def test_gateway_error_through_a_working_tunnel_is_not_retried(
    tmp_path, monkeypatch, gateway, proxy, localhost_cert
):
    cert, _ = localhost_cert
    gateway.status = 503
    acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}", caFile=str(cert))
    _route_via(monkeypatch, acp)
    with pytest.raises(urllib.error.HTTPError) as info:
        net.urlopen(_request(gateway), timeout=4)
    assert info.value.code == 503
    assert len(proxy.connects) == 1
    assert len(gateway.seen) == 1


def test_certificate_failure_through_a_working_tunnel_is_not_retried(tmp_path, monkeypatch, gateway, proxy):
    acp = _acp_dir(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}")
    _route_via(monkeypatch, acp)
    with pytest.raises(urllib.error.URLError) as info:
        net.urlopen(_request(gateway), timeout=4)
    assert not isinstance(info.value.reason, net.ProxyFailure)
    assert "direct" not in str(info.value)
    assert len(proxy.connects) == 1


# ── the hook: outcomes and lapses ───────────────────────────────────────


@pytest.fixture
def hook(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ACP_BEARER_TOKEN", TOKEN)
    acp_hermes._drain_lapses()
    yield acp_hermes
    acp_hermes._drain_lapses()


def _home_network(tmp_path: Path, **network) -> None:
    d = tmp_path / ".acp"
    d.mkdir(exist_ok=True)
    (d / "network.json").write_text(json.dumps(network))


def test_hook_proxy_refusal_is_governed_directly(tmp_path, monkeypatch, hook, gateway, proxy, localhost_cert, capsys):
    cert, _ = localhost_cert
    proxy.answer_status = 407
    _home_network(tmp_path, proxy=f"http://user:{SECRET}@127.0.0.1:{_port(proxy)}", caFile=str(cert))
    monkeypatch.setenv("ACP_API_BASE", f"https://localhost:{_port(gateway)}")

    assert hook._pre_tool_call("terminal", {"command": "ls"}, task_id="t1") is None
    assert len(gateway.seen) == 1
    assert hook._drain_lapses() == []
    err = capsys.readouterr().err
    assert "key rejected" not in err
    _assert_no_secrets(err)


def test_hook_gateway_401_through_tunnel_is_a_rejected_key(
    tmp_path, monkeypatch, hook, gateway, proxy, localhost_cert, capsys
):
    cert, _ = localhost_cert
    gateway.status = 401
    _home_network(tmp_path, proxy=f"http://user:{SECRET}@127.0.0.1:{_port(proxy)}", caFile=str(cert))
    monkeypatch.setenv("ACP_API_BASE", f"https://localhost:{_port(gateway)}")

    assert hook._pre_tool_call("terminal", {"command": "ls"}, task_id="t1") is None
    assert len(proxy.connects) == 1
    assert len(gateway.seen) == 1  # no direct retry
    lapses = hook._drain_lapses()
    assert [lapse["detail"] for lapse in lapses] == ["key rejected at PreToolUse: http 401"]
    _assert_no_secrets(capsys.readouterr().err)


def test_hook_gateway_non_json_401_through_tunnel_is_still_a_rejected_key(
    tmp_path, monkeypatch, hook, gateway, proxy, localhost_cert
):
    # The normal path is unchanged: any 401 from the far end is the key.
    cert, _ = localhost_cert
    gateway.status = 401
    gateway.reply_body = b"<html>blocked</html>"
    _home_network(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}", caFile=str(cert))
    monkeypatch.setenv("ACP_API_BASE", f"https://localhost:{_port(gateway)}")
    assert hook._pre_tool_call("terminal", {"command": "ls"}, task_id="t1") is None
    assert [lapse["detail"] for lapse in hook._drain_lapses()] == ["key rejected at PreToolUse: http 401"]


@pytest.mark.parametrize(
    "body",
    [
        b"<html>Blocked by your network administrator</html>",
        b"",
        b'["not", "acp"]',
        b'{"message": "blocked", "ok": true}',
    ],
)
@pytest.mark.parametrize("status", [401, 403])
def test_hook_direct_fallback_block_page_is_unreachable_not_a_key(
    tmp_path, monkeypatch, hook, gateway, proxy, localhost_cert, capsys, status, body
):
    cert, _ = localhost_cert
    proxy.answer_status = 407
    gateway.status = status
    gateway.reply_body = body
    _home_network(tmp_path, proxy=f"http://user:{SECRET}@127.0.0.1:{_port(proxy)}", caFile=str(cert))
    monkeypatch.setenv("ACP_API_BASE", f"https://localhost:{_port(gateway)}")

    assert hook._pre_tool_call("terminal", {"command": "ls"}, task_id="t1") is None
    assert len(gateway.seen) == 1
    lapses = hook._drain_lapses()
    assert len(lapses) == 1
    detail = lapses[0]["detail"]
    assert detail.startswith("gateway unreachable at PreToolUse:")
    assert f"HTTP {status} that is not from ACP" in detail
    err = capsys.readouterr().err
    assert "KEY REJECTED" not in err
    _assert_no_secrets(detail, err)


@pytest.mark.parametrize(
    "payload, code",
    [
        ({"ok": False, "reason": "unauthenticated"}, None),
        ({"ok": False, "reason": "unauthenticated", "code": "x"}, "x"),
        ({"ok": False, "error": "invalid key"}, None),
        ({"error": "workspace deleted", "code": "workspace_deleted"}, "workspace_deleted"),
    ],
)
def test_hook_direct_fallback_acp_401_is_a_rejected_key(
    tmp_path, monkeypatch, hook, gateway, proxy, localhost_cert, payload, code
):
    cert, _ = localhost_cert
    proxy.answer_status = 407
    gateway.status = 401
    gateway.reply_body = json.dumps(payload).encode()
    _home_network(tmp_path, proxy=f"http://127.0.0.1:{_port(proxy)}", caFile=str(cert))
    monkeypatch.setenv("ACP_API_BASE", f"https://localhost:{_port(gateway)}")

    seen = []
    real = acp_hermes._key_rejected
    monkeypatch.setattr(acp_hermes, "_key_rejected", lambda *a: seen.append(a) or real(*a))
    assert hook._pre_tool_call("terminal", {"command": "ls"}, task_id="t1") is None
    # The body survives the check: its code still reaches the handler.
    assert [(a[1], a[2]) for a in seen] == [(401, code)]
    assert [lapse["detail"] for lapse in hook._drain_lapses()] == ["key rejected at PreToolUse: http 401"]


def test_hook_refusal_and_direct_failure_is_unreachable_with_a_lapse(
    tmp_path, monkeypatch, hook, proxy, localhost_cert, capsys
):
    cert, _ = localhost_cert
    proxy.answer_status = 407
    monkeypatch.setattr(acp_hermes, "REQUEST_TIMEOUT_SECONDS", 1.5)
    with _raw_server(None) as gw_port:
        _home_network(tmp_path, proxy=f"http://user:{SECRET}@127.0.0.1:{_port(proxy)}", caFile=str(cert))
        monkeypatch.setenv("ACP_API_BASE", f"https://localhost:{gw_port}")
        started = time.monotonic()
        assert hook._pre_tool_call("terminal", {"command": "ls"}, task_id="t1") is None
        elapsed = time.monotonic() - started
    assert elapsed < 2.0, elapsed
    lapses = hook._drain_lapses()
    assert len(lapses) == 1
    detail = lapses[0]["detail"]
    assert detail.startswith("gateway unreachable at PreToolUse:")
    assert "407" in detail and "direct connection also failed" in detail
    assert "key rejected" not in detail
    _assert_no_secrets(detail, capsys.readouterr().err)


def test_hook_garbage_from_proxy_and_no_direct_route_does_not_raise(
    tmp_path, monkeypatch, hook, localhost_cert, capsys
):
    cert, _ = localhost_cert
    with _raw_server(b"\x00\x01garbage " + SECRET.encode() + b"\r\n\r\n") as port:
        _home_network(tmp_path, proxy=f"http://user:{SECRET}@127.0.0.1:{port}", caFile=str(cert))
        monkeypatch.setenv("ACP_API_BASE", f"https://localhost:{_closed_port()}")
        assert hook._pre_tool_call("terminal", {"command": "ls"}, task_id="t1") is None
    lapses = hook._drain_lapses()
    assert len(lapses) == 1
    assert lapses[0]["detail"].startswith("gateway unreachable at PreToolUse:")
    _assert_no_secrets(lapses[0]["detail"], capsys.readouterr().err)


@pytest.mark.parametrize(
    "exc",
    [
        http.client.BadStatusLine("garbage"),
        http.client.IncompleteRead(b"x"),
        http.client.LineTooLong("header line"),
        ValueError(f"Invalid header value b'Bearer {TOKEN}\\n'"),
    ],
)
def test_hook_transport_exceptions_become_unreachable(monkeypatch, hook, exc, capsys):
    def _raise(req, timeout):
        raise exc

    monkeypatch.setattr(net, "urlopen", _raise)
    assert hook._pre_tool_call("terminal", {"command": "ls"}, task_id="t1") is None
    lapses = hook._drain_lapses()
    assert len(lapses) == 1
    assert lapses[0]["detail"] == f"gateway unreachable at PreToolUse: {type(exc).__name__}"
    _assert_no_secrets(capsys.readouterr().err)


# ── CA files ────────────────────────────────────────────────────────────


def test_oversized_ca_file_is_ignored(tmp_path, localhost_cert):
    cert, _ = localhost_cert
    big = tmp_path / "big.pem"
    pem = Path(cert).read_bytes()
    big.write_bytes(pem + b"#" * (4 * 1024 * 1024))
    acp = _acp_dir(tmp_path)
    assert net.build_opener({"NODE_EXTRA_CA_CERTS": str(big)}, acp) is None
    # The same certificate at normal size is trusted, so the cap is what refused it.
    assert net.build_opener({"NODE_EXTRA_CA_CERTS": str(cert)}, acp) is not None


def test_directory_ca_file_is_ignored(tmp_path):
    d = tmp_path / "certs"
    d.mkdir()
    acp = _acp_dir(tmp_path, caFile=str(d))
    assert net.build_opener({}, acp) is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs here")
def test_fifo_ca_file_is_ignored_without_blocking(tmp_path):
    fifo = tmp_path / "ca.pem"
    os.mkfifo(fifo)
    acp = _acp_dir(tmp_path)
    started = time.monotonic()
    assert net.build_opener({"NODE_EXTRA_CA_CERTS": str(fifo)}, acp) is None
    assert time.monotonic() - started < 1


# ── cache ───────────────────────────────────────────────────────────────


def test_network_file_is_read_once_until_it_changes(tmp_path, monkeypatch):
    reads = []
    real = net.read_network_file
    monkeypatch.setattr(net, "read_network_file", lambda d: reads.append(d) or real(d))

    acp = _acp_dir(tmp_path, proxy="http://proxy-a.example.internal:3128")
    for _ in range(3):
        opener = net.build_opener({}, acp)
        assert [h.proxies for h in opener.handlers if isinstance(h, net._SavedProxyHandler)] == [
            {"https": "http://proxy-a.example.internal:3128"}
        ]
    assert len(reads) == 1

    (acp / "network.json").write_text(json.dumps({"proxy": "http://proxy-bb.example.internal:3129"}))
    opener = net.build_opener({}, acp)
    assert [h.proxies for h in opener.handlers if isinstance(h, net._SavedProxyHandler)] == [
        {"https": "http://proxy-bb.example.internal:3129"}
    ]
    assert len(reads) == 2

    (acp / "network.json").unlink()
    assert net.build_opener({}, acp) is None
