import ctypes
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time

import pytest

import app_storage
from app_storage import (
    ActivityLogFile,
    CorruptStateError,
    InstanceLock,
    JsonStateFile,
    LatestStateWriter,
    StateReadError,
)


TIMESTAMP_LINE_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}  (.*)$")


def test_activity_log_creates_parent_folder_and_formats_multiline_and_unicode(tmp_path):
    log_path = tmp_path / "nested" / "logs" / "activity.log"
    log = ActivityLogFile(log_path)

    log.write("first line\nsecond line")
    log.write("تحميل قائمة 🎬 ✅")
    log.write("")

    assert log_path.is_file()
    raw_lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == 4
    extracted = []
    for line in raw_lines:
        match = TIMESTAMP_LINE_RE.match(line)
        assert match is not None, f"Unexpected timestamp format: {line!r}"
        extracted.append(match.group(1))
    assert extracted == ["first line", "second line", "تحميل قائمة 🎬 ✅", ""]


def test_activity_log_write_handles_lone_surrogates_without_raising(tmp_path):
    log_path = tmp_path / "activity.log"
    log = ActivityLogFile(log_path)

    log.write("broken \ud800 surrogate \udfff title")

    lines = log.tail(5)
    assert len(lines) == 1
    assert r"\ud800" in lines[0]
    assert r"\udfff" in lines[0]


@pytest.mark.parametrize(
    ("initial_size", "expect_rotation"),
    [
        (99, False),
        (100, True),
        (101, True),
    ],
)
def test_activity_log_rotation_boundary_at_limit_and_just_below(
    tmp_path, initial_size, expect_rotation
):
    log_path = tmp_path / "activity.log"
    backup_path = tmp_path / "activity.log.1"
    seed = ("x" * (initial_size - 1) + "\n").encode("utf-8")
    assert len(seed) == initial_size
    log_path.write_bytes(seed)

    log = ActivityLogFile(log_path, max_bytes=100)
    log.write("after-check")

    if expect_rotation:
        assert backup_path.is_file()
        assert backup_path.read_bytes() == seed
        current_lines = log_path.read_text(encoding="utf-8").splitlines()
        assert len(current_lines) == 1
        assert current_lines[0].endswith("  after-check")
    else:
        assert not backup_path.exists()
        current_text = log_path.read_text(encoding="utf-8")
        assert current_text.startswith(seed.decode("utf-8"))
        assert current_text.splitlines()[-1].endswith("  after-check")


def test_activity_log_keeps_only_one_backup_on_repeated_rotations(tmp_path):
    log_path = tmp_path / "activity.log"
    backup_path = tmp_path / "activity.log.1"
    log = ActivityLogFile(log_path, max_bytes=10)

    log.write("gen-1")
    log.write("gen-2")
    log.write("gen-3")

    assert backup_path.is_file()
    assert not (tmp_path / "activity.log.2").exists()
    assert backup_path.read_text(encoding="utf-8").splitlines()[-1].endswith("  gen-2")
    assert log_path.read_text(encoding="utf-8").splitlines()[-1].endswith("  gen-3")


def test_activity_log_keeps_appending_when_rotation_blocked_by_open_handle(tmp_path):
    log_path = tmp_path / "activity.log"
    backup_path = tmp_path / "activity.log.1"
    seed_line = "2026-01-01 00:00:00  " + ("a" * 80) + "\n"
    log_path.write_text(seed_line, encoding="utf-8")

    # Python's open() on Windows opens without FILE_SHARE_DELETE, blocking os.replace while allowing append
    holder_code = (
        "import sys\n"
        "with open(sys.argv[1], 'rb'):\n"
        "    print('READY', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(log_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "READY"
        log = ActivityLogFile(log_path, max_bytes=len(seed_line))
        log.write("kept-while-locked")
    finally:
        proc.stdin.close()
        proc.wait(timeout=5.0)

    assert not backup_path.exists()
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[0] == seed_line.strip()
    assert lines[1].endswith("  kept-while-locked")


def test_activity_log_multithreaded_writes_lose_or_mix_zero_lines(tmp_path):
    log_path = tmp_path / "activity.log"
    log = ActivityLogFile(log_path, max_bytes=10_000_000)
    thread_count = 8
    per_thread = 50
    barrier = threading.Barrier(thread_count)

    def worker(tid):
        barrier.wait()
        for seq in range(per_thread):
            log.write(f"worker-{tid}-msg-{seq}")

    threads = [threading.Thread(target=worker, args=(tid,)) for tid in range(thread_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive()

    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == thread_count * per_thread
    payloads = []
    for line in lines:
        match = TIMESTAMP_LINE_RE.match(line)
        assert match is not None
        payloads.append(match.group(1))
    expected = {f"worker-{tid}-msg-{seq}" for tid in range(thread_count) for seq in range(per_thread)}
    assert set(payloads) == expected


def test_activity_log_swallows_os_errors_for_uncreatable_folder_and_readonly_file(tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    blocked_log = ActivityLogFile(blocker / "activity.log")
    blocked_log.write("cannot create parent")
    assert blocked_log.tail(10) == []

    readonly_path = tmp_path / "readonly.log"
    readonly_path.write_text("2026-01-01 00:00:00  existing\n", encoding="utf-8")
    os.chmod(readonly_path, stat.S_IREAD)
    try:
        readonly_log = ActivityLogFile(readonly_path)
        readonly_log.write("blocked write")
        assert readonly_log.tail(5) == ["2026-01-01 00:00:00  existing"]
    finally:
        os.chmod(readonly_path, stat.S_IWRITE | stat.S_IREAD)


@pytest.mark.parametrize(
    ("backup_lines", "current_lines", "count", "expected"),
    [
        ([], [], 5, []),
        (["b1", "b2"], ["c1", "c2"], 0, []),
        (["b1", "b2"], ["c1", "c2"], -3, []),
        (["b1", "b2"], ["c1", "c2", "c3"], 2, ["c2", "c3"]),
        (["b1", "b2"], ["c1", "c2"], 2, ["c1", "c2"]),
        (["b1", "b2", "b3"], ["c1", "c2"], 4, ["b2", "b3", "c1", "c2"]),
        (["b1", "b2"], ["c1", "c2"], 10, ["b1", "b2", "c1", "c2"]),
        (["b1", "b2"], None, 1, ["b2"]),
    ],
)
def test_activity_log_tail_handles_counts_and_backup_spillover(
    tmp_path, backup_lines, current_lines, count, expected
):
    log_path = tmp_path / "activity.log"
    backup_path = tmp_path / "activity.log.1"
    if backup_lines:
        backup_path.write_text("\n".join(backup_lines) + "\n", encoding="utf-8")
    if current_lines is not None:
        log_path.write_text("\n".join(current_lines) + ("\n" if current_lines else ""), encoding="utf-8")

    log = ActivityLogFile(log_path)
    assert log.tail(count) == expected


def test_activity_log_tail_replaces_invalid_utf8_bytes(tmp_path):
    log_path = tmp_path / "activity.log"
    log_path.write_bytes(b"2026-01-01 00:00:00  ok\n2026-01-01 00:00:01  bad-\xff\xfe-bytes\n")

    log = ActivityLogFile(log_path)
    lines = log.tail(5)
    assert len(lines) == 2
    assert lines[0] == "2026-01-01 00:00:00  ok"
    assert "\ufffd" in lines[1]


def _open_exclusive_windows(path):
    """Open path with dwShareMode=0 so any concurrent open() fails with PermissionError."""
    kernel32 = ctypes.windll.kernel32
    GENERIC_READ = 0x80000000
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(
        str(path), GENERIC_READ, 0, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None
    )
    assert handle not in (0, INVALID_HANDLE_VALUE)
    return handle


def _close_handle_windows(handle):
    ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))


def test_json_state_file_missing_and_round_trip(tmp_path):
    state_path = tmp_path / "nested" / "queue.json"
    sf = JsonStateFile(state_path)

    assert sf.read() is None
    sf.delete()  # missing file is fine

    payload = {"version": 1, "items": [{"index": 1, "title": "تجربة 🎵"}], "pending_links": []}
    sf.write(payload)

    assert sf.read() == payload
    assert [n for n in os.listdir(state_path.parent) if n.endswith(".tmp")] == []

    sf.delete()
    assert not state_path.exists()
    assert sf.read() is None


@pytest.mark.parametrize(
    "raw_bytes",
    [
        b"",
        b'{"version": 1, "items": [',
        b"\x00" * 64,
        b"[1, 2, 3]",
        b'{"version": 2, "items": []}',
        b'{"version": true, "items": []}',
        b'{"items": []}',
        b"\xff\xfe\x00\x01",
    ],
)
def test_json_state_file_quarantines_corrupt_content_with_original_bytes(tmp_path, raw_bytes):
    state_path = tmp_path / "queue.json"
    bad_path = tmp_path / "queue.json.bad"
    state_path.write_bytes(raw_bytes)
    sf = JsonStateFile(state_path)

    with pytest.raises(CorruptStateError):
        sf.read()

    assert not state_path.exists()
    assert bad_path.is_file()
    assert bad_path.read_bytes() == raw_bytes


def test_json_state_file_unreadable_locked_file_raises_state_read_error_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(app_storage, "IO_RETRY_DELAY", 0.01)
    state_path = tmp_path / "queue.json"
    bad_path = tmp_path / "queue.json.bad"
    original = json.dumps({"version": 1, "items": [], "pending_links": []}).encode("utf-8")
    state_path.write_bytes(original)
    sf = JsonStateFile(state_path)

    handle = _open_exclusive_windows(state_path)
    try:
        with pytest.raises(StateReadError) as exc_info:
            sf.read()
        assert not isinstance(exc_info.value, CorruptStateError)
    finally:
        _close_handle_windows(handle)

    assert state_path.read_bytes() == original
    assert not bad_path.exists()


def test_json_state_file_retries_transient_replace_permission_error(tmp_path, monkeypatch):
    monkeypatch.setattr(app_storage, "IO_RETRY_DELAY", 0.005)
    state_path = tmp_path / "queue.json"
    sf = JsonStateFile(state_path)
    real_replace = os.replace
    attempts = {"n": 0}

    def flaky_replace(src, dst):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise PermissionError("antivirus scan lock")
        return real_replace(src, dst)

    monkeypatch.setattr(app_storage.os, "replace", flaky_replace)
    payload = {"version": 1, "items": [], "pending_links": ["https://example.com/a"]}
    sf.write(payload)

    assert attempts["n"] == 3
    assert sf.read() == payload
    assert [n for n in os.listdir(tmp_path) if n.endswith(".tmp")] == []


def test_json_state_file_permanent_replace_failure_keeps_old_file_and_cleans_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(app_storage, "IO_RETRY_DELAY", 0.005)
    state_path = tmp_path / "queue.json"
    sf = JsonStateFile(state_path)
    original = {"version": 1, "items": [], "pending_links": ["https://example.com/orig"]}
    sf.write(original)

    def always_denied(src, dst):
        raise PermissionError("locked permanently")

    monkeypatch.setattr(app_storage.os, "replace", always_denied)
    with pytest.raises(PermissionError):
        sf.write({"version": 1, "items": [], "pending_links": ["https://example.com/new"]})

    assert sf.read() == original
    assert [n for n in os.listdir(tmp_path) if n.endswith(".tmp")] == []


def test_json_state_file_rejects_nan_without_leaving_tmp(tmp_path):
    state_path = tmp_path / "queue.json"
    sf = JsonStateFile(state_path)
    original = {"version": 1, "items": [], "pending_links": []}
    sf.write(original)

    with pytest.raises(ValueError):
        sf.write({"version": 1, "items": [{"duration": float("nan")}], "pending_links": []})

    assert sf.read() == original
    assert [n for n in os.listdir(tmp_path) if n.endswith(".tmp")] == []


def test_latest_state_writer_coalesces_200_submits_and_handles_delete(tmp_path):
    state_path = tmp_path / "queue.json"
    sf = JsonStateFile(state_path)
    write_count = {"n": 0}
    orig_write = sf.write

    def counting_write(state):
        write_count["n"] += 1
        return orig_write(state)

    sf.write = counting_write
    writer = LatestStateWriter(sf)
    try:
        for i in range(200):
            writer.submit({"version": 1, "items": [], "pending_links": [f"https://example.com/{i}"]})
        assert writer.close(timeout=5.0) is True
    finally:
        writer.close(timeout=1.0)

    assert sf.read() == {"version": 1, "items": [], "pending_links": ["https://example.com/199"]}
    assert write_count["n"] < 200

    # Submit then None deletes the file
    writer2 = LatestStateWriter(sf)
    try:
        writer2.submit({"version": 1, "items": [], "pending_links": ["https://example.com/keep"]})
        writer2.submit(None)
        assert writer2.close(timeout=5.0) is True
    finally:
        writer2.close(timeout=1.0)

    assert not state_path.exists()


def test_latest_state_writer_survives_os_error_and_serves_next_submit(tmp_path, monkeypatch):
    monkeypatch.setattr(app_storage, "IO_RETRY_DELAY", 0.005)
    state_path = tmp_path / "queue.json"
    sf = JsonStateFile(state_path)
    old_payload = {"version": 1, "items": [], "pending_links": ["https://example.com/old"]}
    sf.write(old_payload)

    fail_writes = {"fail": True}
    first_failed = threading.Event()
    real_replace = os.replace

    def gated_replace(src, dst):
        if fail_writes["fail"]:
            first_failed.set()
            raise PermissionError("blocked")
        return real_replace(src, dst)

    monkeypatch.setattr(app_storage.os, "replace", gated_replace)
    writer = LatestStateWriter(sf)
    try:
        writer.submit({"version": 1, "items": [], "pending_links": ["https://example.com/failed"]})
        assert first_failed.wait(timeout=5.0)
        # Wait on the writer's Condition until the failed generation finishes
        deadline = time.monotonic() + 5.0
        with writer._cond:
            while writer._completed_gen < 1:
                remaining = deadline - time.monotonic()
                assert remaining > 0
                writer._cond.wait(timeout=remaining)
        assert sf.read() == old_payload
        assert [n for n in os.listdir(tmp_path) if n.endswith(".tmp")] == []

        fail_writes["fail"] = False
        next_payload = {"version": 1, "items": [], "pending_links": ["https://example.com/recovered"]}
        writer.submit(next_payload)
        assert writer.close(timeout=5.0) is True
        assert sf.read() == next_payload
    finally:
        fail_writes["fail"] = False
        writer.close(timeout=1.0)


def test_latest_state_writer_close_waits_for_slow_write_and_times_out_when_blocked(tmp_path):
    state_path = tmp_path / "queue.json"
    sf = JsonStateFile(state_path)
    started = threading.Event()
    release = threading.Event()
    real_write = sf.write

    def slow_write(state):
        started.set()
        release.wait(timeout=5.0)
        return real_write(state)

    sf.write = slow_write
    writer = LatestStateWriter(sf)
    payload = {"version": 1, "items": [], "pending_links": ["https://example.com/slow"]}
    try:
        writer.submit(payload)
        assert started.wait(timeout=5.0)
        assert writer.close(timeout=0.05) is False
        release.set()
        assert writer.close(timeout=5.0) is True
        assert sf.read() == payload
    finally:
        release.set()
        writer.close(timeout=1.0)


def test_instance_lock_blocks_second_process_and_frees_on_terminate_process(tmp_path):
    lock_path = tmp_path / "queue.lock"
    repo_dir = os.path.dirname(os.path.abspath(app_storage.__file__))
    holder_code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from app_storage import InstanceLock\n"
        "lock = InstanceLock(sys.argv[2])\n"
        "ok = lock.acquire()\n"
        "print('ACQUIRED' if ok else 'REFUSED', flush=True)\n"
        "sys.stdin.read()\n"
    )
    probe_code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from app_storage import InstanceLock\n"
        "lock = InstanceLock(sys.argv[2])\n"
        "ok = lock.acquire()\n"
        "print('ACQUIRED' if ok else 'REFUSED', flush=True)\n"
        "lock.release()\n"
    )

    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, repo_dir, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "ACQUIRED"

        # A real second process is refused while holder is alive
        probe1 = subprocess.run(
            [sys.executable, "-c", probe_code, repo_dir, str(lock_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert probe1.returncode == 0, probe1.stderr
        assert probe1.stdout.strip() == "REFUSED"

        # Killing holder with TerminateProcess frees the lock immediately
        holder.kill()
        holder.wait(timeout=5.0)
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5.0)

    probe2 = subprocess.run(
        [sys.executable, "-c", probe_code, repo_dir, str(lock_path)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert probe2.returncode == 0, probe2.stderr
    assert probe2.stdout.strip() == "ACQUIRED"


def test_instance_lock_release_reacquire_unopenable_and_non_windows(tmp_path, monkeypatch):
    lock_path = tmp_path / "queue.lock"
    lock1 = InstanceLock(lock_path)
    lock2 = InstanceLock(lock_path)

    assert lock1.acquire() is True
    assert lock2.acquire() is False
    lock1.release()
    assert lock2.acquire() is True
    lock2.release()
    assert lock1.acquire() is True
    lock1.release()

    # Unopenable path raises OSError (distinct from False)
    blocker = tmp_path / "file_blocker"
    blocker.write_text("not a dir", encoding="utf-8")
    broken_lock = InstanceLock(blocker / "queue.lock")
    with pytest.raises(OSError):
        broken_lock.acquire()

    # Non-Windows fallback (msvcrt unavailable) returns True
    monkeypatch.setattr(app_storage, "msvcrt", None)
    fallback_lock = InstanceLock(blocker / "ignored.lock")
    assert fallback_lock.acquire() is True
    fallback_lock.release()


@pytest.mark.parametrize("bad_value", [float("nan"), object()])
def test_latest_state_writer_survives_type_and_value_errors_and_advances_generation(
    tmp_path, bad_value
):
    state_path = tmp_path / "queue.json"
    sf = JsonStateFile(state_path)
    original = {"version": 1, "items": [], "pending_links": ["https://example.com/orig"]}
    sf.write(original)

    writer = LatestStateWriter(sf)
    try:
        writer.submit({"version": 1, "items": [{"bad": bad_value}], "pending_links": []})
        deadline = time.monotonic() + 2.0
        with writer._cond:
            while writer._completed_gen < 1:
                remaining = deadline - time.monotonic()
                assert remaining > 0, "Writer thread died or did not advance _completed_gen"
                writer._cond.wait(timeout=remaining)
        assert sf.read() == original
        assert [n for n in os.listdir(tmp_path) if n.endswith(".tmp")] == []

        recovered = {"version": 1, "items": [], "pending_links": ["https://example.com/after"]}
        writer.submit(recovered)
        assert writer.close(timeout=5.0) is True
        assert sf.read() == recovered
    finally:
        writer.close(timeout=1.0)


def test_json_state_file_corrupt_locked_file_raises_state_read_error(tmp_path, monkeypatch):
    monkeypatch.setattr(app_storage, "IO_RETRY_DELAY", 0.005)
    state_path = tmp_path / "queue.json"
    bad_path = tmp_path / "queue.json.bad"
    corrupt_bytes = b"{broken json"
    state_path.write_bytes(corrupt_bytes)

    holder_code = (
        "import sys\n"
        "with open(sys.argv[1], 'rb'):\n"
        "    print('READY', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(state_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "READY"
        sf = JsonStateFile(state_path)
        with pytest.raises(StateReadError) as exc_info:
            sf.read()
        assert not isinstance(exc_info.value, CorruptStateError)
    finally:
        proc.stdin.close()
        proc.wait(timeout=5.0)

    assert state_path.read_bytes() == corrupt_bytes
    assert not bad_path.exists()
