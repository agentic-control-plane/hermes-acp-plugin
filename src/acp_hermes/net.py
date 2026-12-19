"""How the plugin reaches ACP on a company network.

The ACP installer saves what it finds in ~/.acp/network.json:

    {"proxy": "http://host:port" | null, "caFile": "<absolute path>" | null, ...}

Python already honours HTTPS_PROXY / NO_PROXY and the macOS / Windows
system proxy settings, so the saved proxy is used only when neither carries
one. Python ignores NODE_EXTRA_CA_CERTS, which the other ACP hooks honour,
so that file and the saved caFile are added to the system roots here; full
certificate and hostname checks stay on.

With nothing configured (no network.json values, no extra CA file and no
https proxy in the environment or system settings), `urlopen` makes exactly
the plain `urllib.request.urlopen(req, timeout=...)` call.

When a proxy is in use and it refuses the CONNECT (any non-2xx answer),
answers garbage or cannot be reached within a short window, the request is
tried once directly to ACP inside the same overall time budget. Anything that
happens after the tunnel is up (an HTTP answer from ACP, a certificate
failure) is ACP's answer and is returned as before.
"""

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import re
import socket
import ssl
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

NETWORK_FILE = "network.json"
# network.json is a few hundred bytes; anything far larger is not ours.
_MAX_NETWORK_FILE_BYTES = 64 * 1024
# A CA bundle is at most a few hundred KB; anything larger is skipped.
_MAX_CA_FILE_BYTES = 4 * 1024 * 1024
# How long the proxy gets to accept the TCP connection (an off-network laptop
# fails here fast) ...
PROXY_CONNECT_WINDOW_SECONDS = 1.0
# ... and, from the start, to answer the CONNECT: this share of the timeout.
# The rest is left for the one direct attempt.
PROXY_ANSWER_SHARE = 0.5
PROXY_ANSWER_DEFAULT_SECONDS = 2.0
# After a proxy failure followed by a direct attempt, go direct for this long.
PROXY_DOWN_SECONDS = 60.0
# Below this, a direct attempt has no realistic chance; report the proxy failure.
_MIN_DIRECT_SECONDS = 0.05


def _read_regular_file(path: str | Path, limit: int, follow_symlinks: bool) -> bytes | None:
    """The bytes of a regular file of at most `limit` bytes, else None.
    Opened with O_NONBLOCK so a FIFO in its place cannot hang the open."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if not follow_symlinks:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        # O_NOFOLLOW is missing on some platforms; check the link itself too.
        if not follow_symlinks and Path(path).is_symlink():
            return None
        raw = b""
        while len(raw) <= limit:
            chunk = os.read(fd, limit + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > limit:
        return None
    return raw


def read_network_file(acp_dir: Path) -> dict:
    """{"proxy": str | None, "ca_file": str | None} from <acp_dir>/network.json.

    A missing file, a symlink or other non-regular file, bad JSON or a
    non-object gives None for both. Each value is None unless it is valid:
    proxy a non-empty http:// URL with a host, a valid port and no path,
    query or fragment; caFile an absolute path."""
    out: dict[str, Any] = {"proxy": None, "ca_file": None}
    raw = _read_regular_file(
        Path(acp_dir) / NETWORK_FILE, _MAX_NETWORK_FILE_BYTES, follow_symlinks=False
    )
    if raw is None:
        return out
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return out
    if not isinstance(data, dict):
        return out

    proxy = data.get("proxy")
    if isinstance(proxy, str) and proxy.lower().startswith("http://"):
        try:
            parts = urllib.parse.urlsplit(proxy)
            # .port raises ValueError for a bad port. A path, query or
            # fragment means an unencoded "/", "?" or "#" (most likely in a
            # password) has moved the host; refuse rather than guess.
            port = parts.port
            if (
                parts.hostname
                and port != 0
                and parts.path in ("", "/")
                and not parts.query
                and not parts.fragment
                and "#" not in proxy
                and "?" not in proxy
            ):
                out["proxy"] = proxy
        except ValueError:
            pass

    ca_file = data.get("caFile")
    if isinstance(ca_file, str) and ca_file and os.path.isabs(ca_file):
        out["ca_file"] = ca_file
    return out


def no_proxy_match(host: str, port: int, no_proxy: str | None) -> bool:
    """True when host:port is covered by a NO_PROXY list.

    Comma-separated; "*" matches everything; an entry matches the host and
    its subdomains (a leading "." or "*." is ignored); an optional ":port"
    must match too; case-insensitive."""
    if not no_proxy or not host:
        return False
    host = host.strip().lower().rstrip(".").strip("[]")
    for raw in no_proxy.split(","):
        entry = raw.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        entry_port: int | None = None
        name, sep, maybe_port = entry.rpartition(":")
        # "::1" is an address, not a host with a port.
        if sep and maybe_port.isdigit() and name and (":" not in name or name.endswith("]")):
            entry = name
            entry_port = int(maybe_port)
        entry = entry.strip("[]")
        if entry.startswith("*."):
            entry = entry[2:]
        entry = entry.lstrip(".").rstrip(".")
        if not entry:
            continue
        if entry_port is not None and entry_port != port:
            continue
        if host == entry or host.endswith("." + entry):
            return True
    return False


def _host_port(req: urllib.request.Request) -> tuple[str, int]:
    parts = urllib.parse.urlsplit("//" + (req.host or ""))
    try:
        port = parts.port
    except ValueError:
        port = None
    return parts.hostname or "", port or 443


class _SavedProxyHandler(urllib.request.ProxyHandler):
    """Sends https through the proxy saved in network.json, except for hosts
    in the given NO_PROXY list. Only the "https" scheme is handled."""

    def __init__(self, proxy: str, no_proxy: str | None) -> None:
        super().__init__({"https": proxy})
        self._no_proxy = no_proxy

    def proxy_open(self, req, proxy, type):  # noqa: A002 — urllib's signature
        host, port = _host_port(req)
        if no_proxy_match(host, port, self._no_proxy):
            return None
        parts = urllib.parse.urlsplit(proxy)
        hostport = parts.hostname or ""
        if ":" in hostport:
            hostport = f"[{hostport}]"
        try:
            proxy_port = parts.port
        except ValueError:
            # read_network_file refuses these; never echo the URL, which
            # may hold credentials.
            raise urllib.error.URLError(
                f"saved proxy {hostport} has an invalid port"
            ) from None
        if proxy_port:
            hostport = f"{hostport}:{proxy_port}"
        # Same rule as urllib's own ProxyHandler: credentials only when both
        # a user and a password are given.
        if parts.username and parts.password:
            user_pass = (
                f"{urllib.parse.unquote(parts.username)}:"
                f"{urllib.parse.unquote(parts.password)}"
            )
            creds = base64.b64encode(user_pass.encode()).decode("ascii")
            # urllib moves this header onto the CONNECT; the target never sees it.
            req.add_header("Proxy-authorization", "Basic " + creds)
        # https keeps its own scheme and is tunnelled with CONNECT.
        req.set_proxy(hostport, "http")
        return None


class ProxyFailure(OSError):
    """The proxy refused the CONNECT, answered something that is not HTTP, or
    could not be reached in time. Never carries proxy credentials or the
    request's headers."""


def _describe(exc: BaseException) -> str:
    # http.client errors can quote what the peer sent; name the class only.
    if isinstance(exc, http.client.HTTPException):
        return type(exc).__name__
    text = str(exc) or type(exc).__name__
    return text[:200]


class _TunnelAwareHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that, when tunnelling through a proxy, gives the proxy
    a short window to accept and answer the CONNECT, and raises ProxyFailure
    for anything that goes wrong before the tunnel is up. After that, errors
    (TLS, the gateway's own answer) are raised unchanged."""

    def connect(self) -> None:
        if not self._tunnel_host:
            super().connect()
            return
        full = self.timeout
        start = time.monotonic()
        if isinstance(full, (int, float)):
            window = min(full, PROXY_CONNECT_WINDOW_SECONDS)
            answer = min(full, max(window, full * PROXY_ANSWER_SHARE))
            self._acp_end: float | None = start + full
        else:
            window = PROXY_CONNECT_WINDOW_SECONDS
            answer = PROXY_ANSWER_DEFAULT_SECONDS
            self._acp_end = None
        self._acp_proxy_deadline = start + answer
        self._acp_tunnelled = False
        host = f"[{self.host}]" if ":" in self.host else self.host
        label = f"{host}:{self.port}"
        self.timeout = window
        try:
            super().connect()
        except (OSError, http.client.HTTPException) as exc:
            if self._acp_tunnelled:
                raise
            raise ProxyFailure(f"proxy {label} could not be used: {_describe(exc)}") from exc
        finally:
            self.timeout = full

    def _tunnel(self) -> None:  # type: ignore[override]
        self.sock.settimeout(max(0.01, self._acp_proxy_deadline - time.monotonic()))
        super()._tunnel()
        self._acp_tunnelled = True
        # A late but healthy proxy: the request gets what is left of the budget.
        if self._acp_end is None:
            self.sock.settimeout(socket.getdefaulttimeout())
        else:
            self.sock.settimeout(max(0.01, self._acp_end - time.monotonic()))


class _TunnelAwareHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_TunnelAwareHTTPSConnection, req, context=self._context)


def _lookup_system_https_proxy() -> str | None:
    try:
        if sys.platform == "darwin":
            proxies = urllib.request.getproxies_macosx_sysconf()
        elif os.name == "nt":
            proxies = urllib.request.getproxies_registry()
        else:
            return None
    except Exception:
        return None
    value = proxies.get("https") if isinstance(proxies, dict) else None
    return value or None


_cache_lock = threading.Lock()
_system_proxy: list[str | None] = []  # empty until looked up once
_network_cache: dict[str, tuple[tuple, dict]] = {}
_ctx_cache: dict[tuple, ssl.SSLContext | None] = {}
# proxy URL -> clock time until which it is skipped (it failed recently).
_proxy_down: dict[str, float] = {}
_clock = time.monotonic


def _system_https_proxy() -> str | None:
    """The https proxy from the macOS or Windows system settings, if any,
    looked up once per process as urllib's own default opener does."""
    with _cache_lock:
        if not _system_proxy:
            _system_proxy.append(_lookup_system_https_proxy())
        return _system_proxy[0]


def _reset_caches() -> None:
    with _cache_lock:
        _system_proxy.clear()
        _network_cache.clear()
        _ctx_cache.clear()
        _proxy_down.clear()


def _stat_key(path: str | Path, follow_symlinks: bool = True) -> tuple | None:
    try:
        st = os.stat(path, follow_symlinks=follow_symlinks)
    except (OSError, ValueError):
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino, st.st_mode)


def _cached_network_file(acp_dir: Path) -> dict:
    """read_network_file, re-read only when the file's mtime or size changes."""
    path = Path(acp_dir) / NETWORK_FILE
    key = _stat_key(path, follow_symlinks=False)
    if key is None:
        return {"proxy": None, "ca_file": None}
    name = str(path)
    with _cache_lock:
        hit = _network_cache.get(name)
    if hit is not None and hit[0] == key:
        return dict(hit[1])
    value = read_network_file(acp_dir)
    with _cache_lock:
        if hit is not None:
            # network.json changed: give every proxy a fresh chance.
            _proxy_down.clear()
        _network_cache[name] = (key, dict(value))
    return value


def _env_proxies(env: Mapping[str, str]) -> dict[str, str]:
    """The proxies urllib would take from env: any *_proxy variable,
    lowercase winning, NO_PROXY left out."""
    proxies: dict[str, str] = {}
    for name, value in env.items():
        if value and name.lower().endswith("_proxy"):
            proxies.setdefault(name[:-6].lower(), value)
    for name, value in env.items():
        if value and name.endswith("_proxy") and name == name.lower():
            proxies[name[:-6]] = value
    proxies.pop("no", None)
    return proxies


def _env_has_any_proxy(env: Mapping[str, str]) -> bool:
    """True when env carries any *_proxy variable (NO_PROXY included). urllib
    then takes its proxies from the environment only and never looks at the
    system settings, so a system https proxy would not be used."""
    return any(value and name.lower().endswith("_proxy") for name, value in env.items())


_PEM_CERT = re.compile(rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.S)


def _ca_context(paths: list[str]) -> ssl.SSLContext | None:
    """A default (verifying) context with each readable CA file added to the
    system roots, or None when no file could be loaded. A file that is not a
    regular file, or is over 4 MB, is skipped; nothing here can block."""
    ctx: ssl.SSLContext | None = None
    loaded = False
    for path in paths:
        raw = _read_regular_file(path, _MAX_CA_FILE_BYTES, follow_symlinks=True)
        if not raw:
            continue
        pem = _PEM_CERT.findall(raw)
        cadata: str | bytes = b"\n".join(pem).decode("ascii", "replace") if pem else raw
        if ctx is None:
            ctx = ssl.create_default_context()
        try:
            ctx.load_verify_locations(cadata=cadata)
        except (OSError, ssl.SSLError, ValueError):
            continue
        loaded = True
    return ctx if loaded else None


def _cached_ca_context(paths: list[str]) -> ssl.SSLContext | None:
    key = tuple((p, _stat_key(p)) for p in paths)
    with _cache_lock:
        if key in _ctx_cache:
            return _ctx_cache[key]
    ctx = _ca_context(paths)
    with _cache_lock:
        _ctx_cache[key] = ctx
    return ctx


def build_opener(
    env: Mapping[str, str] | None = None, acp_dir: Path | None = None
) -> urllib.request.OpenerDirector | None:
    """An opener for the proxy in use and extra CA files, or None when
    nothing applies (the caller then makes the plain urlopen call).

    When a proxy is in use, the opener carries `acp_direct`: an opener that
    uses no proxy at all, for the one direct attempt after a proxy failure."""
    if env is None:
        env = os.environ
    if acp_dir is None:
        acp_dir = Path.home() / ".acp"
    saved = _cached_network_file(acp_dir)

    # The environment's https proxy, else the system's (urllib reads the
    # system settings only when no *_proxy variable is set), else the saved one.
    if _env_has_any_proxy(env):
        ambient = _env_proxies(env)
    else:
        system = _system_https_proxy()
        ambient = {"https": system} if system else {}
    proxy_handler: urllib.request.ProxyHandler | None = None
    if ambient.get("https"):
        # The same proxies urllib's default handler would use, with its own
        # NO_PROXY and credential handling.
        proxy_handler = urllib.request.ProxyHandler(ambient)
    elif saved["proxy"]:
        no_proxy = env.get("no_proxy") or env.get("NO_PROXY")
        proxy_handler = _SavedProxyHandler(saved["proxy"], no_proxy)

    ca_files = [p for p in (saved["ca_file"], env.get("NODE_EXTRA_CA_CERTS")) if p]
    ctx = _cached_ca_context(ca_files) if ca_files else None

    if proxy_handler is None and ctx is None:
        return None
    handlers: list[urllib.request.BaseHandler] = []
    if proxy_handler is not None:
        handlers.append(proxy_handler)
    handlers.append(_TunnelAwareHTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    if proxy_handler is not None:
        direct: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler({})]
        if ctx is not None:
            direct.append(urllib.request.HTTPSHandler(context=ctx))
        opener.acp_direct = urllib.request.build_opener(*direct)  # type: ignore[attr-defined]
        opener.acp_proxy = ambient.get("https") or saved["proxy"]  # type: ignore[attr-defined]
    return opener


def _direct_request(req: urllib.request.Request) -> urllib.request.Request:
    """A fresh copy of req for the direct attempt, without proxy credentials."""
    headers = {
        k: v for k, v in req.header_items() if k.lower() not in ("proxy-authorization", "host")
    }
    return urllib.request.Request(
        req.full_url,
        data=req.data,
        headers=headers,
        origin_req_host=req.origin_req_host,
        unverifiable=req.unverifiable,
        method=req.get_method(),
    )


_MAX_ERROR_BODY_BYTES = 64 * 1024


def _acp_rejection_or_unreachable(exc: urllib.error.HTTPError, first: str) -> urllib.error.URLError:
    """A 401/403 from the direct attempt: the same HTTPError (body intact)
    when it carries ACP's JSON error shape (an object with "ok": false or a
    string "reason", "error" or "code"), else a URLError so the caller reads
    it as unreachable."""
    try:
        body = exc.read(_MAX_ERROR_BODY_BYTES + 1) or b""
    except Exception:
        body = b""
    finally:
        # The original is replaced or dropped either way; release its socket.
        try:
            exc.close()
        except Exception:
            pass
    try:
        parsed = json.loads(body) if len(body) <= _MAX_ERROR_BODY_BYTES else None
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and (
        parsed.get("ok") is False
        or any(isinstance(parsed.get(k), str) for k in ("reason", "error", "code"))
    ):
        return urllib.error.HTTPError(exc.url, exc.code, exc.msg, exc.hdrs, io.BytesIO(body))
    return urllib.error.URLError(
        f"{first}; direct connection got HTTP {exc.code} that is not from ACP"
    )


def urlopen(req, timeout: float):
    """What every call to ACP uses. Raises what urllib.request.urlopen raises.

    Through a proxy, a proxy failure (no TCP accept within
    PROXY_CONNECT_WINDOW_SECONDS, no CONNECT answer within
    PROXY_ANSWER_SHARE of `timeout`, a refusal or garbage) is followed by
    one direct attempt with what is left of `timeout`. If ACP answers that
    attempt, the proxy is skipped (direct only) for PROXY_DOWN_SECONDS; any
    failed direct attempt ends the skip. If the direct attempt fails too, a
    URLError naming both is raised."""
    try:
        opener = build_opener()
    except Exception:
        opener = None
    if opener is None:
        return urllib.request.urlopen(req, timeout=timeout)
    direct = getattr(opener, "acp_direct", None)
    if direct is None:
        return opener.open(req, timeout=timeout)

    deadline = time.monotonic() + timeout
    proxy_key = getattr(opener, "acp_proxy", None) or ""
    with _cache_lock:
        until = _proxy_down.get(proxy_key)
        if until is not None and _clock() >= until:
            del _proxy_down[proxy_key]
            until = None
    retry = _direct_request(req)
    if until is not None:
        first = "proxy failed recently and is skipped"
    else:
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except urllib.error.URLError as exc:
            if not isinstance(exc.reason, ProxyFailure):
                raise
            first = str(exc.reason)

    remaining = deadline - time.monotonic()
    if remaining < _MIN_DIRECT_SECONDS:
        raise urllib.error.URLError(f"{first}; no time left to try directly")

    # The proxy is skipped only once ACP itself has answered directly, and
    # the skip ends as soon as a direct attempt fails.
    def acp_answered() -> None:
        if until is None:
            with _cache_lock:
                _proxy_down[proxy_key] = _clock() + PROXY_DOWN_SECONDS

    def direct_failed() -> None:
        with _cache_lock:
            _proxy_down.pop(proxy_key, None)

    try:
        resp = direct.open(retry, timeout=remaining)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            # Off the proxy, a 401/403 may be a firewall's block page rather
            # than ACP rejecting the key: only ACP's JSON shape counts as one.
            out = _acp_rejection_or_unreachable(exc, first)
            if isinstance(out, urllib.error.HTTPError):
                acp_answered()
            else:
                direct_failed()
            raise out from None
        # Any other HTTP answer is handled as on the normal path.
        acp_answered()
        raise
    except urllib.error.URLError as exc:
        direct_failed()
        reason = exc.reason
        detail = _describe(reason) if isinstance(reason, BaseException) else str(reason)
        raise urllib.error.URLError(f"{first}; direct connection also failed: {detail}") from None
    except (OSError, http.client.HTTPException) as exc:
        direct_failed()
        raise urllib.error.URLError(
            f"{first}; direct connection also failed: {_describe(exc)}"
        ) from None
    except BaseException:
        direct_failed()
        raise
    acp_answered()
    return resp
