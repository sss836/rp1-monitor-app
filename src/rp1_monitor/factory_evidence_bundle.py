"""Reproducible USTAR archive of one local result revision."""

import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing, contextmanager
from copy import copy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import RLock
from uuid import UUID

from . import factory_result_summary as summary
from . import factory_traceability
from .factory_basic_checks import BASIC_CHECKS
from .factory_motion_report import motion_report
from .factory_store import ANGLE_CALIBRATION_SOURCE, ZERO_REFERENCE_SOURCE, _json, _sync_directory
from .factory_test_catalog import MOTION_CASE_CODES
from .factory_test_report import export_test_report

RESERVE = 512 * 1024**2


@dataclass(frozen=True)
class BundleInfo:
    path: Path
    bundle_sha256: str
    bundle_bytes: int
    manifest_sha256: str


@contextmanager
def regular(path):
    path = Path(path)
    if any(p.is_symlink() for p in path.parents):
        raise ValueError("证据目录不能包含符号链接")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("证据必须为普通文件")
        yield stream


def digest(stream):
    sha = hashlib.sha256()
    for data in iter(lambda: stream.read(1024**2), b""):
        sha.update(data)
    return sha.hexdigest()


@dataclass(frozen=True)
class Entry:
    name: str
    kind: str
    source: str
    data: bytes | Path
    size: int
    sha: str

    def describe(self):
        return {"path": self.name, "kind": self.kind, "source_kind": self.source,
                "bytes": self.size, "sha256": self.sha}

    @classmethod
    def memory(cls, name, kind, source, data, expected=None):
        sha = hashlib.sha256(data).hexdigest()
        if expected and sha != expected:
            raise ValueError("证据 SHA256 与本机记录不符")
        return cls(name, kind, source, data, len(data), sha)

    def write(self, archive):
        head = tarfile.TarInfo(self.name)
        head.size, head.mode = self.size, 0o644
        if isinstance(self.data, bytes):
            archive.addfile(head, io.BytesIO(self.data))
            return
        with regular(self.data) as stream:
            sha = hashlib.sha256()
            class Reader:
                def read(self, size):
                    data = stream.read(size)
                    sha.update(data)
                    return data
            archive.addfile(head, Reader())
            if stream.read(1) or sha.hexdigest() != self.sha:
                raise ValueError("归档期间证据字节发生变化")


def _source(value):
    return "simulated" if value == "simulated" else "real"


def _details(store, sn, source, include_sqlite, selected_cases, trace, motion_files):
    def includes(case):
        return selected_cases is None or case in selected_cases

    # Older firmware checks cite the same original receipt as parameter checks.
    # Carry a shared receipt only when the chosen project's own audit references it.
    motor_refs = set()
    if selected_cases is not None and "SYS-003" in selected_cases:
        firmware = [r for r in trace["rows"] if r["case_code"] == "SYS-003"]
        firmware.extend(h["snapshot"] for h in trace["source_history"] if h["row_key"] == "SYS-003")
        for row in firmware:
            motor_refs.update(row.get("evidence", "").splitlines())
    entries = []
    sql = store.db.execute
    board_rows = sql("""SELECT *, count(*) OVER (PARTITION BY report_id) AS report_count
                        FROM board_evidence WHERE sn=?""", (sn,)) if includes("SYS-001") else ()
    for row in board_rows:
        data = row["payload"].encode()
        src = _source(json.loads(data)["source_kind"])
        name = f"{UUID(row['report_id'])}.json"
        # One board run can produce different original reports under the same UUID.
        # Keep the existing path for unambiguous reports and their frozen retries.
        if row["report_count"] > 1:
            plugin = row["plugin_id"]
            if plugin not in BASIC_CHECKS:
                raise ValueError("未知的板卡检查项目")
            name = f"{plugin}/{name}"
        entries.append(Entry.memory(f"board/{name}", "board_report", src, data, row["sha256"]))
    for row in sql("SELECT * FROM calibration_checks WHERE sn=?", (sn,)) if includes("SYS-006") else ():
        data = row["payload"].encode()
        record = json.loads(data)
        hashed = data
        if record.get("source_kind") in {ANGLE_CALIBRATION_SOURCE, ZERO_REFERENCE_SOURCE}:
            hashed = _json({k: v for k, v in record.items() if k != "saved_at"}).encode()
        if hashlib.sha256(hashed).hexdigest() != row["sha256"]:
            raise ValueError("标定证据 SHA256 不符")
        entries.append(Entry.memory(f"calibration/{UUID(row['run_id'])}-{row['sequence']}.json",
                                    "calibration_check", _source(record.get("source_kind")), data))
    for row in sql("""SELECT h.*,d.sha256 FROM dexhand_checks h
                      LEFT JOIN dexhand_capture_hashes d ON d.capture_id=h.id WHERE h.sn=?""", (sn,)) if includes("SYS-013") else ():
        if not row["sha256"]:
            raise ValueError("灵巧手捕获摘要缺失")
        entries.append(Entry.memory(f"dexhand/{UUID(row['id'])}.json", "dexhand_capture",
                                    _source(row["source_kind"]), row["capture"].encode(), row["sha256"]))
    observations = {o["attachment_id"]: o for o in store.soc_observations(sn)} if includes("SYS-008") else {}
    for row in sql("SELECT * FROM attachments WHERE sn=?", (sn,)):
        if (selected_cases is not None and row["attachment_id"] not in observations
                and (row["item"] != 1 or not (includes("SYS-003") or includes("SYS-004")))):
            continue
        item = json.loads(row["payload"])
        uid = str(UUID(row["attachment_id"]))
        if item["sn"] != sn or item["attachment_id"] != uid:
            raise ValueError("附件归属不符")
        if obs := observations.pop(uid, None):
            if obs["screenshot"]["sha256"] != item["sha256"]:
                raise ValueError("SOC 截图摘要不符")
            name, kind, src = f"soc/{UUID(obs['observation_id'])}.png", "soc_screenshot", _source(obs["source_kind"])
        elif row["item"] == 1 and (summary._MOTOR_NAME.fullmatch(item["name"]) or summary._MOTOR_FIRMWARE_NAME.fullmatch(item["name"])):
            case = "SYS-003" if summary._MOTOR_FIRMWARE_NAME.fullmatch(item["name"]) else "SYS-004"
            if not includes(case) and str(store.attachments / uid) not in motor_refs:
                continue
            name, kind, src = f"motor/{uid}.json", "motor_receipt", source
            with regular(store.attachments / uid) as stream:
                record = json.loads(stream.read(2 * 1024**2 + 1))
                if record.get("sn") != sn:
                    raise ValueError("电机回执 SN 不符")
        else:
            continue
        entries.append(Entry(name, kind, src, store.attachments / uid, item["bytes"], item["sha256"]))
    if observations:
        raise ValueError("SOC 证据附件缺失")
    dof = store.model_dof(sn)
    for row in sql("SELECT * FROM segments WHERE sn=?", (sn,)):
        segment = json.loads(row["manifest"])
        if (dof == 28 and segment["test_type"] == "stunt") or not includes(MOTION_CASE_CODES[segment["test_type"]]):
            continue
        uid = str(UUID(row["segment_id"]))
        if segment["sn"] != sn or segment["segment_id"] != uid:
            raise ValueError("运动片段归属不符")
        folder = store.packages / uid
        with regular(folder / "manifest.json") as stream:
            raw = stream.read(65537)
        src = _source(segment["source_kind"])
        entries.append(Entry.memory(f"segments/{uid}/manifest.json", "segment_manifest", src, raw,
                                    hashlib.sha256(row["manifest"].encode()).hexdigest()))
        report = Entry.memory(f"segments/{uid}/summary.json", "segment_key_summary", src,
                              _json(motion_report(store, segment)).encode())
        entries.append(report)
        motion_files[uid] = report.data
        if include_sqlite:
            entries.append(Entry(f"segments/{uid}/segment.sqlite", "segment_sqlite", src, folder / "segment.sqlite",
                                 segment["bytes"], segment["sha256"]))
    return entries


def build_bundle(store, sn, *, csv_sha256, trace_sha256, include_segment_sqlite=False, max_bytes=4 * 1024**3, out_dir, trace_version=None, selected_cases=None, report_uploader=None):
    sn = store.validate_sn(sn)
    out_dir = Path(out_dir).absolute()
    if any(p.is_symlink() for p in (out_dir, *out_dir.parents)):
        raise ValueError("证据包缓存路径无效")
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if max_bytes < tarfile.RECORDSIZE or shutil.disk_usage(out_dir).free < RESERVE:
        raise ValueError("证据包预算或磁盘空间不足")
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".bundle-") as work:
        temp = Path(work)
        frozen = copy(store)
        frozen.lock = RLock()
        with closing(sqlite3.connect(temp / "snapshot.sqlite")) as db:
            db.row_factory = sqlite3.Row
            with store.lock:
                store.db.backup(db)
            frozen.db = db
            all_rows = summary._csv_rows(frozen, sn)
            rows = all_rows
            if selected_cases is not None:
                rows = [r for r in rows if r["case_code"] in selected_cases]
            raw = summary.build_result_csv(frozen, sn, rows=rows)
            if hashlib.sha256(raw).hexdigest() != csv_sha256:
                raise ValueError("本地结果与提交版本不符，请重新核实")
            trace = factory_traceability.manifest(db, sn, all_rows, csv_sha256, summary._rules()["_source_sha256"])
            if selected_cases is not None:
                from .factory_trace_upload import select_trace_projects

                trace = select_trace_projects(trace, selected_cases, csv_sha256)
            if trace_version is not None:
                trace["software_version"] = trace_version
            source = _source("simulated" if any(row["source_kind"] == "simulated" for row in rows) else
                             (frozen.sn_identity(sn) or {}).get("source_kind"))
            entries = [Entry.memory("trace.json", "trace", source, summary._json(trace).encode(), trace_sha256)]
            motion_files = {}
            entries.extend(_details(frozen, sn, source, include_segment_sqlite, selected_cases, trace, motion_files))
            generated = datetime.fromisoformat(trace["created_at"])
            html = export_test_report(frozen, sn, temp, file_format="html", generated=generated,
                                      selected_cases=selected_cases, motion_files=motion_files, report_uploader=report_uploader)
            pdf = temp / "report.pdf"
            # Font subsetting uses the process clock. Isolate the reproducible-build
            # environment from every other GUI and collection worker.
            renderer = ("import sys; from weasyprint import HTML\n"
                        "def local_only(url): raise ValueError('external report resource')\n"
                        "HTML(string=sys.stdin.buffer.read().decode(), url_fetcher=local_only).write_pdf(sys.stdout.buffer)")
            with regular(html) as src, pdf.open("xb") as dst:
                subprocess.run([sys.executable, "-c", renderer], stdin=src, stdout=dst, check=True, timeout=300,
                               env={**os.environ, "SOURCE_DATE_EPOCH": str(int(generated.timestamp())), "PYTHONHASHSEED": "0"})
            with regular(pdf) as stream:
                entries.append(Entry("report.pdf", "report_pdf", source, pdf, os.fstat(stream.fileno()).st_size, digest(stream)))
        entries.sort(key=lambda e: e.name)
        if len({e.name for e in entries}) != len(entries):
            raise ValueError("证据文件路径冲突")
        manifest = Entry.memory("manifest.json", "manifest", source, _json({
            "schema": "rp1.factory-evidence.v1", "sample_id": sn, "csv_sha256": csv_sha256, "trace_sha256": trace_sha256,
            "software_version": trace["software_version"], "created_at": trace["created_at"],
            "files": [e.describe() for e in entries],
        }).encode())
        entries.insert(0, manifest)
        size = 1024 + sum(512 + (entry.size + 511) // 512 * 512 for entry in entries)
        size = (size + tarfile.RECORDSIZE - 1) // tarfile.RECORDSIZE * tarfile.RECORDSIZE
        if size > max_bytes or shutil.disk_usage(out_dir).free < size + RESERVE:
            raise ValueError("证据包超过上限或磁盘预留空间不足")
        draft = temp / "bundle.tar"
        with draft.open("xb") as output:
            os.fchmod(output.fileno(), 0o600)
            with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
                for entry in entries:
                    entry.write(archive)
            output.flush()
            os.fsync(output.fileno())
        with regular(draft) as stream:
            sha = digest(stream)
        path = out_dir / f"{hashlib.sha256(sn.encode()).hexdigest()}-{sha}.tar"
        try:
            os.link(draft, path)
        except FileExistsError:
            with regular(path) as stream:
                if digest(stream) != sha:
                    raise ValueError("已缓存的证据包与摘要不符") from None
        _sync_directory(out_dir)
        return BundleInfo(path, sha, size, manifest.sha)
