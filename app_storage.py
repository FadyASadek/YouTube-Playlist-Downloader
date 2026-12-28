import os
import threading
import time
from collections import deque


LOG_MAX_BYTES = 2_000_000


class ActivityLogFile:
    """Append-only UTF-8 activity log with single-backup size rotation.

    Opens and closes the file on each write so another app window never holds
    an open handle that blocks Windows rotation renames.
    """

    def __init__(self, path, max_bytes=LOG_MAX_BYTES):
        self._path = str(path)
        self._backup_path = f"{self._path}.1"
        self._max_bytes = max_bytes
        self._lock = threading.Lock()

    def write(self, message):
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        lines = str(message).splitlines() or [""]
        payload = "".join(f"{timestamp}  {line}\n" for line in lines).encode(
            "utf-8", errors="backslashreplace"
        )
        with self._lock:
            self._append_locked(payload)

    def _append_locked(self, payload):
        parent = os.path.dirname(os.path.abspath(self._path))
        try:
            if parent:
                os.makedirs(parent, exist_ok=True)
            self._rotate_if_oversized_locked()
            with open(self._path, "ab") as log_file:
                log_file.write(payload)
        except OSError:
            pass

    def _rotate_if_oversized_locked(self):
        if self._max_bytes <= 0:
            return
        try:
            current_size = os.path.getsize(self._path)
        except OSError:
            return
        if current_size < self._max_bytes:
            return
        try:
            os.replace(self._path, self._backup_path)
        except OSError:
            # Another process may hold an open handle without FILE_SHARE_DELETE; keep appending.
            pass

    def tail(self, count):
        if count <= 0:
            return []
        with self._lock:
            current_lines = self._read_last_lines(self._path, count)
            if len(current_lines) >= count:
                return current_lines
            remaining = count - len(current_lines)
            backup_lines = self._read_last_lines(self._backup_path, remaining)
            return backup_lines + current_lines

    def _read_last_lines(self, path, count):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as log_file:
                return list(deque((line.rstrip("\r\n") for line in log_file), maxlen=count))
        except OSError:
            return []
