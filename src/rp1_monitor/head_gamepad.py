"""SYS-016. Compare live NX evdev samples with RK3588 /joy, one gesture at a time."""
from copy import deepcopy

BRIDGE = "1.7.5-1"
BUTTONS = "a b x y lb rb ltb rtb select start mode ls rs du dd dl dr".split()
OPTIONAL = BUTTONS[6:11]
# Axis index and expected sign, in rp-server order. Both triggers rest at +1.
AXES = {"lx-": (0, -1), "lx+": (0, 1), "ly+": (1, 1), "ly-": (1, -1),
        "rx+": (3, 1), "rx-": (3, -1), "ry+": (4, 1), "ry-": (4, -1),
        "lt": (2, -1), "rt": (5, -1)}
NAMES = {
    "a": "A", "b": "B", "x": "X", "y": "Y", "lb": "LB", "rb": "RB",
    "ls": "LS 左摇杆按下", "rs": "RS 右摇杆按下",
    "du": "十字键 ↑", "dd": "十字键 ↓", "dl": "十字键 ←", "dr": "十字键 →",
    "select": "选择 / View", "start": "开始 / Menu", "mode": "模式 / Xbox",
    "lx-": "左摇杆 ←", "lx+": "左摇杆 →", "ly+": "左摇杆 ↑", "ly-": "左摇杆 ↓",
    "rx+": "右摇杆 ←", "rx-": "右摇杆 →", "ry+": "右摇杆 ↑", "ry-": "右摇杆 ↓",
    "lt": "LT 左扳机", "rt": "RT 右扳机", "ltb": "LT 数字键", "rtb": "RT 数字键",
}
TRIGGERS = ("lt", "rt")
LEFT = ("lx-", "lx+", "ly+", "ly-")
SIDES = ("nx", "rk")
FRESH = .25  # The relay itself expires after 250 ms.
ENDINGS = {"complete": "已完成", "failed": "快检不通过", "stop": "手动结束", "timeout": "监听到时",
           "removed": "手柄已断开", "multiple": "检测到多个手柄", "changed": "手柄能力变化",
           "stream": "监听中断"}
ISSUES = {"": "", "active": "操作中", "mixed": "同时操作，请重测", "gap": "数据中断，请重测",
          "baseline": "主控未就绪", "unfinished": "操作未结束", "stuck": "主控未复位"}


def mapping(key):
    if key in BUTTONS:
        return f"buttons[{BUTTONS.index(key)}]"
    index, sign = AXES[key]
    return f"axes[{index}] " + ("+1→−1" if key in TRIGGERS else ("+" if sign > 0 else "−"))


def supports(key, optional):
    return key not in OPTIONAL or optional is None or BUTTONS.index(key) in optional


def required(optional):
    return [k for k in NAMES if supports(k, optional)]


def _valid_optional(value):
    return (isinstance(value, list) and len(value) <= len(OPTIONAL)
            and all(type(i) is int and 6 <= i <= 10 for i in value) and sorted(set(value)) == value)


def _axis(value):
    return type(value) in (int, float) and -1 <= value <= 1


def check_sample(side, sample):
    fields = {"t", "b", "a"} | ({"optional"} if side == "nx" else set())
    if (not isinstance(sample, dict) or sample.keys() != fields
            or type(sample["t"]) not in (float, int) or not 0 <= sample["t"] < 1e12
            or not isinstance(sample["a"], list) or len(sample["a"]) != 6 or not all(map(_axis, sample["a"]))
            or not isinstance(sample["b"], list) or len(sample["b"]) != len(BUTTONS)
            or not all(type(b) is int and b in (0, 1) for b in sample["b"])
            or (side == "nx" and (not _valid_optional(sample["optional"])
                                 or any(sample["b"][i] and i not in sample["optional"] for i in range(6, 11))))):
        raise ValueError("手柄数据格式与当前映射表不符")
    return sample


def neutral(frame):
    axes = frame["a"]
    return (not any(frame["b"]) and min(axes[2], axes[5]) >= .9
            and all(abs(axes[i]) <= .12 for i in (0, 1, 3, 4)))


def active(frame):
    keys = {key: 1 for key, down in zip(BUTTONS, frame["b"]) if down}
    for key, (index, sign) in AXES.items():
        value = frame["a"][index]
        if (value < .70 if key in TRIGGERS else value * sign >= .45):
            keys[key] = value
    return keys


def _full(key, value):
    if value is None:
        return False
    if key in BUTTONS:
        return value == 1
    return value * AXES[key][1] >= (.8 if key in TRIGGERS else .60)


def _row():
    return dict(nx=None, rk=None, nx_up=False, rk_up=False, nx_mid=False, rk_mid=False,
                paired=False, mid=False, wrong="", issue="active")


def status(key, row):
    if not row or row["issue"] == "active":
        return "incomplete"
    if row["issue"] == "stuck":
        return "fail"
    if row["issue"] or not _full(key, row["nx"]) or not row["nx_up"]:
        return "incomplete"
    if row["wrong"] or not row["paired"] or not row["rk_up"] or abs(row["nx"] - row["rk"]) > .20:
        return "fail"
    if key in TRIGGERS and not row["mid"]:
        return "fail" if row["nx_mid"] else "incomplete"
    return "pass"


def explanation(key, row):
    if not row:
        return "未测试"
    if row["issue"]:
        return ISSUES[row["issue"]]
    if row["wrong"]:
        return "串到 " + NAMES[row["wrong"]]
    if row["nx"] is None:
        return "NX 未响应"
    if not _full(key, row["nx"]):
        return "未扣到底" if key in TRIGGERS else "幅度不足"
    if not row["nx_up"]:
        return "NX 未复位"
    if row["rk"] is None:
        return "主控无响应"
    if not row["paired"] or abs(row["nx"] - row["rk"]) > .20:
        return "两端不一致"
    if not row["rk_up"]:
        return "主控未复位"
    if key in TRIGGERS and not row["mid"]:
        return "半扣不一致" if row["nx_mid"] else "请缓慢半扣"
    return "已穿透"


def reading(key, row, side):
    if not row or row[side] is None:
        return "—"
    if key in BUTTONS:
        return "0→1→0" if row[side + "_up"] else "0→1"
    value = f"{row[side]:+.2f}"
    if row[side + "_up"]:
        value += "→松开" if key in TRIGGERS else "→中"
    return value


def is_quick(data):
    # Before the quick check, every automatic record was a full mapping.
    return data.get("mode") == "quick"


def quick_actions(data):
    return "a", next((k for k in LEFT if k in data["rows"]), None)


def _release(rows, side):
    if any(row and row["issue"] == "stuck" and side == "rk" for row in rows):
        return "未复位"
    if all(row and row[side + "_up"] and not row["issue"] for row in rows):
        return "已复位"
    return "未确认"


def lines(data):
    if is_quick(data):
        actions = quick_actions(data)
        rows = [data["rows"].get(k) for k in actions]
        for key, row in zip(actions, rows):
            if not key:
                yield "左摇杆", "axes[0/1]", "—", "—", "未测试"
                continue
            name = "A 键" if key == "a" else NAMES[key]
            yield name, mapping(key), reading(key, row, "nx"), reading(key, row, "rk"), explanation(key, row)
        nx, rk = (_release(rows, side) for side in SIDES)
        result = "已复位" if nx == rk == "已复位" else "未确认"
        yield "松开复位", "两次操作", nx, rk, "主控未复位" if rk == "未复位" else result
        return
    for key, name in NAMES.items():
        row = data["rows"].get(key)
        if supports(key, data["optional"]):
            rk = reading(key, row, "rk")
            if row and row["wrong"] and rk == "—":
                rk = NAMES[row["wrong"]]
            yield name, mapping(key), reading(key, row, "nx"), rk, explanation(key, row)
        else:
            yield name, mapping(key), "—", "—", "未提供此键"


def counts(data):
    keys = quick_actions(data) if is_quick(data) else required(data["optional"])
    states = [status(k, data["rows"].get(k)) for k in keys]
    return states.count("pass"), states.count("fail"), len(keys)


def verdict(data):
    passed, failed, total = counts(data)
    if failed:
        return "fail"
    return "pass" if passed == total and data["end"] == "complete" else "incomplete"


def progress_text(data):
    passed, failed, total = counts(data)
    if data["optional"] is None:
        return "NX 未取得手柄数据"
    return f"通过 {passed}/{total}，不通过 {failed}，未完成 {total - passed - failed}"


def summary(data):
    return ("穿透快检" if is_quick(data) else "完整映射") + " · " + progress_text(data)


def validate(data, boards):
    if (boards["main"]["versions"].get("roboparty-rp-server") != BRIDGE
            or not boards["nx"]["versions"].get("roboparty-nvi") or boards["nx"]["error"]):
        raise ValueError("手柄映射缺少可核对的 NX 或主控桥接版本")
    fields = {"optional", "rows", "frames", "end"}
    if isinstance(data, dict) and is_quick(data):
        fields.add("mode")
    if (not isinstance(data, dict) or data.keys() != fields
            or not isinstance(data["end"], str) or data["end"] not in ENDINGS
            or not isinstance(data["frames"], dict) or data["frames"].keys() != set(SIDES)
            or any(type(v) is not int or not 0 <= v <= 100000 for v in data["frames"].values())
            or not isinstance(data["rows"], dict) or set(data["rows"]) - NAMES.keys()
            or (data["optional"] is None and (data["frames"]["nx"] or data["rows"]))
            or (data["optional"] is not None and (not _valid_optional(data["optional"]) or not data["frames"]["nx"]))):
        raise ValueError("手柄映射测试记录无效")
    if is_quick(data) and data["rows"].keys() - set(quick_actions(data)):
        raise ValueError("穿透快检仅记录 A 键和一次左摇杆操作")
    template = _row()
    for k, row in data["rows"].items():
        if (not supports(k, data["optional"]) or not isinstance(row, dict) or row.keys() != template.keys()
                or not isinstance(row["wrong"], str) or (row["wrong"] and row["wrong"] not in NAMES)
                or not isinstance(row["issue"], str) or row["issue"] not in ISSUES or row["issue"] == "active"
                or any(type(row[field]) is not bool for field, v in template.items() if type(v) is bool)):
            raise ValueError("手柄逐项证据不完整")
        for side in SIDES:
            value = row[side]
            if ((value is not None and (not data["frames"][side] or not _axis(value)
                                        or (k in BUTTONS and value != 1)
                                        or (k in AXES and (value >= .70 if k in TRIGGERS else value * AXES[k][1] < .45))))
                    or (row[side + "_up"] and value is None)
                    or (row[side + "_mid"] and (k not in TRIGGERS or value is None))):
                raise ValueError("手柄按键或轴读数无效")
        if ((row["paired"] and not all(_full(k, row[s]) for s in SIDES))
                or (row["mid"] and not (row["nx_mid"] and row["rk_mid"]))):
            raise ValueError("缺少同一动作的两端证据")
    if data["end"] == "complete" and verdict(data) != "pass":
        raise ValueError("手柄动作未全部通过，不能登记完成")
    if data["end"] == "failed":
        passed, failed, total = counts(data)
        if not is_quick(data) or not failed or passed + failed != total:
            raise ValueError("快检未取得两次明确的动作结论")
    return data


def _group(key):
    # A trigger can also have a digital click. No other chords are a single test.
    return {"ltb": "lt", "rtb": "rt"}.get(key, key)


class Session:
    """Use workstation arrival times. Board wall clocks are independent."""

    def __init__(self, *, quick=False):
        self.data = dict(optional=None, frames=dict(nx=0, rk=0), rows={}, end="")
        if quick:
            self.data["mode"] = "quick"
        self.sticks = {}
        self.last = {}
        self.held = {side: {} for side in SIDES}
        self.center = {}
        self.centered_at = {}
        self.focus = []
        self.armed = False
        self.issue = ""
        self.last_key = ""

    def invalidate(self, side):
        self.last.pop(side, None)
        self.held[side] = {}
        self.center.pop(side, None)
        self.centered_at.pop(side, None)
        if side == "nx":
            self.armed = False
        if self.focus and not (side == "rk" and self.issue == "baseline"):
            self.issue = "gap"

    def feed(self, side, sample, now):
        check_sample(side, sample)
        if self.data["end"]:
            return
        self.tick(now)
        if self.data["end"]:
            return
        if side == "nx":
            if self.data["optional"] is not None and sample["optional"] != self.data["optional"]:
                self.finish("changed")
                return
            self.data["optional"] = sample["optional"]
        self.data["frames"][side] += 1
        self.last[side] = now
        self.held[side] = active(sample)
        self.sticks[side] = sample["a"][:2]
        if neutral(sample):
            self.center.setdefault(side, now)
            if now - self.center[side] >= .06:
                self.centered_at[side] = now
            if side == "nx" and now - self.center[side] >= .5:
                self.armed = True
        else:
            self.center.pop(side, None)
        if not self.focus and self.armed and self.held["nx"]:
            self._start(now)
        if self.focus:
            self._observe()
            self.tick(now)

    def _start(self, now):
        held = self.held["nx"]
        if is_quick(self.data):
            if "a" in held:
                self.focus = ["a"]
            elif any(k in held for k in LEFT):
                # A new push replaces the previous push even if the direction changed.
                for key in LEFT:
                    self.data["rows"].pop(key, None)
                self.focus = [max(LEFT, key=lambda k: abs(held.get(k, 0)))]
            else:
                return
        else:
            keys = {_group(k) for k in held}
            self.focus = [k for k in required(self.data["optional"]) if _group(k) in keys]
        self.issue = "" if now - self.centered_at.get("rk", -1) <= FRESH else "baseline"
        self.last_key = self.focus[0]
        for k in self.focus:
            self.data["rows"][k] = _row()

    def _observe(self):
        # A diagonal is one push. Record its dominant axis, but compare both
        # components in the paired samples before accepting the movement.
        stick = is_quick(self.data) and self.focus[0] in LEFT
        allowed = set(self.focus)
        if stick:
            allowed.update(k for k in LEFT if AXES[k][0] != AXES[self.focus[0]][0])
        if len({_group(k) for k in self.focus}) > 1 or self.held["nx"].keys() - allowed:
            self.issue = "mixed"
        extra = self.held["rk"].keys() - allowed
        for k in self.focus:
            row = self.data["rows"][k]
            if extra:
                row["wrong"] = sorted(extra)[0]
            for side in SIDES:
                value = self.held[side].get(k)
                if value is not None:
                    sign = AXES[k][1] if k in AXES else 1
                    if row[side] is None or value * sign > row[side] * sign:
                        row[side] = value
                    if k in TRIGGERS and not _full(k, row[side]) and abs(value) <= .55:
                        row[side + "_mid"] = True
                    row[side + "_up"] = False
                elif side in self.center and row[side] is not None:
                    row[side + "_up"] = self.last[side] - self.center[side] >= .06
            nx, rk = (self.held[s].get(k) for s in SIDES)
            # A peak from an earlier action or the other side's old frame is not a match.
            if nx is not None and rk is not None and abs(nx - rk) <= .20:
                if (_full(k, nx) and _full(k, rk)
                        and (not stick or all(abs(x - y) <= .20 for x, y in zip(self.sticks["nx"], self.sticks["rk"])))):
                    row["paired"] = True
                if (k in TRIGGERS and max(abs(nx), abs(rk)) <= .55
                        and not any(_full(k, row[s]) for s in SIDES)):
                    row["mid"] = True

    def tick(self, now):
        for side in SIDES:
            if side in self.last and now - self.last[side] > FRESH:
                self.invalidate(side)
        if not self.focus or "nx" not in self.center:
            return
        if self.last["nx"] - self.center["nx"] < .10:
            return
        if "rk" not in self.center or self.last["rk"] - self.center["rk"] < .06:
            if now - self.center["nx"] < .50:
                return
            self.issue = self.issue or "stuck"
        self._close(self.issue)
        passed, failed, total = counts(self.data)
        if passed == total:
            self.finish("complete")
        elif is_quick(self.data) and passed + failed == total:
            self.finish("failed")

    def _close(self, issue):
        for k in self.focus:
            self.data["rows"][k]["issue"] = issue
        self.focus.clear()

    def finish(self, reason):
        if not self.data["end"]:
            self._close("unfinished")
            self.data["end"] = reason
        return self.data

    def view(self):
        return dict(data=deepcopy(self.data), held=deepcopy(self.held), focus=list(self.focus),
                    centered=list(self.center), ready=self.armed and "nx" in self.center and "rk" in self.center
                    and self.last["rk"] - self.center["rk"] >= .06, last=self.last_key)
