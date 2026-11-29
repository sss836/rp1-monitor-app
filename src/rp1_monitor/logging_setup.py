"""Bounded, private, redacted diagnostics shared by native PC processes."""
import asyncio
import json
import logging
import os
import re
import secrets
import threading
import time
import traceback
from collections import Counter, deque
from contextlib import contextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import unquote, urlsplit


class SecretRegistry:
    def __init__(self):
        self._values = set()
        self._temporary = Counter()
        self._lock = threading.Lock()

    def add(self, value):
        if isinstance(value, str) and len(value) >= 6:
            with self._lock:
                self._values.add(value)

    @contextmanager
    def using(self, *values):
        values = [v for v in values if isinstance(v,str) and len(v)>=6]
        with self._lock:
            self._temporary.update(values)
        try:
            yield
        finally:
            with self._lock:
                self._temporary.subtract(values)
                self._temporary += Counter()

    def scrub(self, text):
        with self._lock:
            values = sorted(self._values.union(self._temporary), key=len, reverse=True)
        for value in values:
            text = text.replace(value, "***")
        return text


registry = SecretRegistry()
_FIELD = re.compile(
    r"""(?ix)(["']?[\w.-]*(?:password|passwd|secret|token|api[_-]?key|authorization|cookie|csrf|sudo|rp1_session)["']?\s*[:=]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:bearer\s+)?[^\s;&,}\]]+)"""
)
_PKCE = re.compile(r"""(?i)(["']?(?:desktop_code|code_verifier|verifier|state|code)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s;&,}\]]+)""")
_BEARER = re.compile(r"(?i)(\bBearer\s+)[^\s,;\"']+")
_POSTGRES = re.compile(r"(?i)(postgres(?:ql)?(?:\+\w+)?://[^/@\s:]*:)[^@\s]+(@)")


def scrub(text):
    text = _PKCE.sub(lambda m: m[1] + "***", str(text))
    text = _BEARER.sub(r"\1***", str(text))
    text = _POSTGRES.sub(r"\1***\2", text)
    return registry.scrub(_FIELD.sub(lambda m: m[1] + "***", text))


def add_database_secret(url):
    password = urlsplit(url).password
    if password:
        registry.add(password)
        registry.add(unquote(password))


def new_incident():
    return secrets.token_hex(4)


class ErrorThrottle:
    def __init__(self, interval=60, clock=time.monotonic):
        self.interval, self.clock = interval, clock
        self._state = {}
        self._lock = threading.Lock()

    def allow(self, key, exc_type):
        with self._lock:
            now = self.clock()
            identity = key, exc_type
            previous, count = self._state.get(identity, (float("-inf"), 0))
            if now - previous < self.interval:
                self._state[identity] = previous, count + 1
                return None
            self._state[identity] = now, 0
            return count


class JsonRedactingFormatter(logging.Formatter):
    def __init__(self, role, strict=False):
        super().__init__()
        self.role = role
        self.strict = strict

    def item(self, record):
        event = str(record.msg)
        if not re.fullmatch(r"[a-z][a-z0-9_.]+", event):
            event = "process.message"
        result = dict(ts=datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                      level=record.levelname, role=self.role, pid=record.process,
                      thread=record.threadName, logger=record.name, event=event,
                      message="" if self.strict else getattr(record, "detail", record.getMessage()),
                      code=getattr(record, "code", ""), incident=getattr(record, "incident", ""),
                      robot_id=getattr(record, "robot_id", ""), sn=getattr(record, "sn", ""),
                      suppressed=getattr(record, "suppressed", 0))
        if record.exc_info and record.exc_info[0]:
            kind, error, tb = record.exc_info
            result["exc_type"] = kind.__name__
            result["exc_message"] = "" if self.strict else str(error)
            # Source lines can contain credentials. Keep file, function and line only.
            result["traceback"] = "".join(
                f"{frame.f_code.co_filename}:{number} in {frame.f_code.co_name}\n"
                for frame, number in traceback.walk_tb(tb)
            )
        result = {k: scrub(v) if isinstance(v, str) else v for k, v in result.items()}
        if "traceback" in result:
            result["traceback"] = result["traceback"][-16000:]
        return result

    def format(self, record):
        return json.dumps(self.item(record), ensure_ascii=False)


def source_for(item):
    logger = item.get("logger", "")
    if logger.startswith("rp1.relay"):
        return "relay"
    if logger.startswith("rp1.platform"):
        return "platform"
    return item.get("role", "")


class LogHub(logging.Handler):
    def __init__(self, capacity=5000):
        super().__init__()
        self.records = deque(maxlen=capacity)
        self.seq = 0
        self.subscribers = {}
        self.setFormatter(JsonRedactingFormatter("desktop"))

    def emit(self, record):
        with self.lock:
            self.seq += 1
            item = dict(self.formatter.item(record), seq=self.seq)
            self.records.append(item)
            for queue, loop in list(self.subscribers.items()):
                try:
                    loop.call_soon_threadsafe(self._deliver, queue, item)
                except RuntimeError:
                    self.subscribers.pop(queue, None)

    @staticmethod
    def _deliver(queue, item):
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(item)

    def since(self, seq=0, level="INFO", robot_id=None, source=None, text=None, limit=500):
        threshold = getattr(logging, str(level).upper(), logging.INFO)
        with self.lock:
            result = []
            for row in self.records:
                if row["seq"] <= seq or getattr(logging, row["level"], 0) < threshold:
                    continue
                if robot_id and row["robot_id"] != robot_id or source and source_for(row) != source:
                    continue
                if text and text.casefold() not in json.dumps(row, ensure_ascii=False).casefold():
                    continue
                result.append(dict(row))
                if len(result) >= limit:
                    break
            return result

    def subscribe(self):
        queue = asyncio.Queue(maxsize=5000)
        with self.lock:
            self.subscribers[queue] = asyncio.get_running_loop()
        return queue

    def unsubscribe(self, queue):
        with self.lock:
            self.subscribers.pop(queue, None)


class PrivateRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "a", encoding="utf-8")


hub = LogHub()


def configure(role, directory, *, strict=False):
    directory = Path(directory).expanduser()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid():
        raise ValueError("日志目录必须由本机用户拥有")
    directory.chmod(0o700)
    target = logging.getLogger("rp1")
    for handler in list(target.handlers):
        target.removeHandler(handler)
        if handler is not hub:
            handler.close()
    formatter = JsonRedactingFormatter(role, strict or os.getenv("RP1_LOG_STRICT") == "1")
    file = PrivateRotatingFileHandler(directory / f"{role}.jsonl", maxBytes=20*1024**2, backupCount=10)
    console = logging.StreamHandler()
    console.setLevel(logging.WARNING)
    for handler in (file, console, hub):
        handler.setFormatter(formatter)
        target.addHandler(handler)
    target.setLevel(logging.INFO)
    target.propagate = False
    return hub


def cli_log_dir():
    return Path(os.getenv("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "rp1-monitor/logs"
