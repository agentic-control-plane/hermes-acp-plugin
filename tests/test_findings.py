"""Unit tests for the report's findings and its comparison with the period before."""

from __future__ import annotations

import json
import time
from unittest.mock import patch

import pytest

from acp_hermes import findings, local_store, report
from acp_hermes.cli import main as cli_main

DAY = 86400


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ACP_LOCAL_DB", str(tmp_path / "hermes-local.db"))
    monkeypatch.delenv("ACP_BEARER_TOKEN", raising=False)
    return tmp_path


@pytest.fixture
def base():
    """Start of the seeded activity: two hours ago, well inside the window."""
    return time.time() - 7200


def _insert(table: str, rows: list[dict]) -> None:
    conn = local_store.connect()
    try:
        for row in rows:
            cols = ", ".join(row)
            marks = ", ".join("?" for _ in row)
            conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(row.values()))
        conn.commit()
    finally:
        conn.close()


def _calls(session: str, start: float, count: int, **fields) -> None:
    _insert(
        "model_calls",
        [{"ts": start + i, "session_id": session, "input_tokens": 1000, **fields} for i in range(count)],
    )


def _result(session: str, ts: float, size: int, tool: str = "terminal") -> None:
    _insert(
        "tool_calls",
        [{"ts": ts, "session_id": session, "tool_name": tool, "status": "ok", "result_bytes": size}],
    )


def _cache_calls(session: str, base: float, calls: list[tuple[float, str]]) -> None:
    """Calls of 30,000 prompt tokens: warm ones read 90% from cache, cold ones none."""
    buckets = {
        "warm": {"input_tokens": 3000, "cache_read_tokens": 27000, "cache_write_tokens": 0},
        # Mostly cache writes, so input_tokens alone is far below the size floor.
        "cold": {"input_tokens": 100, "cache_read_tokens": 0, "cache_write_tokens": 29900},
    }
    _insert(
        "model_calls",
        [{"ts": base + at, "session_id": session, **buckets[kind]} for at, kind in calls],
    )


def _prompts(session: str, base: float, sizes: list[int], bucket: str = "input_tokens") -> None:
    _insert(
        "model_calls",
        [{"ts": base + i, "session_id": session, bucket: n} for i, n in enumerate(sizes)],
    )


GROWING = [10_000] * 4 + [25_000] * 12 + [40_000] * 4


def _find(kind: str | None = None) -> list[dict]:
    conn = local_store.connect()
    try:
        found = findings.find(conn, time.time() - 7 * DAY)
    finally:
        conn.close()
    return [f for f in found if kind is None or f["kind"] == kind]


# --- large_tool_result ---


def test_large_tool_result_names_size_and_later_calls(base):
    _calls("s1", base, 2)  # Before the result: not counted.
    _result("s1", base + 10, 492_000)
    _calls("s1", base + 20, 31)
    (finding,) = _find()
    assert finding["kind"] == "large_tool_result"
    assert finding["line"] == (
        "One 492 KB terminal result was followed by 31 more model calls in the same session."
        " Until the context is compacted, each of them can carry it again."
    )
    assert finding["evidence"] == {
        "session_id": "s1",
        "tool": "terminal",
        "result_bytes": 492_000,
        "later_calls": 31,
    }


@pytest.mark.parametrize("size, later", [(492_000, 2), (99_999, 31)])
def test_large_tool_result_needs_size_and_three_later_calls(base, size, later):
    _result("s1", base, size)
    _calls("s1", base + 10, later)
    assert _find() == []


def test_large_tool_result_ignores_calls_from_another_session(base):
    _result("s1", base, 492_000)
    _calls("s1", base + 10, 2)
    _calls("s2", base + 10, 31)
    assert _find() == []


def test_large_tool_result_ranks_by_bytes_times_later_calls(base):
    _result("s1", base, 492_000)
    _calls("s1", base + 10, 3)
    _result("s2", base, 150_000, tool="read_file")
    _calls("s2", base + 10, 31)
    (finding,) = _find()
    assert finding["evidence"]["tool"] == "read_file"
    assert finding["evidence"]["later_calls"] == 31


def test_rows_without_a_session_are_skipped(base):
    _result("", base, 492_000)
    _calls("", base + 10, 31)
    _cache_calls("", base + 100, [(0, "warm"), (10, "cold"), (20, "warm"), (30, "cold")])
    _prompts("", base + 200, GROWING)
    assert _find() == []


# --- cache_restart ---


def test_two_cache_restarts_are_counted(base):
    _cache_calls("s1", base, [(0, "warm"), (60, "cold"), (120, "warm"), (180, "cold")])
    (finding,) = _find()
    assert finding["kind"] == "cache_restart"
    assert finding["evidence"] == {"session_id": "s1", "count": 2}
    assert finding["line"] == (
        "The prompt cache started over 2 times in one session."
        " A changed system prompt or tool list, or an edit to earlier messages, does that."
    )


def test_one_cache_restart_is_not_a_finding(base):
    _cache_calls("s1", base, [(0, "warm"), (60, "cold"), (120, "warm")])
    assert _find() == []


def test_cache_restarts_are_not_added_up_across_sessions(base):
    _cache_calls("s1", base, [(0, "warm"), (60, "cold")])
    _cache_calls("s2", base, [(0, "warm"), (60, "cold")])
    assert _find() == []


def test_low_cache_call_after_twenty_minutes_is_not_counted(base):
    late = [(0, "warm"), (60, "cold"), (120, "warm"), (120 + 1200, "cold")]
    _cache_calls("s1", base, late)
    assert _find() == []

    _cache_calls("s2", base, [*late, (1400, "warm"), (1460, "cold")])
    (finding,) = _find()
    assert finding["evidence"] == {"session_id": "s2", "count": 2}


# --- growing_context ---


# One bucket carries the whole prompt each time, so leaving any out of the sum fails.
@pytest.mark.parametrize("bucket", ["input_tokens", "cache_read_tokens", "cache_write_tokens"])
def test_growing_context_counts_every_prompt_token_bucket(base, bucket):
    _prompts("s1", base, GROWING, bucket)
    (finding,) = _find("growing_context")
    assert finding["line"] == (
        "In your longest-growing session the prompt went from 10K to 40K tokens."
    )
    assert finding["evidence"] == {
        "session_id": "s1",
        "calls": 20,
        "first_prompt_tokens": 10_000,
        "last_prompt_tokens": 40_000,
    }


def test_growing_context_needs_twenty_calls(base):
    _prompts("s1", base, [10_000] * 4 + [25_000] * 11 + [40_000] * 4)
    assert _find() == []


def test_growing_context_needs_three_times_the_start(base):
    _prompts("s1", base, [10_000] * 4 + [20_000] * 12 + [29_000] * 4)
    assert _find() == []


# --- all findings ---


def _seed_all_kinds(base: float) -> None:
    _result("s1", base, 492_000)
    _calls("s1", base + 10, 31)
    _cache_calls("s2", base, [(0, "warm"), (60, "cold"), (120, "warm"), (180, "cold")])
    _prompts("s3", base, GROWING)


def test_report_lists_findings_without_network_or_dollar_figures(base):
    _seed_all_kinds(base)
    with patch("urllib.request.urlopen", side_effect=AssertionError("no network expected")):
        data = report.gather()
        text = report.render(data)
    assert [f["kind"] for f in data["findings"]] == [
        "large_tool_result",
        "cache_restart",
        "growing_context",
    ]
    assert "WHAT STANDS OUT" in text
    for finding in data["findings"]:
        assert "$" not in finding["line"]
        assert f"  {finding['line']}" in text.splitlines()


def test_activity_before_the_window_is_not_a_finding(base):
    _seed_all_kinds(base - 8 * DAY)
    assert _find() == []


def test_database_error_gives_no_findings():
    conn = local_store.connect()
    conn.close()
    assert findings.find(conn, 0) == []


# --- previous period ---


def test_previous_period_is_the_same_length_just_before(base):
    _calls("s1", base, 1, cost_usd=6.32)
    _calls("s1", base - 8 * DAY, 2, cost_usd=2.05)
    _calls("s1", base - 15 * DAY, 1, cost_usd=100.0)
    data = report.gather(days=7)
    assert data["previous"] == {"cost_usd": pytest.approx(4.10), "calls": 2}
    assert "  Previous 7 days: $4.10 (now $6.32)" in report.render(data).splitlines()


def test_previous_period_without_priced_calls_is_none(base):
    _calls("s1", base, 1, cost_usd=6.32)
    assert report.gather()["previous"] is None
    _calls("s1", base - 8 * DAY, 2)
    data = report.gather()
    assert data["previous"] is None
    assert "Previous" not in report.render(data)


# --- output that must not change ---


def test_render_is_unchanged_without_findings_or_previous(base):
    _calls(
        "s1",
        base,
        2,
        model="claude-sonnet-5",
        output_tokens=200,
        cache_read_tokens=4000,
        cache_write_tokens=500,
        cost_usd=0.009,
    )
    data = report.gather()
    assert data["findings"] == []
    assert data["previous"] is None
    assert report.render(data) == "\n".join(
        [
            f"ACP local report — last 7 days (this machine, {local_store.db_path()})",
            "",
            "MODEL SPEND",
            "  model" + " " * 29 + "  calls   in-tok  out-tok  cache  est cost",
            "  claude-sonnet-5" + " " * 19 + "      2     2.0K      400    73%    $0.018",
            "  total" + " " * 29 + "      2     2.0K      400           $0.018",
            "",
            "CACHE  hit rate 73% (8.0K of 11K prompt tokens read from cache)",
            "",
            "— This is one machine's local view. Policies, inline approvals, the team",
            "  dashboard, and every machine in one place: `hermes-acp login` (free).",
            "  https://cloud.agenticcontrolplane.com",
        ]
    )


def test_json_adds_findings_and_previous_and_keeps_existing_keys(base, capsys):
    _seed_all_kinds(base)
    _calls("s1", base - 8 * DAY, 1, cost_usd=1.5)
    assert cli_main(["report", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data["findings"]) == 3
    assert all(set(f) == {"kind", "line", "evidence"} for f in data["findings"])
    assert data["previous"] == {"cost_usd": 1.5, "calls": 1}
    assert set(data) - {"findings", "previous"} == {
        "days", "db_path", "models", "totals", "composition", "tools", "tasks",
    }
    assert set(data["models"][0]) == {
        "model", "calls", "input_tokens", "output_tokens", "cache_read_tokens",
        "cache_write_tokens", "reasoning_tokens", "cost_usd", "unpriced_calls",
        "fallback_calls",
    }
    assert set(data["totals"]) == {
        "calls", "input_tokens", "output_tokens", "prompt_tokens", "cache_read_tokens",
        "cost_usd", "unpriced_calls", "fallback_calls", "cache_hit_rate", "sessions",
    }
    assert data["totals"]["calls"] == 31 + 4 + 20
    assert set(data["composition"]) == {
        "turns", "system_chars", "user_chars", "assistant_chars", "tool_chars", "other_chars",
    }
    assert set(data["tools"][0]) == {"tool", "calls", "errors", "avg_ms", "result_bytes"}
    assert set(data["tasks"]) == {
        "count", "median_cost_usd", "p90_cost_usd", "max_cost_usd",
        "token_count", "median_tokens", "p90_tokens", "max_tokens",
    }
