"""How the plugin reaches ACP on a company network.

The ACP installer saves what it finds in ~/.acp/network.json:

    {"proxy": "http://host:port" | null, "caFile": "<absolute path>" | null, ...}

Python already honours HTTPS_PROXY / NO_PROXY and the macOS / Windows
system proxy settings, so the saved proxy is used only when neither carries
one. Python ignores NODE_EXTRA_CA_CERTS, which the other ACP hooks honour,
so that file and the saved caFile are added to the system roots here; full
certificate and hostname checks stay on.

With nothing configured, `urlopen` makes exactly the plain
`urllib.request.urlopen(req, timeout=...)` call.
"""

from __future__ import annotations

import base64
import json
import os
import ssl
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

NETWORK_FILE = "network.json"
# network.json is a few hundred bytes; anything far larger is not ours.
_MAX_NETWORK_FILE_BYTES = 64 * 1024


def read_network_file(acp_dir: Path) -> dict:
    """{"proxy": str | None, "ca_file": str | None} from <acp_dir>/network.json.

    A missing file, a symlink or other non-regular file, bad JSON or a
    non-object gives None for both. Each value is None unless it is valid:
    proxy a non-empty http:// URL with a host, a valid port and no path,
    query or fragment; caFile an absolute path."""
    out: dict[str, Any] = {"proxy": None, "ca_file": None}
    path = Path(acp_dir) / NETWORK_FILE
    # O_NONBLOCK so a FIFO in its place cannot hang the open; it has no
    # effect on the regular file this must be.
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError:
        return out
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return out
        # O_NOFOLLOW is missing on some platforms; check the link itself too.
        if path.is_symlink():
            return out
        raw = b""
        while len(raw) <= _MAX_NETWORK_FILE_BYTES:
            chunk = os.read(fd, _MAX_NETWORK_FILE_BYTES + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
    except OSError:
        return out
    finally:
        os.close(fd)
    if len(raw) > _MAX_NETWORK_FILE_BYTES:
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


def _system_https_proxy() -> str | None:
    """The https proxy from the macOS or Windows system settings, if any.
    urllib's default handler already uses it, so the saved one must not win."""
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


def _env_has_any_proxy(env: Mapping[str, str]) -> bool:
    """True when env carries any *_proxy variable (NO_PROXY included). urllib
    then takes its proxies from the environment only and never looks at the
    system settings, so a system https proxy would not be used."""
    return any(value and name.lower().endswith("_proxy") for name, value in env.items())


def _ca_context(paths: list[str]) -> ssl.SSLContext | None:
    """A default (verifying) context with each readable CA file added to the
    system roots, or None when no file could be loaded."""
    ctx: ssl.SSLContext | None = None
    loaded = False
    for path in paths:
        if not os.path.isfile(path):
            continue
        if ctx is None:
            ctx = ssl.create_default_context()
        try:
            ctx.load_verify_locations(cafile=path)
        except (OSError, ssl.SSLError, ValueError):
            continue
        loaded = True
    return ctx if loaded else None


def build_opener(
    env: Mapping[str, str] | None = None, acp_dir: Path | None = None
) -> urllib.request.OpenerDirector | None:
    """An opener for the saved proxy and extra CA files, or None when
    nothing applies (the caller then makes the plain urlopen call)."""
    if env is None:
        env = os.environ
    if acp_dir is None:
        acp_dir = Path.home() / ".acp"
    saved = read_network_file(acp_dir)
    handlers: list[urllib.request.BaseHandler] = []

    proxy = saved["proxy"]
    env_has_proxy = bool(env.get("HTTPS_PROXY") or env.get("https_proxy"))
    system_proxy_in_use = not _env_has_any_proxy(env) and bool(_system_https_proxy())
    if proxy and not env_has_proxy and not system_proxy_in_use:
        no_proxy = env.get("no_proxy") or env.get("NO_PROXY")
        handlers.append(_SavedProxyHandler(proxy, no_proxy))

    ca_files = [p for p in (saved["ca_file"], env.get("NODE_EXTRA_CA_CERTS")) if p]
    if ca_files:
        ctx = _ca_context(ca_files)
        if ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ctx))

    if not handlers:
        return None
    return urllib.request.build_opener(*handlers)


def urlopen(req, timeout: float):
    """What every call to ACP uses. Raises what urllib.request.urlopen raises."""
    try:
        opener = build_opener()
    except Exception:
        opener = None
    if opener is None:
        return urllib.request.urlopen(req, timeout=timeout)
    return opener.open(req, timeout=timeout)
