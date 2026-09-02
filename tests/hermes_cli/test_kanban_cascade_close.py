"""Tests for the ``cascade_close_targets`` process-fix.

The retro ``stale-card-close-task-misses-target`` showed that a "close-X"
worker could finish its own task without ever closing the stale ``X`` it
was created to retire.  The fix introduces
:func:`hermes_cli.kanban_db.cascade_close_targets` plus a CLI flag
``--close-target`` and the matching ``close_target`` tool parameter.

These tests cover the DB helper directly and the ``kanban complete``
end-to-end path through ``run_slash``.  The tool surface in
``tools/kanban_tools.py`` has its own dedicated tests; we don't
duplicate them here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban import kanban_command


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _create(conn, title, assignee="devops", status="ready"):
    tid = kb.create_task(conn, title=title, assignee=assignee)
    if status != "ready":
        # Move the row to whatever non-ready status we want by abusing
        # the public surface: complete is what actually flips rows
        # off 'ready'. For 'todo' we just leave it (create_task defaults
        # to 'todo' actually — see kanban_db.create_task).
        if status == "todo":
            conn.execute(
                "UPDATE tasks SET status='todo' WHERE id=?", (tid,)
            )
        elif status == "blocked":
            conn.execute(
                "UPDATE tasks SET status='blocked' WHERE id=?", (tid,)
            )
        elif status == "done":
            kb.complete_task(conn, tid, result="seed")
    return tid


def _status(conn, tid):
    row = conn.execute(
        "SELECT status FROM tasks WHERE id=?", (tid,)
    ).fetchone()
    assert row is not None, f"task {tid} disappeared"
    return row["status"]


def _events_of_kind(conn, tid, kind):
    return [
        ev["kind"] for ev in
        conn.execute(
            "SELECT kind FROM task_events WHERE task_id=? AND kind=?",
            (tid, kind),
        ).fetchall()
    ]


# ---------------------------------------------------------------------------
# cascade_close_targets: direct helper tests
# ---------------------------------------------------------------------------


def test_cascade_close_targets_noop_for_already_done(kanban_home):
    """An already-terminal target is a successful no-op so the cascade
    is safe to re-run."""
    conn = kb.connect()
    try:
        target = _create(conn, "stale-target", status="done")
        worker = _create(conn, "close-worker", status="ready")
        closed, failed = kb.cascade_close_targets(
            conn,
            [target],
            actor="devops",
            reason="retro-fix verify",
            on_behalf_of=worker,
        )
        assert closed == [target]
        assert failed == {}
        # No new cascade event for an already-done target (no
        # transition actually happened).
        assert _events_of_kind(conn, target, "cascade_close_target") == []
    finally:
        conn.close()


def test_cascade_close_targets_promotes_todo_then_completes(kanban_home):
    """A 'todo' target is force-promoted to ready then completed."""
    conn = kb.connect()
    try:
        target = _create(conn, "stale-todo", status="todo")
        worker = _create(conn, "close-worker", status="ready")
        closed, failed = kb.cascade_close_targets(
            conn,
            [target],
            actor="devops",
            reason="retro-fix verify",
            on_behalf_of=worker,
        )
        assert closed == [target]
        assert failed == {}
        assert _status(conn, target) == "done"
        # Both transitions audited: manual promote + cascade close.
        assert "promoted_manual" in _events_of_kind(conn, target, "promoted_manual")
        assert _events_of_kind(conn, target, "cascade_close_target") == [
            "cascade_close_target"
        ]
        # The worker gets the aggregator event for forensics.
        assert _events_of_kind(conn, worker, "cascade_close_targets") == [
            "cascade_close_targets"
        ]
    finally:
        conn.close()


def test_cascade_close_targets_handles_blocked(kanban_home):
    """A 'blocked' target is also force-promoted, not just 'todo'."""
    conn = kb.connect()
    try:
        target = _create(conn, "stale-blocked", status="blocked")
        worker = _create(conn, "close-worker", status="ready")
        closed, failed = kb.cascade_close_targets(
            conn, [target], actor="devops", on_behalf_of=worker,
        )
        assert closed == [target]
        assert failed == {}
        assert _status(conn, target) == "done"
    finally:
        conn.close()


def test_cascade_close_targets_records_unknown_id_in_failed(kanban_home):
    """Missing target ids land in ``failed`` rather than raising."""
    conn = kb.connect()
    try:
        worker = _create(conn, "close-worker", status="ready")
        closed, failed = kb.cascade_close_targets(
            conn,
            ["t_doesnotexist_zzzzzz"],
            actor="devops",
            on_behalf_of=worker,
        )
        assert closed == []
        assert "t_doesnotexist_zzzzzz" in failed
        assert "not found" in failed["t_doesnotexist_zzzzzz"]
    finally:
        conn.close()


def test_cascade_close_targets_dedupes_and_strips(kanban_home):
    """Whitespace and duplicates collapse before the DB sees them."""
    conn = kb.connect()
    try:
        a = _create(conn, "a", status="ready")
        b = _create(conn, "b", status="ready")
        closed, failed = kb.cascade_close_targets(
            conn,
            [a, f"  {a}  ", "", b, "  "],
            actor="devops",
        )
        assert closed == [a, b]
        assert failed == {}
    finally:
        conn.close()


def test_cascade_close_targets_partial_failure_does_not_abort_others(kanban_home):
    """A failure on one target doesn't roll back the others."""
    conn = kb.connect()
    try:
        good = _create(conn, "good", status="todo")
        closed, failed = kb.cascade_close_targets(
            conn,
            ["t_phantom_xx", good],
            actor="devops",
        )
        assert closed == [good]
        assert "t_phantom_xx" in failed
        assert _status(conn, good) == "done"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI: kanban complete --close-target end-to-end
# ---------------------------------------------------------------------------


def test_cli_complete_close_target_closes_stale_and_worker(kanban_home):
    """The retro scenario: a 'close-X' worker must retire X, not just itself."""
    conn = kb.connect()
    try:
        # Set up: stale target in todo, worker in ready.
        stale = _create(conn, "stale-diagnostic", status="todo")
        worker = _create(conn, "close-stale", status="ready")
        # Worker body tells the model to cascade-close.
        args = type(
            "Args",
            (),
            {
                "task_ids": [worker],
                "result": "stale-after-upstream-fix: PR #X merged",
                "summary": "stale-diagnostic retired by retro cascade",
                "metadata": None,
                "close_target": [stale],
                "allow_cascade_failure": False,
            },
        )()
        args.kanban_action = "complete"; rc = kanban_command(args)
        assert rc == 0, "complete should succeed when cascade closes cleanly"
        assert _status(conn, stale) == "done"
        assert _status(conn, worker) == "done"
    finally:
        conn.close()


def test_cli_complete_close_target_refuses_when_target_fails(kanban_home):
    """Without --allow-cascade-failure, a cascade failure aborts the worker."""
    conn = kb.connect()
    try:
        worker = _create(conn, "close-stale", status="ready")
        args = type(
            "Args",
            (),
            {
                "task_ids": [worker],
                "result": None,
                "summary": "should-not-complete",
                "metadata": None,
                "close_target": ["t_phantom_unreachable"],
                "allow_cascade_failure": False,
            },
        )()
        args.kanban_action = "complete"; rc = kanban_command(args)
        assert rc == 1, "complete should refuse on cascade failure"
        # Worker must still be in-flight (not done).
        assert _status(conn, worker) != "done"
    finally:
        conn.close()


def test_cli_complete_close_target_allow_cascade_failure_completes_anyway(kanban_home):
    """With --allow-cascade-failure the worker still completes on partial failure."""
    conn = kb.connect()
    try:
        good = _create(conn, "good-stale", status="todo")
        worker = _create(conn, "close-stale", status="ready")
        args = type(
            "Args",
            (),
            {
                "task_ids": [worker],
                "result": None,
                "summary": "best-effort",
                "metadata": None,
                "close_target": ["t_phantom_xx", good],
                "allow_cascade_failure": True,
            },
        )()
        args.kanban_action = "complete"; rc = kanban_command(args)
        assert rc == 0, "complete should still succeed with allow_cascade_failure"
        assert _status(conn, good) == "done"
        assert _status(conn, worker) == "done"
    finally:
        conn.close()


def test_cli_complete_close_target_rejects_self_target(kanban_home):
    """Worker cannot list itself as a cascade target."""
    conn = kb.connect()
    try:
        worker = _create(conn, "self-closer", status="ready")
        args = type(
            "Args",
            (),
            {
                "task_ids": [worker],
                "result": None,
                "summary": "self",
                "metadata": None,
                "close_target": [worker],
                "allow_cascade_failure": False,
            },
        )()
        args.kanban_action = "complete"; rc = kanban_command(args)
        assert rc == 2, "self-target must be refused with exit 2"
        assert _status(conn, worker) != "done"
    finally:
        conn.close()


def test_cli_complete_without_close_target_is_unchanged(kanban_home):
    """Regression: the new flag must not break the legacy one-shot complete."""
    conn = kb.connect()
    try:
        worker = _create(conn, "vanilla-worker", status="ready")
        args = type(
            "Args",
            (),
            {
                "task_ids": [worker],
                "result": "ok",
                "summary": "vanilla",
                "metadata": None,
                "close_target": None,
                "allow_cascade_failure": False,
            },
        )()
        args.kanban_action = "complete"; rc = kanban_command(args)
        assert rc == 0
        assert _status(conn, worker) == "done"
    finally:
        conn.close()
