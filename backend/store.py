"""SQLite persistence. Credentials are hashed; model keys never enter this database."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "datamind.sqlite3"
        with self.connection() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL, password_hash TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
                    title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    filename TEXT, original BLOB, sheet TEXT, sheets_json TEXT,
                    table_json TEXT, profile_json TEXT, messages_json TEXT NOT NULL DEFAULT '[]',
                    active_run_id TEXT
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
                    title TEXT NOT NULL, created_at TEXT NOT NULL, result_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS task_owner ON tasks(user_id, updated_at);
                CREATE INDEX IF NOT EXISTS task_runs ON runs(task_id, created_at);
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def create_user(self, name, email, password_hash):
        user = {"id": uuid.uuid4().hex, "name": name, "email": email}
        with self.connection() as db:
            db.execute("INSERT INTO users VALUES(?,?,?,?,?)", (user["id"], email, name, password_hash, now()))
        return user

    def find_user(self, email):
        with self.connection() as db:
            row = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        return dict(row) if row else None

    def session(self, token):
        if not token or len(token) > 200:
            return None
        key = token_hash(token)
        with self.connection() as db:
            row = db.execute("""SELECT users.id, users.name, users.email FROM sessions
                JOIN users ON users.id=sessions.user_id
                WHERE sessions.token_hash=? AND sessions.expires_at>?""", (key, time.time())).fetchone()
        return (dict(row), key) if row else None

    def create_session(self, token, user_id, lifetime):
        with self.connection() as db:
            db.execute("DELETE FROM sessions WHERE expires_at<=?", (time.time(),))
            db.execute("INSERT INTO sessions VALUES(?,?,?)", (token_hash(token), user_id, time.time() + lifetime))

    def end_session(self, token):
        with self.connection() as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))

    def create_task(self, user_id, title):
        task_id, timestamp = uuid.uuid4().hex, now()
        with self.connection() as db:
            count = db.execute("SELECT COUNT(*) FROM tasks WHERE user_id=?", (user_id,)).fetchone()[0]
            if count >= 200:
                raise ValueError("当前账户已达到 200 个任务的上限。")
            db.execute("INSERT INTO tasks(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)",
                       (task_id, user_id, title, timestamp, timestamp))
        return task_id

    def list_tasks(self, user_id):
        with self.connection() as db:
            rows = db.execute("SELECT id,title,updated_at,filename,profile_json FROM tasks WHERE user_id=? ORDER BY updated_at DESC,rowid DESC", (user_id,)).fetchall()
        return [{"id": r["id"], "title": r["title"], "updatedAt": r["updated_at"], "filename": r["filename"],
                 "rowCount": json.loads(r["profile_json"])["rowCount"] if r["profile_json"] else 0} for r in rows]

    def get_task(self, task_id, user_id):
        with self.connection() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=? AND user_id=?", (task_id, user_id)).fetchone()
        return dict(row) if row else None

    def rename(self, task_id, user_id, title):
        with self.connection() as db:
            db.execute("UPDATE tasks SET title=?,updated_at=? WHERE id=? AND user_id=?", (title, now(), task_id, user_id))

    def import_data(self, task_id, user_id, filename, original, parsed, profile):
        # An import starts a fresh task data history; old versions never point at another file.
        with self.connection() as db:
            db.execute("DELETE FROM runs WHERE task_id IN (SELECT id FROM tasks WHERE id=? AND user_id=?)", (task_id, user_id))
            db.execute("""UPDATE tasks SET filename=?,original=?,sheet=?,sheets_json=?,table_json=?,
                profile_json=?,messages_json='[]',active_run_id=NULL,updated_at=? WHERE id=? AND user_id=?""",
                (filename, original, parsed["sheet"], encode(parsed["sheets"]), encode(parsed["table"]),
                 encode(profile), now(), task_id, user_id))

    def add_run(self, task_id, user_id, prompt, result):
        run_id, timestamp = uuid.uuid4().hex, now()
        with self.connection() as db:
            row = db.execute("SELECT messages_json FROM tasks WHERE id=? AND user_id=?", (task_id, user_id)).fetchone()
            if not row:
                raise ValueError("任务不存在。")
            messages = json.loads(row[0])
            messages += [{"role": "user", "content": prompt, "createdAt": timestamp},
                         {"role": "assistant", "content": result["summary"], "createdAt": timestamp}]
            db.execute("INSERT INTO runs VALUES(?,?,?,?,?)", (run_id, task_id, result["title"], timestamp, encode(result)))
            db.execute("UPDATE tasks SET messages_json=?,active_run_id=?,updated_at=? WHERE id=? AND user_id=?",
                       (encode(messages[-100:]), run_id, timestamp, task_id, user_id))
        return run_id

    def get_run(self, task_id, run_id):
        with self.connection() as db:
            row = db.execute("SELECT * FROM runs WHERE id=? AND task_id=?", (run_id, task_id)).fetchone()
        return dict(row) if row else None

    def task_view(self, task, run_id=None):
        dataset = None
        if task["table_json"]:
            table, profile = json.loads(task["table_json"]), json.loads(task["profile_json"])
            dataset = {"filename": task["filename"], "sheet": task["sheet"], "sheets": json.loads(task["sheets_json"]),
                       "columns": table["columns"], "rows": table["rows"][:100], "rowCount": profile["rowCount"],
                       "columnCount": profile["columnCount"], "profile": profile}
        chosen = run_id or task["active_run_id"]
        run = self.get_run(task["id"], chosen) if chosen else None
        result = json.loads(run["result_json"]) if run else None
        if result:
            result["table"]["rowCount"] = len(result["table"]["rows"])
            result["table"]["rows"] = result["table"]["rows"][:100]
        with self.connection() as db:
            records = db.execute("SELECT id,title,created_at,result_json FROM runs WHERE task_id=? ORDER BY rowid DESC", (task["id"],)).fetchall()
        runs = []
        for record in records:
            r = json.loads(record["result_json"])
            runs.append({"id": record["id"], "title": record["title"], "createdAt": record["created_at"],
                         "operation": r["operation"], "steps": r["steps"]})
        return {"id": task["id"], "title": task["title"], "createdAt": task["created_at"], "updatedAt": task["updated_at"],
                "dataset": dataset, "result": result, "messages": json.loads(task["messages_json"]),
                "runs": runs, "activeRunId": chosen}
