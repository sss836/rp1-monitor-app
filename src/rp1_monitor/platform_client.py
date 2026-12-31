"""Memory-only human platform session for native UI workers, independent of Qt."""

import json
import logging
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import UUID

from . import __version__
from .factory_bridge import (
    MAX_RESPONSE_BUDGET_BYTES,
    UPLOADER_HINT,
    BridgeError,
    JsonHttpClient,
    timestamp,
)
from .logging_setup import new_incident, registry


class NativePlatformError(BridgeError):
    def __init__(self, code, status=None):
        super().__init__(code, status)
        messages = {
            "report_uploader_name_required": UPLOADER_HINT + "请填写后重新提交。",
            "report_submission_reason_too_long": "上传人和提交说明合计超过归档长度限制，请缩短提交说明。",
            "password_login_disabled": "量产服务尚未启用个人账号登录，请联系后台管理员。",
            "mfg_password_reset_by_admin": "请联系量产后台管理员重置个人账号密码。",
            "login_rate_limited": "登录尝试过于频繁，请稍后使用个人账号重试。",
            "https_required": "量产账号登录需要 HTTPS 和受信任的服务器证书。",
            "review_in_feishu_only": "请在飞书审批中审核。",
            "simulated_not_accepted": "模拟数据不能上传到量产台账。",
            "upload_version_too_old": "当前版本过低，任务保留，请先升级上位机后重试。",
            "sn_domain_mismatch": "请核对 SN 测试性质并登录对应系统。",
            "idempotency_conflict": "内容与原提交不一致，请重新核实后提交。",
            "sn_plan_model_mismatch": "工单机型与这份结果的机型不符，请核对机身 SN、实物机型和结果文件。",
            "sn_plan_invalid": "计划查询响应不完整，请重新核对。",
            "factory_mfg_only": "工厂整机结果请登录量产测试系统上传。",
            "backup_read_denied": "平台拒绝读取原件，请核对账号权限、轮次和备份状态。",
            "ledger_names_required": "请分别填写实际测试人和报告提交人的中文姓名。",
            "ledger_evidence_incomplete": "本轮实测原件不完整，请在原工位补齐证据后重新同步台账。",
            "ledger_submission_unavailable": "量产平台暂未支持统一提交，请联系管理员升级。",
            "ledger_basis_stale": "提交依据已变化，请重新同步、核对后再提交。",
            "ledger_conflict": "本轮有结论冲突，请点击同步，核对候选记录和原件。",
            "ledger_catalog_stale": "机型或目录已变化，请点击同步，核对机型和适用项目。",
            "ledger_stale_pass": "报告未提交。实测与复核记录需要核对，已上传的原件保留。",
            "ledger_reimage_required": "实测镜像已升级，请核对本版 SYS-001 自检和 SYS-004 参数。已上传的原件保留。",
            "ledger_motor_incomplete": "SYS-003 / SYS-004 电机回执不完整。请先从原工位同步维护后的同次只读检查原件。",
            "ledger_board_versions": "SYS-001 基础自检的版本记录冲突，请核对 RP005 软件包及 RP022 电池固件原件。",
            "ledger_backup_invalid": "备份原件与本次批次或身份不一致，请核对原工位记录。",
            "ledger_original_invalid": "原件校验失败。请核对自检批次、电机只读回执和无线原件。",
            "local_operation_failed": "本机处理未完成。请在“日志与报错”按诊断编号查看异常，并核对平台回执。",
            "ledger_backup_stale": "本次判定的台账和备份不一致，请同步后重新核对。",
            "ledger_backup_identity": "原件的机器人、机型或轮次与当前样品不符，请核对原工位备份。",
            "ledger_originals_missing": "所选结论缺少对应原件，请在产生这条实测的工位完成同步。",
            "ledger_board_evidence": "自检批次或证据不完整，请同步该批次的 17 项原件。",
            "ledger_row_mismatch": "有项目缺少完整的同机实测摘要，请回原工位核对并同步。",
            "ledger_ack_mismatch": "待测试项目已变化，请重新确认后再提交。",
            "ledger_cycle_closed": "该 SN 的测试轮次已关闭；返修复测须由测试管理员在平台开启新轮次。",
            "ledger_cycle_open": "该 SN 已有进行中的测试轮次。",
            "ledger_cycle_unknown": "平台没有该测试轮次，请先同步。",
            "ledger_identity_stale": "机器人档案身份已被其他上位机更新，请重新读取机器人后再试。",
            "task_owner_or_destination_mismatch": "当前账号和平台下找不到对应任务。请核对原提交账号及平台。新报告请在「结果与提交」中提交。",
            "ledger_hw_bound_elsewhere": "该主控已登记到其他 SN，无法自动归并。请核对铭牌并联系平台管理员。",
            "ledger_robot_bound": "该机器人已有正式 SN，请连接实机，在同步时核对铭牌。",
            "ledger_sn_retired": "已更正的历史编号不能单独同步，请连接实机并使用正式 SN。",
            "ledger_reason_required": "更换主板或机器人编号需要填写原因。",
            "ledger_integrity": "测试事件内容与编号不符，已拒绝；请保留本机记录并联系管理员。",
            "ledger_summary_mismatch": "测试事件摘要与哈希不符，已拒绝；请保留本机记录并联系管理员。",
            "ledger_invalid_event": "测试事件格式无效，已拒绝。",
            "ledger_report_pending": "报告仍在生成，请稍后查看。",
            "ledger_batch_size": "单次上传的测试事件数量超出范围，请重试。",
            "ledger_scope_mismatch": "一次只能上传同一 SN、同一测试轮次的事件。",
            "ledger_invalid_sn": "SN 格式无效。",
            "ledger_archive_mismatch": "关联的结果归档不属于该 SN。",
            "ledger_already_sent": "该报告的飞书消息已发送成功。",
            "ledger_send_in_progress": "飞书消息仍在发送，请稍后查看结果。",
            "mtbf_integrity": "MTBF运行事件与平台已有记录不一致，已拒绝；请保留各端记录并联系管理员。",
            "asset_edit_required": "当前账号没有该计划样品的写入权限，运行记录保留在本机和机器人。",
            "mtbf_filter_required": "请按机器人、计划样品或运行段读取MTBF运行事件。",
            "mtbf_robot_required": "请先在设备连接中接入真实机器人，再开始或结束运行段。",
            "mfg_station_only": "整机上位机仅支持量产岗位或系统管理员登录。",
            "station_login_mismatch": "工位配置错误，请联系管理员（登录通道与 /etc/rp1-monitor/station.toml 不一致或该文件无效，修正后重启上位机）。",
            "mfg_session_required": "该 SN 为量产测试，请登录量产系统。",
            "rd_session_required": "该 SN 为研发测试，请登录研发系统。",
            "cancelled": "操作已取消，已冻结的待传任务仍保留。",
            "login_required": "请先登录平台。",
            "password_change_required": "首次登录必须先修改密码。",
            "invalid_credentials": "账号、当前密码或登录信息不正确。",
            "csrf_invalid": "平台会话校验失败，请重新登录。",
            "forbidden": "当前账号没有此操作权限。",
            "factory_scope_required": "当前工厂账号不能访问研发分区。",
            "request_deadline_exceeded": "平台请求超时；未确认的任务仍保留，请核对后重试。",
            "network_error": "平台网络不可达，未确认的任务仍保留。",
            "archive_context_conflict": "该原始文件已关联其他用例、资产或测试上下文，请先在平台核对原归档；本次未修改旧归类。",
            "archive_verification_conflict": "该原始文件已有不同的人工核实版本，请在平台核对后处理；本次声明未被当成已接收。",
            "archive_identity_or_owner_mismatch": "平台回执身份与冻结任务不一致，任务已保留，请核对原归档。",
            "verification_station_context_mismatch": "人工核实工位必须与本次冻结的执行上下文工位一致。",
            "export_evidence_changed": "导出证据文件已变化，停止上传；请重新读取原始记录并核实。",
            "research_outbox_full": "研发待传任务达到磁盘预算；原件保留，请先处理已有任务。",
            "recording_export_directory_full": "导出证据目录达到磁盘预算；未删除已有证据，请检查存储空间。",
            "recording_export_disk_reserve": "磁盘可用空间不足预留预算，已停止导出并移除未完成副本。",
            "recording_not_ended": "只能导出已经封口的PostgreSQL记录；此状态不代表硬件测试完成。",
            "factory_robot_identity_mismatch": "填写的机器人编号与本地样品绑定不同，请核对后提交。",
            "invalid_selected_cases": "请重新预览并勾选原 CSV 中已有的整机项目。",
            "factory_final_verdict_required": "请在本机核对所选项目及子项。适用项须填写通过或不通过，机型不适用项须标明不适用，再重新提交。",
            "factory_csv_changed_since_preview": "结果CSV与核实预览时的SHA256不同；未创建上传任务，请重新预览核实。",
            "csv_file_required": "请选择原17列整机结果CSV文件，文件名须以.csv结尾。",
            "invalid_17_column_csv": "请核对原17列顺序和长度。最多1000行，电机实测、标准和备注每栏最多2097152字符，其他栏最多65536字符。未上传。",
            "invalid_utf8_csv": "无法按UTF-8读取原CSV，或CSV引号格式无效；请重新用原导出功能生成文件。",
            "csv_single_sn_required": "一个结果CSV须对应一个非空、明确且一致的样品SN；未上传。",
            "csv_single_model_required": "一个结果CSV须对应同一实际24轴或28轴机型；未上传。",
            "csv_source_or_record_identity_mismatch": "CSV各行上位机编号须一致，记录编号不得为空；请核对原文件。",
            "csv_record_identity_invalid_or_duplicate": "原CSV记录编号为空、无效或重复；不得把不同结果合并成同一记录编号。",
            "csv_factory_project_mapping_invalid": "CSV项目、层级或结论与当前SYS-001至SYS-012及原子项定义不符；请核对原文件。",
            "invalid_source_id": "CSV上位机编号格式无效，请核对原工厂导出文件中的上位机编号；不得填机器人SN或路径。",
            "input_file_unavailable": "无法读取所选本地文件，请检查文件是否存在及当前用户读取权限，再重新预览。",
            "invalid_input_file": "所选文件不是允许大小的普通文件；工厂结果CSV最多4MiB，请重新选择原工厂导出文件。",
            "input_file_too_large": "所选本地文件超出读取预算；工厂结果CSV最多4MiB，请重新选择原导出文件。",
        }
        self.incident = new_incident()
        self.message = messages.get(code, f"操作未完成（{code}），请核对平台回执或本地配置。")


class PlatformSessionClient(JsonHttpClient):
    def __init__(self, url, *, ca_file=None, allow_http=False, timeout=15, system="RD", workstation_type=None):
        parts = urlsplit(url)
        if system == "MFG" and parts.scheme != "https" and not (
                allow_http and parts.scheme == "http" and parts.hostname in {"127.0.0.1", "::1", "localhost"}):
            raise NativePlatformError("https_required")
        super().__init__(url, ca_file=ca_file, allow_http=allow_http, timeout=timeout,
                         response_bytes=MAX_RESPONSE_BUDGET_BYTES)
        self._ca_file, self._allow_http = ca_file, allow_http
        if system not in {"RD", "MFG"}:
            raise ValueError("未知系统")
        self.system = system
        self.workstation_type = workstation_type or system
        self.workstation = None
        self.user = None
        self.expires_at = None
        self.generation = 0
        self.cancel_event = None

    def check_cancel(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise NativePlatformError("cancelled")

    def clear(self):
        self._ledger_inventory = None
        self.cookies.clear()
        self.workstation = None
        self.user, self.expires_at = None, None
        self.generation += 1

    def csrf(self):
        values = [cookie.value for cookie in self.cookies if cookie.name == "rp1_csrf"]
        return values[0] if len(values) == 1 else ""

    def session(self):
        expires = timestamp(self.expires_at)
        if self.user and expires and expires <= datetime.now(timezone.utc):
            self.clear()
        role = self.user.get("role") if self.user else None
        ready = bool(self.user and not self.user.get("must_change_password"))
        roles = (self.user or {}).get("mfg_roles", [])
        mfg = self.system == "MFG"
        return {
            "system": self.system, "mfg_roles": roles if mfg else [],
            "authenticated": bool(self.user), "user": dict(self.user) if self.user else None,
            "expires_at": self.expires_at, "generation": self.generation,
            "can_submit_factory": mfg and ready and bool({"MFG_ADMIN", "MFG_OPERATOR"}.intersection(roles)),
            "can_submit_research": not mfg and ready and role in {"SYSTEM_ADMIN", "TEST_EXECUTOR"},
            "can_review_factory": not mfg and ready and role in {"SYSTEM_ADMIN", "TEST_EXECUTOR", "FACTORY_REVIEWER"},
        }

    def display_session(self, directory):
        if not self.session()["can_submit_factory" if self.system == "MFG" else "can_submit_research"] or not self.csrf():
            return None
        from .display_presence import DisplaySession

        return DisplaySession(self, directory, ca_file=self._ca_file, allow_http=self._allow_http)

    def motion_reader(self, generation, cancelled):
        """An independent GET transport. Slow history must not occupy the upload worker."""
        from copy import copy

        user, expiry = self.user, self.expires_at
        if generation != self.generation or not user:
            raise NativePlatformError("login_required", 401)
        if self.system != "MFG":
            raise NativePlatformError("forbidden", 403)
        reader = MotionReader(self.base_url, ca_file=self._ca_file, allow_http=self._allow_http,
                              system="MFG", timeout=10)
        reader.user = dict(user)
        reader.expires_at = expiry
        reader.generation = generation
        reader.cancel_event = cancelled
        for cookie in self.cookies:
            if cookie.name == "rp1_session":
                reader.cookies.set_cookie(copy(cookie))
        reader.active = lambda: self.generation == generation and self.user is user
        reader.check_cancel()
        return reader

    def call(self, method, path, *, payload=None, body=None, key=None, public=False):
        self.check_cancel()
        if not public and not self.session()["authenticated"]:
            raise NativePlatformError("login_required", 401)
        headers = {"X-RP1-Client-Version": __version__}
        if self.system == "MFG":
            headers["X-RP1-System"] = "MFG"
        if method not in {"GET", "HEAD"}:
            if not public:
                if not self.csrf():
                    raise NativePlatformError("csrf_invalid", 403)
                headers["X-CSRF-Token"] = self.csrf()
            if payload is not None:
                body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
                headers["Content-Type"] = "application/json"
            elif body is not None:
                headers["Content-Type"] = "application/octet-stream"
            if key:
                headers["Idempotency-Key"] = key
        try:
            response = self.request(method, path, body=body, headers=headers)
        except BridgeError as exc:
            logging.getLogger("rp1.platform").warning(
                "platform.request_failed", exc_info=True,
                extra={"code": exc.code, "detail": f"HTTP {exc.status} {path.split('?', 1)[0]}"},
            )
            self.check_cancel()
            if exc.status == 401 and exc.code != "invalid_credentials":
                self.clear()
            raise NativePlatformError(exc.code, exc.status) from None
        if response == {} and method == "POST" and path == "/api/v1/auth/logout":
            return {}
        if "data" not in response:
            raise NativePlatformError("invalid_platform_envelope")
        return response["data"]

    def backup_reader(self, route):
        from .ledger_download import BatchReader

        return BatchReader(self, route)

    def _adopt(self, response):
        user = response.get("user") if isinstance(response, dict) else None
        if not isinstance(user, dict) or not user.get("id") or user.get("kind") != "HUMAN":
            self.clear()
            raise NativePlatformError("invalid_login_response")
        if self.system == "RD" and user.get("system") not in {None, "RD"}:
            self.clear()
            raise NativePlatformError("invalid_login_response")
        if self.system == "MFG" and (user.get("system") != "MFG"
                or not isinstance(user.get("mfg_roles"), list)
                or not all(isinstance(item, str) for item in user["mfg_roles"])):
            self.clear()
            raise NativePlatformError("invalid_login_response")
        if self.system == "MFG" and {"MFG_OPERATOR", "MFG_ADMIN"}.isdisjoint(user["mfg_roles"]):
            self.clear()
            raise NativePlatformError("mfg_station_only")
        try:
            UUID(str(user["id"]))
        except (ValueError, TypeError, AttributeError):
            self.clear()
            raise NativePlatformError("invalid_login_response") from None
        if timestamp(response.get("expires_at")) is None:
            self.clear()
            raise NativePlatformError("invalid_login_response")
        if not self.csrf() or not any(c.name == "rp1_session" for c in self.cookies):
            self.clear()
            raise NativePlatformError("invalid_login_response")
        self.user, self.expires_at = dict(user), response.get("expires_at")
        self.generation += 1
        return self.session()

    def login(self, username, password, *, workstation=None):
        if self.session()["authenticated"]:
            self.logout()
        self.clear()
        body = {"username": username, "password": password}
        if self.system == "MFG" and workstation:
            from .factory_bridge import source_id

            self.workstation = source_id(workstation)
            body["workstation"] = self.workstation
        with registry.using(password):
            try:
                return self._adopt(self.call("POST", "/api/v1/auth/login", payload=body, public=True))
            except Exception:
                self.clear()
                raise

    def current_me(self):
        previous = self.session()["user"] or {}
        response = self.call("GET", "/api/v1/auth/me")
        current = response.get("user") if isinstance(response, dict) else None
        if not isinstance(current, dict) or current.get("id") != previous.get("id"):
            self.clear()
            raise NativePlatformError("invalid_login_response")
        # A profile refresh for the same authenticated session must not restart its five-minute timer.
        generation = self.generation
        same_identity = current == previous and response.get("expires_at") == self.expires_at
        result = self._adopt(response)
        if same_identity:
            self.generation = generation
            result = self.session()
        return result

    def change_password(self, current_password, new_password):
        if self.system == "MFG" and not (self.user or {}).get("password_change_supported"):
            raise NativePlatformError("mfg_password_reset_by_admin")
        with registry.using(current_password, new_password):
            self.call("POST", "/api/v1/auth/change-password", payload={
                "current_password": current_password, "new_password": new_password,
            })
            return self.current_me()

    def logout(self):
        try:
            self.call("POST", "/api/v1/auth/logout")
        finally:
            self.clear()

    def post(self, path, body, content_type, *, idempotency_key=None):
        """Compatibility used by the original factory uploader/receipt verifier."""
        self.check_cancel()
        if not self.session()["can_submit_factory"]:
            raise NativePlatformError("forbidden", 403)
        headers = {"X-RP1-Client-Version": __version__, "Content-Type": content_type, "X-CSRF-Token": self.csrf()}
        headers["X-RP1-System"] = "MFG"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            response = self.request("POST", path, body=body, headers=headers)
        except BridgeError as exc:
            logging.getLogger("rp1.platform").warning(
                "platform.request_failed", exc_info=True,
                extra={"code": exc.code, "detail": f"HTTP {exc.status} {path.split('?', 1)[0]}"},
            )
            self.check_cancel()
            if exc.status == 401:
                self.clear()
            raise NativePlatformError(exc.code, exc.status) from None
        if not isinstance(response.get("data"), dict):
            raise NativePlatformError("invalid_platform_envelope")
        return response["data"]

    def upload_result(self, metadata, raw_bytes, idempotency_key):
        from .factory_bridge import PlatformClient
        # The sidecar digest is private outbox metadata. The MFG CSV route
        # accepts only the result fields and binds the trace through /trace.
        if self.system == "MFG":
            metadata = {name: value for name, value in metadata.items() if name != "trace_sha256"}
        return PlatformClient.upload_result(self, metadata, raw_bytes, idempotency_key)

    def upload_trace(self, archive_id, raw_bytes, digest):
        from .factory_bridge import PlatformClient
        return PlatformClient.upload_trace(self, archive_id, raw_bytes, digest)


class MotionReader(PlatformSessionClient):
    """A history read must never turn into synchronization or submission."""

    active = None

    def call(self, method, path, **options):
        if method != "GET" or not path.startswith("/api/v1/factory/robot-ledgers/") or options:
            raise NativePlatformError("forbidden", 403)
        return super().call(method, path)

    def check_cancel(self):
        super().check_cancel()
        session = self.session()
        if (self.active and not self.active()) or not session["authenticated"]:
            raise NativePlatformError("login_required", 401)
        if not session["can_submit_factory"]:
            raise NativePlatformError("forbidden", 403)
