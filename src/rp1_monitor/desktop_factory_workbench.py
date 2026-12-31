"""Factory case navigation, reusing the panel's existing tools and records."""

from datetime import datetime

from PySide6.QtCore import QSignalBlocker, QSize, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .dexhand_test import RULE as DEXHAND_RULE
from .factory_case_review import QUESTIONS, RUN, available_decisions, can_skip_run
from .factory_result_summary import current_measurement, motor_detail_issue
from .factory_test_catalog import (
    CATEGORY_NAMES,
    HEAD_CASE_CODE,
    MOTION_CASE_CODES,
    WIFI_CASES,
    test_catalog,
)
from .wifi_results import history_text
from .wifi_results import verdict as wifi_verdict
from .wifi_session import can_open as can_open_wifi
from .wifi_session import eligibility
from .zero_review import complete_feedback, review_detail


def _label(text="", name=""):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    if name:
        widget.setObjectName(name)
    return widget


class _Disclosure(QPushButton):
    """Use a bound Qt receiver rather than a signal closure owning its sender."""

    def __init__(self, text, content):
        super().__init__("▸  " + text)
        self.caption = text
        self.content = content
        self.setObjectName("workbenchDisclosure")
        self.setCheckable(True)
        self.toggled.connect(self._expanded)

    def _expanded(self, checked):
        self.content.setVisible(checked)
        self.setText(("▾  " if checked else "▸  ") + self.caption)


_SHORT_NAMES = {
    "SYS-006": "软件归零核对",
    "SYS-002": "灯板确认", "SYS-003": "电机固件", "SYS-004": "电机参数",
    "SYS-012": "急停对频", "SYS-011": "UFO特技",
}
_DESCRIPTIONS = {
    "SYS-014": "仅 2.0.5。读取两端网卡，机器人临时连接工位 Wi-Fi，核对 DHCP 并恢复。",
    "SYS-015": "仅 2.0.5。以样品 SN 开热点。电脑手动连接后，核对 DHCP，测试空载、双向吞吐、满载及停压后延迟。",
    "SYS-001": "打开现有硬件自检工具。17项检查逐项归档到当前SN。",
    "SYS-002": "通过当前实机的后台连接点亮灯板，再记录现场观察。",
    "SYS-003": "在电机维护页读取固件版本，记录保存到当前SN。",
    "SYS-004": "按型号编辑工位目标参数。检查实际值后可选择电机并确认更新差异。",
    "SYS-013": "每侧先检测通信 30 秒，再回零并执行 10 秒空载动作。先固定手臂、清空活动范围。重新读取仅读取身份。",
    "SYS-012": "现场完成远程急停开关对频后，直接记录是否通过。",
    "SYS-005": "保留现有标零工具，完成操作后返回当前SN确认流程状态。",
    "SYS-006": "点击“连接并只读预检”核对关节。4 秒复位后按全身实测角逐轴补偿。保持期间目视核对刻线，点“核对完成，双肘缓降并失能”，现场确认失能后选择结论。",
    "SYS-007": "由人员操作独立急停遥控器，完成后确认现场测试结果。",
    "SYS-008": "开始监听SOC，分别标记换电前后的两块电池，再确认主控与通信状态。",
    "SYS-009": "站立记录达到2小时；策略由人员在机器人端手动启动。",
    "SYS-010": "行走、跑步无两小时时长要求，保留各自原始类型与人工结论。",
    "SYS-011": "24轴使用UFO特技，无两小时时长要求；策略由人员在机器人端手动启动。",
}
_HELP = {
    "SYS-014": "保持网线连接，临时接入 WPA2 网络。网关回包率 ≥95%（5/5）且已恢复网络即通过。",
    "SYS-015": "手动接入热点后点击「已连接，核对并测速」。各段回包率均 ≥95% 且已恢复网络即通过。空载、停压后各至少 95/100，上行、下行各至少 24/25。",
    "SYS-001": "在硬件自检页点击“一键执行17项基础自检”。原14项、IMU连续数据、IMU固件版本、BMS重启恢复依次运行，中文逐项结果自动保存。已经完成的自检也可在原工具中关联当前SN。",
    "SYS-002": "核对SN与当前连接后点击测试。上位机发送固定RGB点灯命令，收到成功回执后由人员确认灯板实际是否亮起。",
    "SYS-003": "固件版本按实际读取值记录；没有定义允许版本时，由现场人员确认测试结论。",
    "SYS-004": "操作前停止 deploy、标零及其他电机工具。更新按型号限定的 KP、KD、POS、SPD、TOR、Kt、CUR、CAN_TIMEOUT 和脚本列出的 Pn 差异，先保存原值，逐项读回。",
    "SYS-013": "固定手臂并退出策略和其他手部程序。清空手指全行程空间，确认可以独立切断手部供电。左右手分别记录，均通过后整项通过。\n" + DEXHAND_RULE,
    "SYS-012": "本页只保存人员点击的通过／不通过结论，不发送对频、急停或电源命令。",
    "SYS-005": "前往“角度与标定”中的现有标零流程。工具使用设备设置中的主界面连接，跳转只定位入口，不自动执行。返回后确认完成或中断；逐电机写零结果仍需后续标定检查。",
    "SYS-006": "缓降前实测软件角与 ±0.5° 的比较仅供参考。人员按现场刻线对齐情况判定。中断或缺反馈不能判通过。不写硬件零位。编码器复查和对侧行程检查单独保留。",
    "SYS-007": "独立急停按钮切断电机电源，主控应保持供电；电机反馈中断不能混同主控掉电。本页只记录人工结论，不发送急停或电源命令；本项不单独要求两小时。",
    "SYS-008": "要求主控全程不断电、无重启，换电后供电、BMS通信及运行正常。允许全程连接网线；SOC变化不能自动证明已换电或通过。缺失、过期不补零，断流标未知；缺少SOC仍可记录人工结论。",
    "SYS-009": "站立记录达到2小时（7200秒）满足时长要求；结论由人员依据实际测试填写。",
    "SYS-010": "行走、跑步无两小时时长要求；保留各自原始类型和现场人工结论。",
    "SYS-011": "特技无两小时时长要求；24轴使用UFO，28轴不适用。现场结论由人员填写。",
}


class _CaseStack(QStackedWidget):
    """A long inactive test must not stretch every other project."""
    def minimumSizeHint(self):
        page = self.currentWidget()
        if page is None:
            return QSize(0, 0)
        size = page.minimumSizeHint()
        size.setHeight(max(size.height(), page.heightForWidth(max(1, self.width()))))
        return size

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self.updateGeometry()

    def sizeHint(self):
        page = self.currentWidget()
        return page.sizeHint() if page else QSize(0, 0)


class FactoryWorkbench(QWidget):
    """One case per page; report status comes only from already loaded rows."""

    def __init__(self, host, record):
        super().__init__(host)
        self.host = host
        self.setObjectName("factoryWorkbench")
        self.current_code = ""
        self._rows = []
        self._rows_sn = ""
        self._report_signature = None
        self._busy = False
        self._walk_type = "walking"
        self.case_items = {}
        self.case_pages = {}
        self.status_labels = {}
        self.environment_labels = {}
        self.feedback_labels = {}
        self.evidence_labels = {}
        self.wifi_buttons = {}
        self.motor_confirmation_buttons = {}
        self.motor_confirmation_labels = {}
        self.review_buttons = {}
        self.review_prompts = {}
        self.motion_slots = {}
        self.motion_actions = {}
        self.catalog = {row["code"]: row for row in test_catalog(host.model.currentData(), wifi=True)}
        host.tool_buttons = {}
        host.motion_export_buttons = []
        host.motion_record_box = record
        record.setParent(self)
        record.hide()
        record.setTitle("")
        record.setObjectName("workbenchRecord")

        # These existing controls keep their callbacks and data lifetime. Only
        # their visual parent changes; no recorder or connection is recreated.
        host.functional_check_box.setParent(self)
        host.functional_check_box.hide()
        record.layout().removeWidget(host.manual_deploy_guide)
        host.manual_deploy_guide.setParent(self)
        host.manual_deploy_guide.hide()
        for button in record.findChildren(QPushButton):
            button.setObjectName("workbenchQuiet")
        host.start_button.setObjectName("workbenchPrimary")
        host.read_button.setObjectName("workbenchPrimary")
        host.motion_notice.setTextFormat(Qt.TextFormat.PlainText)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        layout.addWidget(self.splitter)
        navigation = QFrame()
        navigation.setObjectName("workbenchPane")
        nav_layout = QVBoxLayout(navigation)
        nav_layout.setContentsMargins(12, 14, 12, 10)
        nav_layout.setSpacing(9)
        nav_head = QHBoxLayout()
        nav_head.addWidget(_label("测试清单", "workbenchSection"), 1)
        self.pass_count = _label("", "workbenchCount")
        self.pass_count.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        nav_head.addWidget(self.pass_count)
        nav_layout.addLayout(nav_head)
        self.tree = QTreeWidget()
        self.tree.setObjectName("workbenchTree")
        self.tree.setHeaderHidden(True)
        self.tree.setColumnCount(2)
        self.tree.setRootIsDecorated(False)
        self.tree.setIndentation(0)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tree.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.setMinimumWidth(250)
        self.tree.setMinimumHeight(260)
        self.tree.setVerticalScrollMode(QTreeWidget.ScrollMode.ScrollPerPixel)
        self.tree.setAccessibleName("整机测试清单")
        self.case_filter = QComboBox()
        self.case_filter.setObjectName("factoryCaseFilter")
        self.case_filter.addItem("全部分类", "")
        for key, caption in CATEGORY_NAMES.items():
            self.case_filter.addItem(caption, key)
        self.case_filter.setAccessibleName("测试项目分类")
        self.case_filter.currentIndexChanged.connect(self._filter_cases)
        self.case_progress = QProgressBar()
        self.case_progress.setTextVisible(False)
        self.case_progress.setFixedHeight(7)
        self.case_summary = _label("请选择样品", "workbenchMuted")
        self.case_summary.setWordWrap(True)
        self.case_summary.setToolTip("以本次打开的 SN 和当前机型为准。仅统计主项，模拟证据单独列出。")
        nav_layout.addWidget(self.case_progress)
        nav_layout.addWidget(self.case_filter)
        nav_layout.addWidget(self.tree, 1)
        self.wifi_note = _label("", "workbenchMuted")
        nav_layout.addWidget(self.wifi_note)
        nav_layout.addWidget(self.case_summary)
        self.pages = _CaseStack()
        self.pages.currentChanged.connect(self.pages.updateGeometry)
        self.splitter.setHandleWidth(14)
        self.pages.setObjectName("workbenchPages")
        self.pages.setMinimumWidth(0)
        self.splitter.addWidget(navigation)
        self.splitter.addWidget(self.pages)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([305, 1000])

        # Stable numeric order; grouping is available without sacrificing space for headers.
        for code, row in sorted(self.catalog.items()):
            self._add_case_item(code, row)
            self._build_page(row)
        self.tree.currentItemChanged.connect(self._tree_changed)
        host.notice.text_changed.connect(self._notice_changed)
        self.setStyleSheet(_STYLE)
        self.select_case("SYS-001")
        self.refresh_status([])

    def _add_case_item(self, code, row):
        item = QTreeWidgetItem([f"{code}  {_SHORT_NAMES.get(code, row['name'])}", "未测"])
        item.setData(0, Qt.ItemDataRole.UserRole, code)
        item.setSizeHint(0, QSize(0, 31))
        item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.tree.addTopLevelItem(item)
        self.case_items[code] = item

    def sync_head_option(self, enabled):
        code = HEAD_CASE_CODE
        self.host.head_button.setVisible(enabled)
        if not enabled:
            if code in self.case_items:
                self.host.head_mirror.stop()
                if self.current_code == code:
                    self.select_case("SYS-001")
                self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(self.case_items.pop(code)))
                self.head_page.clear()
            return
        if code not in self.case_items:
            if code not in self.catalog:
                self.catalog[code] = next(row for row in test_catalog(28, interactive_head=True) if row["code"] == code)
                self._build_page(self.catalog[code])
            self._add_case_item(code, self.catalog[code])
            self._filter_cases()
        self.head_page.refresh()

    @property
    def current_page(self):
        return self.pages.currentWidget()

    def _button(self, layout, text, action, *, primary=False):
        button = self.host._button(layout, text, action)
        button.setObjectName("workbenchPrimary" if primary else "workbenchQuiet")
        button.setMinimumHeight(35)
        button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        return button

    def _disclosure(self, layout, text, content):
        toggle = _Disclosure(text, content)
        content.hide()
        layout.addWidget(toggle)
        layout.addWidget(content)

    def _build_page(self, row):
        host, code = self.host, row["code"]
        page = QFrame()
        page.setObjectName("workbenchPane")
        body = QVBoxLayout(page)
        body.setContentsMargins(18, 14, 18, 14)
        body.setSpacing(10)
        top = QHBoxLayout()
        top.setSpacing(12)
        title = _label(row["name"], "workbenchTitle")
        title.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        top.addWidget(title)
        top.addWidget(_label(f"{code}   /   {CATEGORY_NAMES[row['category']]}", "workbenchEyebrow"), 1)
        badge = _label("未测", "workbenchBadge")
        badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        top.addWidget(badge)
        self.status_labels[code] = badge
        if row["category"] == "MOTION":
            export_button = self._button(top, "导出报告 CSV", lambda: host.result_summary.export())
            export_button.setEnabled(False)
            host.motion_export_buttons.append(export_button)
        body.addLayout(top)
        if code == HEAD_CASE_CODE:
            from .desktop_interactive_head import HeadChecksPage

            self.head_page = HeadChecksPage(self)
            body.addWidget(self.head_page)
            self.case_pages[code] = page
            self.pages.addWidget(page)
            return
        for key, question in QUESTIONS.items():
            if key.split("/")[0] != code:
                continue
            bar = QFrame()
            bar.setObjectName("caseQuestion")
            line = QHBoxLayout(bar)
            line.setContentsMargins(12, 8, 12, 8)
            prompt = _label(question, "workbenchSection")
            line.addWidget(prompt, 1)
            self.review_prompts[key] = prompt
            self.review_buttons[key] = {}
            if key == "SYS-001":
                self.board_review_button = self._button(
                    line, "复核 17 个子项", lambda: host.show_case_result("SYS-001"), primary=True)
            for answer in ("通过", "不通过"):
                button = self._button(line, answer, lambda _checked=False, k=key, v=answer:
                                      host.confirm_case(k, v), primary=answer == "通过")
                button.setAccessibleName(f"{key} 人工确认 {answer}")
                if key == "SYS-001":
                    button.setText("复核" + answer)
                self.review_buttons[key][answer] = button
            body.addWidget(bar)
            bar.hide()
        if code == "SYS-010":
            children = QHBoxLayout()
            self.walk_status = _label("", "workbenchMuted")
            children.addWidget(self.walk_status, 1)
            self.skip_run = self._button(children, "无跑步策略，标记不适用",
                                         lambda: host.confirm_case(RUN, "不适用"))
            body.addLayout(children)
        self.environment_labels[code] = _label("", "workbenchMuted")
        body.addWidget(self.environment_labels[code])
        if row["category"] != "MOTION":
            body.addWidget(_label(_DESCRIPTIONS[code], "workbenchMuted"))
        actions = QHBoxLayout()
        actions.setSpacing(10)
        if code == "SYS-006":
            for target, caption in (("software_zero", "打开软件归零"), ("zero_reference_check", "标零位复查"),
                                    ("calibration_check", "对侧行程检查（选测）")):
                host.tool_buttons[target] = self._button(actions, caption,
                    lambda _checked=False, route=target, item=row["item"]: host.tool_requested.emit(route, item),
                    primary=target == "software_zero")
        elif code in ("SYS-001", "SYS-005"):
            target, caption = {
                "SYS-001": ("board", "前往硬件自检（17项）"),
                "SYS-005": ("calibration", "前往标定"),
            }[code]
            host.tool_buttons[target] = self._button(actions, caption,
                lambda _checked=False, route=target, item=row["item"]: host.tool_requested.emit(route, item), primary=True)
            if code == "SYS-001" and not host.store.free_test:
                self.recover_board = self._button(actions, "核对本机完整批次", host.review_full_board)
                self.recover_board.hide()
                self._button(actions, "同步部署版本", host.read_deploy_revision)
                self._button(actions, "重新核验镜像", host.recheck_wifi_image)
                host.deploy_revision_label = _label("部署版本　未采集", "workbenchMuted")
                host.deploy_revision_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                body.addWidget(host.deploy_revision_label)
        elif code in ("SYS-003", "SYS-004"):
            section = "firmware" if code == "SYS-003" else "parameters"
            button = self._button(actions,
                "前往电机固件维护" if section == "firmware" else "前往电机参数检查 / 更新",
                lambda _checked=False, section=section: host.open_motor_parameters(section), primary=True)
            if code == "SYS-004":
                from .desktop_motor_profile import edit_motor_profile

                host.parameter_button = button
                self._button(actions, "编辑工位型号参数…", lambda: edit_motor_profile(host))
            else:
                host.firmware_button = button
        elif code in WIFI_CASES:
            from .desktop_wifi import open_wifi

            caption = "Wi-Fi 连接测试" if code == "SYS-014" else "AP 热点测试"
            self.wifi_buttons[code] = self._button(actions, caption, lambda: open_wifi(host, code), primary=True)
        elif code == "SYS-013":
            from . import desktop_hands
            host.hand_cards = _label("读取手部 SN 与固件版本", "workbenchMuted")
            host.hand_cards.setTextFormat(Qt.TextFormat.PlainText)
            host.hand_cards.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            body.addWidget(host.hand_cards)
            self.hand_buttons = [
                self._button(actions,"重新读取",lambda: host.observe_hand("probe")),
                self._button(actions,"测试待测手",lambda: host.observe_hand("pending"),primary=True),
                self._button(actions,"查看曲线",lambda: desktop_hands.curves(host)),
                self._button(actions,"版本与登记",lambda: desktop_hands.manage(host))
            ]
            for side, label in (("left", "左手复测"), ("right", "右手复测")):
                self.hand_buttons.append(self._button(actions, label,
                    lambda _checked=False, value=side: host.observe_hand(value), primary=True))
        elif code == "SYS-002":
            host.light_confirm_button = self._button(actions, "SYS-002 · 测试灯板", host.test_light, primary=True)
        elif code in ("SYS-007", "SYS-008"):
            key = "remote_estop" if code == "SYS-007" else "battery_hot_swap"
            button = host.functional_buttons[key]
            button.setParent(page)
            button.setObjectName("workbenchPrimary")
            button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            actions.addWidget(button)
            button.show()
        if row["category"] != "MOTION":
            actions.addStretch()
            body.addLayout(actions)
            if code == "SYS-013":
                body.addWidget(_label("自动识别手部 SN 和固件 → 运行一轮动作 → 自动停止并核对失能 → 保存判定结果",
                                      "workbenchHint"))
        if row["category"] == "MOTION":
            if code == "SYS-011":
                self.stunt_notice = _label("", "workbenchMuted")
                body.addWidget(self.stunt_notice)
            slot = QWidget()
            slot_layout = QVBoxLayout(slot)
            slot_layout.setContentsMargins(0, 0, 0, 0)
            body.addWidget(slot)
            self.motion_slots[code] = slot_layout
        else:
            heading = "自动判定结果" if code == "SYS-013" else "测试返回后的确认"
            body.addWidget(_label("无线测量记录" if code in WIFI_CASES else heading, "workbenchSection"))
            evidence = _label("尚未记录结果。", "workbenchEvidence")
            body.addWidget(evidence)
            self.evidence_labels[code] = evidence
            if code in ("SYS-003", "SYS-004"):
                confirmation_note = _label("人工复核：尚未确认。", "workbenchSection")
                body.addWidget(confirmation_note)
                self.motor_confirmation_labels[code] = confirmation_note
                confirmation = QHBoxLayout()
                self.motor_confirmation_buttons[code] = {}
                for verdict, caption in (("通过", "确认无问题，标记通过"), ("不通过", "标记不通过")):
                    button = self._button(confirmation, caption,
                        lambda _checked=False, value=code, result=verdict: host.confirm_motor_check(value, result),
                        primary=verdict == "通过")
                    button.setAccessibleName(f"{code} {caption}")
                    self.motor_confirmation_buttons[code][verdict] = button
                confirmation.addStretch()
                body.addLayout(confirmation)
                body.addWidget(_label("先读取检查结果，再点击确认。结论保存到当前SN，并进入报告。", "workbenchMuted"))
            elif code == "SYS-002":
                host.light_stage_note = _label("灯板现场确认：尚未记录。")
                body.addWidget(host.light_stage_note)
            elif code == "SYS-005":
                host.calibration_confirmation_note = _label("整机标定：尚未确认。")
                body.addWidget(host.calibration_confirmation_note)
                self._button(body, "标定结束，确认状态", host.confirm_calibration)
            elif code == "SYS-006":
                review = QHBoxLayout()
                self.zero_buttons = {}
                for status, caption in (("pass", "通过"), ("fail", "不通过")):
                    button = self._button(review, caption, lambda _checked=False, value=status:
                                          host.confirm_software_zero(value), primary=status == "pass")
                    button.setAccessibleName(f"SYS-006 人工核对 {caption}")
                    self.zero_buttons[status] = button
                review.addStretch()
                body.addLayout(review)
                self.zero_note = _label("请先打开软件归零，完成后由人员判定。", "workbenchMuted")
                body.addWidget(self.zero_note)
                host.calibration_stage_note = _label("标定检查：尚未关联；先选SN，已有结果可导入。")
                extras = QWidget()
                extra_layout = QVBoxLayout(extras)
                extra_layout.addWidget(host.calibration_stage_note)
                self._button(extra_layout, "导入已有标定检查 JSON", host.import_calibration_check)
                self._disclosure(body, "其他检查记录与导入", extras)
            elif code == "SYS-012":
                host.estop_pairing_note = _label("未测试；请先选择整机SN。")
                body.addWidget(host.estop_pairing_note)
                host.estop_pairing_box = page
                pairing = QHBoxLayout()
                host.estop_pairing_buttons = {}
                for value, caption in (("pass", "通过"), ("fail", "不通过")):
                    button = self._button(pairing, caption,
                        lambda _checked=False, status=value: host.record_estop_pairing(status), primary=value == "pass")
                    button.setAccessibleName(f"{code} 远程急停开关对频测试 {caption}")
                    host.estop_pairing_buttons[value] = button
                pairing.addStretch()
                body.addLayout(pairing)
        feedback = _label("", "workbenchFeedback")
        feedback.hide()
        body.addWidget(feedback)
        self.feedback_labels[code] = feedback
        results = QHBoxLayout()
        if row["category"] == "MOTION":
            self.motion_actions[code] = results
        if code in WIFI_CASES:
            self._button(results, "查看无线复测历史", lambda: open_wifi(host, code, history=True))
        else:
            result_button = self._button(results, "查看结果 / 逐项复核", lambda _checked=False, value=code: host.show_case_result(value))
            if code == "SYS-001":
                self.board_details_button = result_button
                result_button.setText("查看并复核 17 个子项")
        if code == "SYS-001":
            host.tool_buttons["hardware_notes"] = self._button(results, "查看灯板 / 电机参数说明",
                lambda: host.tool_requested.emit("hardware_notes", 1))
        results.addStretch()
        body.addLayout(results)
        help_widget = _label(_HELP.get(code, host.manual_deploy_guide.text()), "workbenchHelp")
        self._disclosure(body, "操作说明、通过标准与连接要求", help_widget)
        body.addStretch(1)
        self.case_pages[code] = page
        self.pages.addWidget(page)

    def _filter_cases(self):
        category = self.case_filter.currentData()
        if category and self.catalog[self.current_code]["category"] != category:
            if not self.select_category(category):
                self.case_filter.setCurrentIndex(0)
                return
        for code, item in self.case_items.items():
            item.setHidden(bool(category and self.catalog[code]["category"] != category))
        self.tree.scrollToItem(self.case_items[self.current_code])

    def _tree_changed(self, current, _previous):
        if current is not None:
            code = current.data(0, Qt.ItemDataRole.UserRole)
            if code:
                self.select_case(code)

    def select_case(self, code):
        busy = self._busy or self.host.busy or getattr(getattr(self.host, "result_summary", None), "busy", False)
        if code == HEAD_CASE_CODE and code not in self.case_items:
            return False
        if code in WIFI_CASES and (code not in self.case_items or self.case_items[code].isDisabled()):
            return False
        if code not in self.case_pages or (busy and code != self.current_code):
            return False
        host, row = self.host, self.catalog[code]
        self.current_code = code
        if self.case_filter.currentData() and self.case_filter.currentData() != row["category"]:
            self.case_filter.setCurrentIndex(0)
        host.selected_stage = row["item"]
        if self.tree.currentItem() is not self.case_items[code]:
            with QSignalBlocker(self.tree):
                self.tree.setCurrentItem(self.case_items[code])
        self.pages.setCurrentWidget(self.case_pages[code])
        if code == HEAD_CASE_CODE:
            self.head_page.refresh()
        if row["category"] == "MOTION":
            desired = {"SYS-009": "standing", "SYS-010": self._walk_type, "SYS-011": "stunt"}[code]
            with QSignalBlocker(host.test_type):
                host.test_type.setCurrentIndex(host.test_type.findData(desired))
            self.motion_slots[code].addWidget(host.motion_record_box)
            self.motion_actions[code].insertWidget(0, host.motion_result_button)
            host.motion_type_options.setVisible(code == "SYS-010")
            host.motion_record_heading.setText(f"本轮{row['name']}记录")
            host.motion_result_button.setText("另存本机运控数据附件")
            host.motion_record_box.show()
        self._notice_changed(host.notice.text())
        self.update_model_controls()
        self.pages.updateGeometry()
        self.updateGeometry()
        return True

    def select_stage(self, number):
        code = {1: "SYS-001", 2: "SYS-005", 3: "SYS-006", 5: "SYS-011"}.get(number)
        if number == 4:
            code = "SYS-009"
        return self.select_case(code) if code else False

    def select_category(self, category):
        code = next((code for code, row in self.catalog.items() if row["category"] == category), None)
        return self.select_case(code) if code else False

    def motion_type_changed(self):
        kind = self.host.test_type.currentData()
        if kind in ("walking", "running"):
            self._walk_type = kind
        code = MOTION_CASE_CODES.get(kind)
        if code:
            self.select_case(code)

    def set_busy(self, busy):
        self._busy = bool(busy)
        self.tree.setEnabled(not self._busy)
        self.case_filter.setEnabled(not self._busy)

    def update_model_controls(self):
        host = self.host
        supported = host.model.currentData() != 28
        self.stunt_notice.setText("24轴使用UFO特技。" if supported else "28轴不适用UFO特技，无需开始记录；已有历史结果仍可查看。")
        enabled = not self._busy and not host.busy and not host.closing
        if getattr(host, "workbench", None) is self:
            host.update_motion_controls()
        for button in self.wifi_buttons.values():
            button.setEnabled(enabled and can_open_wifi(host))
        for button in self.hand_buttons:
            button.setEnabled(enabled and bool(host.sn) and host.model.currentData() == 28)
        for button in host.estop_pairing_buttons.values():
            button.setEnabled(enabled and bool(host.sn))
        host.tool_buttons["software_zero"].setEnabled(enabled and bool(host.sn))
        self.update_zero_review()
        self._update_confirmation_controls()
        self.refresh_status()

    def update_zero_review(self):
        host = self.host
        latest = host.result_rows[2]["latest"] if host.sn and getattr(host, "result_rows", None) else None
        receipt = (latest or {}).get("software_zero")
        current = receipt and latest["sn"] == host.sn and receipt["dof"] == host.model.currentData()
        pending = bool(current and latest["status"] == "incomplete")
        error = host.zero_save_errors.get(host.sn)
        ready = pending and not (self._busy or host.busy or host.closing or error)
        self.zero_buttons["pass"].setEnabled(bool(ready and complete_feedback(receipt)))
        self.zero_buttons["fail"].setEnabled(bool(ready))
        if error:
            message = error
        elif not current:
            message = "请先打开软件归零，完成后由人员判定。"
        elif not pending:
            message = "本次人工结论已保存。重新归零可开始复测，原记录保留。"
        elif receipt["angles_deg"] is None:
            message = f"本轮已中断，可记录不通过或重新归零。{receipt['reason']}"
        else:
            message = "缓降前实测 · " + review_detail(receipt["angles_deg"], receipt["dof"])
            if complete_feedback(receipt):
                message += "请现场确认电机已失能，再按刻线核对结果选择通过或不通过。"
            else:
                message += "反馈或失能请求记录不完整，不能判通过。"
            if receipt.get("elbow_trim_deg"):
                left, right = receipt["elbow_trim_deg"]
                message += f" 核对时左肘命令 {left:+.2f}°，右肘命令 {right:+.2f}°。"
        self.zero_note.setText(message)

    def _update_confirmation_controls(self):
        idle = not self._busy and not self.host.busy and not self.host.closing
        rows = {row.get("row_key"): row for row in self._rows} if self._rows_sn == self.host.sn else {}
        for code in ("SYS-001", "SYS-005", "SYS-009", "SYS-010", "SYS-011"):
            group = [row for row in rows.values() if row.get("case_code") == code]
            choices = available_decisions(group)
            motion = code in MOTION_CASE_CODES.values()
            active = motion and self.host._active_motion_row()
            recording = bool(active and active["sn"] == self.host.sn and MOTION_CASE_CODES.get(active["test_type"]) == code)
            if code == "SYS-010":
                self.walk_status.setText(rows.get(code, {}).get("child_summary", ""))
                self.walk_status.setVisible(bool(self.walk_status.text()))
                self.skip_run.setVisible(can_skip_run(group) and not self.host.has_running_record())
                self.skip_run.setEnabled(idle and not recording)
            for key, buttons in self.review_buttons.items():
                if key.split("/")[0] != code:
                    continue
                prompt = self.review_prompts[key]
                prompt.parentWidget().setVisible(key in choices)
                if key == "SYS-001":
                    self.board_details_button.setVisible(key not in choices)
                    self.board_review_button.setEnabled(idle)
                    if hasattr(self, "recover_board"):
                        self.recover_board.setVisible(key in choices and any(
                            r["level"] == "子项" and r["verdict"] == "未测试" for r in group))
                        self.recover_board.setEnabled(idle)
                if key not in choices:
                    continue
                reason = choices[key]
                text = QUESTIONS[key]
                if key == "SYS-001":
                    missing = sum(r["level"] == "子项" and r["verdict"] == "未测试" for r in group)
                    text = "SYS-001 主项复核"
                    if missing and reason:
                        text = f"本轮已取得 {17 - missing}/17 项，还缺 {missing} 项报告。"
                        reason = ("已测完可点「核对本机完整批次」。" if hasattr(self, "recover_board")
                                  else "请前往硬件自检，完成本轮后再复核通过。")
                    elif not reason:
                        text = "同一批次 17 项均已通过，请核对明细后点「复核通过」。"
                if rows[key].get("source_kind") == "simulated":
                    text = "模拟数据 · " + text
                if recording:
                    reason = "本项正在记录，请结束记录后再确认。"
                if motion and rows[key].get("robot_summary") and key != "SYS-010":
                    text += "（机器人摘要）"
                    if key == "SYS-009" and not reason:
                        text += "\n选择通过时会核实时长，缺原片段时自动补读。"
                prompt.setText(text + ("\n" + reason if reason else ""))
                buttons["通过"].setEnabled(idle and not reason)
                buttons["不通过"].setEnabled(idle and not recording)
                buttons["通过"].setToolTip(reason or "保存本项人工结论")
        for code, buttons in self.motor_confirmation_buttons.items():
            available = idle and bool(self.host.sn) and bool(rows.get(code, {}).get("evidence"))
            for button in buttons.values():
                button.setEnabled(available)
                button.setToolTip("保存本项人工结论" if available else "先打开SN并读取本项检查结果")

    def _notice_changed(self, text):
        for code, label in self.feedback_labels.items():
            if code == self.current_code:
                label.setText("最近操作提示：" + text)
                label.setVisible(bool(text) and self.catalog[code]["category"] != "MOTION")
            else:
                label.hide()

    def show_environment(self):
        from .factory_board_profile import environment_of, matching_release
        from .image_compatibility import case_guidance
        from .inspection import check_wireless_reference, cycle_start

        row = self.host.image_reading
        wifi, reason = eligibility(self.host)
        available = can_open_wifi(self.host)
        note = "可进入测试，执行前核验镜像" if available and not wifi else reason or "已核验 2.0.5"
        self.wifi_note.setText("无线专项 · " + note)
        self.wifi_note.setToolTip(reason)
        session = self.host.image_session()
        history = []
        opened, issue = None, ""
        if session and not self.host.store.free_test:
            try:
                with self.host.store.lock:
                    opened = cycle_start(self.host.store.db, session[0])
                    history = [r for r in self.host.store.wifi_history(session[0])
                               if r["robot_id"] == session[1] and r["sn"] == session[0]
                               and r["source_kind"] == "ros2" and not r.get("simulated")]
                    for record in history:
                        check_wireless_reference(self.host.store.db, record)
            except (ValueError, TypeError, KeyError):
                issue = "请核对本轮台账、无线原件与机器人摘要后重新同步。"
                self.wifi_note.setText("无线专项 · " + issue)
        env = self.host.wifi_environment or (environment_of(row) if row else None)
        version = matching_release(env) if not self.host.wifi_issue else None
        if (not available and self.current_code in WIFI_CASES
                and not any(r["code"] == self.current_code for r in history)):
            self.select_case("SYS-001")
        self._filter_cases()
        for code in WIFI_CASES:
            records = [r for r in history if r["code"] == code]
            matching = [r for r in records if r["image"] == wifi]
            recent = next((r for r in matching if not opened or
                           datetime.fromisoformat(r["saved"].replace("Z", "+00:00")) >= opened), None)
            details = "当前样品尚无无线测量记录。"
            status = "未测" if available else "不可用"
            if issue:
                status, details = "待核对", issue
            elif recent:
                status = wifi_verdict(recent) + (" · 机器人" if recent.get("robot_summary") else "")
                from . import reimage
                from .factory_ledger import utc_time
                source = reimage.installation_source(self.host.store, session[0], recent.get("measurement_id"))
                if source:
                    status += " · " + source
                if sum(utc_time(x["saved"]) == utc_time(recent["saved"]) for x in matching) > 1:
                    status = "待核对 · 同时存在多份记录"
                details = history_text(recent, wifi)
                if any(r["image"] != wifi for r in records):
                    details += "\n另有其他镜像的记录，可查看无线复测历史。"
            elif matching:
                status = "有历史"
                details = "当前轮次尚无同镜像测量记录。上轮记录可在无线复测历史中查看。"
            elif records:
                changed = bool(wifi or version and version != "2.0.5")
                status = "镜像已变" if changed else "有历史"
                message = "镜像已变更，当前镜像未测。" if changed else "当前镜像尚未核验。"
                details = message + "以下为历史记录。\n" + history_text(records[0], wifi)
            if code == "SYS-014" and HEAD_CASE_CODE in self.case_items:
                from . import interactive_head
                snap = self.head_page.snapshot
                head = snap["checks"].get("head_wifi", {}) if snap and snap["sn"] == self.host.sn else {}
                head_state = interactive_head.RESULTS.get(head.get("result"), "未测")
                details = (f"主控 Wi-Fi　{status}\n{details}\n\n交互头 Wi-Fi　{head_state}\n"
                           + head.get("note", "通过有线 ADB 测试 RoboParty_5G，需确认无线 IPv4。"))
                status = interactive_head.combine(status.split(" · ")[0], head_state)
                if not recent and not head and not issue:
                    status = "未测" if available else "不可用"
                self.wifi_buttons[code].setText("测试主控与交互头 Wi-Fi")
            elif code == "SYS-014":
                self.wifi_buttons[code].setText("Wi-Fi 连接测试")
            item = self.case_items[code]
            item.setDisabled(not available and not records)
            item.setText(1, status)
            color = {"通过": "#20815b", "不通过": "#b33b46"}.get(status.split(" · ")[0])
            item.setForeground(1, QColor(color or ("#986923" if records else "#42546c")))
            for column in (0, 1):
                item.setToolTip(column, details if records else reason or self.catalog[code]["name"])
            self.status_labels[code].setText(status)
            self.evidence_labels[code].setText(details)
            self.case_pages[code].setEnabled(not item.isDisabled())
            self.wifi_buttons[code].setEnabled(available)
        notes = case_guidance(row, self.host.model.currentData()) if row else {}
        for code, label in self.environment_labels.items():
            message = notes.get(code, "")
            if not row and code == "SYS-001":
                message = "无线专项 · " + note + "。"
                message += " RP002 正式自检和 Deploy 配置另行核对。"
            if code in WIFI_CASES and available and not wifi:
                message = "可直接进入测试，先核验实机镜像。仅支持 RoboPi2 2.0.5。"
            if code in WIFI_CASES and wifi and not self.host.wifi_report_id:
                message = "当前镜像已核验。提交时由平台核对本轮 RP002 与无线记录。"
            if code in WIFI_CASES and not available:
                message = reason
            label.setText(message)
            label.setVisible(bool(message))

    def refresh_status(self, rows=None):
        if rows is not None:
            self._rows = list(rows)
            self._rows_sn = self.host.sn
            self._report_signature = None
        signature = (self.host.sn, self.host.model.currentData())
        if self._report_signature == signature:
            return
        self._report_signature = signature
        self.show_environment()
        by_code = {row.get("case_code"): row for row in self._rows
                   if row.get("level") != "子项" and self._rows_sn == self.host.sn}
        colors = {"通过": "#20815b", "不通过": "#b33b46", "待复核": "#986923", "中断": "#986923"}
        counts = dict(passed=0, failed=0, review=0, missing=0, simulated=0)
        from . import reimage
        origins = reimage.labels(self.host.store, self.host.sn, self._rows) if self.host.sn else {}
        for code, item in self.case_items.items():
            if code in WIFI_CASES or code == HEAD_CASE_CODE:
                continue
            row = by_code.get(code, {}) if self.host.sn else {}
            verdict = str(row.get("verdict") or "未测试")
            if code in ("SYS-001", "SYS-004") and origins.get(code) == "镜像升级，需补测":
                verdict = "未测试"
            motor_issue = motor_detail_issue(code, row.get("actual_result"), verdict)
            if motor_issue and verdict == "通过":
                verdict = "待复核"
            if code == "SYS-011" and self.host.model.currentData() == 28:
                verdict = "不适用"
            if code == "SYS-013":
                if not self.host.sn:
                    verdict = "待选样品"
                elif self.host.model.currentData() != 28:
                    verdict = "不适用"
            simulated = "simulated" in str(row.get("source_kind", "")).lower()
            if self.host.sn and verdict not in ("不适用", "待选样品"):
                bucket = {"通过":"passed", "不通过":"failed", "未测试":"missing"}.get(verdict, "review")
                counts["simulated" if simulated else bucket] += 1
            text = "未测" if verdict == "未测试" else verdict
            if code in origins:
                text += " · " + origins[code]
            if motor_issue:
                text += " · 明细不全"
            elif row.get("edited") and verdict != row.get("original_verdict"):
                text += " · 改判"
            elif row.get("robot_summary"):
                text += " · 机器人"
            if simulated:
                text += " · 模拟"
            color = colors.get(verdict, "#7b899e")
            item.setText(1, text)
            item.setForeground(1, QColor(color))
            item.setToolTip(1, text)
            actual = current_measurement(row) if row else ""
            if motor_issue:
                actual = motor_issue + "\n" + actual
            item.setToolTip(0, f"{self.catalog[code]['name']}\n{actual or '尚未保存结果'}")
            self.status_labels[code].setText("结论 · " + text)
            self.status_labels[code].setStyleSheet(f"color:{color};background:#f5f8fc;border:1px solid #dce4ef;border-radius:5px;padding:6px 10px;")
            if code in self.motor_confirmation_labels:
                confirmed = row.get("edited") and verdict in ("通过", "不通过")
                self.motor_confirmation_labels[code].setText(f"已保存人工结论：{verdict}。" if confirmed else "人工复核：尚未确认。")
            if code in self.evidence_labels:
                summary = actual or "尚未记录结果。"
                if not motor_issue and row.get("edited") and verdict != row.get("original_verdict"):
                    summary = f"本次人工结论 · {verdict}\n实测记录（保留改判前的观察）\n{summary}"
                if code == "SYS-005" and row.get("robot_summary"):
                    self.host.calibration_confirmation_note.setText(
                        "机器人已记录标定流程完成，请按现场验收结果选择结论。" if row.get("calibration_completed") and verdict == "待复核"
                        else "当前标定结论 · " + verdict)
                if row.get("soc_summary"):
                    summary = row["soc_summary"] + "\n" + summary
                if code == "SYS-013" and not self.host.sn:
                    summary = "请在本页上方打开样品 SN。新建 28 轴样品时，先选择「RP1 · 28轴」，再点击「打开 / 新建SN」。"
                elif code == "SYS-013" and verdict == "不适用":
                    summary = "当前样品登记为 24 轴。灵巧手测试适用于 28 轴 RP1。"
                elif not self.host.sn:
                    summary = "请先打开或新建SN，测试结果将保存到该样品。"
                elif simulated:
                    summary = "SIMULATED · 模拟数据，非实机验收。\n" + summary
                self.evidence_labels[code].setToolTip(summary)
                if motor_issue:
                    summary = motor_issue
                elif len(summary) > 260:
                    summary = summary[:260].rstrip() + "… 完整结果在报告中查看。"
                self.evidence_labels[code].setText(summary)
        total = sum(counts.values())
        message = (f"通过 {counts['passed']}/{total}   ·   未测 {counts['missing']}   ·   不通过 {counts['failed']}\n"
                   f"待核对 {counts['review']}   ·   模拟 {counts['simulated']}") if self.host.sn else "打开样品后显示本机测试进度"
        count_title = "机身通过" if HEAD_CASE_CODE in self.case_items else "已通过"
        self.pass_count.setText(f"{count_title} {counts['passed']} / {total}" if self.host.sn else "待选样品")
        self.case_summary.setText(message)
        self.case_progress.setRange(0, max(1, total))
        self.case_progress.setValue(counts["passed"])
        self.case_progress.setAccessibleName(message)
        self._update_confirmation_controls()


_STYLE = """
QWidget#factoryWorkbench { background:transparent; }
QWidget#factoryWorkbench QFrame#workbenchPane { background:white;border:1px solid #dfe6f0;border-radius:11px; }
QWidget#factoryWorkbench QFrame#caseQuestion {background:#f1f6ff;border:1px solid #c8dcff;border-radius:8px;}
QWidget#factoryWorkbench QTreeWidget#workbenchTree { background:white;border:none;outline:0;font-size:13px; }
QTreeWidget#workbenchTree::item { border-bottom:1px solid #edf1f7;padding:4px 6px; }
QTreeWidget#workbenchTree::item:hover { background:#f3f6fc; }
QTreeWidget#workbenchTree::item:selected { background:#e8efff;color:#244fca;border-radius:5px; }
QWidget#factoryWorkbench QProgressBar {background:#eaf0fa;border:0;border-radius:3px;}
QWidget#factoryWorkbench QProgressBar::chunk {background:#315ee6;border-radius:3px;}
QWidget#factoryWorkbench QLabel#workbenchTitle {color:#132039;font-size:20px;font-weight:700;}
QWidget#factoryWorkbench QLabel#workbenchSection { color:#20304b;font-size:16px;font-weight:600; }
QWidget#factoryWorkbench QLabel#workbenchCount {color:#315ee6;font-size:14px;font-weight:600;}
QWidget#factoryWorkbench QLabel#workbenchEyebrow, QWidget#factoryWorkbench QLabel#workbenchMuted { color:#576d8a;font-size:13px; }
QWidget#factoryWorkbench QLabel#workbenchHint {color:#925019; background:#fff5e3; padding:11px; border-radius:7px;}
QWidget#factoryWorkbench QLabel#workbenchEvidence { color:#263d60;background:#f4f7fc;border-radius:8px;padding:13px;font-size:14px;}
QWidget#factoryWorkbench QLabel#workbenchFeedback {color:#3c608b;border-left:3px solid #a8c1f4;padding:6px 9px;}
QWidget#factoryWorkbench QLabel#workbenchHelp {color:#53627b;padding:6px 12px;}
QWidget#factoryWorkbench QPushButton#workbenchQuiet {background:white;color:#344967;border:1px solid #d2dcea;border-radius:7px;padding:6px 13px;font-weight:500;}
QWidget#factoryWorkbench QPushButton#workbenchQuiet:hover, QWidget#factoryWorkbench QPushButton#workbenchQuiet:checked {background:#edf3ff;color:#2554d8;}
QWidget#factoryWorkbench QPushButton#workbenchPrimary {background:#315ee6;color:white;border:1px solid #2b53d0;border-radius:7px;padding:6px 15px;font-weight:600;}
QWidget#factoryWorkbench QPushButton#workbenchPrimary:hover {background:#244acc;}
QWidget#factoryWorkbench QPushButton#workbenchPrimary:disabled, QWidget#factoryWorkbench QPushButton#workbenchQuiet:disabled { background:#f3f6fa;color:#7a8ca5;border-color:#dce4ef; }
QWidget#factoryWorkbench QPushButton#workbenchDisclosure {background:#fafbfd;color:#435a7b;border:1px solid #e4eaf3;border-radius:6px;text-align:left;padding:6px 12px;font-weight:500;}
QWidget#factoryWorkbench QGroupBox#workbenchRecord {border:none;background:transparent;margin:0;padding:0;}
QWidget#factoryWorkbench QWidget#factoryMotionIdentity {background:transparent;border:0;}
QWidget#factoryWorkbench QWidget#factoryMotionCard { background:white;border:0; }
QWidget#factoryWorkbench QWidget#factoryMotionMetrics {background:#f2f6fc;border-radius:9px;}
QWidget#factoryWorkbench QLabel#factoryMotionCaption {color:#52627f;font-size:13px;}
QWidget#factoryWorkbench QLabel#factoryMotionIdentityValue, QWidget#factoryWorkbench QLabel#factoryMotionConnection {color:#344967;font-weight:600;}
QWidget#factoryWorkbench QLabel#factoryMotionHeading { color:#152946;font-size:16px;font-weight:600; }
QWidget#factoryWorkbench QLabel#factoryMotionValue {color:#172c49;font-size:23px;font-weight:650;}
QWidget#factoryWorkbench QLabel#factoryMotionId {color:#172c49;font-size:18px;font-weight:600;}
QWidget#factoryWorkbench QLabel#factoryMotionState { color:#385171;background:#edf1f7;border-radius:6px;padding:5px 9px;font-weight:600; }
QWidget#factoryWorkbench QLabel#factoryMotionState[state="live"] {color:#05735d;background:#e4f7f1;}
QWidget#factoryWorkbench QLabel#factoryMotionState[state="warn"] {color:#9e5405;background:#fff3de;}
QWidget#factoryWorkbench QLabel#factoryMotionNotice {color:#53657f;font-size:13px;padding:2px 0;}
QWidget#factoryWorkbench QSplitter::handle {background:transparent;width:14px;}
"""
