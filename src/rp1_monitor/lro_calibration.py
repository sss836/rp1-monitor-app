"""Reviewed LRO source pairs for calibration. Also embedded in the native SSH launchers."""

import hashlib
from pathlib import Path

CPP = "src/motors/src/drivers/lro/lro_motor_driver.cpp"
HPP = "src/motors/src/drivers/lro/lro_motor_driver.hpp"

# These identify the two source files, not an installed package or motor firmware.
LEGACY = {
    CPP: "0d593b397b1071dde3642aaab6c79a3e8883206a47e8cc1a02a195ef7a1f3885",
    HPP: "ba9c9192ba95737f48c546c7c799cdaae6f2851f6d438b43f20d320a61513d08",
}
# Deploy f689e1c3 pins roboparty_motors 015ebe23 (2.3.4).
MOTORS_234 = {
    CPP: "7665990ea5bcaae45dd5dc0e72874926581e7bef3be0d6e3fdb796f63a0edd96",
    HPP: "6464feb48f8248aabe1bc66977767ad4daf60b2e52ec995591e4cfa6da3a6494",
}


def reviewed_lro_sources(root, *, allow_crlf=False):
    """Return a copy of a complete pinned pair, never a union of per-file matches."""
    base = Path(root).resolve(strict=True)
    observed = {}
    for relative in (CPP, HPP):
        path = (base / relative).resolve(strict=True)
        if not path.is_relative_to(base) or not path.is_file():
            raise ValueError("LRO 驱动源码路径无效：" + relative)
        raw = path.read_bytes()
        if allow_crlf and b"\r\n" in raw and b"\x00" not in raw:
            lf = raw.replace(b"\r\n", b"\n")
            if b"\r" not in lf:
                raw = lf
        observed[relative] = hashlib.sha256(raw).hexdigest()
    for pair in (LEGACY, MOTORS_234):
        if observed == pair:
            return pair.copy()
    raise ValueError("LRO 驱动源码未匹配已核对的完整版本，请核对 .cpp 和 .hpp 是否混用或修改"
                     f"（SHA-256 前缀 .cpp={observed[CPP][:12]}，.hpp={observed[HPP][:12]}）")
