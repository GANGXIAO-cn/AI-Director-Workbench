"""Server-side .env shared by model, image and RunningHub requests."""
from contextlib import contextmanager
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import re

from dotenv.parser import parse_stream

from .storage import write_atomic


MIGRATED = "# Workbench imported credentials.local.json"


def assignment(name, value):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError("无效的凭证配置名称")
    quoted = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"{name}='{quoted}'\n"


class LocalCredentials:
    def __init__(self, data_dir):
        directory = Path(data_dir)
        self.path = Path(os.environ.get("ADW_ENV_FILE") or directory / ".env").resolve()
        legacy = directory / "credentials.local.json"
        if legacy.is_file() and MIGRATED not in self._text().splitlines():
            self._import_legacy(legacy)

    def _text(self):
        try:
            return self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    @contextmanager
    def _lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_name(self.path.name + ".lock")
        with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR, 0o600), "r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def _import_legacy(self, legacy):
        with self._lock():
            text = self._text()
            if MIGRATED in text.splitlines():
                return
            values = json.loads(legacy.read_text(encoding="utf-8"))
            if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
                raise ValueError("原工作台凭证文件格式无效")
            existing = {binding.key for binding in parse_stream(StringIO(text))}
            additions = [assignment(k, v) for k, v in values.items() if k not in existing]
            if text and not text.endswith("\n"):
                text += "\n"
            write_atomic(self.path, (text + "".join(additions) + MIGRATED + "\n").encode())

    def get(self, name):
        values = {b.key:b.value for b in parse_stream(StringIO(self._text())) if b.key == name}
        return values.get(name)

    def _update(self, name, value):
        with self._lock():
            text = self._text()
            lines = [b.original.string for b in parse_stream(StringIO(text)) if b.key != name]
            result = "".join(lines)
            if value is not None:
                if result and not result.endswith("\n"):
                    result += "\n"
                result += assignment(name, value)
            if result != text:
                write_atomic(self.path, result.encode())

    def set(self, name, value):
        self._update(name, value)

    def forget(self, name):
        self._update(name, None)
