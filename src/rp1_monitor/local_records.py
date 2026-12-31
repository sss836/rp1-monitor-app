"""Incremental local factory summaries. Raw evidence and exports remain durable."""

import fcntl
import hashlib
import json
import os
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .factory_result_summary import VERDICTS, _csv_rows, build_result_csv
from .upload_ledger import private_db


def workstation_type(directory):
    path = Path(directory) / "settings.json"
    if not path.exists():
        return "MFG"
    system = json.loads(path.read_text()).get("workstation_type", "MFG")
    if system not in {"MFG", "RD"}:
        raise ValueError("工位类型必须为 MFG 或 RD")
    return system


def initialize_index(store):
    db = store.db
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sn_domain(sn TEXT PRIMARY KEY,
            system TEXT NOT NULL CHECK(system IN ('MFG','RD')), locked INTEGER NOT NULL DEFAULT 0 CHECK(locked IN (0,1)),
            set_at TEXT NOT NULL,set_by TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sn_domain_history(id INTEGER PRIMARY KEY,sn TEXT NOT NULL,
            at TEXT NOT NULL,actor TEXT NOT NULL,previous TEXT,system TEXT NOT NULL,locked INTEGER NOT NULL);
        CREATE TRIGGER IF NOT EXISTS sn_domain_no_update BEFORE UPDATE ON sn_domain_history
            BEGIN SELECT RAISE(ABORT,'immutable domain history'); END;
        CREATE TRIGGER IF NOT EXISTS sn_domain_no_delete BEFORE DELETE ON sn_domain_history
            BEGIN SELECT RAISE(ABORT,'immutable domain history'); END;
        CREATE TABLE IF NOT EXISTS record_dirty(sn TEXT PRIMARY KEY,marked_at TEXT NOT NULL,generation INTEGER NOT NULL);
    """)
    stamp = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
    # The dirty marker is the trigger target. Never install a recursive trigger on it.
    names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    with db:
        for name in names:
            if name in {"sn_domain", "record_dirty"}:
                continue
            quoted = '"' + name.replace('"', '""') + '"'
            if "sn" not in {r[1] for r in db.execute(f"PRAGMA table_info({quoted})")}:
                continue
            for action in ("INSERT", "UPDATE"):
                trig = '"' + f"dirty_{name}_{action}".replace('"', '""') + '"'
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name=?", (f"dirty_{name}_{action}",)
                ).fetchone():
                    continue
                db.execute(f"""CREATE TRIGGER {trig} AFTER {action} ON {quoted} BEGIN
                    INSERT INTO record_dirty VALUES(NEW.sn,{stamp},1)
                    ON CONFLICT(sn) DO UPDATE SET marked_at=excluded.marked_at,generation=generation+1; END""")
                if action == "INSERT":
                    db.execute(
                        f"INSERT OR IGNORE INTO record_dirty SELECT DISTINCT sn,{stamp},1 FROM {quoted}"
                    )
        # Report station ID is global and appears in every CSV.
        for action in ("INSERT", "UPDATE"):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS report_settings_dirty_{action} AFTER {action} ON report_settings
                BEGIN UPDATE record_dirty SET marked_at={stamp},generation=generation+1; END""")


@contextmanager
def domain_guard(store, sn):
    name = hashlib.sha256(sn.encode()).hexdigest()
    folder = store.directory / ".domain-locks"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink():
        raise ValueError("测试性质锁目录不能是符号链接")
    fd = os.open(folder / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("此 SN 的提交或性质修改正在进行，请稍后重试") from None
        yield
    finally:
        os.close(fd)


@dataclass
class RecordSummary:
    sn: str
    model: str
    system: str
    locked: bool
    robot_id: str
    source_kind: str
    first_tested_at: str
    last_tested_at: str
    counts: dict
    failures: list
    edited: bool
    current_csv_sha256: str
    last_export: dict = field(default_factory=dict)
    upload_state: str = "unsubmitted"
    review_state: str = ""
    last_submitted_at: str = ""
    account: str = ""
    upload_system: str = ""
    platform_link: str = ""
    reviewer: str = ""
    review_comment: str = ""
    selected_cases: list = field(default_factory=list)


class LocalRecordIndex:
    def __init__(self, store, ledger):
        self.store, self.ledger = store, ledger
        # V1 used the legacy CSV row IDs and provenance. Its hashes can differ at
        # the same store generation, including while an older workbench is open.
        self.path = store.directory / "local-records-cache-v3.sqlite"
        with private_db(self.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS summaries(sn TEXT PRIMARY KEY,generation INTEGER NOT NULL,payload TEXT NOT NULL)"
            )

    def refresh(self, *, full=False):
        store = self.store
        with private_db(self.path) as db:
            cached = {} if full else dict(db.execute("SELECT sn,generation FROM summaries"))
            with store.lock:
                dirty = list(store.db.execute("SELECT sn,generation FROM record_dirty ORDER BY sn"))
            for sn, generation in dirty:
                if store.canonical_sn(sn) != sn:
                    db.execute("DELETE FROM summaries WHERE sn=?", (sn,))
                    continue
                if cached.get(sn) == generation:
                    continue
                store.sn_domain(sn)
                with store.lock, store.db:
                    store.db.execute("BEGIN IMMEDIATE")
                    rows = _csv_rows(store, sn)
                    digest = hashlib.sha256(build_result_csv(store, sn, rows=rows)).hexdigest()
                    identity = store.sn_identity(sn) or {}
                    times = [r[k] for r in rows for k in ("started_at", "ended_at") if r[k]]
                    result_times = store.db.execute(
                        "SELECT min(created_at),max(created_at) FROM results WHERE sn=?", (sn,)
                    ).fetchone()
                    times.extend(v for v in result_times if v)
                    robot_times = store.db.execute(
                        "SELECT min(observed_at),max(observed_at) FROM robot_result_cache WHERE sn=?", (sn,)
                    ).fetchone()
                    times.extend(value for value in robot_times if value)
                    model_label = store.model_label(sn)
                    head_times = store.db.execute(
                        "SELECT min(observed_at),max(observed_at) FROM interactive_head_records WHERE sn=?", (sn,)
                    ).fetchone()
                    times.extend(value for value in head_times if value)
                    domain = dict(
                        store.db.execute("SELECT * FROM sn_domain WHERE sn=?", (sn,)).fetchone()
                    )
                    generation = store.db.execute(
                        "SELECT generation FROM record_dirty WHERE sn=?", (sn,)
                    ).fetchone()[0]
                projects = [r for r in rows if r["level"] == "项目"]
                counts = Counter(r["verdict"] for r in projects)
                result = RecordSummary(
                    sn,
                    model_label,
                    domain["system"],
                    bool(domain["locked"]),
                    identity.get("robot_id", ""),
                    "simulated" if any(r["source_kind"] == "simulated" for r in rows) else identity.get("source_kind", ""),
                    min(times, default=""),
                    max(times, default=""),
                    {k: counts[k] for k in sorted(VERDICTS)},
                    [r["case_code"] for r in projects if r["verdict"] == "不通过"],
                    any(r["edited"] for r in rows),
                    digest,
                )
                db.execute(
                    """INSERT INTO summaries VALUES(?,?,?) ON CONFLICT(sn) DO UPDATE
                    SET generation=excluded.generation,payload=excluded.payload WHERE summaries.generation<=excluded.generation""",
                    (sn, generation, json.dumps(asdict(result), ensure_ascii=False)),
                )

    def list(self, filters=None):
        filters = filters or {}
        uploads, exports = self.ledger.latest()
        with private_db(self.path) as db:
            values = [
                RecordSummary(**json.loads(r[0]))
                for r in db.execute("SELECT payload FROM summaries ORDER BY sn")
            ]
        results = []
        for s in values:
            s.last_export = exports.get(s.sn, {})
            row = uploads.get(s.sn)
            if row:
                s.selected_cases = json.loads(row["selected_cases"]) if row.get("selected_cases") else []
                s.upload_state = row["status"]
                s.review_state = row.get("review_state") or (
                    row["status"]
                    if row["status"] in {"approved", "rejected", "pending_review"}
                    else ""
                )
                s.reviewer, s.review_comment = row["reviewer"] or "", row["review_comment"] or ""
                s.last_submitted_at = row["submitted_at"]
                s.account, s.upload_system = row["account_name"], row["system"]
                if row["archive_id"]:
                    suffix = (
                        "/archives/"
                        if row["system"] == "MFG"
                        else "/?view=factory&kind=whole&domain=FACTORY&factory_archive="
                    )
                    s.platform_link = row["platform_url"] + suffix + row["archive_id"]
                if s.current_csv_sha256 != (row.get("original_csv_sha256") or row["csv_sha256"]):
                    s.upload_state = "changed"
            if any(
                filters.get(k) and getattr(s, k) != filters[k]
                for k in ("model", "system", "upload_state", "review_state")
            ):
                continue
            if filters.get("sn", "").casefold() not in s.sn.casefold():
                continue
            if filters.get("from") and s.last_tested_at[:10] < filters["from"]:
                continue
            if filters.get("to") and s.last_tested_at[:10] > filters["to"]:
                continue
            if filters.get("attention") and s.upload_state not in {
                "unsubmitted",
                "changed",
                "rejected",
                "failed",
            }:
                continue
            results.append(s)
        return results
