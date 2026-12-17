"""Job list in SQLite. Each job is a row with a JSON body."""

from __future__ import annotations

import contextlib
import fcntl
import json
import secrets
import sqlite3
import time
from pathlib import Path

from ivg.paths import IvgError, db_path, lock_dir

# needs_confirmation: waits for `ivg confirm` (price over 3 zł, or another line offered)
# queued:     approved, waits for a free slot
# submitting: the paid request is being sent
# running:    accepted by the provider, being checked
# done / failed / dropped / unknown (provider can't confirm the order: never resent)
ACTIVE = ("queued", "submitting", "running")
ATTENTION = ("needs_confirmation", "unknown")
FINAL = ("done", "failed", "dropped", "unknown")

_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def new_id(prefix: str) -> str:
    return prefix + "-" + "".join(secrets.choice(_ALPHABET) for _ in range(6))


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=30, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            batch TEXT,
            kind TEXT NOT NULL,
            state TEXT NOT NULL,
            created REAL NOT NULL,
            updated REAL NOT NULL,
            body TEXT NOT NULL
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state)")
    conn.execute("CREATE INDEX IF NOT EXISTS jobs_batch ON jobs(batch)")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS batches (
            id TEXT PRIMARY KEY,
            created REAL NOT NULL,
            body TEXT NOT NULL
        )"""
    )
    return conn


def _row(row) -> dict:
    job = json.loads(row[6])
    job.update({"id": row[0], "batch": row[1], "kind": row[2], "state": row[3], "created": row[4], "updated": row[5]})
    return job


def insert(job: dict) -> dict:
    now = time.time()
    job.setdefault("created", now)
    job["updated"] = now
    body = {k: v for k, v in job.items() if k not in ("id", "batch", "kind", "state", "created", "updated")}
    with contextlib.closing(connect()) as conn:
        conn.execute(
            "INSERT INTO jobs (id, batch, kind, state, created, updated, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (job["id"], job.get("batch"), job["kind"], job["state"], job["created"], job["updated"], json.dumps(body, ensure_ascii=False)),
        )
    return job


def save(job: dict) -> dict:
    job["updated"] = time.time()
    body = {k: v for k, v in job.items() if k not in ("id", "batch", "kind", "state", "created", "updated")}
    with contextlib.closing(connect()) as conn:
        conn.execute(
            "UPDATE jobs SET state=?, updated=?, body=?, batch=? WHERE id=?",
            (job["state"], job["updated"], json.dumps(body, ensure_ascii=False), job.get("batch"), job["id"]),
        )
    return job


def claim(job_id: str, from_state: str, to_state: str) -> bool:
    """Atomically move a job between states; False if someone else did."""
    with contextlib.closing(connect()) as conn:
        cur = conn.execute(
            "UPDATE jobs SET state=?, updated=? WHERE id=? AND state=?",
            (to_state, time.time(), job_id, from_state),
        )
        return cur.rowcount == 1


def get(job_id: str) -> dict:
    with contextlib.closing(connect()) as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        raise IvgError(f"No job {job_id}.", code="not_found")
    return _row(row)


def find(states=None, batch=None, kind=None, limit=50, since=None) -> list[dict]:
    sql, args = "SELECT * FROM jobs WHERE 1=1", []
    if states:
        sql += f" AND state IN ({','.join('?' * len(states))})"
        args += list(states)
    if batch:
        sql += " AND batch=?"
        args.append(batch)
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    if since:
        sql += " AND created>=?"
        args.append(since)
    sql += " ORDER BY created DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with contextlib.closing(connect()) as conn:
        return [_row(r) for r in conn.execute(sql, args).fetchall()]


def count(states, kind=None, provider=None) -> int:
    jobs = find(states=states, kind=kind, limit=0)
    if provider:
        jobs = [j for j in jobs if (j.get("route") or {}).get("provider") == provider]
    return len(jobs)


def insert_batch(batch: dict) -> None:
    with contextlib.closing(connect()) as conn:
        conn.execute(
            "INSERT INTO batches (id, created, body) VALUES (?, ?, ?)",
            (batch["id"], time.time(), json.dumps(batch, ensure_ascii=False)),
        )


def get_batch(batch_id: str) -> dict:
    with contextlib.closing(connect()) as conn:
        row = conn.execute("SELECT body FROM batches WHERE id=?", (batch_id,)).fetchone()
    if not row:
        raise IvgError(f"No batch {batch_id}.", code="not_found")
    return json.loads(row[0])


def save_batch(batch: dict) -> None:
    with contextlib.closing(connect()) as conn:
        conn.execute("UPDATE batches SET body=? WHERE id=?", (json.dumps(batch, ensure_ascii=False), batch["id"]))


@contextlib.contextmanager
def job_lock(job_id: str, wait: bool = False):
    """Exclusive per-job lock across processes. Yields False if busy (wait=False)."""
    path: Path = lock_dir() / f"{job_id}.lock"
    handle = path.open("a")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        handle.close()


@contextlib.contextmanager
def global_lock(name: str):
    path = lock_dir() / f"{name}.lock"
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
