"""Durable local submission history; each status transition is retained."""

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from .factory_traceability import now

RECEIPT_STATES = {"PENDING": "pending_review", "APPROVED": "approved", "REJECTED": "rejected",
                  "SUPERSEDED": "superseded"}


def review_text(value, separator):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return separator.join(part for part in value if isinstance(part, str) and part)
    return ""


@contextmanager
def private_db(path):
    path = Path(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    os.close(fd)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        with db:
            yield db
    finally:
        db.close()


class UploadLedger:
    def __init__(self, directory):
        self.path = Path(directory) / "upload-ledger.sqlite"
        with private_db(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT sql FROM sqlite_master WHERE name='upload_ledger'").fetchone()
            migrate = prior and "evidence_ready" not in prior[0]
            if migrate:
                db.execute("ALTER TABLE upload_ledger RENAME TO upload_ledger_u2")
            db.execute("""CREATE TABLE IF NOT EXISTS upload_ledger(
                  id INTEGER PRIMARY KEY, sn TEXT NOT NULL, system TEXT NOT NULL CHECK(system IN ('MFG','RD')),
                  platform_url TEXT NOT NULL, account_id TEXT NOT NULL, account_name TEXT NOT NULL,
                  source_id TEXT NOT NULL, csv_sha256 TEXT NOT NULL, trace_sha256 TEXT, evidence_sha256 TEXT,
                  task_key TEXT UNIQUE NOT NULL, archive_id TEXT,
                  status TEXT NOT NULL CHECK(status IN ('queued','uploading','pending_review','approved','rejected','failed','superseded','evidence_uploading','evidence_ready')),
                  review_revision INTEGER, reviewer TEXT, review_comment TEXT,
                  submitted_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_error TEXT, review_state TEXT)""")
            columns = {r["name"] for r in db.execute("PRAGMA table_info(upload_ledger)")}
            for name in ("selected_cases", "original_csv_sha256", "report_uploader"):
                if name not in columns:
                    db.execute(f"ALTER TABLE upload_ledger ADD COLUMN {name} TEXT")
            if migrate:
                columns = ",".join(r["name"] for r in db.execute("PRAGMA table_info(upload_ledger_u2)"))
                db.execute(f"INSERT INTO upload_ledger ({columns}) SELECT {columns} FROM upload_ledger_u2")
                db.execute("UPDATE upload_ledger SET review_state=status WHERE status IN ('pending_review','approved','rejected')")
            db.execute("""CREATE TABLE IF NOT EXISTS evidence_trace_versions(
                task_key TEXT PRIMARY KEY, software_version TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS evidence_tasks(
                id INTEGER PRIMARY KEY,task_key TEXT NOT NULL,bundle_sha256 TEXT NOT NULL,bundle_bytes INTEGER NOT NULL,
                manifest_sha256 TEXT NOT NULL,path TEXT NOT NULL,status TEXT NOT NULL,
                UNIQUE(task_key,bundle_sha256))""")
            db.executescript("""
                CREATE INDEX IF NOT EXISTS upload_ledger_v2_sn ON upload_ledger(sn,id DESC);
                CREATE TABLE IF NOT EXISTS upload_ledger_events(id INTEGER PRIMARY KEY,
                  ledger_id INTEGER NOT NULL, at TEXT NOT NULL, from_status TEXT, to_status TEXT NOT NULL, detail TEXT);
                CREATE TABLE IF NOT EXISTS local_exports(id INTEGER PRIMARY KEY,sn TEXT NOT NULL,
                    at TEXT NOT NULL, sha256 TEXT NOT NULL, path TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS local_exports_sn ON local_exports(sn,id DESC);
                CREATE TRIGGER IF NOT EXISTS ledger_v2_no_delete BEFORE DELETE ON upload_ledger
                    BEGIN SELECT RAISE(ABORT,'retain submission history'); END;
                CREATE TRIGGER IF NOT EXISTS ledger_event_no_update BEFORE UPDATE ON upload_ledger_events
                    BEGIN SELECT RAISE(ABORT,'immutable ledger events'); END;
                CREATE TRIGGER IF NOT EXISTS ledger_event_no_delete BEFORE DELETE ON upload_ledger_events
                    BEGIN SELECT RAISE(ABORT,'immutable ledger events'); END;
            """)

    def enqueue(self, sn, system, url, user, meta, task_key, trace_sha256=None):
        from .factory_bridge import report_uploader_from_reason

        with private_db(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT id FROM upload_ledger WHERE task_key=?", (task_key,)).fetchone():
                return
            at = now()
            previous = db.execute(
                "SELECT * FROM upload_ledger WHERE sn=? AND status!='superseded'", (sn,)
            ).fetchall()
            cases = meta.get("selected_cases")
            for row in previous:
                if cases:
                    prior = json.loads(row["selected_cases"]) if row["selected_cases"] else None
                    # A partial receipt cannot replace other already archived cases.
                    # Prevent an older overlapping pending task later restoring stale rows.
                    if row["archive_id"]:
                        if not prior or not set(prior).issubset(cases):
                            continue
                    elif prior and set(prior).isdisjoint(cases):
                        continue
                self._transition(db, row, "superseded", detail=task_key)
                db.execute("UPDATE evidence_tasks SET status='superseded' WHERE task_key=?", (row["task_key"],))
            ledger_id = db.execute(
                """INSERT INTO upload_ledger(sn,system,platform_url,account_id,account_name,
                source_id,csv_sha256,trace_sha256,task_key,status,submitted_at,updated_at,selected_cases,original_csv_sha256,report_uploader)
                VALUES(?,?,?,?,?,?,?,?,?,'queued',?,?,?,?,?)""",
                (
                    sn,
                    system,
                    url,
                    str(user["id"]),
                    user.get("name") or user.get("display_name") or user.get("username") or "",
                    meta["source_id"],
                    meta["sha256"],
                    trace_sha256,
                    task_key,
                    at,
                    at,
                    json.dumps(cases) if cases else None,
                    meta.get("original_csv_sha256"),
                    report_uploader_from_reason(meta.get("reason")),
                ),
            ).lastrowid
            frozen = meta.get("frozen_evidence")
            if frozen:
                sha = frozen["bundle_sha256"]
                path = self.path.parent / "evidence-bundles" / f"{hashlib.sha256(sn.encode()).hexdigest()}-{sha}.tar"
                db.execute("""INSERT INTO evidence_tasks(task_key,bundle_sha256,bundle_bytes,manifest_sha256,path,status)
                    VALUES(?,?,?,?,?,'uploading')""", (task_key, sha, frozen["bundle_bytes"], frozen["manifest_sha256"], str(path)))
            db.execute(
                """INSERT INTO upload_ledger_events(ledger_id,at,to_status,detail) VALUES(?,?,'queued',?)""",
                (
                    ledger_id,
                    at,
                    json.dumps(
                        {k: meta[k] for k in ("verified", "completed", "reason", "selected_cases", "original_csv_sha256") if k in meta},
                        ensure_ascii=False,
                    ),
                ),
            )

    def mark_superseded_outbox(self, box, sn):
        """Reconcile after a crash or after a newer choice replaced a queued task."""
        with private_db(self.path) as db, box.db:
            box.db.executemany("""UPDATE tasks SET status='superseded' WHERE task_key=?
                                  AND status IN ('pending','blocked')""",
                               db.execute("SELECT task_key FROM upload_ledger WHERE sn=? AND status='superseded'", (sn,)))

    @staticmethod
    def _transition(db, row, status, detail=None, **fields):
        at = now()
        edits = {**fields, "status": status, "updated_at": at}
        db.execute(
            "UPDATE upload_ledger SET " + ",".join(k + "=?" for k in edits) + " WHERE id=?",
            (*edits.values(), row["id"]),
        )
        db.execute(
            """INSERT INTO upload_ledger_events(ledger_id,at,from_status,to_status,detail)
                      VALUES(?,?,?,?,?)""",
            (row["id"], at, row["status"], status, detail),
        )

    def update(self, key, status, *, receipt=None, last_error=None):
        with private_db(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM upload_ledger WHERE task_key=?", (key,)).fetchone()
            if row is None:
                raise ValueError("上传台账记录不存在")
            if row["status"] == "superseded":
                raise ValueError("该提交已被新的核实记录取代")
            fields = {"last_error": last_error}
            if receipt:
                review = receipt.get("review") or {}
                reviewers = review_text(review.get("approvers"), "、")
                comments = review_text(review.get("comments"), "；")
                fields.update(
                    archive_id=str(UUID(receipt["id"])),
                    review_revision=receipt["revision"],
                    reviewer=reviewers or review.get("reviewer") or review.get("reviewer_name"),
                    review_comment=comments or review.get("comment") or review.get("reason"),
                )
            if status in RECEIPT_STATES.values():
                fields["review_state"] = status
                if status == "superseded":
                    db.execute("UPDATE evidence_tasks SET status='superseded' WHERE task_key=?", (key,))
                elif row["status"] in {"evidence_uploading", "evidence_ready"}:
                    status = row["status"]
                    fields["last_error"] = row["last_error"]
            if row["status"] != status or any(row[k] != v for k, v in fields.items()):
                self._transition(db, row, status, last_error, **fields)

    def evidence_status(self, task_key, status, error=None):
        if status not in {"evidence_uploading", "evidence_ready"}:
            raise ValueError("证据任务状态无效")
        with private_db(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM upload_ledger WHERE task_key=?", (task_key,)).fetchone()
            if row and row["status"] != "superseded":
                self._transition(db, row, status, detail=error, last_error=error)

    def set_evidence(self, task_key, digest):
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("证据包摘要无效")
        with private_db(self.path) as db:
            updated = db.execute(
                "UPDATE upload_ledger SET evidence_sha256=?,updated_at=? WHERE task_key=?",
                (digest, now(), task_key),
            )
            if not updated.rowcount:
                raise ValueError("上传台账记录不存在")

    def refresh_reviews(self, client, *, backfill=False):
        if client is None or not client.session()["authenticated"]:
            return 0
        user = client.session()["user"]
        with private_db(self.path) as db:
            pending = db.execute(
                """SELECT * FROM upload_ledger WHERE (status='pending_review' OR (status IN ('evidence_uploading','evidence_ready') AND review_state='pending_review')
                OR (? AND COALESCE(reviewer,'')='' AND
                (status IN ('approved','rejected') OR (status IN ('evidence_uploading','evidence_ready') AND review_state IN ('approved','rejected')))))
                AND archive_id IS NOT NULL AND system=? AND platform_url=?""",
                (backfill, user.get("system", "RD"), client.base_url),
            ).fetchall()
        changed = 0
        for row in pending:
            if not client.session()["authenticated"]:
                break
            detail = client.call(
                "GET", "/api/v1/factory/robot-result-archives/" + str(UUID(row["archive_id"]))
            )
            if (
                detail.get("id") != row["archive_id"]
                or detail.get("status") not in RECEIPT_STATES
                or detail.get("sha256") != row["csv_sha256"]
                or type(detail.get("revision")) is not int
                or detail["revision"] < (row["review_revision"] or 1)
            ):
                raise ValueError("审核回执与台账记录不一致")
            self.update(row["task_key"], RECEIPT_STATES[detail["status"]], receipt=detail)
            changed += 1
        return changed

    def record_export(self, sn, path, digest):
        with private_db(self.path) as db:
            db.execute(
                "INSERT INTO local_exports(sn,at,sha256,path) VALUES(?,?,?,?)",
                (sn, now(), digest, str(path)),
            )

    def latest(self):
        with private_db(self.path) as db:
            return (
                {
                    r["sn"]: dict(r)
                    for r in db.execute("""SELECT * FROM upload_ledger WHERE id IN
                    (SELECT max(id) FROM upload_ledger GROUP BY sn)""")
                },
                {
                    r["sn"]: dict(r)
                    for r in db.execute("""SELECT * FROM local_exports WHERE id IN
                    (SELECT max(id) FROM local_exports GROUP BY sn)""")
                },
            )
