"""Shared RP1 board criteria, independent of TUI verdicts and motor count."""

import math
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .board_check_view import BoardCheckView, board_check_view
from .image_environment import release_version
from .robopi_tui import PLUGIN_VERSIONS

IMAGE_IDENTITY_203 = {
    "BOARD": "robopi2",
    "VENDOR": "roboparty-os",
    "KERNEL_TARGET": "current",
    "VERSION": "26.11.0-trunk-2.0.3",
    "REVISION": "26.11.0-trunk-2.0.3",
    "IMAGE_UUID": "e8713364-c43f-4b1b-b816-3ebf2939d39c",
    "BUILD_REPOSITORY_COMMIT": "4b8460569-dirty",
}


class USBRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=80)
    vendor_id: str = Field(pattern=r"^[0-9a-f]{4}$")
    product_id: str = Field(pattern=r"^[0-9a-f]{4}$")
    count: int = Field(ge=1, le=16)
    min_speed_mbps: float = Field(gt=0, le=100000, allow_inf_nan=False)


class BoardRequirements(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    schema_version: Literal[1] = 1
    name: str = Field(min_length=1, max_length=100)
    ethernet_interfaces: list[str] = Field(min_length=1, max_length=8)
    can_interfaces: dict[str, int] = Field(min_length=1, max_length=16)
    can_bitrates: dict[str, int] = Field(default_factory=dict, max_length=16)
    usb_devices: list[USBRequirement] = Field(min_length=1, max_length=32)
    serial_ports: list[str] = Field(default_factory=list, max_length=32)
    follow_bms_serial: bool = True
    bms_firmware_versions: list[str] = Field(default_factory=list, max_length=32)
    motor_firmware_versions: list[str] = Field(default_factory=list, max_length=32)
    imu_firmware_versions: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("ethernet_interfaces", "serial_ports", "bms_firmware_versions", "motor_firmware_versions", "imu_firmware_versions")
    @classmethod
    def unique_names(cls, values):
        if len(values) != len(set(values)) or any(not value.strip() or len(value) > 100 or any(ord(c) < 32 for c in value) for value in values):
            raise ValueError("配置值不能为空、重复或包含控制字符")
        return values

    @model_validator(mode="after")
    def valid_can(self):
        if any(not name or len(name) > 32 or not name.replace("_", "").isalnum() or mtu not in (16, 72) for name, mtu in self.can_interfaces.items()):
            raise ValueError("CAN接口名称无效，MTU应为16或72")
        if any(name not in self.can_interfaces or not 0 < value <= 10000000 for name, value in self.can_bitrates.items()):
            raise ValueError("CAN波特率必须绑定已有接口且为有效正数")
        ids = [(row.vendor_id, row.product_id) for row in self.usb_devices]
        if len(ids) != len(set(ids)):
            raise ValueError("USB设备标识不能重复，请用数量字段表示同型号多台设备")
        return self


class BoardTestProfile(BoardRequirements):
    image_identity: dict[str, str] = Field(default_factory=lambda: dict(IMAGE_IDENTITY_203))
    image_versions: list[str] = Field(default_factory=lambda: ["2.0.3"], min_length=1, max_length=32)

    image_profiles: dict[str, BoardRequirements] = Field(default_factory=dict, max_length=32)

    @field_validator("image_versions")
    @classmethod
    def valid_image_versions(cls, values):
        if len(set(values)) != len(values) or any(
            len(value) > 32 or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value) for value in values
        ):
            raise ValueError("镜像版本请填写不重复的三段版本号，例如 2.0.3, 2.0.4")
        return values

    @model_validator(mode="after")
    def valid_image(self):
        if (self.image_identity.keys() != IMAGE_IDENTITY_203.keys()
                or any(not value.strip() or len(value) > 100 or any(ord(c) < 32 for c in value)
                       for value in self.image_identity.values())):
            raise ValueError("镜像身份基准必须包含完整有效字段")
        if self.image_profiles:
            self.valid_image_versions(list(self.image_profiles))
        return self

    def effective(self, version):
        selected = self.image_profiles.get(version)
        values = dict(selected) if selected else {}
        return self.model_copy(update={**values, "image_profiles": {}})


def environment_of(row):
    extra = row.get("factory_observations") if isinstance(row, dict) else None
    env = extra.get("environment") if isinstance(extra, dict) else None
    return env if isinstance(env, dict) else {}


def plugin_version(identity, row):
    extra = (row or {}).get("factory_observations") or {}
    versions = extra.get("plugin_versions") or {}
    return versions.get(identity) or ((row or {}).get("plugin") or {}).get("version")


def matching_release(env):
    if not env or env.get("changed"):
        return None
    for key in ("image", "runtime"):
        item = env.get(key)
        if (not isinstance(item, dict) or item.get("duplicate") or item.get("BOARD") != "robopi2"
                or not release_version(item.get("VERSION")) or item.get("REVISION") != item.get("VERSION")):
            return None
    if env["image"]["VERSION"] == env["runtime"]["VERSION"]:
        return release_version(env["image"]["VERSION"])
    return None


def selected_image(reports):
    """An independent inventory can select a profile before RP002, never override it."""
    if reports.get("RP002"):
        return detected_image(reports["RP002"])
    versions = {matching_release(environment_of(r)) for r in reports.values() if environment_of(r)}
    return versions.pop() if len(versions) == 1 else None


def detected_image(row):
    """Only native evidence selects a rule. The operator's target is never used as a reading."""
    if not isinstance(row, dict) or row.get("result") not in ("pass", "fail", "needs_review"):
        return None
    details = row.get("details")
    snapshot = details.get("snapshot") if isinstance(details, dict) else None
    if not isinstance(snapshot, dict):
        return None
    version = release_version(snapshot.get("VERSION"))
    if not version or snapshot.get("BOARD", "robopi2") != "robopi2":
        return None
    if snapshot.get("REVISION", snapshot.get("VERSION")) != snapshot.get("VERSION"):
        return None
    env = environment_of(row)
    if env:
        if not matching_release(env) or env["image"].get("VERSION") != snapshot.get("VERSION"):
            return None
        if any(env["image"].get(k) != snapshot.get(k) for k in ("IMAGE_UUID", "BUILD_REPOSITORY_COMMIT", "VENDOR")):
            return None
    return version


def default_board_profile():
    return BoardTestProfile.model_validate_json((Path(__file__).parent / "data/factory-board-rp1.json").read_text())


def _outcome(readings, failures, missing, scope):
    if failures:
        return BoardCheckView("不通过", "；".join(failures), tuple(readings), "按上述差异处理后重测本项。")
    if missing:
        return BoardCheckView("未完成", "；".join(missing), tuple(readings), "补齐所列证据后重测；无需逐项人工确认。")
    return BoardCheckView("通过", scope, tuple(readings), "")


def _float(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def factory_board_view(identity, report, profile, reports=None, *, nx_usb=None):
    profile = BoardTestProfile.model_validate(profile)
    try:
        selected = plugin_version(identity, report)
        if identity in PLUGIN_VERSIONS and selected and selected not in PLUGIN_VERSIONS[identity]:
            return _outcome([], [], [f"{identity} 插件版本 {selected} 未适配"], "")
        if environment_of(report).get("changed"):
            return _outcome([], [], ["检查期间镜像身份发生变化，请重新读取"], "")
        image_row = report if identity == "RP002" else (reports or {}).get("RP002")
        version = selected_image({**(reports or {}), identity: report})
        if identity != "RP002" and report:
            observation, baseline = environment_of(report), environment_of(image_row)
            if observation and not matching_release(observation):
                return _outcome([], [], ["出厂和运行信息缺失、重复或不一致，请核对本机镜像"], "")
            if baseline and observation and any(baseline.get(k) != observation.get(k) for k in ("image", "runtime")):
                return _outcome([], [], ["与 RP002 的镜像身份不一致，请在本机重新检查"], "")
            if profile.image_profiles and not version and identity in {"RP003", "RP011", "RP022", "RP029", "IMU_FIRMWARE"}:
                return _outcome([], [], ["请先核对 RP002，无法选择镜像测试标准"], "")
        view = _factory_board_view(identity, report, profile.effective(version), reports, nx_usb=nx_usb)
        if selected and identity in {"RP002", "RP003", "RP012"}:
            observed = (environment_of(report).get("image") or {}).get("VERSION")
            label = f"镜像 {release_version(observed) or version or '待核对'} · {identity} 插件 {selected}"
            return BoardCheckView(view.label, view.summary, (label, *view.readings), view.action)
        return view
    except (TypeError, KeyError, AttributeError, ValueError):
        return BoardCheckView("未完成", "报告字段格式不匹配，无法按内置标准判定。", (), "更新采集端或展开原始证据核对；原始结果已保留。")


def _factory_board_view(identity, report, profile, reports=None, *, nx_usb=None):
    """Apply explicit inventory criteria, preserving acquisition errors and raw data."""
    native = board_check_view(identity, report)
    plugin = plugin_version(identity, report)
    if identity == "RP002" and report and report.get("result") in {"pass", "fail", "needs_review"}:
        details = report.get("details") or {}
        if report.get("result") == "fail" and not details.get("mismatches"):
            return native
        snapshot = details.get("snapshot") or {}
        readings = [f"{key}：{snapshot.get(key) or '未知'}" for key in IMAGE_IDENTITY_203]
        readings.append("允许的镜像版本：" + "、".join(profile.image_versions))
        env = environment_of(report)
        if env:
            for key, title in (("image", "出厂"), ("runtime", "运行")):
                item = env.get(key) or {}
                readings.append(f"{title}版本 {item.get('VERSION') or '未知'}，修订 {item.get('REVISION') or '未知'}")
                if item.get("duplicate"):
                    readings.append("重复字段 " + "、".join(item["duplicate"]))
        if plugin in ("1.1", "1.2"):
            # 1.0 compared a fixed manifest. Later releases also support
            # per-board manifests or dynamic checks, including non-Armbian boards.
            mode = details.get("mode")
            checks = details.get("checks")
            if mode not in ("consistency", "approved-manifest") or not isinstance(checks, list) or not checks:
                return _outcome(readings, [], ["缺少镜像核对方式或原生逐项结果"], "")
            if details.get("board") != "robopi2":
                return _outcome(readings, ["插件读取的板型不是 RoboPi2"], [], "")
            for check in checks:
                if (not isinstance(check, dict) or not isinstance(check.get("ok"), bool)
                        or (not check["ok"] and check.get("check") not in (details.get("mismatches") or {}))):
                    return _outcome(readings, [], ["原生逐项检查与差异清单不一致"], "")
            readings.append("身份核对方式 " + ("动态一致性" if mode == "consistency" else "板型清单"))
        version = detected_image(report)
        if not version:
            return _outcome(readings, [], ["镜像与运行信息缺失、重复或不一致，请核对板型和两个版本文件"], "")
        failures = []
        if version not in profile.image_versions:
            failures.append(f"镜像版本 {version} 未列入允许版本")
        # A site may replace an obsolete version baseline, never a vendor, board,
        # kernel, UUID or another original failed check.
        mismatches = details.get("mismatches") or {}
        if not isinstance(mismatches, dict):
            return _outcome(readings, [], ["原生镜像差异格式无效"], "")
        for field, diff in mismatches.items():
            if field in ("VERSION", "REVISION") and isinstance(diff, dict) and diff.get("actual") == snapshot.get(field):
                continue
            failures.append(f"{field} 实测 {snapshot.get(field, '未知')}，原生基准 {diff.get('expected', '未知') if isinstance(diff, dict) else '未知'}")
        if report.get("result") == "needs_review" and not failures:
            return _outcome(readings, [], ["原生插件要求人工复核"], "")
        return _outcome(readings, failures, [], f"镜像版本 {version} 符合本次允许版本。")
    # Only the external hubs move to NX. Keep the RK3588 inventory, USB-CAN
    # driver, errors and all unrecognised plug-ins under the original checks.
    if (identity == "RP012" and nx_usb is not None and report
            and report.get("result") in {"pass", "needs_review", "fail"}):
        from . import head_usb

        if plugin not in ("1.0", "1.1") or not isinstance((report.get("details") or {}).get("hubs"), list):
            return _outcome([], [], ["主控扩展坞插件或清单不完整，无法核对本轮来源"], "")
        proof = nx_usb.get(identity)
        try:
            devices = head_usb.inventory(proof, identity, report)
        except ValueError as exc:
            return _outcome([], [], [str(exc)], "")
        hubs = [d for d in devices if (d["vendor_id"], d["product_id"]) == head_usb.HUB_3
                and d["device_class"] == "09"]
        readings = [f"NX {proof['address']} · {proof['observed_at']}，主控原件仅供对照。"]
        readings.extend(f"NX {h['device']} · USB 3.0 Hub · {h['speed_mbps']} Mb/s" for h in hubs)
        if not any(float(h["speed_mbps"]) >= 5000 for h in hubs):
            return _outcome(readings, ["NX 未识别到速率达到 5000 Mb/s 的外部 USB 3.0 Hub"], [], "")
        return _outcome(readings, [], [], "NX 外部 USB 3.0 Hub 已识别，速率达到 5000 Mb/s。")
    if not report or report.get("result") not in {"pass", "needs_review"}:
        return native
    details, reports = report.get("details") or {}, reports or {}
    readings, failures, missing = [], [], []
    if identity == "RP012" and plugin in ("1.0", "1.1"):
        # 1.1 lists SuperSpeed peripherals separately. Never count a disk or
        # the controller root hub as an external expansion hub.
        hubs = details.get("hubs")
        devices = details.get("superspeed_devices", []) if plugin == "1.1" else []
        if not isinstance(hubs, list) or not isinstance(devices, list):
            return _outcome([], [], ["无法读取扩展坞和高速外设清单"], "")
        external = [h for h in hubs if isinstance(h, dict) and
                    re.fullmatch(r"[0-9]+-[0-9]+(?:[.][0-9]+)*", str(h.get("device", "")))]
        readings = list(native.readings)
        if plugin == "1.1":
            readings.append(f"另有 {len(devices)} 台 SuperSpeed 外设，不计作扩展坞。")
        if not external or report["result"] == "needs_review":
            return _outcome(readings, [], ["未确认外部 USB 3.0 Hub，高速外设不能替代扩展坞"], "")
        rates = [_float(h.get("speed_mbps")) for h in external]
        if not any(rate is not None and rate >= 5000 for rate in rates):
            return _outcome(readings, [], ["缺少外部 Hub 达到 5000 Mb/s 的有效记录"], "")
        return _outcome(readings, [], [], "外部 USB 3.0 Hub 已识别，速率达到 5000 Mb/s。")
    if identity == "IMU_FIRMWARE":
        actual = details.get("version")
        if not isinstance(actual, str) or not actual.strip():
            return _outcome([], [], ["IMU固件版本未读取到"], "")
        readings.append(f"IMU固件版本：{actual}；设备ID：{details.get('imu_id', '未知')}。")
        if not profile.imu_firmware_versions:
            return BoardCheckView("未完成", "已读到IMU固件版本；未设置允许版本，合格状态待确认。", tuple(readings), "在主控测试标准中设置此型号允许的IMU版本。")
        if actual not in profile.imu_firmware_versions:
            return _outcome(readings, [f"IMU固件版本 {actual} 不符合允许版本：{'、'.join(profile.imu_firmware_versions)}"], [], "")
        return _outcome(readings, [], [], "IMU固件版本符合已配置的允许版本。")
    if identity == "RP007":
        # RP007 is an inventory check. Older saved profiles can still contain
        # stricter CAN/IMU settings; they no longer gate this four-port check.
        observations = report.get("factory_observations") or {}
        extra = observations.get("can_interfaces") if isinstance(observations, dict) else None
        extra = extra if isinstance(extra, dict) else {}
        inventories = [details.get("interfaces"), extra.get("interfaces")]
        if not any(isinstance(rows, list) for rows in inventories):
            return _outcome([], [], ["报告未提供可识别的 CAN 接口清单"], "")
        interfaces = {
            row["name"]: row
            for rows in inventories if isinstance(rows, list)
            for row in rows if isinstance(row, dict) and isinstance(row.get("name"), str)
        }
        required = ("can0", "can1", "can2", "can3")
        for name in required:
            row = interfaces.get(name)
            if row is None:
                failures.append(f"未读到 CAN 接口 {name}")
                continue
            readings.append(f"{name}：已识别。")
            fields = [f"{label} {row[key]}" for key, label in (("can_state", "状态"), ("mtu", "MTU"), ("bitrate", "波特率 / bit/s")) if row.get(key) is not None]
            if fields:
                readings.append(f"{name}：{'；'.join(fields)}（仅记录）。")
        readings.append(f"已读到 {sum(name in interfaces for name in required)}/4 路：can0、can1、can2、can3。")
        readings.append("本项只核对四路接口是否存在；状态、模式和波特率仅记录，IMU连续数据单独检查。")
        return _outcome(readings, failures, [], "已读到 can0、can1、can2、can3，4路 CAN 接口齐全。")
    inventory_key = {"RP003": "interfaces", "RP011": "devices", "RP029": "ports"}.get(identity)
    if inventory_key and not isinstance(details.get(inventory_key), list):
        return _outcome([], [], ["报告未提供可识别的设备清单，无法按内置标准判定"], "")
    if identity == "RP003":
        interfaces = {row.get("name"): row for row in details.get("interfaces", []) if isinstance(row, dict)}
        for name in profile.ethernet_interfaces:
            row = interfaces.get(name)
            if sum(isinstance(item, dict) and item.get("name") == name for item in details["interfaces"]) > 1:
                missing.append(f"{name} 接口记录重复，请重读")
                continue
            if row and plugin == "1.1":
                # Additional telemetry is optional. No DHCP or external connectivity required.
                readings.append(f"{name} 驱动 {row.get('driver') or '未知'}，协商速率 {row.get('speed') or '未知'}，"
                                f"IPv4 {row.get('ipv4') or '未提供'}。")
            if row is None:
                failures.append(f"缺少网口 {name}")
            elif not row.get("operstate") or str(row.get("carrier", "")) not in {"0", "1"}:
                missing.append(f"{name} 的运行或链路状态未提供")
            elif row["operstate"] != "up" or str(row["carrier"]) != "1":
                failures.append(f"{name} 未建立网线链路")
            else:
                readings.append(f"{name}：接口运行，已检测到物理链路。")
        return _outcome(readings, failures, missing, "所需网口已识别，已检测到物理链路。")
    if identity == "RP011":
        devices = [row for row in details.get("devices", []) if isinstance(row, dict)]
        nx_devices = None
        if nx_usb is not None:
            from . import head_usb

            proof = nx_usb.get(identity)
            try:
                nx_devices = head_usb.inventory(proof, identity, report)
                readings.append(f"NX {proof['address']} · {proof['observed_at']}。")
            except ValueError as exc:
                missing.append(str(exc))
            if not {head_usb.HUB_2, head_usb.HUB_3}.issubset(
                    {(r.vendor_id, r.product_id) for r in profile.usb_devices}):
                missing.append("交互头机型的 NX 扩展坞标准缺少 USB2 或 USB3 项")
        for required in profile.usb_devices:
            label, inventory = required.label, devices
            if nx_usb is not None:
                if (required.vendor_id, required.product_id) in (head_usb.HUB_2, head_usb.HUB_3):
                    if nx_devices is None:
                        continue
                    label = "NX " + label
                    inventory = [row for row in nx_devices if row["device_class"] == "09"]
                else:
                    label = "RK3588 " + label
            found = [row for row in inventory if str(row.get("vendor_id", "")).lower() == required.vendor_id
                     and str(row.get("product_id", "")).lower() == required.product_id]
            count = len(found)
            readings.append(f"{label} {required.vendor_id}:{required.product_id}：{count}/{required.count} 台。")
            if count != required.count:
                failures.append(f"{label} 数量应为 {required.count}，实际 {count}")
            for row in found:
                speed = _float(row.get("speed_mbps"))
                if speed is None:
                    missing.append(f"{label} 连接速率未提供")
                elif speed < required.min_speed_mbps:
                    failures.append(f"{label} 速率 {speed:g}，要求至少 {required.min_speed_mbps:g} Mb/s")
                else:
                    readings.append(f"{label}：{speed:g} Mb/s，速率符合要求。")
        return _outcome(readings, failures, missing, "必需 USB 设备齐全，数量与连接速率符合配置。")
    if identity == "RP029":
        ports = {f"/dev/{name}" if not str(name).startswith("/dev/") else str(name) for name in details.get("ports", [])}
        required = set(profile.serial_ports)
        if profile.follow_bms_serial:
            bms = reports.get("RP020") or {}
            bms_details = bms.get("details") or {}
            if bms.get("result") != "pass":
                missing.append("先取得 BMS 端口检查结果，自动确定其串口要求")
            elif bms_details.get("port_type") == "serial" and bms_details.get("port"):
                required.add(bms_details["port"])
            elif bms_details.get("port_type") == "can":
                readings.append("BMS 使用 CAN；本项不要求 BMS 串口。")
            else:
                missing.append("BMS 端口类型或路径未提供")
        for name in sorted(required):
            if name not in ports:
                failures.append(f"缺少必需串口 {name}")
            else:
                readings.append(f"{name}：已识别。")
        readings.append(f"共识别 {len(ports)} 个串口；额外串口不影响判定。")
        readings.append("本项仅检查端口存在；实际收发由外设功能测试验证。")
        return _outcome(readings, failures, missing, "配置要求的串口存在性检查通过。")
    if identity == "RP022" and profile.bms_firmware_versions:
        actual = details.get("software_version")
        if not actual:
            missing.append("BMS 固件版本未提供")
        elif actual not in profile.bms_firmware_versions:
            failures.append(f"BMS 固件版本 {actual} 不符合允许版本：{'、'.join(profile.bms_firmware_versions)}")
        else:
            readings.append(f"BMS 固件版本 {actual} 符合允许版本。")
        return _outcome(readings, failures, missing, "BMS 固件版本核对通过。")
    return native
