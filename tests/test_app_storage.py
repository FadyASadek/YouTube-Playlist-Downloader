import os
import re
import stat
import subprocess
import sys
import threading

import pytest

from app_storage import ActivityLogFile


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
