"""Keep this machine's proxy settings out of every test.

A proxy in the environment or the system settings makes net.urlopen use its
own opener, which would bypass the tests' urlopen patches."""

from __future__ import annotations

import pytest

from acp_hermes import net


@pytest.fixture(autouse=True)
def _no_machine_proxy(monkeypatch):
    for name in (
        "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
        "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    net._reset_caches()
    monkeypatch.setattr(net, "_system_https_proxy", lambda: None)
