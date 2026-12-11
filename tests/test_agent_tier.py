"""Agent tier on the wire.

Runs nobody is watching report `agent_tier: "background"` with
`tier_signals` saying why; every other run keeps `"interactive"`. Hermes is
not installed here: its modules are faked in sys.modules and the terminal
check goes through the plugin's `_has_tty` helper.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

import acp_hermes as plugin

ENV_VARS = (
    "HERMES_INTERACTIVE",
    "HERMES_YOLO_MODE",
    "HERMES_CRON_SESSION",
    "HERMES_SINGLE_QUERY_SESSION",
    "HERMES_GATEWAY_SESSION",
    "HERMES_SESSION_PLATFORM",
    "CI",
    "HERMES_KANBAN_TASK",
    "HERMES_DELEGATED_CHILD_CONTEXT",
)
ALLOWED_SIGNAL_KEYS = {"entrypoint", "ci", "detectError"}


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def _gateway(reply: dict, recorded: list):
    def _impl(req, timeout):  # noqa: ARG001 — match urlopen signature
        recorded.append(req)
        return FakeResponse(json.dumps(reply).encode())

    return _impl


class Hermes:
    """Fake Hermes state the plugin reads."""

    def __init__(self) -> None:
        self.yolo: object = False
        self.mode: object = "manual"


@pytest.fixture(autouse=True)
def hermes(tmp_path, monkeypatch):
    """An attended terminal, same as tests/test_native_ask.py, with isolated
    credentials so no test reads a real ~/.acp."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ACP_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("ACP_API_BASE", raising=False)
    # A CA file here would make net.urlopen bypass the urlopen patches below.
    monkeypatch.delenv("NODE_EXTRA_CA_CERTS", raising=False)
    monkeypatch.setenv("ACP_LOCAL_METERING", "off")
    (tmp_path / ".acp").mkdir()
    (tmp_path / ".acp" / "credentials").write_text("acp_test_token")
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")

    state = Hermes()
    tools = types.ModuleType("tools")
    approval = types.ModuleType("tools.approval")
    approval.is_current_session_yolo_enabled = lambda: state.yolo
    approval_context = types.ModuleType("tools.approval_context")
    approval_context._get_approval_mode = lambda: state.mode
    tools.approval = approval
    tools.approval_context = approval_context
    monkeypatch.setitem(sys.modules, "tools", tools)
    monkeypatch.setitem(sys.modules, "tools.approval", approval)
    monkeypatch.setitem(sys.modules, "tools.approval_context", approval_context)
    # No session env helper: the plugin falls back to os.environ.
    monkeypatch.setitem(sys.modules, "gateway", None)
    monkeypatch.setitem(sys.modules, "gateway.session_context", None)
    monkeypatch.setattr(plugin, "_has_tty", lambda: True)

    plugin._reset_ledger_for_tests()
    yield state
    plugin._reset_ledger_for_tests()


def _session_finite(monkeypatch, unattended_turn=lambda: False, finite_turn_required=lambda: None) -> None:
    gateway = types.ModuleType("gateway")
    session_finite = types.ModuleType("gateway.session_finite")
    session_finite.unattended_turn = unattended_turn
    session_finite.finite_turn_required = finite_turn_required
    monkeypatch.setitem(sys.modules, "gateway", gateway)
    monkeypatch.setitem(sys.modules, "gateway.session_finite", session_finite)


def _boom(*_a, **_k):
    raise RuntimeError("unreadable")


# --- background ------------------------------------------------------------------


def _yolo_env(mp, h):
    mp.setenv("HERMES_YOLO_MODE", "1")


def _session_yolo(mp, h):
    h.yolo = True


def _unattended(mp, h):
    _session_finite(mp, unattended_turn=lambda: True)


def _approvals_off(mp, h):
    h.mode = "off"


def _finite(mp, h):
    _session_finite(mp, finite_turn_required=lambda: True)


def _cron(mp, h):
    mp.setenv("HERMES_CRON_SESSION", "1")


def _single_query(mp, h):
    mp.setenv("HERMES_SINGLE_QUERY_SESSION", "1")


def _gateway_session(mp, h):
    mp.setenv("HERMES_GATEWAY_SESSION", "1")


def _session_platform(mp, h):
    mp.setenv("HERMES_SESSION_PLATFORM", "telegram")


def _ci(mp, h):
    mp.setenv("CI", "1")


def _kanban(mp, h):
    mp.setenv("HERMES_KANBAN_TASK", "task-42")


def _subagent(mp, h):
    mp.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")


BACKGROUND = [
    pytest.param(_yolo_env, "yolo", id="yolo-env"),
    pytest.param(_session_yolo, "yolo", id="session-yolo"),
    pytest.param(_unattended, "yolo", id="unattended-turn"),
    pytest.param(_approvals_off, "approvals-off", id="approvals-off"),
    pytest.param(_finite, "single-query", id="finite-turn"),
    pytest.param(_cron, "cron", id="cron"),
    pytest.param(_single_query, "single-query", id="single-query-env"),
    pytest.param(_gateway_session, "gateway", id="gateway"),
    pytest.param(_session_platform, "gateway", id="platform"),
    pytest.param(_ci, "ci", id="ci"),
    pytest.param(_kanban, "kanban", id="kanban-worker"),
    pytest.param(_subagent, "subagent", id="subagent"),
]


@pytest.mark.parametrize("setup,entrypoint", BACKGROUND)
def test_unwatched_runs_are_background(hermes, monkeypatch, setup, entrypoint):
    setup(monkeypatch, hermes)
    tier, signals = plugin._agent_tier()
    assert tier == "background"
    assert isinstance(signals, dict)
    assert signals["entrypoint"] == entrypoint
    assert len(signals["entrypoint"]) <= 32
    assert set(signals) <= ALLOWED_SIGNAL_KEYS
    if entrypoint == "ci":
        assert signals["ci"] is True
        assert signals == {"entrypoint": "ci", "ci": True}
    else:
        assert signals == {"entrypoint": entrypoint}


def _no_tools_approval(mp, h):
    mp.setitem(sys.modules, "tools.approval", None)


def _approval_mode_raises(mp, h):
    mp.setattr(sys.modules["tools.approval_context"], "_get_approval_mode", _boom)


def _session_yolo_raises(mp, h):
    mp.setattr(sys.modules["tools.approval"], "is_current_session_yolo_enabled", _boom)


@pytest.mark.parametrize(
    "unreadable",
    [_no_tools_approval, _approval_mode_raises, _session_yolo_raises],
    ids=["tools-approval-import-fails", "approval-mode-raises", "session-yolo-raises"],
)
def test_unreadable_hermes_settings_do_not_hide_a_cron_run(hermes, monkeypatch, unreadable):
    """_read_attended stops at "unknown" here; the tier still sees cron."""
    unreadable(monkeypatch, hermes)
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    assert plugin._attended()["mode"] == "unknown"
    assert plugin._agent_tier() == ("background", {"entrypoint": "cron"})


@pytest.mark.parametrize("name,entrypoint", [("CI", "ci"), ("HERMES_CRON_SESSION", "cron")])
@pytest.mark.parametrize("value", ["1", "true", "TRUE", "Yes", " yes "])
def test_ci_and_cron_truthy_values_are_background(monkeypatch, name, entrypoint, value):
    monkeypatch.setenv(name, value)
    tier, signals = plugin._agent_tier()
    assert tier == "background"
    assert signals["entrypoint"] == entrypoint


@pytest.mark.parametrize("name", ["CI", "HERMES_CRON_SESSION"])
@pytest.mark.parametrize("value", ["0", "false", "no", "off", "", "  "])
def test_ci_and_cron_non_truthy_values_stay_interactive(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert plugin._agent_tier() == ("interactive", {})


@pytest.mark.parametrize("platform", ["cli", "tui", "desktop", "local", "CLI", " Desktop "])
def test_local_session_platforms_stay_interactive(monkeypatch, platform):
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", platform)
    assert plugin._agent_tier() == ("interactive", {})


@pytest.mark.parametrize("platform", ["telegram", "discord", "slack", "Signal"])
def test_messaging_session_platforms_are_background(monkeypatch, platform):
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", platform)
    assert plugin._agent_tier() == ("background", {"entrypoint": "gateway"})


@pytest.mark.parametrize(
    "name,mode",
    [("HERMES_KANBAN_TASK", "kanban"), ("HERMES_DELEGATED_CHILD_CONTEXT", "subagent")],
)
def test_kanban_and_subagent_runs_never_claim_a_person(monkeypatch, name, mode):
    assert plugin._attended()["claim"] is True
    monkeypatch.setenv(name, "1")
    assert plugin._attended() == {"claim": False, "source": "env", "mode": mode}
    assert plugin._NOBODY_WHY[mode]


def test_subagent_inside_a_gateway_session_reports_gateway(monkeypatch):
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")
    assert plugin._agent_tier() == ("background", {"entrypoint": "gateway"})


# --- interactive -----------------------------------------------------------------


def _attended_terminal(mp, h):
    pass


def _no_tty(mp, h):
    mp.setattr(plugin, "_has_tty", lambda: False)


def _not_interactive(mp, h):
    mp.delenv("HERMES_INTERACTIVE", raising=False)


def _approval_context_import_fails(mp, h):
    mp.setitem(sys.modules, "tools.approval_context", None)


def _approval_mode_unknown(mp, h):
    h.mode = "auto"


def _session_yolo_non_bool(mp, h):
    h.yolo = "yes"


def _unattended_raises(mp, h):
    _session_finite(mp, unattended_turn=_boom)


def _finite_raises(mp, h):
    _session_finite(mp, finite_turn_required=_boom)


INTERACTIVE = [
    pytest.param(_attended_terminal, id="attended-terminal"),
    pytest.param(_no_tty, id="no-tty"),
    pytest.param(_not_interactive, id="hermes-interactive-unset"),
    pytest.param(_no_tools_approval, id="tools-approval-import-fails"),
    pytest.param(_approval_context_import_fails, id="approval-context-import-fails"),
    pytest.param(_approval_mode_raises, id="approval-mode-raises"),
    pytest.param(_approval_mode_unknown, id="approval-mode-unknown"),
    pytest.param(_session_yolo_raises, id="session-yolo-raises"),
    pytest.param(_session_yolo_non_bool, id="session-yolo-non-bool"),
    pytest.param(_unattended_raises, id="unattended-turn-raises"),
    pytest.param(_finite_raises, id="finite-turn-raises"),
]


@pytest.mark.parametrize("setup", INTERACTIVE)
def test_every_other_run_stays_interactive(hermes, monkeypatch, setup):
    setup(monkeypatch, hermes)
    assert plugin._agent_tier() == ("interactive", {})


def test_attended_terminal_pre_tool_use_sends_interactive_and_no_signals():
    recorded: list = []
    with patch("urllib.request.urlopen", _gateway({"decision": "allow"}, recorded)):
        plugin._pre_tool_call("terminal", {"command": "ls"}, task_id="t1", tool_call_id="c1")
    (body,) = (json.loads(r.data) for r in recorded)
    assert body["agent_tier"] == "interactive"
    assert "tier_signals" not in body


def test_detection_failure_is_interactive_with_detect_error(monkeypatch):
    monkeypatch.setattr(plugin, "_env_set", _boom)
    assert plugin._agent_tier() == ("interactive", {"detectError": True})
    recorded: list = []
    with patch("urllib.request.urlopen", _gateway({"decision": "allow"}, recorded)):
        assert plugin._pre_tool_call("terminal", {"command": "ls"}, task_id="t1", tool_call_id="c1") is None
    (body,) = (json.loads(r.data) for r in recorded)
    assert body["agent_tier"] == "interactive"
    assert body["tier_signals"] == {"detectError": True}


# --- both hooks carry it -----------------------------------------------------------


def test_pre_tool_use_body_carries_background_tier(monkeypatch):
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    recorded: list = []
    with patch("urllib.request.urlopen", _gateway({"decision": "allow"}, recorded)):
        plugin._pre_tool_call("terminal", {"command": "ls"}, task_id="t1", tool_call_id="c1")
    (body,) = (json.loads(r.data) for r in recorded)
    assert body["hook_event_name"] == "PreToolUse"
    assert body["agent_tier"] == "background"
    assert body["tier_signals"] == {"entrypoint": "cron"}


def test_post_tool_call_body_carries_background_tier(monkeypatch):
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    recorded: list = []
    with patch("urllib.request.urlopen", _gateway({"action": "pass"}, recorded)):
        plugin._pre_tool_call("terminal", {"command": "ls"}, task_id="t", tool_call_id="c1")
        plugin._post_tool_call("terminal", {"command": "ls"}, result="ok", task_id="t", tool_call_id="c1")
    pre, post = (json.loads(r.data) for r in recorded)
    assert post["hook_event_name"] == "PostToolUse"
    assert post["agent_tier"] == pre["agent_tier"] == "background"
    assert post["tier_signals"] == pre["tier_signals"] == {"entrypoint": "cron"}


class _Ctx:
    def __init__(self) -> None:
        self.hooks: dict = {}

    def register_hook(self, name, fn):
        self.hooks[name] = fn


def test_transform_tool_result_body_carries_background_tier(monkeypatch):
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    ctx = _Ctx()
    plugin.register(ctx)
    assert plugin._transform_registered is True
    recorded: list = []
    args = {"command": "cat notes.txt"}
    with patch("urllib.request.urlopen", _gateway({"action": "pass"}, recorded)):
        ctx.hooks["post_tool_call"]("terminal", args, result="ok", task_id="t", tool_call_id="c1")
        assert recorded == []  # parked for the transform
        ctx.hooks["transform_tool_result"](
            tool_name="terminal", args=args, result="ok", task_id="t", tool_call_id="c1"
        )
    (post,) = (json.loads(r.data) for r in recorded if r.full_url.endswith("/govern/tool-output"))
    assert post["hook_event_name"] == "PostToolUse"
    assert post["agent_tier"] == "background"
    assert post["tier_signals"] == {"entrypoint": "cron"}


def test_tier_is_not_hardcoded_in_the_source():
    source = Path(plugin.__file__).read_text(encoding="utf-8")
    assert '"agent_tier": "interactive"' not in source
