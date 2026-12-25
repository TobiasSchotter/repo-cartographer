from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS repo_maps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_name TEXT NOT NULL,
    repo_url TEXT NOT NULL DEFAULT '',
    file_count INTEGER NOT NULL DEFAULT 0,
    edge_count INTEGER NOT NULL DEFAULT 0,
    total_loc INTEGER NOT NULL DEFAULT 0,
    graph_json TEXT NOT NULL,
    brief_json TEXT NOT NULL DEFAULT '{}',
    model_used TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS map_qa (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES repo_maps(id) ON DELETE CASCADE,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_map_qa_map_id ON map_qa(map_id, id ASC);
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


class MapStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.executescript(SCHEMA_SQL)
            conn.commit()

    def save_map(
        self,
        *,
        graph: dict[str, Any],
        brief: dict[str, Any],
        model_used: str,
    ) -> int:
        metrics = graph.get("metrics") or {}
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                """
                INSERT INTO repo_maps
                    (repo_name, repo_url, file_count, edge_count, total_loc,
                     graph_json, brief_json, model_used, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    graph["repo_name"],
                    graph.get("repo_url", ""),
                    int(metrics.get("file_count", 0)),
                    int(metrics.get("edge_count", 0)),
                    int(metrics.get("total_loc", 0)),
                    json.dumps(graph, ensure_ascii=False),
                    json.dumps(brief, ensure_ascii=False),
                    model_used,
                    _utc_now(),
                ),
            )
            conn.commit()
            assert cur.lastrowid is not None
            return cur.lastrowid

    def list_maps(self, limit: int = 25) -> list[dict[str, Any]]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT id, repo_name, repo_url, file_count, edge_count, total_loc, model_used, created_at
                FROM repo_maps
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_map(self, map_id: int) -> dict[str, Any] | None:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM repo_maps WHERE id = ?", (map_id,)).fetchone()
            if not row:
                return None
            qa_rows = conn.execute(
                "SELECT id, question, answer, total_tokens, created_at FROM map_qa WHERE map_id = ? ORDER BY id ASC",
                (map_id,),
            ).fetchall()
        d = dict(row)
        d["graph"] = json.loads(d.pop("graph_json"))
        d["brief"] = json.loads(d.pop("brief_json") or "{}")
        d["qa"] = [dict(q) for q in qa_rows]
        return d

    def delete_map(self, map_id: int) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("DELETE FROM repo_maps WHERE id = ?", (map_id,))
            conn.commit()
            return cur.rowcount > 0

    def add_qa(self, *, map_id: int, question: str, answer: str, total_tokens: int = 0) -> dict[str, Any]:
        now = _utc_now()
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "INSERT INTO map_qa (map_id, question, answer, total_tokens, created_at) VALUES (?, ?, ?, ?, ?)",
                (map_id, question, answer, int(total_tokens), now),
            )
            conn.commit()
            assert cur.lastrowid is not None
            return {
                "id": cur.lastrowid,
                "question": question,
                "answer": answer,
                "total_tokens": int(total_tokens),
                "created_at": now,
            }
