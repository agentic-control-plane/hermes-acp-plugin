"""ACP plugin for Hermes Agent: governance + local self-optimization data.

Two independent planes, one plugin:

Cloud governance (needs `hermes-acp login`):
  - POST /govern/tool-use   — pre-call policy check, can deny / ask / allow
  - POST /govern/tool-output — post-call observation, fire-and-forget
  - Every PreToolUse says whether a person can answer a prompt here
    (`attended`), and declares `capabilities: ["native_ask"]` only when one
    can. An ACP `ask` then escalates to Hermes's NATIVE approval gate
    ({"action": "approve"}): the user answers [o]nce/[s]ession/[a]lways/[d]eny
    inline, same as Hermes's own dangerous-shell tier. When nobody can be
    asked (--yolo, /yolo, approvals off, cron, -q, a messaging gateway, no
    terminal, or a state the plugin cannot read) the ask is blocked instead,
    because Hermes would run an approved call unasked in those modes.

Local metering (works with ZERO credentials, nothing leaves the machine):
  - post_api_request → model calls (tokens, cache buckets, cost via Hermes's
    own pricing engine) into ~/.acp/hermes-local.db
  - post_llm_call → context composition by role per turn
  - post_tool_call → tool durations, status, result sizes
  Read it back with `hermes-acp report` (or `report --json` for agents that
  want to optimize themselves). ACP_LOCAL_METERING=off disables.

Everything fails OPEN: an ACP outage, a full disk, or a locked SQLite file
must never block a Hermes run.

Pre-lapse ledger (0.3.0): a tool call that ran WITHOUT a pre-call policy
check is a coverage gap ACP must be able to see. Two ways it happens:
  - the gateway was unreachable at pre_tool_call (we fail open), or
  - Hermes never invoked pre_tool_call for the call at all (seen in
    production 2026-09-22: one PostToolUse, no PreToolUse, decision "pass").
The pre hook records every call it handled; the post hook checks the
ledger and carries any lapse to the gateway as `pre_lapse: [{at, tool,
detail}]` on the next PostToolUse — the same wire contract the Claude Code
plugin uses — so the console shows "ran ungoverned" instead of a
clean pass. Both hooks also send `call_id` so the rows pair.

Personal data removal (0.4.0): Hermes's `transform_tool_result` hook runs
after post_tool_call and before the result reaches the conversation; the
first string it returns replaces the result. When that hook registers,
post_tool_call parks its PostToolUse body instead of sending it and
transform_tool_result sends it (one request per call), declaring
`capabilities: ["output_rewrite"]` when the whole result is a string the
gateway saw untruncated. A rewritten string in the reply is returned; any
failure returns None so Hermes keeps the original. A parked body that no
transform claims (a Hermes that accepts the hook name but never calls it) is
sent on the next post_tool_call from the same thread, or at exit.
"""

from __future__ import annotations

import atexit
import datetime as _dt
import hashlib
import http.client
import importlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any

from . import local_store, net, pricing


# Only used when the package is imported from a source tree without dist
# metadata (tests, `python -m` from a checkout). tests/test_cli.py pins it
# to pyproject's version so a release bump can't leave it behind again.
_FALLBACK_VERSION = "0.5.1"


def _dist_version() -> str:
    """Version from package metadata so the wire `X-GS-Client` can never
    drift from what pip installed (issue #6: 0.2.4 on the wire, 0.2.6 dist)."""
    try:
        from importlib.metadata import version

        return version("acp-hermes")
    except Exception:
        return _FALLBACK_VERSION


PLUGIN_VERSION = _dist_version()
CLIENT_ID = f"hermes-plugin/{PLUGIN_VERSION}"

DEFAULT_API_BASE = "https://api.agenticcontrolplane.com"
REQUEST_TIMEOUT_SECONDS = 4.0
POST_HOOK_PAYLOAD_CEILING = 200 * 1024  # 200 KB, matches backend scan ceiling.

# Pre-lapse ledger bounds. Gateway caps: 20 items, at<=40, tool<=120,
# detail<=200 chars (hookGovernance.ts PRE_LAPSE_*); we stay inside them.
PRE_LEDGER_MAX = 256
PRE_LAPSE_MAX_ITEMS = 20
_PRE_LAPSE_TOOL_MAX = 120
_PRE_LAPSE_DETAIL_MAX = 200

_ledger_lock = threading.Lock()
# call key -> True once pre_tool_call handled that call (any outcome).
_pre_ledger: "OrderedDict[str, bool]" = OrderedDict()
# Lapses waiting to ride the next PostToolUse.
_pending_lapses: list[dict[str, str]] = []

# transform_tool_result pairing. Set by register() once Hermes accepted the
# hook; post_tool_call then parks its PostToolUse here for the transform.
_transform_registered = False
_atexit_armed = False
PENDING_POSTS_MAX = 64
# call key -> {"body", "lapses", "token", "tool", "thread", "original"}
_pending_posts: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
# Keys whose PostToolUse transform_tool_result already sent because it ran
# before post_tool_call (Hermes's sequential registry path). Bounded so a
# transform with no post after it cannot grow this without limit.
HANDLED_POSTS_MAX = 256
_handled_posts: "OrderedDict[str, str]" = OrderedDict()
REWRITE_CAPABILITY = "output_rewrite"
_NO_TRANSFORM_STATUSES = frozenset({"blocked", "timeout", "cancelled"})
# About how long the exit flush may spend sending parked posts. Not a hard
# wall clock: urlopen's timeout applies per socket operation.
EXIT_FLUSH_BUDGET_SECONDS = 5.0


def _call_key(tool_name: str, args: Any, tool_call_id: str) -> str:
    """Stable identity for one tool call. Hermes passes tool_call_id to both
    hooks (0.19 and main); fall back to tool + args digest when absent."""
    if tool_call_id:
        return f"id:{tool_call_id}"
    try:
        blob = json.dumps(args, sort_keys=True, default=str)
    except Exception:
        blob = str(args)
    return f"{tool_name}:{hashlib.sha256(blob.encode('utf-8', 'replace')).hexdigest()[:16]}"


def _note_pre(key: str) -> None:
    with _ledger_lock:
        _pre_ledger[key] = True
        _pre_ledger.move_to_end(key)
        while len(_pre_ledger) > PRE_LEDGER_MAX:
            _pre_ledger.popitem(last=False)


def _pop_pre(key: str) -> bool:
    with _ledger_lock:
        return _pre_ledger.pop(key, None) is not None


def _note_lapse(tool_name: str, detail: str) -> None:
    entry = {
        "at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tool": tool_name[:_PRE_LAPSE_TOOL_MAX] or "unknown",
        "detail": " ".join(detail.split())[:_PRE_LAPSE_DETAIL_MAX],
    }
    with _ledger_lock:
        if len(_pending_lapses) < PRE_LAPSE_MAX_ITEMS:
            _pending_lapses.append(entry)


def _drain_lapses() -> list[dict[str, str]]:
    with _ledger_lock:
        out = list(_pending_lapses)
        _pending_lapses.clear()
        return out


def _requeue_lapses(entries: list[dict[str, str]]) -> None:
    """The PostToolUse carrying them failed — keep them for the next one."""
    if not entries:
        return
    with _ledger_lock:
        room = PRE_LAPSE_MAX_ITEMS - len(_pending_lapses)
        if room > 0:
            _pending_lapses[:0] = entries[:room]


def _reset_ledger_for_tests() -> None:
    global _transform_registered
    with _ledger_lock:
        _pre_ledger.clear()
        _pending_lapses.clear()
        _pending_posts.clear()
        _handled_posts.clear()
        _transform_registered = False


def _api_base() -> str:
    return os.environ.get("ACP_API_BASE", DEFAULT_API_BASE).rstrip("/")


def _resolve_token() -> str | None:
    token = os.environ.get("ACP_BEARER_TOKEN")
    if token:
        return token.strip()
    try:
        path = Path.home() / ".acp" / "credentials"
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


KEY_REJECTED_FIX = (
    "Fix: re-run the installer (curl -sf https://agenticcontrolplane.com/install.sh | bash) "
    "or create a key at https://cloud.agenticcontrolplane.com/settings/api-keys and save it: "
    "echo 'gsk_...' > ~/.acp/credentials"
)
WORKSPACE_DELETED_FIX = (
    "The ACP workspace this machine was connected to has been deleted. To remove ACP from "
    "this machine: acp-uninstall (older installs without it: curl -sf "
    "https://agenticcontrolplane.com/uninstall.sh | bash). To keep using ACP, re-run the "
    "installer: curl -sf https://agenticcontrolplane.com/install.sh | bash"
)
_DELETED_NOTICE_WINDOW_SECONDS = 24 * 60 * 60


def _lapse_line(fields: dict[str, Any]) -> None:
    """Append to ~/.acp/lapse.log, the local record shared by every ACP harness
    plugin. Best-effort — never block a call on it."""
    try:
        acp_dir = Path.home() / ".acp"
        acp_dir.mkdir(parents=True, exist_ok=True)
        line = {
            "at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "client": "hermes-plugin",
            **fields,
        }
        with open(acp_dir / "lapse.log", "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
    except Exception:
        pass


def _first_deleted_notice(session_id: str) -> bool:
    """True the first time the workspace-deleted notice is asked for in a
    session, False after (~/.acp/notices/workspace-deleted.<session>, created
    exclusively — the same marker the other harness plugins use). With no
    session id, at most once per 24h via a timestamp marker. Fails toward
    showing: an unwritable marker repeats, never vanishes."""
    sid = re.sub(r"[^A-Za-z0-9._-]", "_", str(session_id or ""))[:120]
    notices = Path.home() / ".acp" / "notices"
    try:
        notices.mkdir(parents=True, exist_ok=True)
        now = _dt.datetime.now(_dt.timezone.utc)
        stamp = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
        if not sid or sid == "unknown":
            marker = notices / "workspace-deleted.no-session"
            last = 0.0
            try:
                raw = marker.read_text(encoding="utf-8").strip()
                last = _dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            except (OSError, ValueError):
                pass
            if now.timestamp() - last < _DELETED_NOTICE_WINDOW_SECONDS:
                return False
            marker.write_text(stamp, encoding="utf-8")
            return True
        fd = os.open(notices / f"workspace-deleted.{sid}", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        try:
            os.write(fd, stamp.encode("utf-8"))
        finally:
            os.close(fd)
        return True
    except FileExistsError:
        return False
    except Exception:
        return True


def _post_json_full(
    path: str, body: dict[str, Any], token: str, timeout: float | None = None
) -> tuple[dict[str, Any] | None, str | None, int | None, str | None]:
    """POST and return (parsed_json, failure_detail, http_status, body_code).
    Exactly one of parsed_json / failure_detail is None. http_status and
    body_code are set only for an HTTP error answer; body_code is a 4xx
    body's machine-readable `code` (e.g. "workspace_deleted")."""
    url = f"{_api_base()}{path}"
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GS-Client": CLIENT_ID,
        },
    )
    try:
        with net.urlopen(
            req, timeout=REQUEST_TIMEOUT_SECONDS if timeout is None else timeout
        ) as resp:
            raw = resp.read()
            if not raw:
                return {}, None, None, None
            try:
                return json.loads(raw), None, None, None
            except json.JSONDecodeError:
                return None, "unparseable gateway response", None, None
    except urllib.error.HTTPError as exc:
        code: str | None = None
        if 400 <= exc.code < 500:
            try:
                parsed = json.loads(exc.read() or b"null")
                if isinstance(parsed, dict) and isinstance(parsed.get("code"), str):
                    code = parsed["code"]
            except Exception:
                pass
        if exc.code in (401, 403):
            # A rejected key, not an outage — the caller names it.
            return None, f"key rejected (HTTP {exc.code})", exc.code, code
        # 4xx/5xx: the gateway answered but did not decide (429, 5xx).
        # Report it as what it is, not as "unreachable".
        sys.stderr.write(f"[ACP] gateway returned HTTP {exc.code}; failing open\n")
        return None, f"http {exc.code}", exc.code, code
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        # OSError covers ssl.SSLError and socket errors raised outside urllib's
        # own wrapping (e.g. while reading the body).
        sys.stderr.write(f"[ACP] gateway unreachable ({exc}); failing open\n")
        reason = getattr(exc, "reason", None) or exc
        return None, f"{type(exc).__name__}: {reason}", None, None
    except (http.client.HTTPException, ValueError) as exc:
        # A peer that does not speak HTTP (BadStatusLine, IncompleteRead,
        # LineTooLong), or a request http.client refuses to send. Named by
        # class only: these messages can quote the peer's bytes or our headers.
        sys.stderr.write(f"[ACP] gateway unreachable ({type(exc).__name__}); failing open\n")
        return None, f"{type(exc).__name__}", None, None


def _post_json_detail(
    path: str, body: dict[str, Any], token: str, timeout: float | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """POST and return (parsed_json, failure_detail). Exactly one is None.
    The detail is what a pre-lapse report carries, so it names the cause."""
    result, failure, _status, _code = _post_json_full(path, body, token, timeout)
    return result, failure


def _key_rejected(tool_name: str, status: int, code: str | None, session_id: str) -> None:
    """A 401/403 is NOT the gateway being down — it is this machine's key being
    revoked, mistyped, or from a deleted workspace. Reading it as "gateway
    returned HTTP 401" left a user running ungoverned believing it was our
    outage. The plugin fails open in every tier (runs nobody is watching
    report "background", everything else "interactive"), so the call
    proceeds; the lapse is logged
    and the message names the cause and the fix. `code: "workspace_deleted"`:
    the owner deleted the workspace on purpose — say so once per session, then
    proceed silently while still logging the lapse. (Ported from
    codex-acp-plugin / pi-acp-plugin.)"""
    detail = f"key rejected (HTTP {status})"
    _note_lapse(tool_name, f"key rejected at PreToolUse: http {status}")
    _lapse_line({"kind": "UNGOVERNED", "tool": tool_name, "session": session_id, "detail": detail})
    deleted = code == "workspace_deleted"
    if deleted and not _first_deleted_notice(session_id):
        return
    fix = WORKSPACE_DELETED_FIX if deleted else KEY_REJECTED_FIX
    sys.stderr.write(
        f"[ACP] ⚠ KEY REJECTED (HTTP {status}): the key in ~/.acp/credentials is revoked or "
        f"invalid — this call proceeded UNGOVERNED and unlogged, and every call will until it "
        f"is fixed. {fix}\n"
    )


def _post_json(path: str, body: dict[str, Any], token: str) -> dict[str, Any] | None:
    return _post_json_detail(path, body, token)[0]


def _notices_off() -> bool:
    return os.environ.get("ACP_SHADOW", "").strip().lower() in ("off", "0", "false")


def _block(message: str) -> dict[str, str]:
    return {"action": "block", "message": message}


# --- Attended claim -----------------------------------------------------------
# Hermes's approval gate approves without asking under --yolo, a session
# /yolo, or approvals.mode "off", and fails closed (or auto-approves, by
# config) where no person is present. So an `approve` returned from
# pre_tool_call only means "a person decides" when all of these hold; the
# plugin tells the gateway which case it is in and blocks an ask otherwise.

NATIVE_ASK_CAPABILITY = "native_ask"
ASK_REASON_PREFIX = "ACP (Agentic Control Plane) asks: "
_TRUTHY = frozenset({"1", "true", "yes", "on"})
# Hermes reads HERMES_YOLO_MODE as on for 1/true/yes/on. The plugin reads it
# as on for every value except an explicit off, so a value Hermes and the
# plugin might read differently never claims a person.
_NOT_YOLO = frozenset({"", "0", "false", "no", "off"})
# approvals.mode values where Hermes puts a plugin ask in front of a person.
# "off" approves unasked. "smart" only lets a model answer dangerous shell
# commands; a plugin ask still goes to the person, so it counts. Any mode not
# listed here, including one a later Hermes adds, never claims a person.
_PERSON_APPROVAL_MODES = frozenset({"manual", "smart"})
# Characters dropped from a gateway reason before Hermes shows it: control
# characters (terminal escapes, carriage returns) other than newline and tab,
# and bidirectional overrides that can reorder what the person reads.
_BIDI_CONTROLS = "".join(
    chr(c) for c in (0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A))
)
_UNSAFE_REASON_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f" + _BIDI_CONTROLS + "]")
# Env vars that mean no person is at a terminal, with the mode each reports.
_NO_PERSON_ENV = (
    ("HERMES_CRON_SESSION", "cron"),
    ("HERMES_SINGLE_QUERY_SESSION", "single-query"),
    ("HERMES_GATEWAY_SESSION", "gateway"),
    ("HERMES_SESSION_PLATFORM", "gateway"),
    ("CI", "ci"),
    ("HERMES_KANBAN_TASK", "kanban"),
    ("HERMES_DELEGATED_CHILD_CONTEXT", "subagent"),
)
_NOBODY_WHY = {
    "yolo": "--yolo skips approval prompts",
    "approvals-off": "approvals are switched off",
    "cron": "this is a cron run",
    "single-query": "this is a single-query run",
    "gateway": "this session runs through a messaging gateway",
    "ci": "this is a CI run",
    "kanban": "this session runs as a kanban worker",
    "subagent": "this session runs as a subagent",
    "no-tty": "there is no terminal",
    "not-interactive": "this is not an interactive Hermes session",
    "unknown": "the plugin cannot confirm that Hermes would ask a person",
}


def _session_env(name: str) -> str:
    """Session-scoped env value from Hermes when it can be read, else the
    process env."""
    try:
        get_session_env = importlib.import_module("gateway.session_context").get_session_env
    except Exception:
        return os.environ.get(name, "")
    try:
        value = get_session_env(name)
    except Exception:
        return os.environ.get(name, "")
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _env_set(name: str) -> bool:
    return bool(os.environ.get(name, "").strip() or _session_env(name).strip())


def _yolo_env() -> bool:
    """`--yolo` sets HERMES_YOLO_MODE. Any value other than an explicit off
    counts, because Hermes treats it as on."""
    return any(
        v.strip().lower() not in _NOT_YOLO
        for v in (os.environ.get("HERMES_YOLO_MODE", ""), _session_env("HERMES_YOLO_MODE"))
    )


def _session_yolo() -> bool | None:
    """True or False from Hermes's /yolo toggle; None when it cannot be read."""
    try:
        value = importlib.import_module("tools.approval").is_current_session_yolo_enabled()
    except Exception:
        return None
    return value if isinstance(value, bool) else None


def _unattended_turn() -> bool | None:
    """True for a turn Hermes runs with nobody to answer (`hermes -z`), which
    its gate approves like yolo; None when it cannot be read. A Hermes without
    the module has no such turn."""
    try:
        module = importlib.import_module("gateway.session_finite")
    except ModuleNotFoundError:
        return False
    except Exception:
        return None
    try:
        value = module.unattended_turn()
    except Exception:
        return None
    return value if isinstance(value, bool) else None


def _finite_turn() -> bool | None:
    """True for a turn Hermes runs as single-query (nobody to answer a
    prompt); None when it cannot be read. Hermes returns None for a turn with
    no marker, and a Hermes without the module has no such turn."""
    try:
        module = importlib.import_module("gateway.session_finite")
    except ModuleNotFoundError:
        return False
    except Exception:
        return None
    try:
        value = module.finite_turn_required()
    except Exception:
        return None
    if value is None:
        return False
    return value if isinstance(value, bool) else None


def _approval_mode() -> str | None:
    """Hermes's approvals.mode, or None when it cannot be read. Only a
    non-empty string counts as read; None or False is never "approvals on"."""
    for module_name in ("tools.approval_context", "tools.approval"):
        try:
            module = importlib.import_module(module_name)
            getter = getattr(module, "_get_approval_mode", None)
        except Exception:
            continue
        if not callable(getter):
            continue
        try:
            value = getter()
        except Exception:
            return None
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
        return None
    return None


def _has_tty() -> bool:
    try:
        return bool(sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty())
    except Exception:
        return False


def _read_attended() -> dict[str, Any]:
    session_yolo = _session_yolo()
    unattended = _unattended_turn()
    finite = _finite_turn()
    approval_mode = _approval_mode()
    if _yolo_env() or session_yolo is True or unattended is True:
        return {"claim": False, "source": "env", "mode": "yolo", "auto_approve": True}
    if approval_mode == "off":
        return {"claim": False, "source": "env", "mode": "approvals-off", "auto_approve": True}
    if (
        session_yolo is None
        or unattended is None
        or finite is None
        or approval_mode not in _PERSON_APPROVAL_MODES
    ):
        # Unreadable, or a mode the plugin does not know: never claim.
        return {"claim": False, "source": "env", "mode": "unknown"}
    if finite is True:
        return {"claim": False, "source": "env", "mode": "single-query"}
    for name, env_mode in _NO_PERSON_ENV:
        if _env_set(name):
            return {"claim": False, "source": "env", "mode": env_mode}
    if not _has_tty():
        return {"claim": False, "source": "env", "mode": "no-tty"}
    if _session_env("HERMES_INTERACTIVE").strip().lower() not in _TRUTHY:
        return {"claim": False, "source": "env", "mode": "not-interactive"}
    return {"claim": True, "source": "env", "mode": "cli"}


def _attended() -> dict[str, Any]:
    """Whether a person can answer Hermes's approval prompt right now."""
    try:
        return _read_attended()
    except Exception:
        return {"claim": False, "source": "env", "mode": "unknown"}


# --- Agent tier -----------------------------------------------------------------
# A run nobody is watching reports `background`; everything else keeps
# `interactive`. The gateway keeps only these tier_signals keys: entrypoint
# (string, 32 chars), ci and detectError (each true).

_TIER_ENTRYPOINT_MAX = 32


def _background_signals(mode: str) -> dict[str, Any]:
    signals: dict[str, Any] = {"entrypoint": mode[:_TIER_ENTRYPOINT_MAX]}
    if mode == "ci":
        signals["ci"] = True
    return signals


# Env vars the tier reads, with the entrypoint each reports. Cron and CI count
# only when switched on; a session platform counts unless it is a local one; a
# kanban worker or a delegated subagent runs with nobody watching. The attended
# check above keeps its own list, which reads every value as "no person".
_TIER_ENV = (
    ("HERMES_CRON_SESSION", "cron"),
    ("HERMES_SINGLE_QUERY_SESSION", "single-query"),
    ("HERMES_GATEWAY_SESSION", "gateway"),
    ("HERMES_SESSION_PLATFORM", "gateway"),
    ("CI", "ci"),
    ("HERMES_KANBAN_TASK", "kanban"),
    ("HERMES_DELEGATED_CHILD_CONTEXT", "subagent"),
)
_TIER_TRUTHY = frozenset({"1", "true", "yes"})
# Session platforms where a person sits at the Hermes UI itself.
_LOCAL_PLATFORMS = frozenset({"cli", "tui", "desktop", "local"})


def _env_values(name: str) -> tuple[str, ...]:
    return tuple(v.strip().lower() for v in (os.environ.get(name, ""), _session_env(name)))


def _env_truthy(name: str) -> bool:
    return any(v in _TIER_TRUTHY for v in _env_values(name))


def _remote_platform(name: str) -> bool:
    return any(v and v not in _LOCAL_PLATFORMS for v in _env_values(name))


def _tier_env_on(name: str) -> bool:
    if name in ("HERMES_CRON_SESSION", "CI"):
        return _env_truthy(name)
    if name == "HERMES_SESSION_PLATFORM":
        return _remote_platform(name)
    return _env_set(name)


def _read_tier() -> tuple[str, dict[str, Any]]:
    """Check every background signal on its own, unlike _read_attended: a
    setting that cannot be read (None) must not hide a cron or gateway run."""
    if _yolo_env() or _session_yolo() is True or _unattended_turn() is True:
        return "background", _background_signals("yolo")
    if _approval_mode() == "off":
        return "background", _background_signals("approvals-off")
    if _finite_turn() is True:
        return "background", _background_signals("single-query")
    for name, env_mode in _TIER_ENV:
        if _tier_env_on(name):
            return "background", _background_signals(env_mode)
    # unknown → interactive (today's value; never tighten on a guess)
    return "interactive", {}


def _agent_tier() -> tuple[str, dict[str, Any]]:
    """(tier, tier_signals) for this call. Never raises."""
    try:
        return _read_tier()
    except Exception:
        # unknown → interactive (today's value; never tighten on a guess),
        # and say so via detectError.
        return "interactive", {"detectError": True}


def _rule_key(tool_name: str, verdict: dict[str, Any], tool_call_id: str) -> str:
    """Unique per ask. Hermes stores a [s]ession or [a]lways answer under this
    key and approves later asks with the same key unasked, so a shared key
    would let one answer silence every later gateway ask. The id is only a
    readable prefix; the fresh uuid makes every key new."""
    ref = next(
        (v for v in (verdict.get("approval_id"), tool_call_id) if isinstance(v, str) and v),
        "",
    )
    ref = re.sub(r"[^A-Za-z0-9._-]", "_", ref)[:64]
    fresh = uuid.uuid4().hex
    return f"acp:{tool_name}:{ref}:{fresh}" if ref else f"acp:{tool_name}:{fresh}"


def _safe_reason(reason: Any) -> str:
    """The gateway reason as text with terminal control characters removed.
    Nothing else changes: no cutting, wrapping or escaping."""
    return _UNSAFE_REASON_CHARS.sub("", reason if isinstance(reason, str) else str(reason))


def _ask_message(reason: Any) -> str:
    reason = _safe_reason(reason)
    if reason.startswith(ASK_REASON_PREFIX) or reason.startswith("[ACP]"):
        return reason
    return f"[ACP] Approval required: {reason}"


def _nobody_to_ask(mode: Any, reason: Any) -> str:
    reason = _safe_reason(reason)
    why = _NOBODY_WHY.get(mode, _NOBODY_WHY["unknown"])
    return (
        f"[ACP] This call needs a person's approval. Hermes cannot ask here ({why}), "
        f"so it is blocked. Approve it in the ACP console, then run it again.\n\n{reason}"
    )


def _pre_tool_call(
    tool_name: str,
    args: dict[str, Any],
    task_id: str = "",
    tool_call_id: str = "",
    **_: Any,
) -> dict[str, str] | None:
    token = _resolve_token()
    if not token:
        return None  # Not configured — pass through.

    # Ledger first: whatever happens next, this call HAD its pre hook run.
    _note_pre(_call_key(tool_name, args, tool_call_id))

    tier, tier_signals = _agent_tier()
    body: dict[str, Any] = {
        "tool_name": tool_name,
        "tool_input": args,
        "session_id": task_id,
        "hook_event_name": "PreToolUse",
        "agent_tier": tier,
    }
    if tier_signals:
        body["tier_signals"] = tier_signals
    if tool_call_id:
        body["call_id"] = tool_call_id
    attended = _attended()
    body["attended"] = attended
    if attended["claim"] is True:
        body["capabilities"] = [NATIVE_ASK_CAPABILITY]
    result, failure, status, code = _post_json_full("/govern/tool-use", body, token)
    if result is None and status in (401, 403):
        _key_rejected(tool_name, status, code, task_id)
        return None
    if result is None:
        # Fail-open (never-brick) — but record that this call ran with no
        # verdict, so the next PostToolUse tells the gateway.
        _note_lapse(tool_name, f"gateway unreachable at PreToolUse: {failure or 'unknown'}")
        return None
    if not isinstance(result, dict):
        # Parsed but not an object: same as unparseable, never an approve.
        _note_lapse(tool_name, "gateway unreachable at PreToolUse: unparseable gateway response")
        return None

    decision = result.get("decision")
    reason = result.get("reason") or "policy did not return a reason"
    if decision == "deny":
        return _block(f"[ACP] Denied by policy: {reason}")
    if decision == "ask":
        # Check again now: a /yolo typed while the request was out counts.
        now = _attended()
        if now["claim"] is not True:
            # Hermes would approve unasked or nobody is there: never approve.
            return _block(_nobody_to_ask(now.get("mode"), reason))
        # Escalate to Hermes's native human-approval gate — the same
        # once/session/always/deny prompt its dangerous-shell tier uses.
        return {
            "action": "approve",
            "message": _ask_message(reason),
            "rule_key": _rule_key(tool_name, result, tool_call_id),
        }
    return None


def _build_entry(
    key: str,
    tool_name: str,
    args: Any,
    result: Any,
    task_id: str,
    duration_ms: Any,
    tool_call_id: str,
    token: str,
) -> dict[str, Any]:
    """Build one PostToolUse request. `original` is the result when it may be
    rewritten: a whole, untruncated string."""
    output_str = result if isinstance(result, str) else json.dumps(result, default=str)
    # Ledger check: did pre_tool_call run for THIS call? If Hermes dispatched
    # the tool without invoking it, the call ran with no policy check and the
    # gateway must not record a clean pass.
    if not _pop_pre(key):
        _note_lapse(
            tool_name,
            "pre-hook-missing: Hermes did not invoke pre_tool_call for this call; "
            "it ran without a policy check",
        )

    truncated = len(output_str.encode("utf-8")) > POST_HOOK_PAYLOAD_CEILING
    if truncated:
        output_str = output_str[:POST_HOOK_PAYLOAD_CEILING]

    tier, tier_signals = _agent_tier()
    body: dict[str, Any] = {
        "tool_name": tool_name,
        "tool_input": args,
        "tool_output": output_str,
        "session_id": task_id,
        "duration_ms": duration_ms,
        "hook_event_name": "PostToolUse",
        "agent_tier": tier,
    }
    if tier_signals:
        body["tier_signals"] = tier_signals
    if tool_call_id:
        body["call_id"] = tool_call_id
    lapses = _drain_lapses()
    if lapses:
        body["pre_lapse"] = lapses
    return {
        "body": body,
        "lapses": lapses,
        "token": token,
        "tool": tool_name,
        "original": result if isinstance(result, str) and not truncated else None,
    }


def _note_handled(key: str, by: str) -> None:
    """Record that `by` ("transform" or "post") already sent this call's
    PostToolUse, so the other hook for the same call does not send again."""
    with _ledger_lock:
        _handled_posts[key] = by
        _handled_posts.move_to_end(key)
        while len(_handled_posts) > HANDLED_POSTS_MAX:
            _handled_posts.popitem(last=False)


def _take_handled(key: str, by: str) -> bool:
    with _ledger_lock:
        if _handled_posts.get(key) != by:
            return False
        del _handled_posts[key]
        return True


def _post_tool_call(
    tool_name: str,
    args: dict[str, Any],
    result: str = "",
    task_id: str = "",
    session_id: str = "",
    turn_id: str = "",
    duration_ms: int = 0,
    status: str = "",
    error_type: str = "",
    tool_call_id: str = "",
    **_: Any,
) -> None:
    output_str = result if isinstance(result, str) else json.dumps(result, default=str)

    if local_store.metering_enabled():
        try:
            local_store.record_tool_call(
                {
                    "session_id": session_id or "",
                    "task_id": task_id or "",
                    "turn_id": turn_id or "",
                    "tool_name": tool_name,
                    "duration_ms": int(duration_ms or 0),
                    "status": status or "",
                    "error_type": error_type or "",
                    "result_bytes": len(output_str.encode("utf-8", errors="replace")),
                }
            )
        except Exception:
            pass

    token = _resolve_token()
    if not token:
        return

    key = _call_key(tool_name, args, tool_call_id)
    if _take_handled(key, "transform"):
        # Transform-first order: transform_tool_result already sent this
        # call's PostToolUse, so the gateway sees it once. Anything this
        # thread parked earlier was never claimed: send it now.
        _flush_thread_parked()
        return

    entry = _build_entry(key, tool_name, args, result, task_id, duration_ms, tool_call_id, token)
    if _transform_registered and _transform_follows(status, error_type):
        # Post-first order: transform_tool_result sends this one, so the
        # gateway sees the call once.
        entry["thread"] = threading.get_ident()
        _park_post(key, entry)
        return
    if _transform_registered and tool_call_id:
        # Sent now; a transform that still arrives for this call must not
        # send it a second time.
        _note_handled(key, "post")
    _flush_post(entry)


def _transform_follows(status: Any, error_type: Any) -> bool:
    """Whether Hermes will run transform_tool_result after this post_tool_call.

    Hermes fires post_tool_call with no transform for blocked, timed-out and
    cancelled calls, and for calls whose dispatch raised (status "error" with
    the exception's type). Those rows are sent at once instead of parked. A
    tool that returned an error result (error_type "tool_error") still goes
    through the transform, so it stays parked and can be rewritten."""
    s = status if isinstance(status, str) else ""
    if s in _NO_TRANSFORM_STATUSES:
        return False
    if s == "error" and error_type != "tool_error":
        return False
    return True


def _show_notice(text: Any) -> None:
    # Gateway notices (cost advisories, shadow) ride `notice`. Hermes has no
    # message channel on the post hook, so they go to stderr, the surface this
    # plugin already uses for the person. Same contract as the Claude Code
    # plugin: ACP_SHADOW=off silences them.
    if isinstance(text, str) and text.strip() and not _notices_off():
        sys.stderr.write(text.strip()[:2000] + "\n")


def _send_post(entry: dict[str, Any], timeout: float | None = None) -> dict[str, Any] | None:
    posted, _failure = _post_json_detail(
        "/govern/tool-output", entry["body"], entry["token"], timeout
    )
    if posted is None:
        _requeue_lapses(entry["lapses"])
    return posted if isinstance(posted, dict) else None


def _show_unreplaced_block(tool_name: str, posted: dict[str, Any]) -> None:
    """Say plainly that a post-hook block changed nothing the model saw.

    A policy outcome, not a shadow notice: ACP_SHADOW=off does not silence it
    and the reason is not cut. Never raises."""
    try:
        if posted.get("action") != "block":
            return
        reason = posted.get("reason")
        if isinstance(reason, str) and reason.strip():
            why = " ".join(_safe_reason(reason).splitlines()).strip()
        else:
            why = ""
        name = " ".join(_safe_reason(tool_name).splitlines()).strip()
        sys.stderr.write(
            f"[ACP] Policy blocks this {name} result ({why or 'governance policy'}), "
            f"but no replacement was returned, so the model saw it unchanged.\n"
        )
    except Exception:
        pass


def _flush_post(entry: dict[str, Any], timeout: float | None = None) -> None:
    """Send a PostToolUse with no rewrite asked for — today's observe path."""
    posted = _send_post(entry, timeout)
    _show_notice(posted.get("notice") if posted else None)
    if posted:
        # No rewrite is asked for here, so a block never has a replacement.
        _show_unreplaced_block(str(entry.get("tool") or ""), posted)


def _park_post(key: str, entry: dict[str, Any]) -> None:
    """Hold a PostToolUse for transform_tool_result (post-first order).

    Hermes runs the two hooks for one call back to back on one thread, in
    either order: post then transform on the concurrent path, transform then
    post on the sequential registry path. In the transform-first order the
    transform has already sent the request and post_tool_call never parks.
    So anything still parked from this thread when a new post arrives was
    never claimed: send it now rather than lose the audit row."""
    stale: list[dict[str, Any]] = []
    with _ledger_lock:
        old = _pending_posts.pop(key, None)
        if old is not None:
            stale.append(old)
        stale.extend(_pop_thread_parked_locked(entry["thread"]))
        _pending_posts[key] = entry
        while len(_pending_posts) > PENDING_POSTS_MAX:
            stale.append(_pending_posts.popitem(last=False)[1])
    for e in stale:
        _flush_post(e)


def _pop_thread_parked_locked(thread: int) -> list[dict[str, Any]]:
    """Remove and return this thread's parked posts. Caller holds _ledger_lock."""
    keys = [k for k, e in _pending_posts.items() if e["thread"] == thread]
    return [_pending_posts.pop(k) for k in keys]


def _flush_thread_parked() -> None:
    """Send whatever this thread left parked and unclaimed (see _park_post).
    Called from the transform-first path too, where post_tool_call never
    parks, so a row parked earlier is not left waiting until exit."""
    with _ledger_lock:
        stale = _pop_thread_parked_locked(threading.get_ident())
    for e in stale:
        _flush_post(e)


def _flush_pending_posts(budget: float | None = None) -> None:
    """Send what is still parked at exit within an overall budget of about
    EXIT_FLUSH_BUDGET_SECONDS, so a down gateway cannot hold up exit for
    long. Whatever does not fit is dropped with one warning."""
    with _ledger_lock:
        stale = list(_pending_posts.values())
        _pending_posts.clear()
    limit = EXIT_FLUSH_BUDGET_SECONDS if budget is None else budget
    deadline = time.monotonic() + limit
    for i, e in enumerate(stale):
        remaining = min(REQUEST_TIMEOUT_SECONDS, deadline - time.monotonic())
        if remaining <= 0.05:
            try:
                sys.stderr.write(
                    f"[ACP] exit: {len(stale) - i} tool-call audit record(s) not sent "
                    f"within {limit:g}s; dropped\n"
                )
            except Exception:
                pass
            return
        try:
            _flush_post(e, remaining)
        except Exception:
            pass


def _types_suffix(pii: dict[str, Any]) -> str:
    types = pii.get("types")
    if isinstance(types, list):
        names = [t for t in types if isinstance(t, str) and t]
        if names:
            return f" ({', '.join(names[:10])})"
    return ""


def _claims_removal(notice: Any) -> bool:
    return isinstance(notice, str) and any(w in notice.lower() for w in ("remov", "redact"))


def _says_found_unchanged(posted: dict[str, Any]) -> bool:
    """Whether the "Personal data found … unchanged" line is due for a reply
    whose rewrite was not handed to Hermes."""
    notice = posted.get("notice")
    pii = posted.get("pii") if isinstance(posted.get("pii"), dict) else {}
    count = pii.get("count")
    found = (isinstance(count, int) and not isinstance(count, bool) and count > 0) or bool(
        _types_suffix(pii)
    )
    return found and (_claims_removal(notice) or not (isinstance(notice, str) and notice.strip()))


def _personal_data_notice(tool_name: str, posted: dict[str, Any], removed: bool) -> None:
    """Say what happened to personal data, and only what happened: "removed"
    only when this hook handed Hermes the rewritten string."""
    notice = posted.get("notice")
    pii = posted.get("pii") if isinstance(posted.get("pii"), dict) else {}
    if removed:
        if isinstance(notice, str) and notice.strip():
            _show_notice(notice)
        else:
            _show_notice(
                f"[ACP] Personal data removed from the {tool_name} result before the model "
                f"saw it{_types_suffix(pii)}."
            )
        return
    if not _claims_removal(notice):
        _show_notice(notice)
    if _says_found_unchanged(posted):
        _show_notice(
            f"[ACP] Personal data found in the {tool_name} result{_types_suffix(pii)}; "
            f"the model saw it unchanged."
        )


def _rewrite_applied(posted: dict[str, Any]) -> bool:
    """True when the gateway says its rewrite may replace the result.

    A reply with a `pii` object is authoritative: only `pii.applied is True`
    counts. In redact mode the gateway always sends `modified_output`, even
    when its own re-check rejected the rewrite (then `applied` is false), so
    `modified_output` alone is not proof. A legacy reply with no `pii` key at
    all keeps the old behaviour and its rewrite fields are trusted."""
    if "pii" not in posted:
        return True
    pii = posted.get("pii")
    return isinstance(pii, dict) and pii.get("applied") is True


def _transform(
    tool_name: str,
    args: Any,
    result: Any,
    tool_call_id: str,
    task_id: str = "",
    duration_ms: Any = 0,
) -> str | None:
    key = _call_key(tool_name, args, tool_call_id)
    with _ledger_lock:
        entry = _pending_posts.pop(key, None)
    if entry is None and _take_handled(key, "post"):
        return None  # post_tool_call already sent this call (no rewrite asked).
    if entry is None:
        # Transform-first order (Hermes's sequential registry path runs this
        # hook before post_tool_call): build and send the request here, and
        # mark the key so the post_tool_call that follows does not send again.
        token = _resolve_token()
        if not token:
            return None  # Not logged in: nothing to do.
        entry = _build_entry(key, tool_name, args, result, task_id, duration_ms, tool_call_id, token)
        _note_handled(key, "transform")
    original = entry.get("original")
    # Rewrite only what the gateway saw, whole: the same string Hermes is
    # about to append to the conversation.
    rewritable = isinstance(original, str) and isinstance(result, str) and result == original
    if rewritable:
        entry["body"]["capabilities"] = [REWRITE_CAPABILITY]
    posted = _send_post(entry)
    if posted is None:
        return None
    rewritten: str | None = None
    if rewritable and _rewrite_applied(posted):
        candidate = posted.get("modified_tool_response")
        if not isinstance(candidate, str):
            candidate = posted.get("modified_output")
        if isinstance(candidate, str) and candidate != original:
            rewritten = candidate
    _personal_data_notice(tool_name, posted, removed=rewritten is not None)
    if rewritten is None and (_notices_off() or not _says_found_unchanged(posted)):
        # One ACP line about the block: the personal-data line already says
        # the model saw it unchanged when it prints. ACP_SHADOW=off silences
        # that line, so the block line stands in for it then.
        _show_unreplaced_block(tool_name, posted)
    return rewritten


def _transform_tool_result(
    tool_name: str = "",
    args: Any = None,
    result: Any = None,
    tool_call_id: str = "",
    task_id: str = "",
    duration_ms: Any = 0,
    **_: Any,
) -> str | None:
    """Return the gateway's rewritten result, or None to keep the original.
    Runs on the conversation path: never raises, never waits past the
    request timeout."""
    try:
        return _transform(tool_name, args, result, tool_call_id, task_id, duration_ms)
    except Exception:
        return None


def _post_api_request(
    model: str = "",
    provider: str = "",
    base_url: str = "",
    api_mode: str = "",
    usage: dict[str, Any] | None = None,
    session_id: str = "",
    task_id: str = "",
    turn_id: str = "",
    api_request_id: str = "",
    api_duration: float = 0.0,
    finish_reason: str = "",
    message_count: int = 0,
    **_: Any,
) -> None:
    """Meter one LLM API request into the local store. Never raises."""
    if not local_store.metering_enabled():
        return
    try:
        u = usage or {}
        cost_usd, cost_status = pricing.estimate_cost_usd(
            model, u, provider=provider, base_url=base_url
        )
        local_store.record_model_call(
            {
                "session_id": session_id or "",
                "task_id": task_id or "",
                "turn_id": turn_id or "",
                "api_request_id": api_request_id or "",
                "model": model or "",
                "provider": provider or "",
                "api_mode": api_mode or "",
                "input_tokens": int(u.get("input_tokens") or 0),
                "output_tokens": int(u.get("output_tokens") or 0),
                "cache_read_tokens": int(u.get("cache_read_tokens") or 0),
                "cache_write_tokens": int(u.get("cache_write_tokens") or 0),
                "reasoning_tokens": int(u.get("reasoning_tokens") or 0),
                "request_count": int(u.get("request_count") or 1),
                "api_duration_ms": int((api_duration or 0) * 1000),
                "finish_reason": finish_reason or "",
                "message_count": int(message_count or 0),
                "cost_usd": cost_usd,
                "cost_status": cost_status,
            }
        )
    except Exception:
        pass


def _bucket_for(role: str, part: Any) -> str:
    if isinstance(part, dict):
        ptype = str(part.get("type") or "")
        if ptype in ("tool_result", "tool_response", "function_call_output"):
            return "tool"
    if role in ("tool", "function"):
        return "tool"
    if role in ("system", "developer"):
        return "system"
    if role in ("user", "assistant"):
        return role
    return "other"


def _part_chars(part: Any) -> int:
    if part is None:
        return 0
    if isinstance(part, str):
        return len(part)
    if isinstance(part, dict):
        for key in ("text", "content", "output"):
            if key in part:
                return _part_chars(part[key])
        try:
            return len(json.dumps(part, default=str))
        except Exception:
            return len(str(part))
    if isinstance(part, list):
        return sum(_part_chars(p) for p in part)
    return len(str(part))


def _post_llm_call(
    conversation_history: list[Any] | None = None,
    session_id: str = "",
    task_id: str = "",
    turn_id: str = "",
    model: str = "",
    **_: Any,
) -> None:
    """Record context composition by role for one completed turn. Never raises."""
    if not local_store.metering_enabled():
        return
    try:
        buckets = {"system": 0, "user": 0, "assistant": 0, "tool": 0, "other": 0}
        history = conversation_history or []
        for msg in history:
            role = str(
                (msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", "")) or ""
            ).lower()
            content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
            parts = content if isinstance(content, list) else [content]
            for part in parts:
                buckets[_bucket_for(role, part)] += _part_chars(part)
        local_store.record_turn(
            {
                "session_id": session_id or "",
                "task_id": task_id or "",
                "turn_id": turn_id or "",
                "model": model or "",
                "message_count": len(history),
                "system_chars": buckets["system"],
                "user_chars": buckets["user"],
                "assistant_chars": buckets["assistant"],
                "tool_chars": buckets["tool"],
                "other_chars": buckets["other"],
            }
        )
    except Exception:
        pass


def _host_supports_transform() -> bool | None:
    """True or False when Hermes's hook list (`hermes_cli.plugins.VALID_HOOKS`)
    says whether transform_tool_result exists; None when that list cannot be
    read, in which case register_hook raising is the only signal left."""
    try:
        from hermes_cli.plugins import VALID_HOOKS  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        if isinstance(VALID_HOOKS, (set, frozenset, list, tuple, dict)):
            return "transform_tool_result" in VALID_HOOKS
    except Exception:
        pass
    return None


def register(ctx: Any) -> None:
    global _transform_registered, _atexit_armed
    ctx.register_hook("pre_tool_call", _pre_tool_call)
    ctx.register_hook("post_tool_call", _post_tool_call)
    # Personal data removal. Hermes warns about an unknown hook name but still
    # stores it, so a successful register_hook call does not prove the hook
    # will ever run. Ask Hermes's own list of hook names first; an older
    # Hermes that does not list transform_tool_result keeps today's
    # behaviour: post_tool_call sends its own PostToolUse.
    supported = _host_supports_transform()
    if supported is not False:
        try:
            ctx.register_hook("transform_tool_result", _transform_tool_result)
        except Exception:
            supported = False
    if supported is not False:
        _transform_registered = True
        if not _atexit_armed:
            atexit.register(_flush_pending_posts)
            _atexit_armed = True
    # Metering hooks — registered individually and fail-open so an older
    # Hermes without these hook names still loads the governance plane.
    for hook, fn in (
        ("post_api_request", _post_api_request),
        ("post_llm_call", _post_llm_call),
    ):
        try:
            ctx.register_hook(hook, fn)
        except Exception:
            pass
