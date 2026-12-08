"""SQLite persistence: conversation memory, turn log, dashboard settings."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_device ON messages(device_id, id);

CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    status TEXT NOT NULL,
    transcript TEXT,
    reply TEXT,
    stt_model TEXT,
    llm_model TEXT,
    tts_provider TEXT,
    timings TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS turns_created ON turns(created_at);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, args)

    # ------------------------------------------------------------ memory
    def history(self, device_id: str, idle_minutes: int, max_turns: int) -> list[dict]:
        """Recent messages of the current session (session = no gap > idle_minutes)."""
        rows = self._exec(
            "SELECT role, content, created_at FROM messages WHERE device_id=? ORDER BY id DESC LIMIT ?",
            (device_id, max_turns * 2),
        ).fetchall()
        session: list[sqlite3.Row] = []
        last = time.time()
        for row in rows:  # newest first
            if last - row["created_at"] > idle_minutes * 60:
                break
            session.append(row)
            last = row["created_at"]
        session.reverse()
        # The API needs the conversation to start with a user turn.
        while session and session[0]["role"] != "user":
            session.pop(0)
        return [{"role": r["role"], "content": r["content"]} for r in session]

    def add_exchange(self, device_id: str, user: str, assistant: str) -> None:
        now = time.time()
        with self._lock:
            self._db.executemany(
                "INSERT INTO messages(device_id, role, content, created_at) VALUES (?,?,?,?)",
                [(device_id, "user", user, now), (device_id, "assistant", assistant, now)],
            )

    def reset(self, device_id: str) -> None:
        self._exec("DELETE FROM messages WHERE device_id=?", (device_id,))

    # ------------------------------------------------------------ turns
    def save_turn(self, turn: dict) -> None:
        self._exec(
            "INSERT OR REPLACE INTO turns(id, device_id, created_at, status, transcript, reply, stt_model, llm_model,"
            " tts_provider, timings, error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                turn["id"], turn["device_id"], turn["created_at"], turn["status"], turn.get("transcript"),
                turn.get("reply"), turn.get("stt_model"), turn.get("llm_model"), turn.get("tts_provider"),
                json.dumps(turn.get("timings") or {}), turn.get("error"),
            ),
        )

    def get_turn(self, turn_id: str) -> dict | None:
        row = self._exec("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
        return self._turn(row) if row else None

    def list_turns(self, limit: int = 50) -> list[dict]:
        rows = self._exec("SELECT * FROM turns ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._turn(r) for r in rows]

    @staticmethod
    def _turn(row: sqlite3.Row) -> dict:
        d = dict(row)
        d["timings"] = json.loads(d["timings"] or "{}")
        return d

    # ------------------------------------------------------------ settings
    def get_settings(self) -> dict:
        return {r["key"]: json.loads(r["value"]) for r in self._exec("SELECT key, value FROM settings").fetchall()}

    def put_settings(self, values: dict) -> None:
        with self._lock:
            for key, value in values.items():
                if value is None:
                    self._db.execute("DELETE FROM settings WHERE key=?", (key,))
                else:
                    self._db.execute(
                        "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, json.dumps(value)),
                    )
