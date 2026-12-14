"""Durable job queue. Each update is committed before it is acknowledged."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .paths import website_folder


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, page_url TEXT NOT NULL, title TEXT NOT NULL,
                folder TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
                url TEXT NOT NULL, page_url TEXT NOT NULL, kind TEXT NOT NULL,
                source TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                path TEXT, bytes INTEGER NOT NULL DEFAULT 0, content_type TEXT,
                error TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE(session_id, url)
            );
            CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(status, created_at);
            CREATE INDEX IF NOT EXISTS jobs_session ON jobs(session_id, created_at);
        """)
        self.db.execute("UPDATE jobs SET status='queued' WHERE status='downloading'")
        self.db.commit()

    def close(self):
        self.db.close()

    def rebase_sessions(self, root: Path):
        """Pending jobs from older versions must also use the flat site layout."""
        rows = self.db.execute("SELECT id, page_url FROM sessions").fetchall()
        with self.db:
            for row in rows:
                self.db.execute("UPDATE sessions SET folder=? WHERE id=?",
                                (str(website_folder(root, row["page_url"])), row["id"]))

    def session(self, session_id: str):
        row = self.db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        return dict(row) if row else None

    def create_session(self, page_url: str, title: str, folder: Path, session_id: str):
        self.db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
                        (session_id, page_url, title, str(folder), now()))
        self.db.commit()
        return self.session(session_id)

    def job(self, job_id: str):
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def begin_upload(self, session_id: str, resource: dict):
        row = self.db.execute("SELECT * FROM jobs WHERE session_id=? AND url=?",
                              (session_id, resource["url"])).fetchone()
        if row:
            if row["status"] in {"queued", "downloading"}:
                return dict(row)
            folder = Path(self.session(session_id)["folder"])
            if row["status"] == "completed" and row["path"] and Path(row["path"]).is_file() and Path(row["path"]).parent == folder:
                return dict(row)
            self.update(row["id"], status="receiving", error=None)
            return self.job(row["id"])
        job_id = uuid4().hex
        self.db.execute("""INSERT INTO jobs
            (id,session_id,url,page_url,kind,source,status,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'receiving',?,?)""", (job_id, session_id, resource["url"],
            resource["page_url"], resource["kind"], resource["source"], now(), now()))
        self.db.commit()
        return self.job(job_id)

    def browser_fallbacks(self, session_id: str):
        return [dict(row) for row in self.db.execute("""SELECT id,url,page_url,kind,source
            FROM jobs WHERE session_id=? AND status='failed'
            AND (error LIKE 'HTTP 401:%' OR error LIKE 'HTTP 403:%')
            ORDER BY updated_at DESC LIMIT 50""", (session_id,))]

    def enqueue(self, session_id: str, resources: list[dict]):
        accepted, duplicates = [], 0
        folder = Path(self.session(session_id)["folder"])
        with self.db:
            for resource in resources:
                previous = self.db.execute("SELECT id,status,path FROM jobs WHERE session_id=? AND url=?",
                                           (session_id, resource["url"])).fetchone()
                if previous and (previous["status"] in {"failed", "skipped"}
                    or previous["status"] == "completed" and (not previous["path"]
                        or not Path(previous["path"]).is_file() or Path(previous["path"]).parent != folder)):
                    self.db.execute("""UPDATE jobs SET status='queued',path=NULL,bytes=0,error=NULL,
                        page_url=?,kind=?,source=?,updated_at=? WHERE id=?""",
                        (resource["page_url"], resource["kind"], resource["source"], now(), previous["id"]))
                    accepted.append(previous["id"])
                    continue
                job_id = uuid4().hex
                cursor = self.db.execute("""INSERT OR IGNORE INTO jobs
                    (id, session_id, url, page_url, kind, source, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (job_id, session_id, resource["url"], resource["page_url"],
                     resource["kind"], resource["source"], now(), now()))
                if cursor.rowcount:
                    accepted.append(job_id)
                else:
                    duplicates += 1
        return accepted, duplicates

    def claim(self):
        row = self.db.execute("""SELECT jobs.*, sessions.folder FROM jobs JOIN sessions
            ON sessions.id=jobs.session_id WHERE jobs.status='queued'
            ORDER BY jobs.created_at LIMIT 1""").fetchone()
        if row is None:
            return None
        self.update(row["id"], status="downloading", attempts=row["attempts"] + 1, error=None)
        return dict(row)

    def update(self, job_id: str, **fields):
        allowed = {"status", "path", "bytes", "content_type", "error", "attempts"}
        if not fields.keys() <= allowed:
            raise ValueError("Unknown job field")
        fields["updated_at"] = now()
        self.db.execute(f"UPDATE jobs SET {', '.join(f'{key}=?' for key in fields)} WHERE id=?",
                        (*fields.values(), job_id))
        self.db.commit()

    def retry(self, session_id: str):
        cursor = self.db.execute("""UPDATE jobs SET status='queued', error=NULL, updated_at=?
            WHERE session_id=? AND status='failed'""", (now(), session_id))
        self.db.commit()
        return cursor.rowcount

    def snapshot(self, session_id: str, limit: int, offset: int):
        session = self.session(session_id)
        if session is None:
            return None
        counts = {status: 0 for status in ("queued", "downloading", "receiving", "completed", "failed", "skipped")}
        for row in self.db.execute("SELECT status, COUNT(*) AS n FROM jobs WHERE session_id=? GROUP BY status", (session_id,)):
            counts[row["status"]] = row["n"]
        rows = self.db.execute("""SELECT * FROM jobs WHERE session_id=?
            ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?""", (session_id, limit, offset))
        total_bytes = self.db.execute("SELECT COALESCE(SUM(bytes), 0) FROM jobs WHERE session_id=? AND status='completed'", (session_id,)).fetchone()[0]
        return {"session": session, "counts": counts, "total": sum(counts.values()),
                "total_bytes": total_bytes, "jobs": [dict(row) for row in rows],
                "limit": limit, "offset": offset}

    def manifest(self, session_id: str) -> str:
        return json.dumps(self.snapshot(session_id, 1_000_000, 0), indent=2, ensure_ascii=False)
