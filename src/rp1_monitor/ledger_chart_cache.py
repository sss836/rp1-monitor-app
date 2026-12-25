"""Disposable motion statistics for sealed logs. No decisions or original files live here."""

import hashlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path

from . import __version__, ledger_progress
from .factory_motion_report import TREND_BUCKETS
from .logging_setup import new_incident

MAX_ENTRY = 16 * 1024**2
MAX_TOTAL = 256 * 1024**2
VERSION = 1


def _encode(obj):
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def _failure():
    logging.getLogger("rp1.factory").warning(
        "ledger.chart_cache_fallback", exc_info=True, extra={"incident": new_incident()}
    )


def _trim(directory):
    size = 0
    entries = []
    for path in directory.iterdir():
        if (
            re.fullmatch("[a-f0-9]{64}\\.chart", path.name)
            and not path.is_symlink()
            and path.is_file()
        ):
            stat = path.stat()
            entries.append((stat.st_mtime_ns, path, stat.st_size))
    for _, path, length in sorted(entries, reverse=True):
        size += length
        if size > MAX_TOTAL:
            path.unlink(missing_ok=True)


def verified_chart(store, cid, segment, verified, calculate):
    """Caller already verified raw size, hash and scope in prepare(). Rebuild mutable fields later."""
    if (verified["sha256"], verified["size"]) != (segment["sha256"], segment["bytes"]):
        raise ValueError("日志内容与清单不符")
    if os.getenv("RP1_LEDGER_DISABLE_CHART_CACHE") == "1":
        return calculate(store, segment)
    directory = Path(store.directory) / "ledger-chart-cache"
    with store.lock:
        exists = store.db.execute("SELECT 1 FROM sqlite_master WHERE name='ledger_meta'").fetchone()
        row = (
            exists
            and store.db.execute(
                "SELECT value FROM ledger_meta WHERE key=?", ("site:" + segment["sn"],)
            ).fetchone()
        )
    site = row[0] if row else ""
    scope = [VERSION, __version__, TREND_BUCKETS, site, cid, segment]
    key = hashlib.sha256(_encode(scope)).hexdigest()
    target = directory / (key + ".chart")
    try:
        directory.mkdir(exist_ok=True, mode=0o700)
        if directory.resolve() != directory.absolute() or target.is_symlink():
            raise ValueError("曲线缓存路径异常")
        if target.is_file():
            with target.open("rb") as stream:
                raw = stream.read(MAX_ENTRY + 1)
            fingerprint, _, payload = raw.partition(b"\n")
            if (
                len(raw) > MAX_ENTRY
                or hashlib.sha256(key.encode() + payload).hexdigest().encode() != fingerprint
            ):
                raise ValueError("曲线缓存校验失败")
            result = json.loads(payload)
            if not isinstance(result, dict) or any(
                result.get(k) != segment[k] for k in ("sn", "segment_id", "sha256")
            ):
                raise ValueError("曲线缓存与日志不匹配")
            ledger_progress.count("chart_hits")
            return result
    except (OSError, ValueError, RecursionError):
        _failure()
    ledger_progress.count("chart_rebuilt")
    result = calculate(store, segment)
    try:
        if directory.resolve() != directory.absolute() or target.is_symlink():
            return result
        payload = _encode(result)
        raw = hashlib.sha256(key.encode() + payload).hexdigest().encode() + b"\n" + payload
        if len(raw) <= MAX_ENTRY:
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as fp:
                temp = Path(fp.name)
                try:
                    fp.write(raw)
                    fp.close()
                    os.replace(temp, target)
                finally:
                    temp.unlink(missing_ok=True)
            _trim(directory)
    except (OSError, ValueError, RecursionError):
        _failure()
    return result
