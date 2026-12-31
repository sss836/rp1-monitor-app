"""Serialized native platform operations; no Qt, robot control or source writes."""

import csv
import hashlib
import io
import json
import logging
import os
import sqlite3
import stat
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID, uuid4

from .factory_bridge import (
    BridgeError,
    Outbox,
    permanent_submission_error,
    private_file,
    result_upload,
    source_id,
    timestamp,
)
from .platform_client import NativePlatformError, PlatformSessionClient
from .recording_export import (
    MAX_EXPORT_BYTES,
    MAX_EXPORT_DIRECTORY_BYTES,
    MAX_METADATA_BYTES,
    MIN_FREE_BYTES,
    ResearchRecordingExporter,
    cancelled,
    canonical,
)

CONTEXT_KEYS = {"campaign_id", "cycle_id", "segment_id", "asset_id", "configuration_id", "test_case_version_id", "station_id"}
VERIFY_KEYS = {"tester", "station_id", "verdict", "notes", "declared_started_at", "declared_ended_at", "declared_active_seconds", "declared_completed_cycles", "declared_exception_count", "discrepancy_reason"}
MTBF_ACTIONS = {"mtbf_flush", "mtbf_view", "mtbf_sync", "mtbf_start", "mtbf_end", "mtbf_mark", "mtbf_save",
                "mtbf_task", "mtbf_flow", "mtbf_resolve", "mtbf_result", "mtbf_details", "mtbf_resend", "mtbf_clear_start", "mtbf_history"}
CHUNK_BYTES = 4 * 1024**2
MAX_PENDING_BYTES = 64 * 1024**3


def uid(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise NativePlatformError("invalid_uuid") from None


def sha256_file(path, event=None):
    digest = hashlib.sha256()
    with Path(path).open("rb") as file:
        for chunk in iter(lambda: file.read(CHUNK_BYTES), b""):
            cancelled(event)
            digest.update(chunk)
    return digest.hexdigest()


class NativePlatformService:
    """One serialized worker owns session and operations; cancel/close are thread safe.

    Budgets describe private disk copies, not memory or measured test exposure.
    Existing source records and exports are never deleted automatically.
    """
    def __init__(self, state_dir, *, factory_directory=None, accept_simulated_for_testing=False, max_export_bytes=MAX_EXPORT_BYTES,
                 max_pending_bytes=MAX_PENDING_BYTES,
                 max_export_directory_bytes=MAX_EXPORT_DIRECTORY_BYTES, min_free_bytes=MIN_FREE_BYTES):
        self.state_dir = Path(state_dir)
        self.accept_simulated_for_testing = accept_simulated_for_testing
        self.factory_directory = Path(factory_directory) if factory_directory else self.state_dir / "local-factory"
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = self.state_dir.lstat()
        if self.state_dir.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise NativePlatformError("state_directory_must_be_private")
        if type(max_pending_bytes) is not int or max_pending_bytes < 0:
            raise NativePlatformError("invalid_pending_budget")
        self.max_pending_bytes = max_pending_bytes
        self.exporter = ResearchRecordingExporter(self.state_dir / "exports", max_export_bytes=max_export_bytes,
                                                  max_directory_bytes=max_export_directory_bytes, min_free_bytes=min_free_bytes)
        self.client = None
        # Station type for local SN classification, taken from "configure" (station.toml in the
        # window), never from the per-user settings.json. Unconfigured use keeps the MFG default.
        self.workstation_type = "MFG"
        self._last_client_generation = 0
        self._ledger_review = None
        self._lock = threading.Lock()
        self._event = None
        self._closed = False
        self.update_check = None
        self.upload_refused = False
        self.update_progress = (0, 0)
        self.update_cache = None
        self._initialize()

    @contextmanager
    def _db(self):
        path = self.state_dir / "research-tasks.sqlite"
        if path.is_symlink():
            raise NativePlatformError("invalid_state_path")
        if path.exists():
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise NativePlatformError("invalid_state_path")
        connection = sqlite3.connect(path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA synchronous=FULL")
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self):
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tasks(
                task_id TEXT PRIMARY KEY,owner_id TEXT NOT NULL,url TEXT NOT NULL,
                domain TEXT NOT NULL CHECK(domain='RESEARCH'),source_recording_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,status TEXT NOT NULL,metadata TEXT NOT NULL,
                archive_id TEXT,last_error TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL)""")
        os.chmod(self.state_dir / "research-tasks.sqlite", 0o600)

    def session(self):
        return self.client.session() if self.client else {
            "authenticated": False, "user": None, "expires_at": None, "generation": 0,
            "can_submit_factory": False, "can_submit_research": False, "can_review_factory": False,
        }

    def cancel_current(self):
        event = self._event
        if event is not None:
            event.set()
        if self.client is not None:
            self.client.cancel_current_request()

    def display_session(self):
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self.client is not None and not self._closed:
                return self.client.display_session(self.state_dir)
        finally:
            self._lock.release()

    def motion_reader(self, generation, cancelled):
        # Uploads use a non-blocking operation lock. Never acquire it for browsing.
        client = self.client
        if self._closed or not client:
            raise NativePlatformError("login_required", 401)
        reader = client.motion_reader(generation, cancelled)
        reader.active = lambda: (not self._closed and self.client is client
                                 and client.generation == generation)
        reader.check_cancel()
        return reader

    def close(self):
        self._closed = True
        self.cancel_current()
        if self._lock.acquire(blocking=False):
            try:
                if self.client:
                    self.client.clear()
            finally:
                self._lock.release()

    def _require(self, permission=None):
        session = self.session()
        if not session["authenticated"]:
            raise NativePlatformError("login_required", 401)
        if session["user"].get("must_change_password"):
            raise NativePlatformError("password_change_required", 403)
        if permission and not session.get(permission):
            raise NativePlatformError("forbidden", 403)
        cancelled(self._event)
        return str(session["user"]["id"])

    def operation(self, action, payload=None):
        """Return an action result plus session; all safe errors attach session.

        The UI freezes ``session_generation`` with non-authentication actions.
        Factory CSV submission and research export intake require separate human
        verified/completed flags; neither successful delivery nor a sealed PG
        recording asserts hardware completion, a passed result or approval.
        """
        if not self._lock.acquire(blocking=False):
            error = NativePlatformError("operation_busy")
            error.session = self.session()
            raise error
        self._event = threading.Event()
        try:
            if self._closed:
                raise NativePlatformError("service_closed")
            payload = dict(payload or {})
            if "session_generation" in payload and payload["session_generation"] != self.session()["generation"]:
                raise NativePlatformError("stale_session_operation")
            if self.client:
                self.client.cancel_event = self._event
            result = self._operation(action, payload)
            if action in {"login", "logout", "factory_submit", "retry", "sn_plan_confirm"}:
                logging.getLogger("rp1.platform").info("platform." + action)
            return {**result, "session": self.session()}
        except BridgeError as exc:
            if exc.status == 426:
                self.upload_refused = True
            error = exc if isinstance(exc, NativePlatformError) else NativePlatformError(exc.code, exc.status)
            logging.getLogger("rp1.platform").exception("platform.operation_failed", extra={"code": error.code, "incident": error.incident})
            error.message += f"（诊断编号 {error.incident}）"
            error.session = self.session()
            raise error from None
        except Exception:
            error = NativePlatformError("local_operation_failed")
            logging.getLogger("rp1.platform").exception("platform.operation_failed", extra={"code": error.code, "incident": error.incident})
            error.message += f"（诊断编号 {error.incident}）"
            error.session = self.session()
            raise error from None
        finally:
            if self.client:
                self.client.cancel_event = None
                if self._closed:
                    self.client.clear()
            self._event = None
            self._lock.release()

    def _operation(self, action, p):
        if action == "configure":
            if self.session()["authenticated"]:
                raise NativePlatformError("logout_before_reconfigure")
            self.update_check = None
            self.upload_refused = False
            if self.client:
                self.client.clear()
                self._last_client_generation = self.client.generation
                self.client = None
            client = PlatformSessionClient(
                p["url"], ca_file=p.get("ca_file") or None, allow_http=p.get("allow_http", False),
                system=p.get("system", "RD"), workstation_type=p.get("workstation_type"),
            )
            client.generation = self._last_client_generation + 1
            self.client = client
            self.workstation_type = client.workstation_type
            self.client.cancel_event = self._event
            return {"url": self.client.base_url}
        if action in MTBF_ACTIONS:
            # Robot and this desktop work without a platform login; see _mtbf.
            return self._mtbf(action, p)
        if self.client is None:
            raise NativePlatformError("platform_not_configured")
        if action == "login":
            if self.client.system == "MFG":
                self.client.login(p["username"], p["password"], workstation=p.get("workstation"))
            else:
                self.client.login(p["username"], p["password"])
            return {}
        if action == "profile":
            self.client.current_me()
            return {}
        if action == "change_password":
            self.client.change_password(p["current_password"], p["new_password"])
            return {}
        if action == "logout":
            self.client.logout()
            return {}
        self._require()
        if action in {"update_check", "update_stage"}:
            from dataclasses import asdict

            from .software_update import DEFAULT_CACHE, UpdateClient

            client = UpdateClient(self.client, self.update_cache or DEFAULT_CACHE)
            if action == "update_check":
                self.update_check = client.check()
                self.upload_refused = not self.update_check.upload_allowed
                cached = [asdict(item) for item in client.staged()]
                manifest = Path(__file__).resolve().parents[2] / "MANIFEST.sha256"
                if not manifest.is_file():
                    manifest = Path("/opt/rp1-monitor-app/source/MANIFEST.sha256")
                return {**asdict(self.update_check), "staged": cached,
                        "manifest_digest": sha256_file(manifest) if manifest.is_file() else "当前安装未提供",
                        "checked_at": datetime.now(timezone.utc).isoformat()}
            release = self.update_check and self.update_check.release
            if not release or p["release"] != asdict(release):
                raise NativePlatformError("update_check_required")
            self.update_progress = (0, release.size_bytes)
            def progress(done, total):
                self.update_progress = done, total
            return asdict(client.stage(release, progress, self._event))
        if action in {"research_submit", "factory_submit", "retry", "retry_evidence", "ledger_final_submit", "ledger_hand_rules", "ledger_hand_installations"} and (
                self.upload_refused or (self.update_check and not self.update_check.upload_allowed)):
            error = NativePlatformError("upload_version_too_old", 426)
            if self.update_check and self.update_check.min_supported_version:
                error.message = f"当前版本低于最低版本 {self.update_check.min_supported_version}，请先升级。"
            raise error
        if action in {"sn_plan", "sn_plan_confirm"}:
            from .sn_plan import query_plan, remember_plan

            if self.session().get("system") != "MFG":
                raise NativePlatformError("sn_plan_invalid")
            sn, model = p["sn"], p["model"]
            plan = query_plan(self.client, sn, model)
            if action == "sn_plan_confirm":
                if plan != p["plan"]:
                    raise NativePlatformError("sn_plan_invalid")
                with closing(self._records_store()) as store:
                    remember_plan(store, self.client, plan, model)
            return {"plan": plan}
        if self.session().get("system") == "MFG" and (action.startswith("research_") or action in {"setup", "contexts"}):
            raise NativePlatformError("factory_scope_required")
        if action == "setup":
            if self.session()["user"]["role"] == "FACTORY_REVIEWER":
                return {"catalog": [], "campaigns": [], "options": {}}
            return {name: self.client.call("GET", f"/api/v1/setup/{name}") for name in ("catalog", "campaigns", "options")}
        if action == "contexts":
            return {"items": self.client.call("GET", f"/api/v1/setup/campaigns/{uid(p['campaign_id'])}/contexts")}
        if action in {"ledger_hand_policy","ledger_hand_rules","ledger_hand_installations"}:
            from urllib.parse import quote as encode_sn

            from . import ledger_sync
            from .local_records import domain_guard

            if self.session().get("system") != "MFG":
                raise NativePlatformError("factory_mfg_only")
            with closing(self._records_store()) as store, domain_guard(store, store.validate_sn(p["sn"])):
                sn = store.validate_sn(p["sn"])
                if store.sn_domain(sn)["system"]!="MFG" or store.model_dof(sn)!=28:
                    raise NativePlatformError("sn_domain_mismatch")
                route = ledger_sync.BASE + encode_sn(sn,safe="") + "/hands"
                if action=="ledger_hand_policy":
                    policy = self.client.call("GET",route)
                else:
                    payload=p["record"]
                    policy=self.client.call("POST",route+"/"+action.split("_")[-1],payload=payload,key=payload["id"])
                from .desktop_hand_state import cache_policy
                cache_policy(store,sn,policy)
                return {"hand_policy":policy}
        if action in {"ledger_identity_review", "ledger_probe", "ledger_status", "ledger_sync", "ledger_final_submit", "ledger_lookup", "ledger_restore", "ledger_find", "ledger_recover"}:
            return self._ledger(action, p)
        if action == "factory_results":
            return self._listing("/api/v1/factory/robot-result-archives", p, {"source_id", "robot_id", "serial_number", "status", "before", "limit"})
        if action == "research_results":
            return self._listing("/api/v1/archives", {**p, "data_domain": "RESEARCH"}, {"q", "submission_status", "before", "limit", "data_domain"})
        if action in {"factory_detail", "research_detail"}:
            prefix = "/api/v1/factory/robot-result-archives" if action == "factory_detail" else "/api/v1/archives"
            archive = self.client.call("GET", prefix + "/" + uid(p["archive_id"]))
            if action == "research_detail" and archive.get("data_domain") != "RESEARCH":
                raise NativePlatformError("archive_domain_mismatch")
            return {"archive": archive}
        if action == "factory_review":
            owner = self._require("can_review_factory")
            archive_id = uid(p["archive_id"])
            review = {key: p[key] for key in ("decision", "expected_revision", "reason")}
            fingerprint = hashlib.sha256(canonical({"owner": owner, "archive_id": archive_id, **review}).encode()).hexdigest()
            archive = self.client.call("POST", f"/api/v1/factory/robot-result-archives/{archive_id}/review",
                                       payload=review, key="native-review-" + fingerprint)
            return {"archive": archive}
        if action == "retry_evidence":
            from .factory_evidence_upload import submit_evidence
            from .local_records import domain_guard
            from .upload_ledger import UploadLedger

            self._require("can_submit_factory")
            if self.session().get("system") != "MFG":
                raise NativePlatformError("factory_mfg_only")
            with closing(self._records_store()) as store, domain_guard(store, p["sn"]):
                ledger = UploadLedger(store.directory)
                if p.get("archive_id"):
                    from .ledger_sync import local_archives

                    choices = local_archives(store, p["sn"], self._require("can_submit_factory"), self.client.base_url)
                    row = next((r for r in choices if r["archive_id"] == p["archive_id"]
                                and r["csv_sha256"] == p.get("csv_sha256")), None)
                else:
                    latest, _ = ledger.latest()
                    row = latest.get(p["sn"])
                if not row:
                    raise NativePlatformError("task_owner_or_destination_mismatch")
                return submit_evidence(self, store, ledger, row["task_key"], resume=True)
        if action == "local_reviews":
            from .upload_ledger import UploadLedger
            if not (self.factory_directory / "upload-ledger.sqlite").is_file():
                return {"refreshed": 0}
            return {"refreshed": UploadLedger(self.factory_directory).refresh_reviews(self.client, backfill=p.get("backfill") is True)}
        if action == "factory_submit":
            return self._factory_submit(p)
        if action == "factory_preview":
            from .factory_preview import preview_result_csv

            self._require("can_submit_factory")
            return {"preview": preview_result_csv(p["path"])}
        if action == "research_records":
            self._require("can_submit_research")
            return {"items": self.exporter.recordings(p["postgres_file"], robot_id=p.get("robot_id"), limit=p.get("limit", 200), cancel_event=self._event)}
        if action == "research_export":
            self._require("can_submit_research")
            return {"export": self.exporter.export(p["postgres_file"], p["recording_id"], robot_id=p.get("robot_id"), cancel_event=self._event)}
        if action == "research_submit":
            self._require("can_submit_research")
            task = self._enqueue_research(p)
            return self._process_research(task["task_id"])
        if action == "tasks":
            return {"items": self._tasks()}
        if action == "retry":
            return self._retry(p.get("task_id"))
        raise NativePlatformError("unsupported_platform_action")

    def _listing(self, path, p, allowed):
        query = {key: value for key, value in p.items() if key in allowed and value is not None and value != ""}
        query["limit"] = min(100, max(1, int(query.get("limit", 50))))
        return self.client.call("GET", path + "?" + urlencode(query))

    def _factory_box(self, owner, source):
        directory = self._factory_directories(owner)[0] / source_id(source)
        return Outbox(directory / "outbox.sqlite")

    def _factory_directories(self, owner):
        system = self.session().get("system", "RD")
        site = hashlib.sha256(self.client.base_url.encode()).hexdigest()
        directory = self.state_dir / system.lower() / site / "factory" / uid(owner)
        return [directory] if system == "MFG" else [directory, self.state_dir / "factory" / uid(owner)]

    def _ledger(self, action, p):
        """Robot test ledger: union with the platform, then (only on request) a final submission.

        The executor's "all tests done and uploaded" is the only trigger of a report. The
        platform recomputes everything from the exact event set the desktop saw.
        """
        from . import ledger_sync

        if self.session().get("system") != "MFG":
            raise NativePlatformError("factory_mfg_only")
        from . import ledger_evidence
        from . import ledger_progress as progress
        if action == "ledger_find":
            self._require("can_submit_factory")
            return ledger_evidence.search(self.client, p["term"])
        if action == "ledger_lookup":
            query = {k: p[k] for k in ("hw_fingerprint", "robot_id") if p.get(k)}
            return self.client.call("GET", "/api/v1/factory/robot-ledgers/lookup?" + urlencode(query))
        from .local_records import domain_guard

        with closing(self._records_store()) as store, domain_guard(store, store.validate_sn(p["sn"])):
            sn = store.validate_sn(p["sn"])
            if store.sn_domain(sn)["system"] != "MFG":
                raise NativePlatformError("sn_domain_mismatch")
            owner = self._require("can_submit_factory")
            binding = (owner, self.client.base_url, self.session()["generation"], sn)
            try:
                ledger_sync.ensure(store)
                if action == "ledger_identity_review":
                    from .identity_review import review

                    self._ledger_review = None
                    if self.upload_refused or (self.update_check and not self.update_check.upload_allowed):
                        raise ledger_sync.LedgerSyncError("ledger_identity_stale", "当前版本暂停上传，请先核对更新。")
                    return review(store, self.client, p, binding)
                if action == "ledger_probe":
                    return {"probe": ledger_evidence.probe(store, self.client, sn)}
                if action == "ledger_recover":
                    self._ledger_review = None
                    try:
                        return {"ledger": ledger_evidence.restore(store, self.client, sn, int(p["n"]), owner)}
                    except (ValueError, OSError) as exc:
                        error = NativePlatformError("ledger_recovery_failed")
                        error.message = str(exc) if isinstance(exc, ValueError) else "恢复失败，请检查本机空间和权限。"
                        raise error from exc
                if action == "ledger_status":
                    return {"ledger": ledger_sync.status(store, sn)}
                if action == "ledger_restore":
                    review = self._ledger_review
                    if not review or review["binding"] != binding or review["token"] != p.get("review_token"):
                        raise NativePlatformError("ledger_basis_stale")
                    restored = ledger_sync.restore_summaries(store, self.client, sn, review["basis"]["cycle_id"])
                    return {"restored": restored, "ledger": ledger_sync.status(store, sn)}
                observer_issues = []
                cycle = ledger_sync.current_cycle(store, sn)[0]
                seen = {e["event_id"] for e in ledger_sync.local_events(store, sn, cycle)}
                # A read failure stops the operation before converting or sending local rows.
                progress.stage("read", "正在核对机器人身份、轮次和平台台账")
                latest = ledger_sync.sync_backend(store, self.client, sn, owner=owner, upload=False)
                pulled_events = sum(e["event_id"] not in seen for e in
                                    ledger_sync.local_events(store, sn, latest["cycle_id"]))
                if action == "ledger_sync":
                    pending = self._ledger_review if p.get("ledger_decision") is not None else None
                    self._ledger_review = None
                    allowed = not self.upload_refused and (not self.update_check or self.update_check.upload_allowed)
                    if p.get("ledger_decision") is not None and (not allowed or not pending
                            or pending["binding"] != binding or pending["token"] != p.get("review_token")):
                        raise NativePlatformError("ledger_basis_stale")
                    context = p.get("live_controller")
                    if p.get("controller_confirmation") and (not context or not allowed):
                        raise ledger_sync.LedgerSyncError("ledger_identity_stale", "连接或上传权限变化，请重新核对。")
                    if context and allowed and latest["cycle_state"] != "CLOSED":
                        from .controller_review import inspect_controller
                        from .sn_correction import inspect_serial
                        try:
                            live = ledger_sync.station_ledger(context, {"op":"read", "cycle_id":latest["cycle_id"]})
                            serial = inspect_serial(store, self.client, latest, context, binding,
                                                    p.get("controller_confirmation"), p.get("observer"), live=live)
                            if serial:
                                return serial
                            check = inspect_controller(store, self.client, latest, context, binding,
                                                       p.get("controller_confirmation"), live=live)
                        except ledger_sync.LedgerSyncError:
                            raise
                        except (OSError, ValueError) as exc:
                            raise ledger_sync.LedgerSyncError("ledger_identity_stale",
                                "无法核对实时主控身份，请检查采集连接并重新同步。") from exc
                        if check:
                            return {"identity_check": check}
                    if (ledger_sync.last_status(store, sn).get("robot", {}).get("state")
                            in {"identity_conflict", "needs_identity", "cycle_behind"}):
                        raise ledger_sync.LedgerSyncError("ledger_identity_stale",
                            "机器人身份或轮次待核对。请连接对应实机、核对铭牌 SN 后点击同步。")
                before_segments = {s["segment_id"] for s in store.list_segments(sn)}
                if action == "ledger_sync" and p.get("observer") and latest["cycle_state"] != "CLOSED":
                    try:
                        ledger_evidence.guard_cycle(store, sn, ledger_sync.current_cycle(store, sn)[0])
                        progress.stage("robot", "正在核对机器人原始日志")
                        observer_issues = ledger_evidence.collect_robot(store, sn, p["observer"])
                    except (ValueError, OSError):
                        observer_issues = [ledger_evidence.incident("未核对机器人记录，请确认采集连接和样品身份")]
                if latest["cycle_state"] != "CLOSED":
                    progress.stage("local", "正在核对本机记录和人工修改")
                    ledger_sync.record_local(store, sn, seen_ids=seen, client=self.client,
                        pending_reads=observer_issues if action == "ledger_sync" and allowed and not pending else None)
                if action == "ledger_sync":
                    if pending:
                        if observer_issues:
                            raise ledger_sync.LedgerSyncError("ledger_basis_stale", "机器人原件待核对，请重新同步。")
                        progress.stage("events", "正在保存判定并重新读取本轮记录")
                        ledger_sync.submit_decision(store, self.client, sn, owner, pending, latest, p["ledger_decision"])
                    try:
                        progress.stage("events", "正在同步新增实测和人工结论")
                        state = ledger_sync.sync_backend(store, self.client, sn, owner=owner, upload=allowed,
                                                         defer_comparison=True)
                    except (BridgeError, ledger_sync.LedgerSyncError) as exc:
                        ledger_sync.remember_status(store, sn, "platform", {"state": "error", "code": exc.code})
                        raise
                    uploaded_events = state.get("uploaded_events", 0)
                    recovery = {}
                    checked = None
                    if (allowed and state.get("measurement_contract") == 1 and state.get("backup_contract") == 1
                            and state["cycle_state"] in ("OPEN", "SUBMITTED") and not observer_issues
                            and not state["problems"]):
                        try:
                            preview = {r["row_key"]: (r["original"] if r["applicable"] else "不适用")
                                       for r in state["rows"]} if not state.get("comparison_ids") else {}
                            progress.stage("inventory", "核对历史原件清单", preview)
                            checked = []
                            recovery = ledger_evidence.automatic(store, self.client, sn, state, owner, checked=checked)
                            if recovery.get("recovery_notes"):
                                checked = None
                            if recovery:
                                completed = ledger_sync.complete_motor_copies(store, sn)
                                state = ledger_sync.sync_backend(store, self.client, sn, owner=owner,
                                                                 reading_back=not completed, defer_comparison=True)
                                uploaded_events += state.get("uploaded_events", 0)
                                state.update(recovery)
                        except ledger_evidence.HistoryPending as exc:
                            # Keep current evidence moving, without attesting a complete merge.
                            checked = None
                            observer_issues = [*observer_issues, "历史原件待核对，尚未完成本轮合并"]
                            state["recovery_notes"] = [str(exc)]
                            if exc.differences:
                                state["history_differences"] = exc.differences
                        except (ValueError, OSError, BridgeError, ledger_sync.LedgerSyncError) as exc:
                            # The event POST succeeded. A failed historical download cannot
                            # attest completeness, but is not an upload or identity failure.
                            if (isinstance(exc, ledger_sync.LedgerSyncError) and
                                    exc.code != "ledger_summary_unavailable"):
                                raise
                            if ledger_sync.download_interrupted(exc):
                                checked = None
                                note = ledger_evidence.incident("历史原件下载未完成，请稍后重试")
                                observer_issues = [*observer_issues, "历史原件待核对，尚未完成本轮合并"]
                                state["recovery_notes"] = [note]
                            else:
                                state["problems"].append(str(exc) if isinstance(exc, ValueError) else
                                                         ledger_evidence.incident("历史原件取回中断，已保留本机记录，请重新同步"))
                    state["transfer"] = dict(pulled=pulled_events, uploaded=uploaded_events,
                        segments=len({s["segment_id"] for s in store.list_segments(sn)} - before_segments))
                    status = {"state": "synced" if allowed and not state["problems"] else "read_only",
                              "problems": state["problems"]}
                    ledger_sync.remember_status(store, sn, "platform", status)
                    try:
                        state = ledger_sync.restore_conflict_summaries(store, self.client, state)
                    except (BridgeError, OSError) as exc:
                        if not ledger_sync.download_interrupted(exc):
                            raise
                        state["summary_issue"] = ledger_evidence.incident("实测摘要下载中断，请重新同步台账核对复测时间。")
                    except ledger_sync.LedgerSyncError as exc:
                        if exc.code != "ledger_summary_unavailable":
                            raise
                        state["summary_issue"] = ledger_evidence.incident(exc.message)
                    if allowed:
                        try:
                            progress.stage("prepare", "正在校验原件并准备备份")
                            backup = ledger_evidence.sync(store, self.client, sn, state, owner, observer_issues, checked=checked)
                        except Exception as exc:
                            reason = getattr(exc, "message", "") or (str(exc) if isinstance(exc,ValueError) else
                                     "原件传输中断，请检查网络、本机文件及剩余空间，重新同步")
                            backup = {"complete": False, "missing": [ledger_evidence.incident(reason)]}
                        backup["observer"] = bool(p.get("observer"))
                        ledger_sync.remember_status(store, sn, "backup", backup)
                        state["backup"] = backup
                    if state.get("reimage_blocker"):
                        state["problems"].append(state["reimage_blocker"])
                    state["problems"].extend(state.get("recovery_notes", []))
                    progress.stage("review", "正在核对本轮结论和补测项目")
                    state["last_sync"] = ledger_sync.last_status(store, sn)
                    if not state["problems"] and not state["readiness"]["hard_blockers"]:
                        issue = ledger_sync.local_review_issue(store, state)
                        if issue:
                            state["problems"].append(issue)
                    state["upload_allowed"] = bool(allowed)
                    state["archives"] = ledger_sync.local_archives(store, sn, owner, self.client.base_url)
                    state["review_token"] = uuid4().hex
                    self._ledger_review = {"binding": binding, "basis": ledger_sync.review_basis(state),
                                           "offer": state.get("decision_review"),
                                           "token": state["review_token"], "backup": dict(state.get("backup") or {}),
                                           "archives": state["archives"]}
                    return {"ledger": state}
                review = self._ledger_review
                if (not review or review["binding"] != binding
                        or review["token"] != p.get("review_token")):
                    raise NativePlatformError("ledger_basis_stale")
                if "archive_id" in p or "csv_sha256" in p:
                    raise NativePlatformError("ledger_archive_mismatch")
                receipt = ledger_sync.final_submit(
                    store, self.client, sn, acknowledged=list(p.get("acknowledged_rows") or ()),
                    note=str(p.get("note") or "")[:1000], owner=owner, expected=review["basis"],
                    tester=p.get("tester_name"), uploader=p.get("report_uploader"), backup=review["backup"])
                self._ledger_review = None
                logging.getLogger("rp1.platform").info("platform.ledger_final_submit")
                return {"receipt": receipt, "ledger": ledger_sync.status(store, sn) | {"archives": review["archives"]}}
            except (ledger_sync.LedgerSyncError, ledger_sync.core.LedgerError) as exc:
                error = NativePlatformError(exc.code)
                error.message = exc.message
                raise error from None

    def _mtbf(self, action, p):
        """MTBF run records: the robot and this desktop always, the platform with a research session.

        Start and end act on the robot's run recording only, never on a policy or motor. Records
        are credited locally as measured time. The v1 platform receives eligible journal events only.
        """
        from . import (
            ledger_sync,
            mtbf_auto,
            mtbf_flow,
            mtbf_identity,
            mtbf_offline,
            mtbf_result,
            mtbf_sync,
        )
        from .logging_setup import new_incident

        session = self.session()
        user = session.get("user") or {}
        online = bool(not p.get("local_only") and self.client is not None and session["authenticated"]
                      and session.get("system") == "RD" and self.client.system == "RD"
                      and getattr(self.client, "workstation_type", self.client.system) == "RD"
                      and user.get("id") and not user.get("must_change_password")
                      and user.get("role") != "FACTORY_REVIEWER")
        plan_code = str(p.get("plan_code") or "").strip()
        mode = p.get("recording_mode")
        explicit = mode in {"daily", "mtbf"}
        if mode == "daily":
            plan_code = mtbf_result.DAILY
        result = {}
        automatic = p.get("automatic") is True and action in {"mtbf_start", "mtbf_end", "mtbf_view", "mtbf_sync", "mtbf_task"}
        flush = action == "mtbf_flush"
        if flush:
            if not online:
                raise NativePlatformError("forbidden", 403)
            self._require("can_submit_research")
        site = str(getattr(self.client, "base_url", "") if online else p.get("auto_site") or "").rstrip("/")
        account = (str(getattr(self.client, "base_url", "")) + "/" + str(user.get("id", ""))) if online else ""
        try:
            if mode is not None and not explicit:
                raise mtbf_sync.MtbfSyncError("mtbf_run_invalid", "请选择日常测试或 MTBF 测试")
            if action == "mtbf_start" and mode != "daily" and (
                    plan_code == mtbf_result.DAILY or explicit and (not plan_code or plan_code.startswith("AUTO-SN-"))):
                raise mtbf_sync.MtbfSyncError("mtbf_run_invalid", "请手动选择 MTBF 计划样品或填写已有编号")
            if not mtbf_sync.core._text(plan_code, 64):
                raise mtbf_sync.MtbfSyncError("mtbf_run_invalid", "计划编号最多 64 个字符，请核对")
            context = mtbf_sync.robot_context(p.get("robot"))
            if action == "mtbf_resend":
                if context or not online or not session.get("can_submit_research"):
                    raise NativePlatformError("forbidden", 403)
                self._require("can_submit_research")
                if not plan_code or not p.get("sn") or not mtbf_sync.core.ROBOT_ID.fullmatch(str(p.get("robot_id") or "")):
                    raise mtbf_sync.MtbfSyncError("mtbf_identity_required", "请选择机器人、样品编号及已绑定的实机 SN")
            if action in {"mtbf_start", "mtbf_end", "mtbf_task", "mtbf_mark", "mtbf_save", "mtbf_history"} and context is None:
                raise mtbf_sync.MtbfSyncError("mtbf_robot_required", "请先在设备连接中接入真实机器人，再开始或结束运行段")
            with closing(self._records_store()) as store:
                mtbf_sync.ensure(store)
                if action == "mtbf_resolve":
                    if not online:
                        raise NativePlatformError("forbidden",403)
                    self._require("can_submit_research")
                    return mtbf_flow.resolve(store,self.client,account,p)
                if action == "mtbf_flow":
                    try:
                        return {"saved": mtbf_flow.append(store, p, account)}
                    except ValueError as error:
                        raise mtbf_sync.MtbfSyncError("mtbf_flow_invalid", str(error)) from error
                if action == "mtbf_result":
                    try:
                        actor=(user.get("display_name") or user.get("username") or str(user["id"])) if online else ""
                        answer = mtbf_result.save(store, p, account=account,actor=actor)
                        return {"answer":answer}
                    except ValueError as exc:
                        raise mtbf_sync.MtbfSyncError("mtbf_result_invalid", str(exc)) from exc
                if flush and not mtbf_auto.count(store, site, account) and not mtbf_flow.pending_scopes(store,site,account):
                    return {"auto_pending": 0}
                follow = p.get("follow_segment")
                if explicit and action == "mtbf_sync" and p.get("watch") and context and follow:
                    state = mtbf_sync.station_runs(context, {"op": "list"})
                    if state.get("active_segment_id") == follow:
                        return {"still_running": True}
                identity = None
                fixed_code = ""
                if automatic and context:
                    if action == "mtbf_view":
                        # A history page change is local-only; this cannot authorize a start.
                        identity = {"sn": p.get("sn") or "", "robot_id": context["robot_id"],
                                    "source": "view", "reason": "", "conflict": False}
                    else:
                        identity = mtbf_identity.resolve_robot_identity(context)
                    if action in {"mtbf_start", "mtbf_end", "mtbf_task"}:
                        if (not identity["sn"] or identity["conflict"] or identity["sn"] != p.get("sn")
                                or identity["robot_id"] != context["robot_id"]):
                            raise mtbf_sync.MtbfSyncError("mtbf_sn_mismatch",
                                identity["reason"] or "实机 SN 已变更，请等待重新识别后再操作")
                        if action == "mtbf_end" or explicit:
                            # The active segment's identity must survive a plan change.
                            # end() checks the exact SN, plan, robot and UUID against a new list.
                            fixed_code = plan_code
                        else:
                            plan_code = mtbf_auto.resolve(identity,
                                mtbf_sync.cached_plans(store, account=account))["plan_code"]
                            fixed_code = plan_code
                if action == "mtbf_task":
                    if not automatic or not explicit or mode != "mtbf":
                        raise mtbf_sync.MtbfSyncError("mtbf_task_invalid", "请核对任务与实机身份")
                    result.update(mtbf_offline.operate(store, context, p, site, account))
                if action == "mtbf_history":
                    return {"history": mtbf_sync.station_runs(context, {"op":"history", "offset": p.get("offset", 0)})}
                if action == "mtbf_details":
                    details=mtbf_sync.details(store,p.get("segment_id"),plan_code,(context or {}).get("robot_id"))
                    details["history"]=mtbf_flow.history(store,p.get("segment_id"),mtbf_flow.owner(account))
                    return {"details":details}
                if action == "mtbf_clear_start":
                    if not context or not p.get("segment_id"):
                        raise mtbf_sync.MtbfSyncError("mtbf_robot_required", "请连接原机器人并重新核对")
                    listing = mtbf_sync.station_runs(context, {"op": "list"})
                    if listing.get("active_segment_id") or any(
                            item["segment_id"] == p["segment_id"] for item in listing["segments"]):
                        raise mtbf_sync.MtbfSyncError("mtbf_target_changed", "设备已有运行记录，请立即同步核对")
                    with store.lock, store.db:
                        store.db.execute("DELETE FROM mtbf_start_intent WHERE robot_id=? "
                                         "AND json_extract(payload,'$.segment_id')=?",
                                         (context["robot_id"], p["segment_id"]))
                if action == "mtbf_save":
                    copied = mtbf_sync.station_runs(context, {"op": "save", "copy_kind": p.get("copy_kind"),
                        "segment_id": p.get("segment_id"), "sha256": p.get("sha256"), "length": p.get("length")})
                    mtbf_sync.remember_copy(store, context["robot_id"], p, copied)
                    return {"copy": copied}
                if action == "mtbf_mark":
                    result["incident"] = mtbf_sync.station_runs(context, {"op": "mark"})
                elif action == "mtbf_start":
                    plan = mtbf_sync._plan(store, plan_code, account=account) or {}
                    operator = str(p.get("operator") or "").strip()
                    if online and not operator:
                        operator = user.get("display_name") or user.get("username") or ""
                    serial = str(p.get("sn") or "").strip()
                    if serial and plan.get("serial_number") and serial != plan["serial_number"]:
                        raise mtbf_sync.MtbfSyncError("mtbf_sn_mismatch", "填写的 SN 与计划样品不一致")
                    if p.get("switch_from"):
                        if (not explicit or p.get("action") not in mtbf_sync.core.ACTIONS
                                or not mtbf_sync.core._text(p.get("scene", ""), 200)):
                            raise mtbf_sync.MtbfSyncError("mtbf_run_invalid", "请核对下一段的动作和场景")
                        previous = mtbf_sync.end(context, p["switch_from"], "normal", plan_code=plan_code, sn=serial)
                        if previous.get("state") != "sealed" or previous.get("segment_id") != p["switch_from"]:
                            raise mtbf_sync.MtbfSyncError("mtbf_target_changed", "前一段结束状态有变化，请同步核对")
                    result["run"] = mtbf_sync.start(
                        context, plan_code=plan_code, action=p.get("action"), scene=str(p.get("scene") or ""),
                        sn=str(plan.get("serial_number") or serial), operator=str(operator),
                        station=ledger_sync.origin_of(store), store=store,
                        auto_site=site if automatic and mode != "daily" else "", auto_account=account)
                elif action == "mtbf_end":
                    expected = (identity["sn"] if automatic else
                                (mtbf_sync._plan(store, plan_code, account=account) or {}).get("serial_number") or p.get("sn"))
                    if expected and p.get("sn") is not None and p.get("sn") != expected:
                        raise mtbf_sync.MtbfSyncError("mtbf_sn_mismatch", "结束目标与计划样品不一致，请先同步核对")
                    result["run"] = mtbf_sync.end(context, p.get("segment_id"), p.get("reason") or "normal",
                                                   plan_code=plan_code, sn=expected)
                listing = None
                if context is not None and action != "mtbf_view" and not flush:
                    # Auto discovery reads the journal before considering any restore.
                    result["robot"], listing = mtbf_sync.robot_step(store, context, restore_sn="" if automatic else None)
                    if identity and listing:
                        if listing.get("confirmed") and identity["sn"] and not identity["conflict"]:
                            failures=mtbf_offline.recover(store,listing["confirmed"],context["robot_id"],identity["sn"],site,account)
                            if failures:
                                listing["offline_error"]=" ".join([listing.get("offline_error",""),*failures[:3]])
                        if listing.get("offline_task") and identity["sn"] and not identity["conflict"]:
                            task = mtbf_offline.inspect(listing, context["robot_id"], identity["sn"])
                            fixed_code = plan_code = task["run"]["plan_code"]
                            mode = "mtbf"
                        if identity["sn"] and listing.get("active_segment_id"):
                            try:
                                mtbf_identity._check_active(listing, context["robot_id"], identity["sn"])
                            except ValueError as error:
                                incident = new_incident()
                                logging.getLogger("rp1.platform").warning("mtbf.active_identity_conflict",
                                    exc_info=True, extra={"incident": incident, "robot_id": context["robot_id"]})
                                identity = {**identity, "sn": "", "conflict": True,
                                            "reason": f"{error}（诊断编号 {incident}）"}
                            else:
                                fixed_code = next(row["plan_code"] for row in listing["segments"]
                                                  if row["segment_id"] == listing["active_segment_id"])
                    elif identity and not listing:
                        identity = {**identity, "sn": "", "reason": "当前运行段读取失败，将自动重试"}
                if (online and action in {"mtbf_sync", "mtbf_start", "mtbf_end", "mtbf_resend", "mtbf_flush", "mtbf_task"}
                        and not (explicit and (mode == "daily" or p.get("watch")))):
                    cancelled(self._event)
                    try:
                        state = mtbf_sync.sync_backend(
                            store, self.client, robot_ids=([context["robot_id"]] if context else
                                                          [p["robot_id"]] if action == "mtbf_resend" else []),
                            detached_sn=p["sn"] if action == "mtbf_resend" else None,
                            plan_codes=[plan_code] if plan_code else [],
                            upload=bool(session.get("can_submit_research")), selected_only=True,
                            detached_segments=p.get("segments") if action == "mtbf_resend" else None,
                            account=account, auto_site=site if automatic or flush else None,
                            auto_sn=(identity or {}).get("sn", ""), explicit=explicit)
                        if not automatic and not flush and context and state.get("pulled") and listing is not None:
                            cancelled(self._event)
                            result["robot"], listing = mtbf_sync.robot_step(store, context)
                    except (BridgeError, mtbf_sync.MtbfSyncError) as exc:
                        incident = getattr(exc, "incident", None) or new_incident()
                        logging.getLogger("rp1.platform").warning("mtbf.platform_sync_failed", exc_info=True,
                            extra={"incident": incident, "code": exc.code})
                        message = getattr(exc, "message", exc.code)
                        state = {"state": "error", "code": exc.code, "message": f"{message}（诊断编号 {incident}）"}
                    mtbf_sync.remember_status(store, mtbf_sync.platform_scope(account), "platform", state)
                    result["platform"] = state
                pending = mtbf_auto.count(store, site, account) + len(mtbf_flow.pending_scopes(store,site,account))
                if flush:
                    return {**result, "auto_pending": pending}
                if identity:
                    if explicit:
                        # Only a real active segment can restore an existing selection. SN is a guard.
                        if fixed_code:
                            plan_code = fixed_code
                        elif identity["conflict"] or p.get("sn") and identity["sn"] != p["sn"]:
                            plan_code = ""
                        identity = {**identity, "plan_code": plan_code, "matched_code": plan_code,
                                    "plan_label": "日常测试" if plan_code == mtbf_result.DAILY else
                                                  "MTBF · " + plan_code if plan_code else "请选择 MTBF 计划样品"}
                    else:
                        identity = mtbf_auto.resolve(identity, mtbf_sync.cached_plans(store, account=account),
                                                     active_code=fixed_code)
                        plan_code = identity["plan_code"]
                    if identity["sn"] and listing:
                        with store.lock:
                            restore = store.db.execute(
                                "SELECT 1 FROM mtbf_events WHERE robot_id=? AND on_robot=0 "
                                "AND json_extract(payload,'$.sn')=? LIMIT 1",
                                (context["robot_id"], identity["sn"])).fetchone()
                        if restore:
                            cancelled(self._event)
                            result["robot"], listing = mtbf_sync.robot_step(store, context, restore_sn=identity["sn"])
                view = mtbf_sync.view(store, robot_id=context["robot_id"] if context else None,
                                      plan_code=plan_code or None, listing=listing, offset=p.get("offset", 0),
                                      account=account, identity=identity, explicit=explicit)
                if explicit and follow and context and action != "mtbf_view" and not view.get("current"):
                    row = store.db.execute("SELECT summary FROM mtbf_projection_v1 WHERE segment_id=? AND robot_id=?",
                                           (follow, context["robot_id"])).fetchone()
                    if row:
                        ended = json.loads(row[0])
                        if (ended.get("ended_at") and (not identity or not identity["conflict"]
                                                      and ended["sn"] == identity["sn"])):
                            answer = mtbf_result.read(store, follow)
                            if answer:
                                ended["has_issue"] = answer["has_issue"]
                            if ended.get("end_fault") == "inference_paused":
                                ended["state_label"] = "推理暂停"
                            result["followed"] = ended
                return {**result, "mtbf": view | {"online": online, "auto_pending": pending, "identity": identity,
                                                   "target": str(getattr(self.client, "base_url", "")) if online else "",
                                                   "can_upload": online and bool(session.get("can_submit_research"))}}
        except mtbf_sync.MtbfSyncError as exc:
            error = NativePlatformError(exc.code)
            error.message = exc.message
            raise error from None

    def _factory_submit(self, p):
        if self.session().get("system") != "MFG":
            raise NativePlatformError("factory_mfg_only")
        owner = self._require("can_submit_factory")
        metadata, raw = result_upload(p["path"], source=p["source_id"], robot_id=p["robot_id"], kind=p["source_kind"],
                                      verified=p.get("verified") is True, completed=p.get("completed") is True,
                                      submit=True, reason=p["reason"], report_uploader=p.get("report_uploader"))
        partial = "selected_cases" in p
        if (partial or p.get("expected_sha256") is not None) and p.get("expected_sha256") != metadata["sha256"]:
            raise NativePlatformError("factory_csv_changed_since_preview")
        cancelled(self._event)
        from .factory_trace_upload import read_trace
        from .local_records import domain_guard
        from .upload_ledger import UploadLedger

        sn = self._csv_sn(raw)
        with closing(self._records_store()) as store, domain_guard(store, sn):
            system = self._check_factory_domain(store, sn, raw, metadata)
            with closing(self._factory_box(owner, metadata["source_id"])) as box:
                trace = read_trace(p["path"], raw)
                if partial:
                    metadata, raw, trace = self._freeze_selected_projects(store, sn, metadata, raw, trace, p["selected_cases"])
                elif p.get("freeze_local_evidence") is True:
                    if trace is None:
                        raise NativePlatformError("factory_trace_payload_required")
                    metadata = self._freeze_factory_evidence(store, sn, metadata, trace)
                cancelled(self._event)
                ledger = UploadLedger(store.directory)
                ledger.mark_superseded_outbox(box, sn)
                key = box.enqueue(self.client.base_url, owner, metadata, raw, trace_raw=trace)
                digest = hashlib.sha256(trace).hexdigest() if trace else None
                ledger.enqueue(sn, system, self.client.base_url, self.session()["user"], metadata, key, digest)
                ledger.mark_superseded_outbox(box, sn)
                receipts = self._drain_local(store, ledger, box, key, system, sn, owner)
                receipt = next((r["receipt"] for r in receipts if r["task_key"] == key), None)
                return {"task": {"task_id": key, "domain": "FACTORY", "status": "sent" if receipt else "pending",
                                 "owner_id": owner, "filename": metadata["filename"], "sha256": metadata["sha256"],
                                 "archive_id": receipt.get("id") if receipt else None,
                                 "trace_status": ("sent" if receipt else "pending") if digest else "none",
                                 "trace_sha256": digest, "selected_cases": metadata.get("selected_cases"),
                                 "original_csv_sha256": metadata.get("original_csv_sha256")}, "receipt": receipt,
                        **{k: v for r in receipts if r["task_key"] == key for k, v in r.items()
                           if k in {"evidence_status", "evidence_sha256", "message", "incident"}}}

    def _freeze_selected_projects(self, store, sn, metadata, raw, trace, selected_cases):
        from .factory_bridge import require_final_factory_results
        from .factory_result_summary import _json
        from .factory_trace_upload import select_project_rows, select_trace_projects

        raw = select_project_rows(raw, selected_cases)
        require_final_factory_results(raw)
        csv_sha = hashlib.sha256(raw).hexdigest()
        cases = sorted(selected_cases)
        metadata = {**metadata, "original_csv_sha256": metadata["sha256"], "sha256": csv_sha,
                    "size_bytes": len(raw), "selected_cases": cases}
        if trace is None:
            return metadata, raw, None
        scoped = select_trace_projects(json.loads(trace), cases, csv_sha)
        trace = _json(scoped).encode()
        return self._freeze_factory_evidence(store, sn, metadata, trace), raw, trace

    def _freeze_factory_evidence(self, store, sn, metadata, trace):
        from .factory_bridge import report_uploader_from_reason
        from .factory_evidence_bundle import build_bundle
        from .platform_settings import PlatformSettings

        bundle = build_bundle(
            store, sn, csv_sha256=metadata["sha256"], trace_sha256=hashlib.sha256(trace).hexdigest(),
            trace_version=json.loads(trace)["software_version"], selected_cases=metadata.get("selected_cases"),
            report_uploader=report_uploader_from_reason(metadata["reason"]),
            include_segment_sqlite=PlatformSettings(self.state_dir).values.get("include_segment_sqlite") is True,
            out_dir=store.directory / "evidence-bundles",
        )
        return {**metadata, "frozen_evidence": {"bundle_sha256": bundle.bundle_sha256, "bundle_bytes": bundle.bundle_bytes,
                                                "manifest_sha256": bundle.manifest_sha256}}

    def _records_store(self):
        from .factory_store import FactoryStore

        return FactoryStore(self.factory_directory, workstation_type=self.workstation_type)

    @staticmethod
    def _csv_sn(raw):
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        next(reader)
        return next(reader)[2]

    def _check_factory_domain(self, store, sn, raw, metadata):
        from .factory_preview import SIMULATED
        from .sn_plan import verify_upload

        system = self.session().get("system")
        if system != "MFG":
            raise NativePlatformError("factory_mfg_only")
        if store.sn_domain(sn)["system"] != system:
            raise NativePlatformError("sn_domain_mismatch")
        bound = store.report_identity(sn) or {}
        if bound.get("robot_id") and bound["robot_id"] != metadata["robot_id"]:
            raise NativePlatformError("factory_robot_identity_mismatch")
        simulated = (metadata["source_kind"] == "simulated" or SIMULATED.search(raw.decode("utf-8-sig"))
                     or bound.get("source_kind") == "simulated")
        if simulated and not (self.accept_simulated_for_testing and metadata["source_kind"] == "simulated"):
            raise NativePlatformError("simulated_not_accepted")
        rows = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
        next(rows)
        verify_upload(store, self.client, sn, next(rows)[3])
        return system

    def _drain_local(self, store, ledger, box, key, system, sn, owner):
        from .upload_ledger import RECEIPT_STATES, private_db

        # A queued CSV can be retried under newer software. Preserve the producer
        # version before the acknowledged trace payload is released by the outbox.
        frozen = box.db.execute("SELECT json_extract(CAST(trace_payload AS TEXT),'$.software_version') FROM tasks WHERE task_key=?",
                                (key,)).fetchone()
        if frozen and isinstance(frozen[0], str):
            with private_db(ledger.path) as db:
                db.execute("INSERT OR IGNORE INTO evidence_trace_versions VALUES(?,?)", (key, frozen[0]))
        ledger.update(key, "uploading")
        def accept(receipt):
            store.lock_sn_domain(sn, system, owner)
            ledger.update(key, RECEIPT_STATES[receipt["status"]], receipt=receipt)

        try:
            receipts = box.drain(self.client, task_key=key, on_receipt=accept)
        except BridgeError as exc:
            saved = box.db.execute("SELECT receipt FROM tasks WHERE task_key=?", (key,)).fetchone()
            receipt = json.loads(saved[0]) if saved and saved[0] else None
            if receipt:
                store.lock_sn_domain(sn, system, owner)
            ledger.update(key, "failed", last_error=exc.code, receipt=receipt)
            raise
        if system == "MFG" and receipts:
            from .factory_evidence_upload import submit_evidence

            for ack in receipts:
                ack.update(submit_evidence(self, store, ledger, key))
        return receipts

    def _retry_factory(self, box, key):
        from .factory_evidence_upload import submit_evidence
        from .local_records import domain_guard
        from .upload_ledger import UploadLedger, private_db

        item = box.db.execute("SELECT metadata,payload,trace_sha256,owner_id FROM tasks WHERE task_key=?", (key,)).fetchone()
        meta, raw, trace, owner = item
        if raw is None:
            with closing(self._records_store()) as store:
                ledger = UploadLedger(store.directory)
                with private_db(ledger.path) as db:
                    row = db.execute("SELECT sn FROM upload_ledger WHERE task_key=?", (key,)).fetchone()
                if not row:
                    raise NativePlatformError("task_owner_or_destination_mismatch")
                with domain_guard(store, row["sn"]):
                    return [submit_evidence(self, store, ledger, key, resume=True)]
        sn, meta = self._csv_sn(raw), json.loads(meta)
        with closing(self._records_store()) as store, domain_guard(store, sn):
            system = self._check_factory_domain(store, sn, raw, meta)
            ledger = UploadLedger(store.directory)
            ledger.enqueue(sn, system, self.client.base_url, self.session()["user"], meta, key, trace)
            return self._drain_local(store, ledger, box, key, system, sn, owner)

    def _export(self, export_id):
        folder = self.state_dir / "exports" / uid(export_id)
        if folder.is_symlink() or (folder / "raw.csv").is_symlink() or (folder / "manifest.json").is_symlink():
            raise NativePlatformError("invalid_export_path")
        meta = json.loads(private_file(folder / "manifest.json", MAX_METADATA_BYTES + 8192))
        path = folder / "raw.csv"
        if meta.get("export_id") != str(export_id) or path.stat().st_size != meta["size_bytes"] or sha256_file(path, self._event) != meta["sha256"]:
            raise NativePlatformError("export_evidence_changed")
        return {**meta, "path": str(path)}

    def _verification(self, p, context):
        value = p.get("verification")
        required = VERIFY_KEYS - {"discrepancy_reason"}
        if not isinstance(value, dict) or set(value) - VERIFY_KEYS or not required <= value.keys():
            raise NativePlatformError("explicit_research_verification_required")
        value = {key: item.strip() if isinstance(item, str) else item for key, item in value.items()}
        if any(not isinstance(value.get(k), str) or not value[k].strip() for k in ("tester", "notes")) or value.get("verdict") not in {"passed", "failed", "blocked"}:
            raise NativePlatformError("explicit_research_verification_required")
        if len(value["tester"]) > 100 or len(value["notes"]) > 1000 or not isinstance(value.get("discrepancy_reason", ""), str) or len(value.get("discrepancy_reason", "")) > 1000:
            raise NativePlatformError("research_verification_too_long")
        value["station_id"] = uid(value["station_id"])
        if value["station_id"] != context["station_id"]:
            raise NativePlatformError("verification_station_context_mismatch")
        start, end = timestamp(value["declared_started_at"]), timestamp(value["declared_ended_at"])
        if start is None or end is None or end < start:
            raise NativePlatformError("invalid_declared_time")
        for name in ("declared_active_seconds", "declared_completed_cycles", "declared_exception_count"):
            number = value[name]
            maximum = 315360000 if name == "declared_active_seconds" else 2147483647
            if isinstance(number, bool) or not isinstance(number, (float, int)) or not 0 <= number <= maximum:
                raise NativePlatformError("explicit_research_numbers_required")
        if value["declared_active_seconds"] > (end - start).total_seconds() + .001:
            raise NativePlatformError("invalid_declared_time")
        if any(type(value[k]) is not int for k in ("declared_completed_cycles", "declared_exception_count")):
            raise NativePlatformError("explicit_research_numbers_required")
        if not p.get("reason") or not isinstance(p["reason"], str) or len(p["reason"]) > 300:
            raise NativePlatformError("submission_reason_required")
        value["reason"] = p["reason"].strip()
        return value

    def _enqueue_research(self, p):
        owner = self._require("can_submit_research")
        if p.get("verified") is not True or p.get("completed") is not True:
            raise NativePlatformError("explicit_verified_completed_submit_required")
        context = p.get("context")
        if not isinstance(context, dict) or set(context) != CONTEXT_KEYS:
            raise NativePlatformError("complete_research_context_required")
        context = {key: uid(value) for key, value in context.items()}
        verification = self._verification(p, context)
        export = self._export(p["export_id"])
        if export.get("source_kind") != "ros2":
            raise NativePlatformError("research_requires_real_source")
        for key in ("test_name", "actual_object"):
            if not isinstance(p.get(key), str) or not p[key].strip() or len(p[key]) > 200:
                raise NativePlatformError("research_identity_required")
        metadata = {"export_id": export["export_id"], "path": export["path"], "filename": export["filename"], "sha256": export["sha256"],
                    "size_bytes": export["size_bytes"], "context": context, "verification": verification,
                    "test_name": p["test_name"].strip(), "actual_object": p["actual_object"].strip(), "reason": p["reason"].strip()}
        fingerprint = hashlib.sha256(canonical({"owner": owner, "url": self.client.base_url, "domain": "RESEARCH", **metadata}).encode()).hexdigest()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT task_id FROM tasks WHERE owner_id=? AND url=? AND fingerprint=? AND status!='sent'", (owner, self.client.base_url, fingerprint)).fetchone()
            if old:
                return {"task_id": old["task_id"]}
            rows = db.execute("SELECT metadata FROM tasks WHERE status!='sent'").fetchall()
            if len(rows) >= 128 or sum(json.loads(row["metadata"])["size_bytes"] for row in rows) + export["size_bytes"] > self.max_pending_bytes:
                raise NativePlatformError("research_outbox_full")
            task_id = str(uuid4())
            db.execute("INSERT INTO tasks(task_id,owner_id,url,domain,source_recording_id,fingerprint,status,metadata,created_at) VALUES(?,?,?,'RESEARCH',?,?,'pending',?,?)",
                       (task_id, owner, self.client.base_url, export["recording_id"], fingerprint, canonical(metadata), datetime.now(timezone.utc).isoformat()))
        return {"task_id": task_id}

    def _update(self, task_id, **values):
        allowed = {"status", "metadata", "archive_id", "last_error"}
        if not values or set(values) - allowed:
            raise NativePlatformError("invalid_task_update")
        with self._db() as db:
            db.execute("UPDATE tasks SET " + ",".join(key + "=?" for key in values) + " WHERE task_id=?", [*values.values(), task_id])

    def _task(self, row):
        meta = json.loads(row["metadata"])
        return {"task_id": row["task_id"], "domain": "RESEARCH", "status": row["status"], "owner_id": row["owner_id"],
                "source_recording_id": row["source_recording_id"], "filename": meta["filename"], "sha256": meta["sha256"],
                "archive_id": row["archive_id"], "last_error": row["last_error"]}

    def _tasks(self):
        owner = self._require()
        with self._db() as db:
            result = [self._task(row) for row in db.execute(
                "SELECT * FROM tasks WHERE owner_id=? AND url=? AND (status!='sent' OR task_id IN "
                "(SELECT task_id FROM tasks WHERE owner_id=? AND url=? AND status='sent' ORDER BY created_at DESC LIMIT 512)) "
                "ORDER BY created_at DESC", (owner, self.client.base_url, owner, self.client.base_url),
            )]
        ledger_states = {}
        if self.session().get("system") == "MFG":
            result = []
            if (self.factory_directory / "upload-ledger.sqlite").is_file():
                from .upload_ledger import UploadLedger, private_db

                with private_db(UploadLedger(self.factory_directory).path) as db:
                    ledger_states = {r["task_key"]: r for r in db.execute(
                        """SELECT l.task_key,l.status,EXISTS(SELECT 1 FROM evidence_tasks e
                           WHERE e.task_key=l.task_key AND e.status='uploading') AS evidence_pending
                           FROM upload_ledger l WHERE l.account_id=? AND l.platform_url=?""", (owner, self.client.base_url))}
        for directory in self._factory_directories(owner):
            for path in sorted(directory.glob("*/outbox.sqlite"))[:100]:
                box = Outbox(path)
                try:
                    for row in box.db.execute("SELECT * FROM tasks WHERE owner_id=? AND platform_url=?", (owner, self.client.base_url)):
                        meta = json.loads(row[3])
                        receipt = json.loads(row[9]) if row[9] else {}
                        status = "upgrade_required" if row[8] == "upload_version_too_old" else row[6]
                        ledger_row = ledger_states.get(row[0])
                        if ledger_row and ledger_row["status"] == "superseded":
                            status = "superseded"
                        elif meta.get("selected_cases") and status == "sent" and ledger_row and ledger_row["evidence_pending"]:
                            status = "evidence_uploading"
                        result.append({"task_id": row[0], "domain": "FACTORY", "status": status, "owner_id": owner, "source_id": meta["source_id"],
                                       "selected_cases": meta.get("selected_cases"), "original_csv_sha256": meta.get("original_csv_sha256"),
                                       "filename": meta["filename"], "sha256": meta["sha256"], "archive_id": receipt.get("id"), "last_error": row[8],
                                       "trace_status": ("sent" if row[13] else "pending") if row[12] else "none", "trace_sha256": row[12]})
                finally:
                    box.close()
        return result

    def _check_archive(self, detail, meta, owner):
        if (detail.get("sha256") != meta["sha256"] or detail.get("size_bytes") != meta["size_bytes"]
                or detail.get("data_domain") != "RESEARCH" or detail.get("origin") != "HISTORY"
                or detail.get("is_owner") is not True or str(detail.get("owner_public_id")) != owner):
            raise NativePlatformError("archive_identity_or_owner_mismatch")
        archive_id = uid(detail.get("id"))
        execution_uuid = uid(detail.get("execution_uuid"))
        identity = meta.get("archive_identity")
        if identity and (archive_id != identity["id"] or execution_uuid != identity["execution_uuid"]):
            raise NativePlatformError("archive_identity_or_owner_mismatch")

    def _check_submission_evidence(self, detail, meta):
        classification = detail.get("classification")
        actual = classification if isinstance(classification, dict) else None
        if (not isinstance(actual, dict) or any(str(actual.get(key)) != value for key, value in meta["context"].items())
                or detail.get("test_name") != meta["test_name"] or detail.get("actual_object") != meta["actual_object"]):
            raise NativePlatformError("archive_context_conflict", 409)
        verification = detail.get("current_verification")
        if not isinstance(verification, dict):
            raise NativePlatformError("archive_verification_conflict", 409)
        for key, expected in meta["verification"].items():
            # reason is an audit column; discrepancy_reason is server-derived.
            if key in {"reason", "discrepancy_reason"}:
                continue
            actual_value = verification.get(key, "" if key == "discrepancy_reason" else None)
            if key in {"declared_started_at", "declared_ended_at"}:
                equal = timestamp(actual_value) == timestamp(expected)
            else:
                equal = actual_value == expected
            if not equal:
                raise NativePlatformError("archive_verification_conflict", 409)

    def _process_research(self, task_id):
        owner = self._require("can_submit_research")
        with self._db() as db:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (uid(task_id),)).fetchone()
        if row is None or row["owner_id"] != owner or row["url"] != self.client.base_url:
            raise NativePlatformError("task_owner_or_destination_mismatch")
        meta = json.loads(row["metadata"])
        archive_id = row["archive_id"]
        try:
            path = Path(meta["path"])
            if path.is_symlink() or path.stat().st_size != meta["size_bytes"] or sha256_file(path, self._event) != meta["sha256"]:
                raise NativePlatformError("export_evidence_changed")
            self._require("can_submit_research")
            if archive_id:
                detail = self.client.call("GET", f"/api/v1/archives/{uid(archive_id)}")
                if uid(detail.get("id")) != archive_id:
                    raise NativePlatformError("archive_identity_or_owner_mismatch")
            else:
                created = self.client.call("POST", "/api/v1/archive-imports", payload={
                    "data_domain": "RESEARCH", "filename": meta["filename"], "size_bytes": meta["size_bytes"], "sha256": meta["sha256"],
                    "test_name": meta["test_name"], "actual_object": meta["actual_object"], "station_id": meta["verification"]["station_id"], "classification": None,
                }, key=task_id + ":create")
                detail = created["archive"]
                self._check_archive(detail, meta, owner)
                archive_id = uid(detail["id"])
                meta["archive_identity"] = {"id": archive_id, "execution_uuid": uid(detail["execution_uuid"])}
                self._update(task_id, archive_id=archive_id, metadata=canonical(meta))
            self._check_archive(detail, meta, owner)
            if detail.get("submission_status") not in {"PENDING", "APPROVED"}:
                from .chunked_upload import ChunkedUploader

                def validate(value):
                    self._require("can_submit_research")
                    self._check_archive(value, meta, owner)

                uploader = ChunkedUploader(self.client, chunk_bytes=CHUNK_BYTES)
                detail = uploader.transfer(
                    f"/api/v1/archives/{archive_id}", detail, path, meta["sha256"], task_id, self._event,
                    processing_key="processing_state", validate=validate,
                    progress_cb=lambda *_: self._update(task_id, status="uploading", last_error=""),
                    on_validating=lambda: self._update(task_id, status="validating", last_error=""),
                )
                if detail.get("processing_state") != "READY":
                    return {"task": {**self._task(row), "archive_id": archive_id, "status": "validating"}, "archive": detail}
                frozen = meta.get("intake")
                if not (frozen and int(detail.get("submission_revision") or 0) > frozen["expected_submission_revision"]):
                    if frozen is None:
                        frozen = {"verification": {**meta["verification"], "expected_revision": int(detail["revision"])}, "context": meta["context"],
                                  "expected_submission_revision": int(detail.get("submission_revision") or 0)}
                        meta["intake"] = frozen
                        self._update(task_id, metadata=canonical(meta))
                    detail = self.client.call("POST", f"/api/v1/archives/{archive_id}/verify-and-submit", payload=frozen, key=task_id + ":intake")
                    self._check_archive(detail, meta, owner)
            if not detail.get("submission_id") or detail.get("submission_status") not in {"PENDING", "APPROVED", "REJECTED"}:
                raise NativePlatformError("archive_submission_unconfirmed")
            uid(detail["submission_id"])
            revision = detail.get("submission_revision")
            if type(revision) is not int or revision < 1 or (meta.get("intake") and revision <= meta["intake"]["expected_submission_revision"]):
                raise NativePlatformError("archive_submission_unconfirmed")
            self._check_submission_evidence(detail, meta)
            self._update(task_id, status="sent", last_error="")
            return {"task": {**self._task(row), "archive_id": archive_id, "status": "sent"}, "archive": detail}
        except OSError:
            # Frozen evidence is required for safe retry; never recreate it from
            # a changed live recording or let one missing file block later tasks.
            self._update(task_id, status="blocked", last_error="export_evidence_unavailable")
            raise NativePlatformError("export_evidence_unavailable") from None
        except BridgeError as exc:
            status = "blocked" if permanent_submission_error(exc) else (
                "pending" if row["status"] == "blocked" else None
            )
            self._update(task_id, last_error=exc.code, **({"status": status} if status else {}))
            raise

    def _retry(self, task_id=None):
        self._require()
        items = [item for item in self._tasks() if item["status"] not in {"sent", "superseded"}
                 and (item["task_id"] == task_id if task_id is not None else item["status"] != "blocked")]
        if task_id is not None and not items:
            # Never silently retry another task when the selection is stale/foreign.
            if not any(item["task_id"] == task_id for item in self._tasks()):
                raise NativePlatformError("task_owner_or_destination_mismatch")
        results = []
        for item in items[:10]:
            cancelled(self._event)
            try:
                if item["domain"] == "RESEARCH":
                    results.append(self._process_research(item["task_id"]))
                else:
                    self._require("can_submit_factory")
                    if self.session().get("system") != "MFG":
                        raise NativePlatformError("factory_mfg_only")
                    box = self._factory_box(item["owner_id"], item["source_id"])
                    try:
                        results.extend(self._retry_factory(box, item["task_id"]))
                    finally:
                        box.close()
            except BridgeError as exc:
                if task_id is not None or not permanent_submission_error(exc):
                    raise
        return {"items": self._tasks(), "results": results}
