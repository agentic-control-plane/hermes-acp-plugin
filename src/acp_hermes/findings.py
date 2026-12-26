"""Cost patterns that stand out in the local metering data.

`find` reads the model_calls and tool_calls tables and returns at most one
finding per kind, the largest. Each is a fact with its numbers, never a
dollar figure. Pure stdlib, no network.
"""

from __future__ import annotations

import sqlite3
from bisect import bisect_right
from typing import Any, NamedTuple

LARGE_RESULT_BYTES = 100_000
LARGE_RESULT_MIN_LATER_CALLS = 3

RESTART_MIN_PROMPT_TOKENS = 20_000
RESTART_COLD_SHARE = 0.10  # Under this share from cache, the call started over.
RESTART_WARM_SHARE = 0.50  # At or above it, the cache was working.
RESTART_WINDOW_SECONDS = 300  # A longer gap can be plain cache expiry.
RESTART_MIN_COUNT = 2

GROWTH_MIN_CALLS = 20
GROWTH_MIN_RATIO = 3


class _Call(NamedTuple):
    ts: float
    prompt: int  # input + cache read + cache write: input_tokens excludes cached tokens
    cache_read: int


def find(conn: sqlite3.Connection, since: float) -> list[dict[str, Any]]:
    """Findings for rows at or after `since`; empty on any database error."""
    try:
        sessions = _calls_by_session(conn, since)
        found = [
            _large_tool_result(conn, since, sessions),
            _cache_restart(sessions),
            _growing_context(sessions),
        ]
    except sqlite3.Error:
        return []
    return [f for f in found if f is not None]


def _calls_by_session(conn: sqlite3.Connection, since: float) -> dict[str, list[_Call]]:
    sessions: dict[str, list[_Call]] = {}
    for session_id, ts, fresh, read, write in conn.execute(
        """
        SELECT session_id, ts, COALESCE(input_tokens, 0),
               COALESCE(cache_read_tokens, 0), COALESCE(cache_write_tokens, 0)
        FROM model_calls WHERE ts >= ? AND session_id != '' ORDER BY ts, id
        """,
        (since,),
    ):
        sessions.setdefault(session_id, []).append(_Call(ts, fresh + read + write, read))
    return sessions


def _fmt_bytes(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f} MB"
    return f"{n / 1_000:.0f} KB"


def _large_tool_result(
    conn: sqlite3.Connection, since: float, sessions: dict[str, list[_Call]]
) -> dict[str, Any] | None:
    times = {session_id: [c.ts for c in calls] for session_id, calls in sessions.items()}
    best: dict[str, Any] | None = None
    best_weight = 0
    for session_id, ts, tool, size in conn.execute(
        """
        SELECT session_id, ts, tool_name, result_bytes FROM tool_calls
        WHERE ts >= ? AND session_id != '' AND result_bytes >= ? ORDER BY ts, id
        """,
        (since, LARGE_RESULT_BYTES),
    ):
        call_times = times.get(session_id, [])
        later = len(call_times) - bisect_right(call_times, ts)
        if later >= LARGE_RESULT_MIN_LATER_CALLS and size * later > best_weight:
            best_weight = size * later
            best = {
                "session_id": session_id,
                "tool": tool or "tool",
                "result_bytes": size,
                "later_calls": later,
            }
    if best is None:
        return None
    return {
        "kind": "large_tool_result",
        # "can": the database does not show whether the result was dropped.
        "line": (
            f"One {_fmt_bytes(best['result_bytes'])} {best['tool']} result was followed by"
            f" {best['later_calls']} more model calls in the same session."
            " Until the context is compacted, each of them can carry it again."
        ),
        "evidence": best,
    }


def _count_restarts(calls: list[_Call]) -> int:
    count = 0
    warm_ts: float | None = None
    for c in calls:
        if not c.prompt:
            continue
        share = c.cache_read / c.prompt
        if share >= RESTART_WARM_SHARE:
            warm_ts = c.ts
        elif (
            share < RESTART_COLD_SHARE
            and c.prompt >= RESTART_MIN_PROMPT_TOKENS
            and warm_ts is not None
            and c.ts - warm_ts < RESTART_WINDOW_SECONDS
        ):
            count += 1
    return count


def _cache_restart(sessions: dict[str, list[_Call]]) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    for session_id, calls in sessions.items():
        count = _count_restarts(calls)
        if count >= RESTART_MIN_COUNT and (best is None or count > best["count"]):
            best = {"session_id": session_id, "count": count}
    if best is None:
        return None
    return {
        "kind": "cache_restart",
        "line": (
            f"The prompt cache started over {best['count']} times in one session."
            " A changed system prompt or tool list, or an edit to earlier messages, does that."
        ),
        "evidence": best,
    }


def _growing_context(sessions: dict[str, list[_Call]]) -> dict[str, Any] | None:
    from .report import _fmt_tokens  # Deferred: report imports this module.

    best: dict[str, Any] | None = None
    best_growth = 0.0
    for session_id, calls in sessions.items():
        # A call with no prompt tokens came without usage data; it says nothing about size.
        prompts = [c.prompt for c in calls if c.prompt]
        if len(prompts) < GROWTH_MIN_CALLS:
            continue
        fifth = len(prompts) // 5
        first = sum(prompts[:fifth]) / fifth
        last = sum(prompts[-fifth:]) / fifth
        if last >= GROWTH_MIN_RATIO * first and last - first > best_growth:
            best_growth = last - first
            best = {
                "session_id": session_id,
                "calls": len(prompts),
                "first_prompt_tokens": round(first),
                "last_prompt_tokens": round(last),
            }
    if best is None:
        return None
    return {
        "kind": "growing_context",
        "line": (
            "In your longest-growing session the prompt went from"
            f" {_fmt_tokens(best['first_prompt_tokens'])} to"
            f" {_fmt_tokens(best['last_prompt_tokens'])} tokens."
        ),
        "evidence": best,
    }
