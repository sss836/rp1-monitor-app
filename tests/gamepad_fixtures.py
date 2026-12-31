"""Synthetic evdev / Joy fixtures. Never open a device or publish a topic."""
from rp1_monitor import head_gamepad as pad

KEYS = "a b x y lb rb ltb rtb select start mode ls rs du dd dl dr".split()
STICKS = {"lx-": (0, -1), "lx+": (0, 1), "ly+": (1, 1), "ly-": (1, -1),
          "rx+": (3, 1), "rx-": (3, -1), "ry+": (4, 1), "ry-": (4, -1)}
TRIGGERS = {"lt": 2, "rt": 5}


def sample(t, *keys, optional=None):
    a, b = [0., 0., 1., 0., 0., 1.], [0] * 17
    for k in keys:
        if k in KEYS:
            b[KEYS.index(k)] = 1
        elif k in STICKS:
            index, sign = STICKS[k]
            a[index] = sign * .95
        else:
            a[TRIGGERS[k[:2]]] = 0. if k.endswith("half") else -1.
    row = dict(t=t, a=a, b=b)
    if optional is not None:
        row["optional"] = list(optional)
    return row


def gestures(optional):
    for k in KEYS:
        if k in ("ltb", "rtb") or (k in KEYS[8:11] and KEYS.index(k) not in optional):
            continue
        yield (k,)
    for k in STICKS:
        yield (k,)
    for k, i in (("lt", 6), ("rt", 7)):
        yield (k + "-half",)
        yield (k, k + "b") if i in optional else (k,)


class Simulated:
    def __init__(self, optional=(8, 9, 10), *, quick=False):
        self.optional = list(optional)
        self.session = pad.Session(quick=quick)
        self.now = 3.
        self.frames(steps=31)

    def frames(self, nx=(), rk="same", steps=10, *, reverse=False):
        if rk == "same":
            rk = nx
        for _ in range(steps):
            self.now += .02
            for side, keys in ([("rk", rk), ("nx", nx)] if reverse else [("nx", nx), ("rk", rk)]):
                if keys is not None:
                    frame = sample(self.now, *keys, optional=self.optional if side == "nx" else None)
                    self.session.feed(side, frame, self.now)
            self.session.tick(self.now)

    def gesture(self, nx, rk="same", *, reverse=False):
        self.frames(nx, rk, reverse=reverse)
        self.frames(reverse=reverse)

    def all(self, *, reverse=False):
        for keys in gestures(self.optional):
            self.frames(keys, reverse=reverse)
            if not keys[0].endswith("half"):
                self.frames(reverse=reverse)
        return self.session.data


def passing_pad():
    return Simulated().all()


def quick_pad(*, wrong=False):
    sim = Simulated(quick=True)
    sim.gesture(("a",), ("b",) if wrong else ("a",))
    sim.gesture(("ly+",))
    return sim.session.finish("stop")


def failing_pad():
    sim = Simulated()
    sim.gesture(("a",), ("b",))
    return sim.session.finish("stop")
