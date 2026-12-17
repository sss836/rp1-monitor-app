"""Durable incremental copies. Only a verified observer archive is test evidence."""

import base64
import json
import logging
import os
import sqlite3
import time
from contextlib import closing, contextmanager

from .factory_client import FactoryClientError
from .factory_models import FactorySegmentStart
from .factory_store import _sample, _timestamp, is_free_session
from .logging_setup import new_incident

log = logging.getLogger(__name__)
CHANNELS = ("motion", "health", "events")
LEGACY_NOTICE = "仅机器人记录。请在测试后更新采集端和工位后台以启用实时同步"


def cache_warning(exc):
    incident = new_incident()
    log.warning("motion mirror unavailable during original import", exc_info=exc, extra={"incident": incident})
    return f"实时缓存异常，请核对本机存储（诊断编号 {incident}）。"


def identity(info):
    return {key: info[key] for key in (*FactorySegmentStart.model_fields, "started_at")}


def check_match(info, expected):
    if identity(info) != identity(expected):
        raise ValueError("片段编号、样品、来源或测试内容不一致，已停止同步")


def sync_problem(exc):
    incident = new_incident()
    log.warning("motion sync failed", exc_info=exc, extra={"incident": incident})
    return f"电脑同步未完成，将自动重试。可在历史片段补读（诊断编号 {incident}）"


class MotionSync:
    """One cursor per channel, derived from committed rows, never from the GUI."""

    def __init__(self, store):
        self.store = store
        self._retry_after = {}
        self._legacy_segment = None
        self.path = store.directory / "motion-sync.sqlite"

    @contextmanager
    def database(self):
        if self.path.is_symlink():
            raise ValueError("实时同步缓存不能使用符号链接")
        if not self.path.exists():
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
        with closing(sqlite3.connect(self.path, timeout=1)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS streams(
                    id TEXT PRIMARY KEY, identity TEXT NOT NULL, verified_sha256 TEXT);
                CREATE TABLE IF NOT EXISTS points(
                    id TEXT, channel TEXT, seq INTEGER, observed_at TEXT, elapsed REAL, payload BLOB,
                    PRIMARY KEY(id, channel, seq)) WITHOUT ROWID;
            """)
            with db:
                yield db

    def pending(self):
        if not self.path.exists():
            return {}
        with self.database() as db:
            return {key: json.loads(data) for key, data in db.execute(
                "SELECT id,identity FROM streams WHERE verified_sha256 IS NULL")}

    def _check_binding(self, row):
        if is_free_session(row["sn"]) != self.store.free_test:
            raise ValueError("自由测试与正式样品记录必须分开")
        bound = self.store.sn_identity(row["sn"])
        if bound and any(bound[key] != row[key] for key in ("robot_id", "source_kind")):
            raise ValueError("当前样品已绑定另一台机器人或来源")

    def watch(self, row):
        self._check_binding(row)
        self._remember(row)

    def _remember(self, row):
        key = row["segment_id"]
        with self.database() as db:
            db.execute("INSERT OR IGNORE INTO streams(id,identity) VALUES(?,?)",
                       (key, json.dumps(identity(row), ensure_ascii=False)))
            saved = db.execute("SELECT identity FROM streams WHERE id=?", (key,)).fetchone()
            check_match(row, json.loads(saved[0]))

    @staticmethod
    def offsets(db, key):
        return {channel: db.execute(
            "SELECT COALESCE(MAX(seq),0) FROM points WHERE id=? AND channel=?",
            (key, channel)).fetchone()[0] for channel in CHANNELS}

    def copy_page(self, client, row):
        key = row["segment_id"]
        with self.database() as db:
            offsets = self.offsets(db, key)
        # No open transaction during network I/O.
        page = client.live_page(key, offsets)
        info = page["info"]
        check_match(info, row)
        totals = {**info["sample_counts"], "events": info["event_count"]}
        if set(totals) != set(CHANNELS) or any(totals[k] < offsets[k] for k in CHANNELS):
            raise ValueError("采集端序号回退，已保留电脑副本")
        cursor = offsets.copy()
        batch = []
        for channel, sequence, stamp, elapsed, encoded in page["rows"]:
            if (channel not in cursor or type(sequence) is not int or sequence != cursor[channel] + 1
                    or sequence > totals[channel]):
                raise ValueError("记录序号不连续，本批次未写入")
            raw = base64.b64decode(encoded, validate=True)
            if channel == "events":
                _timestamp(stamp)
                if elapsed is not None or not isinstance(json.loads(raw), dict):
                    raise ValueError("事件格式错误")
            else:
                _sample((channel, sequence, stamp, elapsed, raw), info)
            batch.append((key, channel, sequence, stamp, elapsed, raw))
            cursor[channel] = sequence
        if not batch and cursor != totals:
            raise ValueError("采集端缺少已声明的记录")
        if not batch:
            return cursor, totals
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.offsets(db, key) != offsets:
                raise ValueError("另一个窗口已同步，请刷新")
            db.executemany("INSERT INTO points VALUES(?,?,?,?,?,?)", batch)
        return cursor, totals

    def prepare_import(self, row):
        # A broken live cache must not prevent an operator from sealing a
        # verified active segment. Identity mismatches still fail closed.
        self._check_binding(row)
        try:
            self._remember(row)
        except (OSError, sqlite3.Error) as exc:
            return cache_warning(exc)
        return ""

    def finish(self, client, row, *, cache_notice=None):
        # Keep the observer's exact SQLite, metadata, end time and summary. Live
        # points are never substituted for missing or corrupted final evidence.
        if row["state"] == "recording" or not row["ended_at"]:
            raise ValueError("机器人尚未确认记录结束")
        if cache_notice is None:
            cache_notice = self.prepare_import(row)
        result = client.import_segment(row["segment_id"], self.store, expected_info=row)
        if not cache_notice:
            try:
                with self.database() as db:
                    db.execute("UPDATE streams SET verified_sha256=? WHERE id=?", (result["sha256"], row["segment_id"]))
            except (OSError, sqlite3.Error) as exc:
                cache_notice = cache_warning(exc)
        if cache_notice:
            result = dict(result, cache_notice=cache_notice)
        self._retry_after.pop(row["segment_id"], None)
        return result

    def poll(self, client, listing, selected_sn):
        """Resume only explicitly tracked records. A poll never starts or seals."""
        current = listing["active_segment_id"]
        pending = self.pending()
        progress, completed = "", None
        for row in sorted(listing["segments"], key=lambda item: item["started_at"]):
            key = row["segment_id"]
            if row["sn"] != selected_sn:
                continue
            if key in pending:
                check_match(row, pending[key])
            if key == current and row["state"] == "recording":
                if key not in pending:
                    self.watch(row)
                # The collector cannot be upgraded mid-recording. Do not generate
                # a 404 every second for a whole run on a legacy observer/relay.
                if self._legacy_segment == key:
                    progress = LEGACY_NOTICE
                    continue
                try:
                    cursor, totals = self.copy_page(client, row)
                except FactoryClientError as exc:
                    if exc.status_code != 404:
                        raise
                    self._legacy_segment = key
                    progress = LEGACY_NOTICE
                else:
                    state = "已同步" if cursor == totals else "正在补传"
                    progress = (f"电脑{state}   运动 {cursor['motion']}/{totals['motion']}   "
                                f"健康 {cursor['health']}/{totals['health']}   "
                                f"事件 {cursor['events']}/{totals['events']}")
                    if not any(totals.values()):
                        progress = "已连接，等待机器人写入首批数据…"
            elif key in pending and row["ended_at"] and completed is None and not current:
                # Never hold up an active stream for a long historical transfer.
                if time.monotonic() < self._retry_after.get(key, 0):
                    progress = "记录已结束，等待自动补读…"
                    continue
                try:
                    completed = self.finish(client, row)
                except (ValueError, OSError, sqlite3.Error):
                    self._retry_after[key] = time.monotonic() + 15
                    raise
        return progress, completed
