"""Standalone, read-only NX sampler sent over ADB. No grabs or network sockets."""
import errno
import fcntl
import json
import os
import struct
import time
from pathlib import Path

# Same event codes and axis orientation as roboparty-nvi 39.2.1-4.
CODES = (304, 305, 307, 308, 310, 311, 312, 313, 314, 315, 316, 317, 318, 544, 545, 546, 547)
SIGNS = (1, -1, 0, -1, -1, 0)


def bitmap(path):
    return sum(int(word, 16) << (64 * i) for i, word in enumerate(reversed(path.read_text().split())))


def pads():
    for node in Path("/sys/class/input").glob("event*"):
        caps = node / "device/capabilities"
        try:
            axes, keys = bitmap(caps / "abs"), bitmap(caps / "key")
        except FileNotFoundError:
            continue
        if axes & 63 == 63 and keys & (1 << 304):
            yield "/dev/input/" + node.name, axes, keys


def absolute(fd, index):
    return struct.unpack("6i", fcntl.ioctl(fd, 0x80184540 + index, bytes(24)))[:3]


def normalized(index, value, lo, hi):
    if hi <= lo:
        raise ValueError("invalid axis range")
    if index in (2, 5):
        x = 1 - 2 * (value - lo) / (hi - lo) if lo >= 0 else -value / max(abs(lo), abs(hi))
    else:
        x = SIGNS[index] * (2 * value - lo - hi) / (hi - lo)
    return round(max(-1.0, min(1.0, x)), 5)


def snapshot(fd, axes, keys):
    # EVIOCGKEY / EVIOCGABS query state without consuming the sender's input queue.
    pressed = int.from_bytes(fcntl.ioctl(fd, 0x80604518, bytes(96)), "little")
    buttons = [(pressed >> code) & 1 for code in CODES]
    for axis, negative in ((17, 13), (16, 15)):
        if axes & (1 << axis):
            value = absolute(fd, axis)[0]
            buttons[negative] |= int(value < 0)
            buttons[negative + 1] |= int(value > 0)
    return dict(b=buttons, a=[normalized(i, *absolute(fd, i)) for i in range(6)],
                optional=[i for i in range(6, 11) if keys & (1 << CODES[i])])


def emit(data):
    print(json.dumps(dict(data, t=time.monotonic()), separators=(",", ":")), flush=True)


def main():
    end = time.monotonic() + 210
    previous = False
    while time.monotonic() < end:
        options = list(pads())
        if len(options) != 1:
            emit(dict(status="multiple" if options else "removed" if previous else "absent"))
            time.sleep(.2)
            continue
        path, axes, keys = options[0]
        try:
            with open(path, "rb", buffering=0) as pad:
                fd = pad.fileno()
                os.set_blocking(fd, False)
                tick = check = time.monotonic()
                while tick < end:
                    if tick >= check:
                        if list(pads()) != options:
                            break
                        check = tick + .25
                    emit(snapshot(fd, axes, keys))
                    previous = True
                    tick = max(tick + .02, time.monotonic())
                    time.sleep(max(0, tick - time.monotonic()))
        except PermissionError:
            emit(dict(status="denied"))
            return
        except OSError as exc:
            if exc.errno not in (errno.ENODEV, errno.ENOENT):
                raise
            time.sleep(.04)


if __name__ == "__main__":
    main()
