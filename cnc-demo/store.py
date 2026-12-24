"""Local SQLite store, so counts, cycles and reasons survive a restart or a power cut.

WAL mode with synchronous=NORMAL: a power cut can lose the last second, never the file.
"""
from __future__ import annotations

import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (t REAL NOT NULL, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cycles (
    start REAL, "end" REAL, seconds REAL, ops TEXT, operator TEXT, counted INTEGER, why TEXT);
CREATE TABLE IF NOT EXISTS reasons (t REAL, kind TEXT, reason TEXT, seconds INTEGER, operator TEXT);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY, operator TEXT, login REAL, logout REAL, why TEXT);
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path), isolation_level=None)  # autocommit
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def get(self, key: str, default=None):
        row = self.db.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key: str, value) -> None:
        if value is None:
            self.db.execute("DELETE FROM kv WHERE k = ?", (key,))
        else:
            self.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (key, json.dumps(value)))

    def add_event(self, t: float, text: str) -> None:
        self.db.execute("INSERT INTO events VALUES (?, ?)", (t, text))

    def add_cycle(self, start, end, seconds, ops, operator, counted, why) -> None:
        self.db.execute("INSERT INTO cycles VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (start, end, seconds, json.dumps(ops), operator, int(counted), why))

    def add_reason(self, t, kind, reason, seconds, operator) -> None:
        self.db.execute("INSERT INTO reasons VALUES (?, ?, ?, ?, ?)", (t, kind, reason, seconds, operator))

    def session_open(self, t, operator) -> int:
        return self.db.execute("INSERT INTO sessions (operator, login) VALUES (?, ?)", (operator, t)).lastrowid

    def session_close(self, session_id, t, why) -> None:
        self.db.execute("UPDATE sessions SET logout = ?, why = ? WHERE id = ? AND logout IS NULL", (t, why, session_id))

    def close(self) -> None:
        self.db.close()
