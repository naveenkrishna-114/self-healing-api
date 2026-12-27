"""
Isolated SQLite storage for Workflow Builder definitions and execution history.

Stores data in its own database file (default ``workflow_builder/data/workflows.db``)
so existing project files and schemas are never touched.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "workflows.db"


def _iso_now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="milliseconds")


class WorkflowStore:
    """Thread-safe SQLite repository for workflows and execution runs."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS workflows (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    steps_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS executions (
                    execution_id TEXT PRIMARY KEY,
                    workflow_id TEXT,
                    workflow_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    duration_ms REAL,
                    summary_json TEXT NOT NULL,
                    step_results_json TEXT NOT NULL,
                    events_json TEXT NOT NULL
                );
                """
            )
            conn.commit()

    # ── Workflow CRUD ────────────────────────────────────────────────────────

    def create_workflow(
        self, name: str, description: str, steps: list[dict[str, Any]]
    ) -> dict[str, Any]:
        wf_id = f"wf-{uuid.uuid4().hex[:10]}"
        now = _iso_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO workflows (id, name, description, steps_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (wf_id, name, description, json.dumps(steps), now, now),
            )
            conn.commit()
        return {
            "id": wf_id,
            "name": name,
            "description": description,
            "steps": steps,
            "created_at": now,
            "updated_at": now,
        }

    def list_workflows(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, name, description, steps_json, created_at, updated_at "
                "FROM workflows ORDER BY updated_at DESC"
            ).fetchall()
        return [self._row_to_workflow(r) for r in rows]

    def get_workflow(self, wf_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, name, description, steps_json, created_at, updated_at "
                "FROM workflows WHERE id = ?",
                (wf_id,),
            ).fetchone()
        return self._row_to_workflow(row) if row is not None else None

    def update_workflow(
        self, wf_id: str, name: str, description: str, steps: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        now = _iso_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE workflows
                SET name = ?, description = ?, steps_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (name, description, json.dumps(steps), now, wf_id),
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
        return self.get_workflow(wf_id)

    def duplicate_workflow(self, wf_id: str) -> dict[str, Any] | None:
        existing = self.get_workflow(wf_id)
        if existing is None:
            return None
        copy_name = f"{existing['name']} (Copy)"
        return self.create_workflow(copy_name, existing["description"], existing["steps"])

    def delete_workflow(self, wf_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM workflows WHERE id = ?", (wf_id,))
            conn.commit()
            return cur.rowcount > 0

    # ── Execution history ────────────────────────────────────────────────────

    def save_execution(self, execution: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO executions (
                    execution_id, workflow_id, workflow_name, status,
                    started_at, ended_at, duration_ms,
                    summary_json, step_results_json, events_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    execution["execution_id"],
                    execution.get("workflow_id"),
                    execution["workflow_name"],
                    execution["status"],
                    execution["started_at"],
                    execution.get("ended_at"),
                    execution.get("duration_ms"),
                    json.dumps(execution.get("summary") or {}),
                    json.dumps(execution.get("step_results") or []),
                    json.dumps(execution.get("events") or []),
                ),
            )
            conn.commit()

    def list_executions(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT execution_id, workflow_id, workflow_name, status,
                       started_at, ended_at, duration_ms, summary_json
                FROM executions
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        results = []
        for r in rows:
            results.append(
                {
                    "execution_id": r["execution_id"],
                    "workflow_id": r["workflow_id"],
                    "workflow_name": r["workflow_name"],
                    "status": r["status"],
                    "started_at": r["started_at"],
                    "ended_at": r["ended_at"],
                    "duration_ms": r["duration_ms"],
                    "summary": json.loads(r["summary_json"]),
                }
            )
        return results

    def get_execution(self, execution_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT execution_id, workflow_id, workflow_name, status,
                       started_at, ended_at, duration_ms,
                       summary_json, step_results_json, events_json
                FROM executions
                WHERE execution_id = ?
                """,
                (execution_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "execution_id": row["execution_id"],
            "workflow_id": row["workflow_id"],
            "workflow_name": row["workflow_name"],
            "status": row["status"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "duration_ms": row["duration_ms"],
            "summary": json.loads(row["summary_json"]),
            "step_results": json.loads(row["step_results_json"]),
            "events": json.loads(row["events_json"]),
        }

    @staticmethod
    def _row_to_workflow(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "description": row["description"],
            "steps": json.loads(row["steps_json"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
