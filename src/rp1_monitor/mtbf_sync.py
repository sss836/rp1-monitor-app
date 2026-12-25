"""MTBF run records on this desktop: union of the robot run journal, this desktop and the platform.

Events are immutable and content-addressed (``mtbf_events``), so every end keeps the union and it
does not matter which desktop meets which robot first. The selected sample's measured time counts
immediately. Operator observations are local and separate from the v1 journal.

- Robot: the observer's journal, read and (after a reimage) restored through the station
  ``mtbf-journal`` route. Starting and ending a run segment use the observer's
  ``/api/v1/mtbf/runs`` through the same tunnel; ending only ends the recording, never a policy.
- Platform: ``/api/v1/mtbf-runs`` with the research session. Without a session only the robot and
  this desktop are synced; pending events go up at the first sync after login.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import stat
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlencode
from uuid import UUID

import httpx

from . import mtbf_events as core
from . import mtbf_result
from .deploy_policy import station_headers
from .factory_client import FactoryClient, FactoryClientError, _local_url

# Sync metadata, not test records: no column is called ``sn``, so the record-change triggers of
# ``local_records.initialize_index`` never treat these tables as sample records.
SCHEMA = """
CREATE TABLE IF NOT EXISTS mtbf_events (
    event_id TEXT PRIMARY KEY, segment_id TEXT NOT NULL, robot_id TEXT NOT NULL, plan_code TEXT NOT NULL,
    payload TEXT NOT NULL, on_robot INTEGER NOT NULL DEFAULT 0, on_backend INTEGER NOT NULL DEFAULT 0,
    backend_error TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS mtbf_events_robot ON mtbf_events(robot_id);
CREATE INDEX IF NOT EXISTS mtbf_events_plan ON mtbf_events(plan_code);
CREATE INDEX IF NOT EXISTS mtbf_events_segment ON mtbf_events(segment_id);
CREATE TABLE IF NOT EXISTS mtbf_cursors (
    side TEXT NOT NULL, scope TEXT NOT NULL, journal TEXT NOT NULL, position INTEGER NOT NULL,
    tail TEXT NOT NULL, checked_at TEXT NOT NULL, PRIMARY KEY(side, scope));
CREATE TABLE IF NOT EXISTS mtbf_projection_v1 (
    segment_id TEXT PRIMARY KEY, robot_id TEXT NOT NULL, plan_code TEXT NOT NULL, summary TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS mtbf_projection_plan ON mtbf_projection_v1(plan_code);
CREATE INDEX IF NOT EXISTS mtbf_projection_robot ON mtbf_projection_v1(robot_id);
CREATE TRIGGER IF NOT EXISTS mtbf_invalidate_insert_v1 AFTER INSERT ON mtbf_events
BEGIN DELETE FROM mtbf_projection_v1 WHERE segment_id=NEW.segment_id; END;
CREATE TRIGGER IF NOT EXISTS mtbf_invalidate_delete_v1 AFTER DELETE ON mtbf_events
BEGIN DELETE FROM mtbf_projection_v1 WHERE segment_id=OLD.segment_id; END;
CREATE TRIGGER IF NOT EXISTS mtbf_invalidate_update_v1 AFTER UPDATE OF payload,segment_id ON mtbf_events
BEGIN DELETE FROM mtbf_projection_v1 WHERE segment_id IN (OLD.segment_id,NEW.segment_id); END;
CREATE INDEX IF NOT EXISTS mtbf_pending ON mtbf_events(on_backend,plan_code,robot_id);
CREATE TABLE IF NOT EXISTS mtbf_auto_segments (
    segment_id TEXT PRIMARY KEY, robot_id TEXT NOT NULL, serial TEXT NOT NULL,
    plan_code TEXT NOT NULL, site TEXT NOT NULL, owner TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mtbf_start_intent (
    robot_id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mtbf_taking(segment_id TEXT PRIMARY KEY,robot_id TEXT,site TEXT,owner TEXT,data TEXT);
CREATE TABLE IF NOT EXISTS mtbf_hold(segment_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS mtbf_versions(owner TEXT,segment_id TEXT,id TEXT,data TEXT,PRIMARY KEY(owner,id));
CREATE TABLE IF NOT EXISTS mtbf_conflicts(owner TEXT,segment_id TEXT,plan_code TEXT,serial TEXT,id TEXT,data TEXT,
    PRIMARY KEY(owner,segment_id));
CREATE TABLE IF NOT EXISTS mtbf_parts(segment_id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mtbf_flow(id TEXT NOT NULL, segment_id TEXT NOT NULL, owner TEXT NOT NULL,
    data TEXT NOT NULL, local INTEGER NOT NULL, synced INTEGER NOT NULL, PRIMARY KEY(id,owner));
CREATE INDEX IF NOT EXISTS mtbf_flow_segment ON mtbf_flow(segment_id);
CREATE TABLE IF NOT EXISTS mtbf_backups(owner TEXT, segment_id TEXT, digest TEXT,
    PRIMARY KEY(owner, segment_id, digest));
CREATE TABLE IF NOT EXISTS mtbf_stats(owner TEXT, plan_code TEXT, serial TEXT, data TEXT,
    PRIMARY KEY(owner,plan_code,serial));
CREATE TABLE IF NOT EXISTS mtbf_copies (
    identifier TEXT NOT NULL, digest TEXT NOT NULL, robot_id TEXT NOT NULL,
    kind TEXT NOT NULL, bytes INTEGER NOT NULL, path TEXT NOT NULL, copied_at TEXT NOT NULL,
    PRIMARY KEY(identifier,digest,robot_id));
CREATE TABLE IF NOT EXISTS mtbf_plans (plan_code TEXT PRIMARY KEY, payload TEXT NOT NULL, checked_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mtbf_status (
    scope TEXT NOT NULL, side TEXT NOT NULL, at TEXT NOT NULL, detail TEXT NOT NULL, PRIMARY KEY(scope, side));
"""
BATCH = 256
ROBOT_PAGE = 2000
PLATFORM_PAGE = 1000
# Sealing a long run includes checkpointing SQLite and hashing the complete file on the robot.
SEAL_TIMEOUT = 600
RUNS_PATH = "/api/v1/mtbf/runs"
BASE = "/api/v1/mtbf-runs"
RUN_FIELDS = ("segment_id", "robot_id", "source_kind", "sn", "plan_code", "action", "scene", "operator", "station")
RUN_STATES = ("recording", "sealed", "interrupted", "fault")
CONTEXT_FIELDS = ("robot_id", "relay_url", "station_url", "station_token_file")
RECENT = 20


class MtbfSyncError(ValueError):
    """A reason the executor can act on; ``code`` is stable for the desktop UI."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def start_request(run):
    """The observer's ``MtbfRunStart`` body, checked here so the executor gets a clear message."""
    if not isinstance(run, dict) or set(run) != set(RUN_FIELDS):
        raise ValueError("开始运行段需要计划、动作和场景")
    body = {name: run[name].strip() if isinstance(run[name], str) else run[name] for name in RUN_FIELDS}
    try:
        if str(UUID(body["segment_id"])) != body["segment_id"]:
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise ValueError("运行段编号无效") from None
    if not isinstance(body["robot_id"], str) or not core.ROBOT_ID.fullmatch(body["robot_id"]):
        raise ValueError("机器人编号无效")
    if body["source_kind"] not in ("ros2", "simulated"):
        raise ValueError("数据来源无效")
    if body["action"] not in core.ACTIONS:
        raise ValueError("请选择走路、跑步、站立、跳舞或特技")
    if not body["plan_code"]:
        raise ValueError("请选择或填写计划样品编号")
    if not all(core._text(body[name], limit) for name, limit in core.TEXT_LIMITS.items()):
        raise ValueError("SN、计划编号、场景、执行人或工位过长，或含控制字符（场景最多200字）")
    return body


def partial_name(robot_id, identifier, kind, expected, length):
    """Never use a remote file name. Bind resume to the entire immutable manifest."""
    digest = hashlib.sha256(core.canonical([robot_id, identifier, kind, expected, length])).hexdigest()
    return ".mtbf-" + digest + ".part"


class RobotMtbfClient(FactoryClient):
    """The observer's MTBF run routes, directly through a tunnel; no policy or motor command."""

    @staticmethod
    def _status(response):
        if 200 <= response.status_code < 300:
            return
        detail = ""
        if response.status_code in {409, 507}:
            # The observer's own reason (for example "已有运行段在记录"), bounded and plain text.
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > 4096:
                    break
            try:
                value = json.loads(bytes(body)).get("detail")
            except (ValueError, AttributeError):
                value = None
            if isinstance(value, str) and core._text(value, 300, required=True):
                detail = value
        message = {
            404: "采集端没有该运行段，或采集端早于0.4.3、尚不支持MTBF运行记录",
            409: detail or "运行段状态已变化；请同步后核对当前运行段",
            422: "运行段请求格式无效；请核对计划、动作和场景",
            507: detail or "采集端磁盘不足或运行日志不可写；已有原始数据保留",
        }.get(response.status_code, "采集端MTBF运行请求未成功；请核对采集端状态")
        status = response.status_code if response.status_code in {404, 409, 422, 507} else 502
        raise FactoryClientError(message, status)

    def _run(self, value, segment_id=None):
        if (not isinstance(value, dict) or not isinstance(value.get("segment_id"), str)
                or value.get("state") not in RUN_STATES or value.get("action") not in (*core.ACTIONS, "PENDING")):
            raise FactoryClientError("采集端返回的MTBF运行段格式无效")
        self._check_identity(value)
        if segment_id is not None and value["segment_id"] != str(segment_id):
            raise FactoryClientError("采集端返回了其他运行段；已有记录保留", 409)
        return value

    def mark(self, robot_id):
        with self._client() as client:
            self._probe(client)
            if (self.robot_id, self.source_kind) != (robot_id, "ros2"):
                raise FactoryClientError("机器人身份已经变化，请重新连接", 409)
            try:
                result = self._json(client, "POST", "/api/v1/mtbf/incidents")
            except FactoryClientError as error:
                if error.status_code == 404:
                    raise FactoryClientError("当前采集端没有取证功能，请升级至 0.4.4 或更新版本", 409) from None
                raise
            self._check_identity(result)
            if str(UUID(str(result.get("incident_id")))) != result.get("incident_id"):
                raise FactoryClientError("采集端返回的取证编号无效")
            return result

    def save_copy(self, robot_id, identifier, kind, expected, length, directory):
        """Native station only. No remote path or remote file name is ever accepted."""
        identifier = str(UUID(str(identifier)))
        if kind not in {"incident", "run"} or not core.HEX64.fullmatch(expected or ""):
            raise ValueError("缺少取证编号或摘要")
        if type(length) is not int or not 0 < length <= core.MAX_COPY_BYTES:
            raise ValueError("文件清单长度无效")
        incident = kind == "incident"
        directory.mkdir(mode=0o700, exist_ok=True)
        if (directory.is_symlink() or directory.stat().st_mode & 0o077
                or directory.stat().st_uid != os.getuid()):
            raise ValueError("本地证据目录权限无效")
        name = identifier + ("." + expected[:12]) + (".jsonl.gz" if incident else ".sqlite")
        target = directory / name
        if target.is_symlink():
            raise ValueError("取证目标不能是符号链接")
        result = {"path": str(target), "sha256": expected, "bytes": length}
        if target.exists():
            check = hashlib.sha256()
            with target.open("rb") as local:
                if os.fstat(local.fileno()).st_size != length:
                    raise ValueError("本地原件长度与设备清单不一致，已保留原文件")
                for block in iter(lambda: local.read(262144), b""):
                    check.update(block)
            if check.hexdigest() == expected:
                return result
            raise ValueError("本地同名文件内容不一致，已保留原文件")
        partial = directory / partial_name(robot_id, identifier, kind, expected, length)
        with self._client() as client:
            self._probe(client)
            if (self.robot_id, self.source_kind) != (robot_id, "ros2"):
                raise ValueError("核对失败，机器人身份或来源已变化")
            route = "/api/v1/mtbf/incidents" if incident else RUNS_PATH
            url = f"{self.url}{route}/{identifier}/data"
            fd = os.open(partial, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, "r+b") as stream:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise ValueError("该证据正在下载，请等待本机任务完成") from None
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or info.st_size > length or not os.path.samestat(info, partial.lstat())):
                    raise ValueError("续传临时文件属性异常，未继续下载")
                size = info.st_size
                if shutil.disk_usage(directory).free < length - size + (512 << 20):
                    if not size:
                        partial.unlink()
                    raise ValueError("工位剩余空间不足，请先备份已有文件")
                digest = hashlib.sha256()
                for block in iter(lambda: stream.read(262144), b""):
                    digest.update(block)
                # Bound idle reads, not total elapsed time. Re-probe before resuming a broken stream.
                for attempt in range(3):
                    if size == length:
                        break
                    if attempt:
                        self._probe(client)
                    headers = {"Accept-Encoding": "identity"}
                    if size:
                        headers["Range"] = f"bytes={size}-"
                    try:
                        with client.stream("GET", url, headers=headers, timeout=httpx.Timeout(10, read=60)) as response:
                            self._status(response)
                            if response.status_code == 206:
                                if response.headers.get("Content-Range") != f"bytes {size}-{length-1}/{length}":
                                    raise ValueError("设备续传范围与文件清单不一致，保留已有下载片段")
                            elif response.status_code == 200:
                                # Older agents may ignore Range. Never concatenate a full response.
                                stream.seek(0)
                                stream.truncate()
                                digest, size = hashlib.sha256(), 0
                            else:
                                raise ValueError("设备未返回文件内容")
                            for block in response.iter_bytes(65536):
                                if size + len(block) > length:
                                    raise ValueError("设备文件超出清单大小，未保存")
                                stream.write(block)
                                digest.update(block)
                                size += len(block)
                        if size == length or incident:
                            break
                    except httpx.HTTPError as exc:
                        if attempt == 2:
                            raise ValueError("连接中断，已保留未核验片段，请连接原机器人后重试") from exc
                    finally:
                        stream.flush()
                        os.fsync(fd)
                if size != length:
                    raise ValueError("文件不完整，请再次点击下载以续传")
                if digest.hexdigest() != expected:
                    partial.unlink()
                    raise ValueError("证据文件 SHA256 不符，未发布到本机证据目录。请重新下载")
                if not os.path.samestat(info, partial.lstat()) or os.fstat(fd).st_size != length:
                    raise ValueError("续传文件已变化，未保存")
                os.link(partial, target, follow_symlinks=False)
                partial.unlink()
                folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(folder)
                finally:
                    os.close(folder)
        return result

    def incident_page(self, robot_id, offset):
        with self._client() as client:
            self._probe(client)
            if (self.robot_id, self.source_kind) != (robot_id, "ros2"):
                raise FactoryClientError("机器人身份已变更，请重新同步核对", 409)
            data = self._json(client, "GET", "/api/v1/mtbf/incidents", params={"offset":offset, "limit":50})
            self._check_identity(data)
            if type(data.get("total")) is not int or not isinstance(data.get("items"), list) or len(data["items"]) > 50:
                raise FactoryClientError("取证目录格式无效")
            for item in data["items"]:
                self._check_identity(item)
                if (str(UUID(str(item.get("incident_id")))) != item["incident_id"]
                        or not core.HEX64.fullmatch(item.get("sha256") or "")
                        or type(item.get("bytes")) is not int or not 0 < item["bytes"] <= core.MAX_COPY_BYTES):
                    raise FactoryClientError("取证目录缺少身份或完整性信息")
            return {"robot_id":robot_id, "items":data["items"], "offset":offset, "total":data["total"]}

    def runs(self):
        with self._client() as client:
            self._probe(client)
            result = self._json(client, "GET", RUNS_PATH)
            segments = result.get("segments")
            while result.get("next_offset") is not None:
                after=result["next_offset"]
                if not isinstance(segments,list) or type(after) is not int or after!=len(segments) or not after:
                    raise FactoryClientError("运行段分页异常")
                following=self._json(client,"GET",RUNS_PATH+"?offset="+str(after))
                if (following.get("snapshot")!=result.get("snapshot") or not following.get("segments")
                        or following.get("active_segment_id")!=result.get("active_segment_id")):
                    raise FactoryClientError("运行段已变化，请重新同步")
                segments.extend(following["segments"])
                result["confirmed"].update(following["confirmed"])
                result["next_offset"]=following.get("next_offset")
            if not isinstance(segments, list):
                raise FactoryClientError("采集端MTBF运行段列表格式无效")
            result["segments"] = [self._run(segment) for segment in segments]
            active = result.get("active_segment_id")
            if active is not None and active not in {segment["segment_id"] for segment in segments}:
                raise FactoryClientError("采集端MTBF运行段列表格式无效")
            return result

    def task(self, task_id, body):
        with self._client() as client:
            self._probe(client)
            if self.robot_id != body.get("robot_id") or self.source_kind != "ros2":
                raise FactoryClientError("离线任务身份已变更", 409)
            reply=self._json(client, "POST", "/api/v1/mtbf/sessions/" + str(UUID(task_id)),
                              json=body, timeout=httpx.Timeout(10, read=SEAL_TIMEOUT))
            return reply

    def start(self, run, *, offline=False):
        try:
            body = start_request(run)
        except ValueError as exc:
            raise FactoryClientError(str(exc), 422) from None
        with self._client() as client:
            self._probe(client)
            self._check_identity(body)
            result = self._run(self._json(client, "POST", "/api/v1/mtbf/sessions" if offline else RUNS_PATH, json=body), body["segment_id"])
            if any(result.get(name) != value for name, value in body.items()):
                raise FactoryClientError("采集端返回的计划、动作或场景与开始请求不一致", 409)
            return result

    def end(self, segment_id, reason="normal", *, target=None):
        """End exactly this run segment's recording; the robot keeps running its policy."""
        identifier = str(UUID(str(segment_id)))
        if reason not in ("normal", "interrupted"):
            raise FactoryClientError("结束原因无效", 422)
        with self._client() as client:
            self._probe(client)
            if target is not None:
                listing = self._json(client, "GET", RUNS_PATH)
                if listing.get("next_offset") is not None:
                    listing = self.runs()
                try:
                    check_end({"robot_id": self.robot_id}, listing, target["plan_code"], identifier, target["sn"])
                except MtbfSyncError as error:
                    raise FactoryClientError(error.message, 409) from None
            path = f"{RUNS_PATH}/{identifier}/end"
            result = self._run(self._json(client, "POST", path, json={"reason": reason},
                                          timeout=httpx.Timeout(10, read=SEAL_TIMEOUT)), identifier)
            if result["state"] == "recording" or result.get("ended_at") is None:
                raise FactoryClientError("采集端尚未确认运行段结束；请同步后核对", 409)
            return result


def robot_context(value):
    """The connected robot as the station knows it, or None (not connected / not a real robot)."""
    if not value:
        return None
    context = {name: value.get(name) for name in CONTEXT_FIELDS} if isinstance(value, dict) else {}
    if (not context or not all(isinstance(item, str) and item for item in context.values())
            or not core.ROBOT_ID.fullmatch(context["robot_id"])):
        raise MtbfSyncError("mtbf_robot_required", "机器人连接信息不完整，请在设备连接中重新接入机器人")
    try:
        _local_url(context["station_url"])
    except ValueError:
        raise MtbfSyncError("mtbf_robot_required", "本机工作站地址无效，请重新启动上位机") from None
    return context


def _station(context, path, body, timeout):
    request = {"robot_id": context["robot_id"], "relay_url": context["relay_url"], **body}
    try:
        with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            response = client.post(_local_url(context["station_url"]) + path, headers=station_headers(context),
                                   json=request)
    except httpx.HTTPError:
        raise MtbfSyncError("mtbf_robot_unavailable", "本机工作站或机器人连接不可用，请重新连接机器人后同步") from None
    if response.status_code != 200:
        try:
            detail = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        raise MtbfSyncError("mtbf_robot_unavailable", detail if isinstance(detail, str)
                            else f"机器人MTBF运行记录请求返回 HTTP {response.status_code}")
    try:
        result = response.json()
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise MtbfSyncError("mtbf_robot_unavailable", "本机工作站返回的MTBF运行记录格式无效")
    return result


def station_journal(context, body):
    return _station(context, "/api/v1/station/mtbf-journal", body, 30)


def station_runs(context, body):
    # The local station responds only after streaming, hashing and fsync of the entire file.
    if body.get("op")=="start" and body["run"]["plan_code"] != mtbf_result.DAILY:
        # A running pre-upgrade station must reject the new request, never create
        # an ordinary transient segment when the user asked for reboot recovery.
        body={**body, "offline_version":1}
    timeout = 60 if body.get("op") == "start" else 20
    if body.get("op") in ("save","task"):
        timeout = httpx.Timeout(20, read=None)
    elif body.get("op") in ("end", "task"):
        timeout = SEAL_TIMEOUT + 60
    return _station(context, "/api/v1/station/mtbf-runs", body, timeout)


def ensure(store):
    with store.lock:
        store.db.executescript(SCHEMA + mtbf_result.SCHEMA)


def save_events(store, events, *, on_robot=False, on_backend=False):
    """Keep unknown valid events and note where known ones are. Returns (new ids, conflicts).

    Nothing is overwritten: an invalid event, or one whose segment already has other robot,
    sample or action, is refused and reported instead.
    """
    added, conflicts, heads = [], [], {}
    with store.lock, store.db:
        for raw in events:
            try:
                event = core.validate(raw)
            except ValueError as exc:
                identifier = raw.get("event_id") if isinstance(raw, dict) else None
                conflicts.append({"event_id": identifier if isinstance(identifier, str) else None,
                                  "message": str(exc)})
                continue
            segment = event["segment_id"]
            if segment not in heads:
                row = store.db.execute("SELECT payload FROM mtbf_events WHERE segment_id=? LIMIT 1",
                                       (segment,)).fetchone()
                heads[segment] = json.loads(row[0]) if row else event
            if any(heads[segment][name] != event[name] for name in core.IDENTITY):
                conflicts.append({"event_id": event["event_id"],
                                  "message": "同一运行段的机器人、样品或动作与已有记录不一致"})
                continue
            known = store.db.execute("SELECT 1 FROM mtbf_events WHERE event_id=?", (event["event_id"],)).fetchone()
            store.db.execute(
                """INSERT INTO mtbf_events(event_id,segment_id,robot_id,plan_code,payload,on_robot,on_backend)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET
                on_robot=max(mtbf_events.on_robot,excluded.on_robot),
                on_backend=max(mtbf_events.on_backend,excluded.on_backend),
                backend_error=CASE WHEN excluded.on_backend=1 THEN '' ELSE mtbf_events.backend_error END""",
                (event["event_id"], segment, event["robot_id"], event["plan_code"],
                 core.canonical(event).decode("utf-8"), int(on_robot), int(on_backend)))
            if known is None:
                added.append(event["event_id"])
    return added, conflicts


def local_events(store, where="", args=()):
    with store.lock:
        rows = store.db.execute("SELECT payload FROM mtbf_events" + where, args).fetchall()
    return [json.loads(row[0]) for row in rows]


def mark(store, ids, column):
    if column not in {"on_robot", "on_backend"}:
        raise ValueError(column)
    extra = ",backend_error=''" if column == "on_backend" else ""
    with store.lock, store.db:
        store.db.executemany(f"UPDATE mtbf_events SET {column}=1{extra} WHERE event_id=?", [(i,) for i in ids])


def cursor(store, side, scope):
    """(journal file, position, id of the event just before the position) or (None, 0, "")."""
    with store.lock:
        row = store.db.execute("SELECT journal,position,tail FROM mtbf_cursors WHERE side=? AND scope=?",
                               (side, scope)).fetchone()
    return tuple(row) if row else (None, 0, "")


def remember_cursor(store, side, scope, journal, position, tail=""):
    with store.lock, store.db:
        store.db.execute("INSERT INTO mtbf_cursors VALUES(?,?,?,?,?,?) ON CONFLICT(side,scope) DO UPDATE SET "
                         "journal=excluded.journal,position=excluded.position,tail=excluded.tail,"
                         "checked_at=excluded.checked_at", (side, scope, journal, position, tail, _now()))


def remember_status(store, scope, side, state):
    with store.lock, store.db:
        store.db.execute("INSERT INTO mtbf_status VALUES(?,?,?,?) ON CONFLICT(scope,side) DO UPDATE SET "
                         "at=excluded.at,detail=excluded.detail",
                         (scope, side, _now(), json.dumps(state, ensure_ascii=False, default=str)))


def last_status(store, scope):
    with store.lock:
        rows = store.db.execute("SELECT side,at,detail FROM mtbf_status WHERE scope=?", (scope,)).fetchall()
    return {side: json.loads(detail) | {"at": at} for side, at, detail in rows}


def platform_scope(account):
    """Keep research responses private to the site and user that received them."""
    return "platform:" + hashlib.sha256(account.encode()).hexdigest()


def remember_plans(store, items, *, account=""):
    """The account's current sample plans replace the cached list (access may have changed)."""
    valid = [item for item in items if isinstance(item, dict) and isinstance(item.get("plan_code"), str)
             and core._text(item["plan_code"], core.TEXT_LIMITS["plan_code"], required=True)]
    with store.lock, store.db:
        # Update the owner and the plan set atomically, even with two desktop windows.
        store.db.execute("INSERT OR REPLACE INTO mtbf_cursors VALUES('plans','owner',?,0,'',?)",
                         (hashlib.sha256(account.encode()).hexdigest(), _now()))
        store.db.execute("DELETE FROM mtbf_plans")
        store.db.executemany("INSERT OR REPLACE INTO mtbf_plans VALUES(?,?,?)", [
            (item["plan_code"], json.dumps(item, ensure_ascii=False), _now()) for item in valid])
    return valid


def cached_plans(store, *, account=None):
    # Explicitly offline. No research plan, SN binding, or edit permission is inherited.
    if account == "":
        return []
    query = "SELECT payload FROM mtbf_plans"
    parameters = ()
    if account is not None:
        query += " WHERE EXISTS(SELECT 1 FROM mtbf_cursors WHERE side='plans' AND scope='owner' AND journal=?)"
        parameters = (hashlib.sha256(account.encode()).hexdigest(),)
    with store.lock:
        rows = store.db.execute(query + " ORDER BY plan_code", parameters).fetchall()
    return [json.loads(row[0]) for row in rows]


def _check_page(page, robot_id):
    if (page.get("robot_id") != robot_id or not isinstance(page.get("events"), list)
            or not all(isinstance(event, dict) for event in page["events"])
            or not isinstance(page.get("total"), int) or not isinstance(page.get("offset"), int)
            or not isinstance(page.get("journal"), str)):
        raise MtbfSyncError("mtbf_robot_unavailable", "机器人返回的MTBF运行日志身份或格式不匹配")
    return page


def sync_robot(store, context, *, exchange=None, restore_sn=None):
    """Union this desktop with the robot journal: read what is new, restore what the robot lacks."""
    exchange = exchange or station_journal
    ensure(store)
    robot_id = context["robot_id"]
    journal, position, tail = cursor(store, "robot", robot_id)
    # Read from the last known event again: if it is not there, the journal was replaced.
    overlap = 1 if position and tail else 0
    previous_length, previous_digest = cursor(store, "robot-prefix", robot_id)[1:]
    request = {"op": "read", "offset": position - overlap, "limit": ROBOT_PAGE}
    if overlap and previous_length == position and previous_digest:
        request["prefix"] = previous_digest
    page = _check_page(exchange(context, request), robot_id)
    if page["offset"] != request["offset"]:
        raise MtbfSyncError("mtbf_robot_unavailable", "机器人返回的日志起点不符，已停止同步")
    reset = journal is not None and (
        page["journal"] != journal or page["total"] < position or page.get("prefix_changed")
        or (overlap and (not page["events"] or page["events"][0].get("event_id") != tail)))
    if reset:
        # The journal is shorter or another file (reimage, new data partition): read it again from
        # the start and give it back every event this desktop has for the robot.
        with store.lock, store.db:
            store.db.execute("UPDATE mtbf_events SET on_robot=0 WHERE robot_id=?", (robot_id,))
        position = 0
        page = _check_page(exchange(context, {"op": "read", "offset": 0, "limit": ROBOT_PAGE}), robot_id)
    read, conflicts = [], []
    while True:
        if any(event.get("robot_id") != robot_id for event in page["events"]):
            raise MtbfSyncError("mtbf_robot_unavailable", "机器人运行日志包含其他机器人的事件，已停止同步")
        added, bad = save_events(store, page["events"], on_robot=True)
        read += added
        conflicts += bad
        position = page["offset"] + len(page["events"])
        if page["events"]:
            tail = str(page["events"][-1].get("event_id", ""))
        if not page["events"] or position >= page["total"]:
            break
        request = {"op": "read", "offset": position, "limit": ROBOT_PAGE}
        if page.get("prefix"):
            request["prefix"] = page["prefix"]
        name = page["journal"]
        page = _check_page(exchange(context, request), robot_id)
        if (page["offset"] != position or page.get("prefix_changed") or page["journal"] != name
                or not page["events"]):
            raise MtbfSyncError("mtbf_robot_unavailable", "翻页期间机器人日志已变更，请重新同步核对")
    remember_cursor(store, "robot", robot_id, page["journal"], position, tail if position else "")
    remember_cursor(store, "robot-prefix", robot_id, page["journal"], position, page.get("overlap_prefix", ""))
    missing = local_events(store, " WHERE robot_id=? AND on_robot=0", (robot_id,))
    if restore_sn is not None:
        # Automatic refresh must never write another SN's journal to a reused robot ID.
        missing = [e for e in missing if restore_sn and e["sn"] == restore_sn and e["source_kind"] == "ros2"]
    missing.sort(key=lambda event: (event["segment_id"], event["sequence"], event["event_id"]))
    for start in range(0, len(missing), BATCH):
        batch = missing[start:start + BATCH]
        answer = exchange(context, {"op": "append", "events": batch})
        confirmed = set(answer.get("confirmed") or ())
        if answer.get("robot_id") != robot_id or any(event["event_id"] not in confirmed for event in batch):
            raise MtbfSyncError("mtbf_robot_unconfirmed", "机器人尚未确认全部MTBF运行事件，等待下次同步重试")
        mark(store, [event["event_id"] for event in batch], "on_robot")
    return {"state": "synced", "read": len(read), "restored": len(missing), "journal_reset": reset,
            "conflicts": conflicts[:20], "conflict_count": len(conflicts)}


def robot_step(store, context, *, journal=None, runs=None, restore_sn=None):
    """Journal union and the observer's run list. Never raises: the state is shown to the executor."""
    runs = runs or station_runs
    listing = None
    try:
        state = sync_robot(store, context, exchange=journal, restore_sn=restore_sn)
        listing = runs(context, {"op": "list"})
        listing["_checked"] = time.monotonic()
        if not isinstance(listing.get("segments"), list):
            raise MtbfSyncError("mtbf_robot_unavailable", "机器人返回的MTBF运行段列表格式无效")
        if listing.get("offline_task"):
            with store.lock,store.db:
                store.db.executemany("INSERT OR IGNORE INTO mtbf_hold VALUES(?)",[(i,) for i in listing["offline_task"]["ids"]])
        # Only an observed matching UUID resolves an ambiguous acknowledgement.
        with store.lock, store.db:
            store.db.executemany("DELETE FROM mtbf_start_intent WHERE robot_id=? "
                                 "AND json_extract(payload,'$.segment_id')=?",
                                 [(context["robot_id"], s.get("segment_id")) for s in listing["segments"]])
        state |= {"active_segment_id": listing.get("active_segment_id"),
                  "active_elapsed_seconds": listing.get("active_elapsed_seconds"),
                  "journal_error": str(listing.get("journal_error") or "")[:300],
                  "fault": str(listing.get("fault") or "")[:300]}
    except Exception as error:  # noqa: BLE001 - reported to the executor; local records stay usable
        state = {"state": "error", "message": str(getattr(error, "message", error))[:300]}
    remember_status(store, context["robot_id"], "robot", state)
    return state, listing


def start(context, *, plan_code, action, scene="", sn="", operator="", station="", runs=None, store=None,
          auto_site="", auto_account=""):
    """Ask the observer to begin a run segment; its journal holds the ``started`` event."""
    run = {"segment_id": str(uuid.uuid4()), "robot_id": context["robot_id"], "source_kind": "ros2",
           "sn": (sn or "").strip()[:96], "plan_code": (plan_code or "").strip(), "action": action,
           "scene": (scene or "").strip(), "operator": (operator or "").strip()[:64],
           "station": (station or "").strip()[:100]}
    try:
        start_request(run)
    except ValueError as exc:
        raise MtbfSyncError("mtbf_run_invalid", str(exc)) from None
    send = runs or station_runs
    if store is None:
        return send(context, {"op": "start", "run": run})
    # Never issue another UUID for an ambiguous acknowledgement. The observer's begin
    # is idempotent for the same UUID and body, even after a workstation restart.
    robot_id = run["robot_id"]
    listing = send(context, {"op": "list"})
    with store.lock, store.db:
        old = store.db.execute("SELECT payload FROM mtbf_start_intent WHERE robot_id=?", (robot_id,)).fetchone()
        if old:
            previous = json.loads(old[0])
            existing = next((item for item in listing["segments"]
                             if item["segment_id"] == previous["segment_id"]), None)
            if existing:
                if any(existing.get(k) != v for k, v in previous.items() if k != "sn" or v):
                    raise MtbfSyncError("mtbf_run_conflict", "已受理运行段与原请求身份不同，请同步核对")
                store.db.execute("DELETE FROM mtbf_start_intent WHERE robot_id=?", (robot_id,))
                return existing
            if any(run[k] != v for k, v in previous.items() if k != "segment_id"):
                raise MtbfSyncError("mtbf_start_pending", "上次开始请求未确认。请先同步核对，勿切换样品重试")
            run = previous
        if listing.get("active_segment_id"):
            raise MtbfSyncError("mtbf_run_active", "已有运行段在记录，请同步核对目标样品和段号")
        store.db.execute("INSERT OR IGNORE INTO mtbf_start_intent VALUES(?,?,?)",
                         (robot_id, json.dumps(run), _now()))
        if auto_site and listing.get('offline_version') != 1:
            from .mtbf_auto import enroll
            enroll(store, run, auto_site, auto_account)
    result = send(context, {"op": "start", "run": run})
    if any(result.get(k) != v for k, v in run.items() if k != "sn" or v):
        raise MtbfSyncError("mtbf_run_conflict", "运行段身份与开始请求不一致，请同步核对")
    with store.lock, store.db:
        store.db.execute("DELETE FROM mtbf_start_intent WHERE robot_id=? AND payload=?", (robot_id, json.dumps(run)))
    return result


def check_end(context, listing, plan_code, segment_id, sn=None):
    item = next((s for s in listing.get("segments", ()) if s.get("segment_id") == segment_id), {})
    if (not plan_code or not segment_id or segment_id != listing.get("active_segment_id")
            or item.get("state") != "recording" or item.get("robot_id") != context["robot_id"]
            or item.get("source_kind") != "ros2" or item.get("plan_code") != plan_code
            or (sn is not None and item.get("sn", "") != sn)):
        raise MtbfSyncError("mtbf_target_changed", "机器人、样品或活动运行段已变化，请重新同步核对")
    return item


def end(context, segment_id, reason="normal", *, runs=None, plan_code=None, sn=None):
    if reason not in ("normal", "interrupted"):
        raise MtbfSyncError("mtbf_run_invalid", "结束原因无效")
    try:
        identifier = str(UUID(str(segment_id)))
    except ValueError:
        raise MtbfSyncError("mtbf_run_invalid", "运行段编号无效") from None
    send = runs or station_runs
    body = {"op": "end", "segment_id": identifier, "reason": reason}
    if plan_code is not None:
        item = check_end(context, send(context, {"op": "list"}), plan_code, identifier, sn)
        body["run"] = {"plan_code": plan_code, "sn": item.get("sn", "")}
    return send(context, body)


def sync_backend(store, client, *, robot_ids=(), plan_codes=(), upload=True, selected_only=False, account="",
                 detached_sn=None, detached_segments=None, auto_site=None, auto_sn="", explicit=False):
    """Plans, events of the connected robot and selected sample, then unacknowledged events in the requested scope."""
    ensure(store)
    plans = client.call("GET", BASE + "/plans")
    if not isinstance(plans, dict) or not isinstance(plans.get("items"), list):
        raise MtbfSyncError("mtbf_platform_invalid", "平台返回的MTBF计划样品格式无效")
    from . import mtbf_auto
    valid_plans = remember_plans(store, mtbf_auto.plan_items(plans), account=account)
    if explicit:
        if auto_site is not None:
            robot_ids = []
        plan_codes = [code for code in plan_codes if code != mtbf_result.DAILY and any(
            item["plan_code"] == code and (not auto_sn or item.get("serial_number") == auto_sn)
            for item in valid_plans)]
    elif auto_site is not None:
        found = mtbf_auto.matches(valid_plans, auto_sn)
        plan_codes = [found[0]["plan_code"]] if len(found) == 1 else []
        # Automatic reads are limited to the sample identified by SN, not all
        # historical robots that happened to use this same device name.
        robot_ids = []
    from . import mtbf_flow
    workflow = type(plans.get("workflow_version")) is int and plans["workflow_version"] == 1
    if workflow and auto_site and upload and not detached_sn:
        queued = mtbf_flow.pending_scopes(store,auto_site,account)
        plan_codes = list(dict.fromkeys([*plan_codes, *(p["plan_code"] for p in valid_plans
            if (p["plan_code"],p.get("serial_number")) in queued and p.get("editable") is True)]))
    if detached_sn is not None:
        editable = any(p.get("serial_number") == detached_sn and p.get("plan_code") in plan_codes
                       and p.get("editable") is True for p in valid_plans)
        if (not upload or not selected_only or not detached_sn or not editable or not detached_segments
                or len(robot_ids) != 1 or len(plan_codes) != 1):
            raise MtbfSyncError("mtbf_identity_required", "请核对研发账号写入权限、样品绑定 SN 和本机待上传范围")
    pulled, conflicts = 0, []
    scopes = [("platform-robot", "robot_id", value) for value in dict.fromkeys(robot_ids) if value and not explicit]
    scopes += [("platform-plan", "plan_code", value) for value in dict.fromkeys(plan_codes) if value]
    for side, name, value in scopes:
        if account:
            side += "-" + hashlib.sha256(account.encode()).hexdigest()[:24]
        after = cursor(store, side, value)[1]
        while True:
            data = client.call("GET", BASE + "/events?" + urlencode({name: value, "after": after,
                                                                     "limit": PLATFORM_PAGE}))
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise MtbfSyncError("mtbf_platform_invalid", "平台返回的MTBF运行事件格式无效")
            added, bad = save_events(store, data["items"], on_backend=True)
            pulled += len(added)
            conflicts += bad
            following = data.get("next_after")
            if following is None:
                break
            if not isinstance(following, int) or isinstance(following, bool) or following <= after:
                raise MtbfSyncError("mtbf_platform_invalid", "平台返回的MTBF运行事件分页无效")
            # Only a full page tells the cursor; the last page is read again next time (union).
            after = following
            remember_cursor(store, side, value, "", after)
    pushed, rejected, errors = 0, [], []
    if upload:
        if auto_site is not None:
            pending = mtbf_auto.pending(store, auto_site, account, valid_plans)
        elif selected_only:
            pending = [e for robot in dict.fromkeys(robot_ids) for plan in dict.fromkeys(plan_codes)
                       for e in local_events(store, " WHERE on_backend=0 AND robot_id=? AND plan_code=?", (robot, plan))]
        else:
            pending = local_events(store, " WHERE on_backend=0")
        if detached_sn is not None:
            # Never include a new event or a different run that arrived while the
            # confirmation was open. Already acknowledged events are harmless.
            selected = set()
            for identifier, fingerprint in detached_segments.items():
                rows = local_events(store, " WHERE segment_id=?", (identifier,))
                if not rows:
                    raise MtbfSyncError("mtbf_target_changed", "所选运行段已变化，请重新核对")
                [row] = core.project(rows)
                if (row["sn"] != detached_sn or row["robot_id"] != robot_ids[0]
                        or row["plan_code"] != plan_codes[0] or row["source_kind"] != "ros2"
                        or row["issues"] or not row["ended_at"] or not row["complete_start"]
                        or fingerprint != event_digest(rows)):
                    raise MtbfSyncError("mtbf_target_changed", "所选运行段或事件已变化，请重新核对")
                selected.add(identifier)
            pending = [e for e in pending if e["segment_id"] in selected]
        with store.lock:
            held={r[0] for r in store.db.execute("SELECT segment_id FROM mtbf_hold")}
            owned={i:station for i,station in store.db.execute("SELECT segment_id,json_extract(data,'$.station') FROM mtbf_parts")}
        pending = [e for e in pending if e["plan_code"] != mtbf_result.DAILY
                   and (e["segment_id"] not in held or e["segment_id"] in owned)
                   and owned.get(e["segment_id"],store.desktop_origin)==store.desktop_origin
                   and (workflow or (e["action"] != "PENDING" and e["segment_id"] not in owned))]
        pending.sort(key=lambda event: (event["segment_id"], event["sequence"], event["event_id"]))
        from itertools import groupby
        groups=([*items] for _,items in groupby(pending,key=lambda e:e["segment_id"])) if workflow else [pending]
        batches=[group[start:start+BATCH] for group in groups for start in range(0,len(group),BATCH)]
        for batch in batches:
            digest = hashlib.sha256("".join(sorted(event["event_id"] for event in batch)).encode()).hexdigest()
            try:
                answer = client.call("POST", BASE + "/events", payload={"events": batch}, key="mtbf-events-" + digest[:48])
                if (not isinstance(answer, dict)
                        or not all(isinstance(answer.get(k), list) for k in ("accepted", "duplicates", "rejected"))
                        or not all(isinstance(i, str) for i in answer["accepted"] + answer["duplicates"])):
                    raise MtbfSyncError("mtbf_platform_invalid", "平台返回的MTBF运行事件回执格式无效")
                sent = {event["event_id"] for event in batch}
                accepted = [i for i in (answer.get("accepted") or []) + (answer.get("duplicates") or []) if i in sent]
                refused_ids = [v.get("event_id") for v in answer.get("rejected", [])
                               if isinstance(v, dict) and isinstance(v.get("event_id"), str)]
                if (set(accepted) | set(refused_ids) != sent or len(accepted) + len(refused_ids) != len(sent)):
                    raise MtbfSyncError("mtbf_platform_invalid", "平台回执未逐项确认，保留本机记录等待重试")
                mark(store, accepted, "on_backend")
                pushed += len(accepted)
                refused = [item for item in answer.get("rejected") or () if isinstance(item, dict)]
                with store.lock, store.db:
                    store.db.executemany("UPDATE mtbf_events SET backend_error=? WHERE event_id=? AND on_backend=0", [
                        (str(item.get("code") or "rejected")[:64], item.get("event_id")) for item in refused])
                rejected += refused
            except mtbf_flow.RECOVERABLE as error:
                if not workflow:
                    raise
                mtbf_flow._issue(errors,batch[0]["segment_id"],"运行事件",error)
    copies=0
    if workflow and account and not detached_sn:
        for code in plan_codes:
            approved=[p for p in valid_plans if p["plan_code"]==code and p.get("serial_number")]
            if len(approved)!=1:
                continue
            plan=approved[0]
            try:
                copies+=mtbf_flow.exchange(store, client, code, plan["serial_number"], account,
                    upload and plan.get("editable") is True, auto_site or account.rsplit("/",1)[0],errors)
            except mtbf_flow.RECOVERABLE as error:
                mtbf_flow._issue(errors,code,"计划登记",error)
    return {"workflow_errors": errors[:12], "workflow":workflow,"backup_pending":copies,"state": "synced", "pulled": pulled, "pushed": pushed, "rejected": len(rejected),
            "rejected_items": rejected[:20], "conflicts": conflicts[:20], "conflict_count": len(conflicts)}


def _plan(store, plan_code, *, account=None):
    return next((item for item in cached_plans(store, account=account) if item.get("plan_code") == plan_code), None)


REJECTED = {
    "mtbf_plan_ambiguous": "同一 SN 对应多个计划样品，暂存本机，待核对",
    "mtbf_identity_required": "请先为计划样品补全实机 SN，记录留在本机",
    "mtbf_sn_mismatch": "本段 SN 与计划绑定的 SN 不一致，请核对原始记录",
    "mtbf_plan_not_found": "平台没有该计划样品或当前账号无权访问，请核对计划编号",
    "asset_edit_required": "当前账号没有该计划样品的写入权限",
    "mtbf_integrity": "与平台已有运行段的机器人、样品或动作不一致",
    "mtbf_invalid_event": "事件格式不被平台接受",
}


def cached_projection(store, where, args, now, active):
    """Immutable events are authoritative. Only a changed segment needs re-projecting."""
    when = now or datetime.now(timezone.utc)
    with store.lock, store.db:
        # Read a consistent snapshot. Triggers invalidate the affected row in the same
        # transaction as event insertion, including imports by an older desktop.
        store.db.execute("BEGIN IMMEDIATE")
        missing = store.db.execute(
            "SELECT DISTINCT segment_id FROM mtbf_events WHERE (" + where + ") "
            "AND NOT EXISTS (SELECT 1 FROM mtbf_projection_v1 AS c "
            "WHERE c.segment_id=mtbf_events.segment_id)", args).fetchall()
        for index in range(0, len(missing), 200):
            batch = [row[0] for row in missing[index:index + 200]]
            params = ",".join("?" for _ in batch)
            events = store.db.execute(f"SELECT payload FROM mtbf_events WHERE segment_id IN ({params})", batch)
            changed = core.project((json.loads(row[0]) for row in events), now=when)
            store.db.executemany("INSERT INTO mtbf_projection_v1 VALUES(?,?,?,?)", [
                (s["segment_id"], s["robot_id"], s["plan_code"], json.dumps(s, ensure_ascii=False))
                for s in changed])
        summaries = store.db.execute("SELECT summary FROM mtbf_projection_v1 WHERE " + where, args).fetchall()
    rows = [core.segment_status(json.loads(entry[0]), when, {active}) for entry in summaries]
    return sorted(rows, key=lambda row: (core.time_key(row["started_at"]), row["segment_id"]))


def event_digest(rows):
    return hashlib.sha256("".join(sorted(e["event_id"] for e in rows)).encode()).hexdigest()


def pending_runs(store, plan_code, rows, selected_sn):
    """A frozen, per-run selection for a disconnected research workstation."""
    with store.lock:
        pending = store.db.execute(
            "SELECT segment_id,COUNT(*),MAX(backend_error) FROM mtbf_events "
            "WHERE on_backend=0 AND plan_code=? GROUP BY segment_id", (plan_code,)).fetchall()
    by_id = {s["segment_id"]: s for s in rows}
    groups = []
    for identifier, count, rejected in pending:
        row = by_id.get(identifier)
        if not row:
            continue
        reason = ""
        if row["source_kind"] != "ros2":
            reason = "模拟来源"
        elif not row["sn"] or row["sn"] != selected_sn:
            reason = "SN 未登记或与样品不符"
        elif row["issues"]:
            reason = "事件顺序有冲突"
        elif not row["ended_at"] or not row["complete_start"]:
            reason = "尚未结束或缺少起点"
        groups.append({"segment_id": identifier, "robot_id": row["robot_id"], "count": count,
                       "at": row["started_at"], "station": row["station"], "sn": row["sn"],
                       "reason": reason, "rejected": REJECTED.get(rejected, rejected),
                       "digest": row["event_digest"]})
    return sorted(groups, key=lambda group: core.time_key(group["at"]), reverse=True)


def details(store, segment_id, plan_code, robot_id):
    """One segment on explicit selection. Keep timestamps and delivery of every marker."""
    with store.lock:
        events = store.db.execute(
            "SELECT payload,on_backend,backend_error FROM mtbf_events WHERE segment_id=? AND "
            "((?<>'' AND plan_code=?) OR (?='' AND robot_id=?))",
            (segment_id, plan_code, plan_code, plan_code, robot_id)).fetchall()
        copies = store.db.execute("SELECT identifier,digest,copied_at,path FROM mtbf_copies").fetchall()
    if not events:
        raise MtbfSyncError("mtbf_not_found", "未找到所选范围的运行段，请刷新核对")
    sources = sorted(((json.loads(e), sent, err) for e, sent, err in events), key=lambda x: x[0]["sequence"])
    faults = []
    related = {segment_id}
    for event, sent, error in sources:
        if event["kind"] != "fault":
            continue
        data = event["data"]
        if data["source"] == "incident":
            related.update(data["message"].split())
        faults.append({"at": event["at"], "seconds": event["elapsed_seconds"],
                       "event_id": event["event_id"], "delivery": "本地留存" if event["plan_code"] == mtbf_result.DAILY else
                       "已回执" if sent else error or "待同步", **data})
    return {"segment": core.project([event for event, *_ in sources])[0],
            "answer": mtbf_result.read(store, segment_id), "faults": faults,
            "copies": [tuple(row) for row in copies if row[0] in related]}


def remember_copy(store, robot_id, request, receipt):
    identifier = str(UUID(str(request["segment_id"])))
    if (not receipt.get("path") or receipt.get("sha256") != request["sha256"]
            or receipt.get("bytes") != request["length"]):
        raise MtbfSyncError("mtbf_copy_mismatch", "本地证据回执与选定的文件不符")
    with store.lock, store.db:
        store.db.execute("INSERT OR REPLACE INTO mtbf_copies VALUES(?,?,?,?,?,?,?)",
                         (identifier, receipt["sha256"], robot_id, request["copy_kind"],
                          receipt["bytes"], receipt["path"], _now()))


def _checkpoint_series(store, rows):
    """Read all saved checkpoints of each visible segment in sequence, outside the GUI.

    A changed or invalidated projection is not joined to newer measurements.
    Existing records, sync payloads and calculations remain unchanged.
    """
    series = {}
    with store.lock:
        for row in rows:
            if not row or row["segment_id"] in series or row["issues"] or not row.get("key"):
                continue
            segment = row["segment_id"]
            samples = store.db.execute(
                "SELECT json_extract(e.payload,'$.elapsed_seconds'), json_extract(e.payload,'$.data.key') "
                "FROM mtbf_events e JOIN mtbf_projection_v1 p ON p.segment_id=e.segment_id "
                "WHERE e.segment_id=? AND e.robot_id=? AND e.plan_code=? "
                "AND json_extract(p.summary,'$.event_digest')=? "
                "AND json_extract(e.payload,'$.kind') IN ('checkpoint','ended') "
                "ORDER BY json_extract(e.payload,'$.sequence')",
                (segment, row["robot_id"], row["plan_code"], row["event_digest"]))
            series[segment] = [{"seconds": elapsed, **json.loads(key)} for elapsed, key in samples]
    return series


def view(store, *, robot_id=None, plan_code=None, listing=None, now=None, offset=0, account=None, identity=None, explicit=False):
    """What the panel shows; reads only this desktop's records (no network)."""
    ensure(store)
    clauses, args = [], []
    serial = (identity or {}).get("sn", "")
    codes = {plan_code} if plan_code else set()
    daily = plan_code == mtbf_result.DAILY
    if serial and not explicit and not daily:
        from .mtbf_auto import sn_code
        codes.add(sn_code(serial))
        if identity.get("matched_code"):
            codes.add(identity["matched_code"])
    for code in sorted(codes):
        clauses.append("plan_code=?")
        args.append(code)
    if robot_id:
        clauses.append("robot_id=?")
        args.append(robot_id)
    offset = max(0, int(offset))
    active = (listing or {}).get("active_segment_id")
    segments = cached_projection(store, " OR ".join(clauses), tuple(args), now, active) if clauses else []
    sample = [segment for segment in segments if segment["plan_code"] in codes
              and (not serial or (segment["sn"] == serial and segment["source_kind"] == "ros2"))]
    if daily and robot_id:
        sample = [s for s in sample if s["robot_id"] == robot_id]
    robot = [segment for segment in segments if robot_id and segment["robot_id"] == robot_id]
    plans = cached_plans(store, account=account)
    effective = identity.get("matched_code") if serial else plan_code
    plan = next((item for item in plans if item["plan_code"] == effective
                 and (not serial or item.get("serial_number") == serial)), None)
    current = next((segment for segment in robot if segment["segment_id"] == active), None)
    if active and current is None:
        info = next((item for item in listing["segments"] if item.get("segment_id") == active), {})
        current = {"segment_id": active, "robot_id": robot_id, "plan_code": info.get("plan_code", ""),
                   "sn": info.get("sn", ""), "source_kind": info.get("source_kind"),
                   "action": info.get("action"), "scene": info.get("scene", ""), "state": "running",
                   "state_label": core.STATE_LABELS["running"], "duration_seconds": 0.0, "key": None,
                   "fault_count": 0, "faults": []}
    if current is not None and active == current["segment_id"]:
        live = (listing or {}).get("active_elapsed_seconds")
        if isinstance(live, (int, float)) and not isinstance(live, bool):
            current = {**current, "duration_seconds": max(current["duration_seconds"], float(live))}
    elif current is None and listing is None:
        # Not connected: the newest segment of this robot that is not known to have ended.
        current = next((segment for segment in reversed(robot) if segment["state"] in {"running", "lost"}), None)
    shown = sample if plan_code else [s for s in robot if s["plan_code"] != mtbf_result.DAILY]
    # Offline unbound segments remain visible. Never fold them into a bound SN.
    known = {(s["sn"], s["robot_id"] if not s["sn"] else "") for s in sample}
    selected_sn = serial or (plan or {}).get("serial_number") or ""
    if not selected_sn and current and current["plan_code"] == plan_code:
        selected_sn = current.get("sn", "")
    if not selected_sn and len(known) == 1:
        selected_sn = next(iter(known))[0]
    eligible = [s for s in sample if s["sn"] == selected_sn and (selected_sn or len(known) == 1)]
    preferred = eligible if plan_code else robot
    preferred = [s for s in preferred if s["source_kind"] == "ros2"] or preferred
    latest = max(preferred, key=lambda segment: (core.time_key(segment["last_at"]), segment["segment_id"]), default=None)
    from . import mtbf_auto
    test_plan = mtbf_auto.test_plan(plan, identified=bool(serial) and not explicit and not daily)
    plan_hours = (plan or {}).get("plan_hours")
    task_hours = (plan or {}).get("plan_task_hours") or None
    if test_plan:
        plan_hours = test_plan["hours"]
        task_hours = {key: hours for key, hours in test_plan["task_hours"].items() if hours}
    scoped = mtbf_auto.plan_segments(test_plan, eligible, sample_code=effective, serial=selected_sn)
    with store.lock:
        # Offline selection is made from recorded sample codes, never the RD plan list.
        # It is a navigation aid only and must not bind a new sample or preselect one.
        local_codes, local_sn_labels = [], {}
        if account == "" and (not robot_id or explicit):
            local_codes = [item[0] for item in store.db.execute(
                "SELECT DISTINCT plan_code FROM mtbf_events WHERE (on_robot=1 OR on_backend=0) "
                "AND plan_code!=? ORDER BY plan_code", (mtbf_result.DAILY,))]
            for code, sn in store.db.execute(
                    "SELECT DISTINCT plan_code,json_extract(payload,'$.sn') FROM mtbf_events "
                    "WHERE (on_robot=1 OR on_backend=0) AND plan_code LIKE 'AUTO-SN-%'"):
                if sn and code == mtbf_auto.sn_code(sn):
                    local_sn_labels[code] = sn
        exclude_others = """AND NOT EXISTS(SELECT 1 FROM mtbf_parts p WHERE p.segment_id=mtbf_events.segment_id
                                  AND json_extract(p.data,'$.station')!=?) """
        unsent = store.db.execute("SELECT count(*) FROM mtbf_events WHERE on_backend=0 AND plan_code!=? "+exclude_others,
                                  (mtbf_result.DAILY,store.desktop_origin)).fetchone()[0]
        refused = store.db.execute("SELECT backend_error,count(*) FROM mtbf_events WHERE on_backend=0 "
                                   "AND backend_error!='' GROUP BY backend_error").fetchall()
        missing = store.db.execute("SELECT count(*) FROM mtbf_events WHERE robot_id=? AND on_robot=0",
                                   (robot_id or "",)).fetchone()[0]
        pending = store.db.execute(
            "SELECT robot_id,COUNT(*) FROM mtbf_events WHERE plan_code=? AND on_backend=0 "
            "AND json_extract(payload,'$.sn')=? AND json_extract(payload,'$.source_kind')='ros2' "
            +exclude_others+"GROUP BY robot_id ORDER BY robot_id", (plan_code, selected_sn,store.desktop_origin)).fetchall()
        intent = store.db.execute("SELECT payload FROM mtbf_start_intent WHERE robot_id=?",
                                  (robot_id,)).fetchone()
    warnings = [f"运行段 {segment['segment_id'][:8]}（{core.ACTIONS.get(segment['action'], '待确认')}）超过15分钟没有新记录，"
                "已标为失联；请连接该机器人同步核对" for segment in shown if segment["state"] == "lost"][-5:]
    if current and plan_code and current["plan_code"] != plan_code:
        warnings.append("正在记录其他样品，请核对运行段编号后操作。")
    if current and "sn" in current and not current["sn"]:
        warnings.append("本段未登记实机 SN，仅本地留存。后续运行前请核对样品 SN。")
    if account != "" and not daily:
        warnings += [f"{count} 条运行事件平台未接收：{REJECTED.get(code, code)}" for code, count in refused]
    if len(eligible) < len(sample):
        warnings.append(f"{len(sample)-len(eligible)} 段样品身份不同或未登记，保留明细，未纳入所选 SN 累计")
    if any(row["issues"] for row in shown):
        warnings.append("有序号、结束或计时冲突，冲突段未累计。请选择运行段查看详情")
    if any(row["clock_skew"] for row in shown):
        warnings.append("存在未来时间，请核对机器人时钟。运行时长仍按设备计时显示")
    if any(((s.get("key") or {}).get("missing_ratio") or 0) >= 0.5 for s in eligible):
        warnings.append("部分运行段缺失率达到 50%，记录时长不能代表实际运动时长")
    with store.lock:
        unresolved=store.db.execute("SELECT count(*) FROM mtbf_taking WHERE robot_id=?",(robot_id or "",)).fetchone()[0]
    if unresolved:
        warnings.append(f"{unresolved} 段已保存到本机，待重连原机器人核实取出回执")
    if (listing or {}).get("offline_error"):
        warnings.append(listing["offline_error"])
    from . import mtbf_flow
    workflow = mtbf_flow.decorate(store, eligible, account, plan_code, selected_sn) if not daily and selected_sn else {}
    for row in scoped:
        if row["segment_id"] in workflow.get("assigned", {}):
            row["action"] = workflow["assigned"][row["segment_id"]]
    unassigned = [r for r in scoped if r["action"] == "PENDING"]
    if unassigned:
        warnings.append(f"{len(unassigned)} 段策略待确认，原始时长已保留，确认后计入对应动作")
    progress = core.progress(scoped, plan_task_hours=task_hours, plan_hours=plan_hours,
                             default_plan=not explicit and not daily and plan is None and not serial and not selected_sn)
    if progress["excluded_hours"] or progress["overlap_hours"]:
        warnings.append(f"未累计：重叠 {progress['overlap_hours']:.2f} h，冲突或缺少起点、观测 {progress['excluded_hours']:.2f} h")
    if progress["simulated_hours"]:
        warnings.append("当前仅展示模拟时长" if progress["source_kind"] == "simulated" else "模拟数据已从实机累计中排除")
    status = {}
    if robot_id:
        robot_status = last_status(store, robot_id).get("robot")
        if robot_status:
            status["robot"] = robot_status
    if account != "" and not daily:
        platform_status = last_status(store, platform_scope(account) if account else "platform").get("platform")
        if platform_status:
            status["platform"] = platform_status
    for side in ("robot", "platform"):
        state = status.get(side) or {}
        if state.get("conflict_count"):
            warnings.append(f"{state['conflict_count']} 条运行事件与已有记录不一致，已拒绝；请保留各端记录并联系管理员")
    robot_state = status.get("robot") or {}
    if listing is not None and robot_state.get("journal_error"):
        warnings.append("机器人运行日志暂不可写：" + robot_state["journal_error"])
    if status.get("platform",{}).get("workflow") is False and not daily:
        warnings.append("研发后台未启用新版接口，策略确认、登记和原件在本机待同步")
    if workflow.get("conflicts"):
        warnings.append("同一段有不同登记，请处理冲突。其他段和原件继续同步。")
    alerts=status.get("platform",{}).get("workflow_errors") or []
    warnings.extend(alerts[:3])
    if (alerts or pending or status.get("platform",{}).get("workflow") is False
        or status.get("platform",{}).get("state")=="error" or status.get("platform",{}).get("rejected")) and workflow.get("statistics"):
        workflow["statistics"].update(approved=False,mtbf=None)
    if status.get("platform",{}).get("backup_pending"):
        warnings.append("原件分块上传中，后续同步将继续传输")
    visible = list(reversed(shown))[offset:offset + RECENT]
    for row in visible:
        if row.get("end_fault") == "inference_paused":
            row["state_label"] = "推理暂停"
        if row.get("end_fault")=="policy_stream_gap":
            row["state_label"]="策略数据中断"
    if test_plan and "windows" in test_plan:
        members = {row["segment_id"] for row in scoped}
        visible = [{**row, "in_test_plan": row["segment_id"] in members} for row in visible]
        if current and current.get("complete_start") and current["segment_id"] not in members:
            warnings.append("当前段开始时未参与此计划，结束本段后可记录新计划的动作。")
        if status.get("platform", {}).get("state") == "error":
            test_plan = {**test_plan, "cached": True}
    return {
        "checkpoint_series": _checkpoint_series(store, [latest, *visible]),
        "robot_id": robot_id, "plan_code": plan_code, "plan": plan, "plans": plans,
        "local_codes": local_codes, "local_sn_labels": local_sn_labels, "test_plan": test_plan,
        "plan_segment_count": len(scoped) if test_plan and "windows" in test_plan else None,
        "progress": progress, "summary": mtbf_result.summary(store, scoped, visible, now),
        "retest_choices":[{k:r[k] for k in ("segment_id","started_at","action","robot_id","end_event","state")}
                          for r in eligible if r.get("end_event") and r.get("key") and r["action"]!="PENDING"
                          and core.measured_intervals([r])[0]],
        "task_rows": [{k:r[k] for k in ("segment_id","action","started_at")} for r in (listing or {}).get("segments",[])
                      if r.get("segment_id") in ((listing or {}).get("offline_task") or {}).get("ids",[])],
        "workflow": workflow, "offline_task": (listing or {}).get("offline_task"),
        "daily": daily, "pause_detection": bool((listing or {}).get("pause_detection")),
        "incident": (listing or {}).get("incident"),
        "current": current, "latest": latest, "segments": visible,
        "offset": offset, "total": len(shown), "selected_sn": selected_sn,
        "pending_runs": pending_runs(store, plan_code, sample, selected_sn) if account != "" and plan_code and not daily and not robot_id else [],
        "listing_at": (listing or {}).get("_checked"),
        "pending_by_robot": [{"robot_id": row[0], "count": row[1]} for row in pending if not daily],
        "pending_start": json.loads(intent[0]) if intent else None,
        "incident_history": (listing or {}).get("incident_history", []),
        "incident_total": (listing or {}).get("incident_total", 0),
        "unsent": unsent, "not_on_robot": missing, "warnings": warnings, "last_sync": status,
        "connected": listing is not None,
    }
