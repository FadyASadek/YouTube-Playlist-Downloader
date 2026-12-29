import json
import os
import tempfile
import threading
import time
from collections import deque

try:
    import msvcrt
except ImportError:
    msvcrt = None


LOG_MAX_BYTES = 2_000_000
IO_RETRY_COUNT = 4
IO_RETRY_DELAY = 0.05
STATE_VERSION = 1


class CorruptStateError(ValueError):
    """Raised when persisted queue JSON is malformed or has an unsupported schema."""


class StateReadError(OSError):
    """Raised when persisted queue JSON cannot be read due to an OS I/O error."""


def _replace_with_retries(src_path, dst_path):
    for attempt in range(IO_RETRY_COUNT + 1):
        try:
            os.replace(src_path, dst_path)
            return
        except PermissionError:
            if attempt >= IO_RETRY_COUNT:
                raise
            time.sleep(IO_RETRY_DELAY)


def _remove_silent(path):
    try:
        os.remove(path)
    except OSError:
        pass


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


class JsonStateFile:
    """Crash-safe versioned JSON state file with fsync, atomic replace, and quarantine."""

    def __init__(self, path):
        self._path = str(path)
        self._bad_path = f"{self._path}.bad"

    def write(self, state):
        parent = os.path.dirname(os.path.abspath(self._path)) or "."
        os.makedirs(parent, exist_ok=True)
        stem = os.path.splitext(os.path.basename(self._path))[0] or "state"
        fd, tmp_path = tempfile.mkstemp(prefix=f".{stem}.", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                fd = -1
                json.dump(state, tmp_file, allow_nan=False)
                tmp_file.flush()
                # fsync prevents NTFS from leaving a zero-filled file after a power cut
                os.fsync(tmp_file.fileno())
            _replace_with_retries(tmp_path, self._path)
        except (OSError, TypeError, ValueError):
            if fd >= 0:
                os.close(fd)
            _remove_silent(tmp_path)
            raise

    def delete(self):
        for attempt in range(IO_RETRY_COUNT + 1):
            try:
                os.remove(self._path)
                return
            except FileNotFoundError:
                return
            except PermissionError:
                if attempt >= IO_RETRY_COUNT:
                    raise
                time.sleep(IO_RETRY_DELAY)

    def read(self):
        raw_bytes = self._read_raw_bytes()
        if raw_bytes is None:
            return None
        parsed = self._parse_v1_payload(raw_bytes)
        if parsed is None:
            self._quarantine_corrupt()
            raise CorruptStateError(f"Invalid saved state in {self._path}")
        return parsed

    def _read_raw_bytes(self):
        for attempt in range(IO_RETRY_COUNT + 1):
            try:
                with open(self._path, "rb") as state_file:
                    return state_file.read()
            except FileNotFoundError:
                return None
            except OSError as exc:
                if attempt >= IO_RETRY_COUNT:
                    raise StateReadError(f"Could not read {self._path}: {exc}") from exc
                time.sleep(IO_RETRY_DELAY)
        return None

    def _parse_v1_payload(self, raw_bytes):
        if not raw_bytes or b"\x00" in raw_bytes:
            return None
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(parsed, dict):
            return None
        version = parsed.get("version")
        if type(version) is not int or version != STATE_VERSION:
            return None
        return parsed

    def _quarantine_corrupt(self):
        try:
            _replace_with_retries(self._path, self._bad_path)
        except OSError as exc:
            raise StateReadError(f"Could not move corrupt state {self._path}: {exc}") from exc


class LatestStateWriter:
    """Single background daemon thread that persists only the newest submitted state."""

    def __init__(self, state_file):
        self._state_file = state_file
        self._cond = threading.Condition()
        self._submitted_gen = 0
        self._completed_gen = 0
        self._pending_state = None
        self._has_pending = False
        self._closed = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def submit(self, state):
        with self._cond:
            if self._closed:
                return
            self._pending_state = state
            self._has_pending = True
            self._submitted_gen += 1
            self._cond.notify_all()

    def close(self, timeout=2.0):
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            self._closed = True
            target_gen = self._submitted_gen
            self._cond.notify_all()
            while self._completed_gen < target_gen:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def _run(self):
        while True:
            with self._cond:
                while not self._has_pending and not self._closed:
                    self._cond.wait()
                if not self._has_pending and self._closed:
                    return
                state = self._pending_state
                target_gen = self._submitted_gen
                self._has_pending = False
                self._pending_state = None
            try:
                self._apply(state)
            finally:
                with self._cond:
                    self._completed_gen = target_gen
                    self._cond.notify_all()

    def _apply(self, state):
        try:
            if state is None:
                self._state_file.delete()
            else:
                self._state_file.write(state)
        except (OSError, TypeError, ValueError):
            pass


class InstanceLock:
    """Single-instance file lock using non-blocking Windows byte-range locking.

    Raises OSError when the lock file cannot be opened so callers distinguish
    an unwritable folder from another running window (False).
    """

    def __init__(self, path):
        self._path = str(path)
        self._fd = None

    def acquire(self):
        if self._fd is not None or msvcrt is None:
            return True
        parent = os.path.dirname(os.path.abspath(self._path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self):
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
