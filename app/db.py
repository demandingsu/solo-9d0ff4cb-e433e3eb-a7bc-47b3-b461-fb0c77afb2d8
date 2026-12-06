"""SQLite 持久化层：小组、球员、单循环场次、免打决定与审计事件。"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path(
    os.environ.get("APP_DB_PATH", str(Path(__file__).resolve().parent.parent / "data" / "tabletennis.db"))
)

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS players (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    seed INTEGER NOT NULL,
    UNIQUE(group_id, name),
    UNIQUE(group_id, seed)
);

CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    player_a_id INTEGER NOT NULL REFERENCES players(id) ON DELETE RESTRICT,
    player_b_id INTEGER NOT NULL REFERENCES players(id) ON DELETE RESTRICT,
    status TEXT NOT NULL DEFAULT 'unplayed'
        CHECK (status IN ('unplayed','played','skipped','replay')),
    winner_id INTEGER REFERENCES players(id) ON DELETE SET NULL,
    score_a INTEGER,
    score_b INTEGER,
    played_at TEXT,
    skip_reason TEXT,
    skip_registered_at TEXT,
    skip_check_json TEXT,
    skip_revoked_at TEXT,
    replay_reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (player_a_id < player_b_id),
    UNIQUE(group_id, player_a_id, player_b_id)
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER REFERENCES groups(id) ON DELETE CASCADE,
    match_id INTEGER REFERENCES matches(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_matches_group ON matches(group_id);
CREATE INDEX IF NOT EXISTS idx_players_group ON players(group_id);
CREATE INDEX IF NOT EXISTS idx_audit_group ON audit_events(group_id);
"""


def db_path() -> Path:
    return DEFAULT_DB_PATH


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    p = Path(path) if path is not None else DEFAULT_DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(path: Path | str | None = None) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def now_iso() -> str:
    """UTC  ISO-8601 时间戳（秒级 + Z）。"""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def row_to_player(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "group_id": row["group_id"],
        "name": row["name"],
        "seed": row["seed"],
    }


def row_to_match(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "group_id": row["group_id"],
        "player_a_id": row["player_a_id"],
        "player_b_id": row["player_b_id"],
        "status": row["status"],
        "winner_id": row["winner_id"],
        "score_a": row["score_a"],
        "score_b": row["score_b"],
        "played_at": row["played_at"],
        "skip_reason": row["skip_reason"],
        "skip_registered_at": row["skip_registered_at"],
        "skip_check_json": row["skip_check_json"],
        "skip_revoked_at": row["skip_revoked_at"],
        "replay_reason": row["replay_reason"],
        "created_at": row["created_at"],
    }


def add_audit(
    conn: sqlite3.Connection,
    kind: str,
    group_id: int | None = None,
    match_id: int | None = None,
    detail: dict[str, Any] | None = None,
) -> int:
    import json

    cur = conn.execute(
        "INSERT INTO audit_events(group_id, match_id, kind, detail_json, created_at) "
        "VALUES (?,?,?,?,?)",
        (
            group_id,
            match_id,
            kind,
            json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
            now_iso(),
        ),
    )
    return int(cur.lastrowid)
