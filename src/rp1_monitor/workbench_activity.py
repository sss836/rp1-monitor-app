"""Kernel-owned markers for concurrent Ubuntu workbenches, including detached windows."""

import hashlib
import logging
import os
import socket
from pathlib import Path
from uuid import uuid4

from .logging_setup import new_incident

PROCFS = Path("/proc")


class WorkbenchPresence:
    def __init__(self, station_directory):
        group = hashlib.sha256(os.fsencode(Path(station_directory).resolve())).hexdigest()[:24]
        self.prefix = "@rp1-workbench-" + group + "-"
        self.name = self.prefix + uuid4().hex
        self.handle = None
        try:
            handle = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                # An abstract name without listen() provides no command endpoint.
                # The kernel releases its name on close, including a process crash.
                handle.bind("\0" + self.name[1:])
            except BaseException:
                handle.close()
                raise
            self.handle = handle
        except OSError:
            logging.getLogger("rp1.desktop").exception("workbench.registration_failed", extra={"incident": new_incident()})

    def peer_is_open(self):
        if self.handle is None:
            raise OSError("未登记当前工作台")
        with Path("/proc/net/unix").open("rb") as registry:
            for line in registry:
                fields = line.rstrip().split(None, 7)
                if len(fields) == 8 and fields[7].startswith(self.prefix.encode()) and fields[7] != self.name.encode():
                    return True
        return False

    def close(self):
        if self.handle is not None:
            self.handle.close()
            self.handle = None


def _desktop_command(args):
    # Debian launchers and the "new robot window" action exec the Python module.
    # The installed console script uses the same subcommand.
    for index in range(min(6, len(args) - 2)):
        if args[index:index + 3] in ([b"-m", b"rp1_monitor.pc_cli", b"desktop"],
                                    [b"-m", b"rp1_monitor.cli", b"desktop"]):
            return True
    return any(os.path.basename(arg) == b"rp1-monitor" and args[index + 1] == b"desktop"
               for index, arg in enumerate(args[:2]) if index + 1 < len(args))


def legacy_desktop_is_open():
    for proc in PROCFS.iterdir():
        if not proc.name.isdecimal() or int(proc.name) == os.getpid():
            continue
        try:
            with (proc / "cmdline").open("rb") as stream:
                args = stream.read(4096).split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue  # The kernel removed a process while taking the snapshot.
        except PermissionError:
            # Other accounts may protect their arguments with procfs permissions.
            # Inaccessible arguments for our own login cannot be assumed idle.
            if proc.stat().st_uid == os.getuid():
                raise
            continue
        if _desktop_command(args):
            return True
    return False
