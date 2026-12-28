import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import tkinter as tk

import pytest

import app_storage
from app_storage import ActivityLogFile, InstanceLock, JsonStateFile
import youtube_downloader_gui as gui
from conftest import FakeVar, make_headless_app, make_video_item


def _make_persistent_app(monkeypatch, save_dir="", **kwargs):
    """Build a headless app with real persistence, populate_video_list, and update_video_status."""
    monkeypatch.setattr(gui.ctk, "BooleanVar", FakeVar)
    app = make_headless_app(save_dir=save_dir, **kwargs)
    app._render_row_batch = lambda _token: setattr(app, "_render_active", False)
    app.update_video_status = gui.YouTubeDownloaderApp.update_video_status.__get__(
        app, gui.YouTubeDownloaderApp
    )
    app.log_message = gui.YouTubeDownloaderApp.log_message.__get__(
        app, gui.YouTubeDownloaderApp
    )
    app._activity_log = ActivityLogFile(gui.ACTIVITY_LOG_FILE)
    app._init_queue_persistence()
    return app


def _flush_writer(app, timeout=5.0):
    """Wait until all currently submitted queue writes have landed on disk."""
    writer = app._queue_writer
    if writer is None:
        return
    deadline = time.monotonic() + timeout
    with writer._cond:
        while writer._completed_gen < writer._submitted_gen or writer._has_pending:
            remaining = deadline - time.monotonic()
            assert remaining > 0, "Timed out waiting for LatestStateWriter to finish"
            writer._cond.wait(timeout=remaining)


def _wait_for_condition(predicate, timeout=10.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def _open_exclusive_windows(path):
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    assert handle not in (0, ctypes.c_void_p(-1).value)
    return handle


def _close_handle_windows(handle):
    ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))


def _valid_saved_item(save_dir, index=1, title="Good Video", url="http://127.0.0.1/good"):
    return {
        "index": index,
        "playlist": "My Playlist",
        "subdir": "My Playlist",
        "source_url": "http://127.0.0.1/playlist",
        "entry": {"webpage_url": url, "title": title, "duration": 90},
        "checked": True,
        "redownload": False,
        "target": {
            "save_dir": str(save_dir),
            "options": {
                "quality": "720p (FFmpeg)",
                "subtitles": False,
                "auto_subtitles": True,
                "embed_subtitles": True,
                "sub_lang": "Arabic + English",
                "thumbnails": False,
            },
        },
    }


def test_crash_mid_download_restores_unfinished_and_resumes_part_with_range(
    monkeypatch, tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    half = len(payload) // 2
    assert half >= 4096

    req1_sent_half = threading.Event()
    release_req1 = threading.Event()
    range_headers = []

    media_server.add_html_video("/crash-v1", "Finished First", "/crash-v1.mp4")
    media_server.add_static("/crash-v1.mp4", payload, "video/mp4")
    media_server.add_html_video("/crash-v2", "Interrupted Second", "/crash-v2.mp4")

    def serve_v2(req, count):
        range_hdr = req.headers.get("Range")
        if range_hdr:
            range_headers.append(range_hdr)
        start = 0
        if range_hdr and range_hdr.startswith("bytes="):
            start_str = range_hdr[len("bytes="):].split("-", 1)[0]
            if start_str.isdigit():
                start = min(int(start_str), len(payload))
        remaining = payload[start:]
        if start > 0:
            req.send_response(206)
            req.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
        else:
            req.send_response(200)
        req.send_header("Content-Type", "video/mp4")
        req.send_header("Content-Length", str(len(remaining)))
        req.send_header("Accept-Ranges", "bytes")
        req.send_header("Connection", "close")
        req.end_headers()
        if count == 1:
            try:
                req.wfile.write(remaining[:half])
                req.wfile.flush()
            except OSError:
                return
            req1_sent_half.set()
            release_req1.wait(timeout=15.0)
            return
        try:
            req.wfile.write(remaining)
            req.wfile.flush()
        except OSError:
            pass

    media_server.add_route("/crash-v2.mp4", serve_v2)

    dl_dir = tmp_path / "crash_dl"
    dl_dir.mkdir()
    repo_dir = os.path.dirname(os.path.abspath(gui.__file__))
    tests_dir = os.path.dirname(os.path.abspath(__file__))

    child_code = (
        "import sys, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "sys.path.insert(0, sys.argv[2])\n"
        "import youtube_downloader_gui as gui\n"
        "from conftest import FakeVar, make_headless_app, make_video_item\n"
        "gui.ctk.BooleanVar = FakeVar\n"
        "gui.QUEUE_FILE = sys.argv[3]\n"
        "gui.QUEUE_LOCK_FILE = sys.argv[4]\n"
        "gui.ACTIVITY_LOG_FILE = sys.argv[5]\n"
        "gui.ensure_ffmpeg_in_path = lambda: True\n"
        "app = make_headless_app(save_dir=sys.argv[6], quality='720p (FFmpeg)', parallel='1')\n"
        "app._render_row_batch = lambda _t: setattr(app, '_render_active', False)\n"
        "app.update_video_status = gui.YouTubeDownloaderApp.update_video_status.__get__(app, gui.YouTubeDownloaderApp)\n"
        "app.check_quality_available = lambda opts, entries: True\n"
        "app._init_queue_persistence()\n"
        "items = [\n"
        "    make_video_item(0, 1, sys.argv[7], title='Finished First'),\n"
        "    make_video_item(1, 2, sys.argv[8], title='Interrupted Second'),\n"
        "]\n"
        "app.fetched_entries = items\n"
        "app.populate_video_list(items)\n"
        "app.start_download()\n"
        "app.download_thread.join(timeout=90.0)\n"
    )

    child = subprocess.Popen(
        [
            sys.executable, "-c", child_code,
            repo_dir, tests_dir,
            gui.QUEUE_FILE, gui.QUEUE_LOCK_FILE, gui.ACTIVITY_LOG_FILE,
            str(dl_dir),
            media_server.url("/crash-v1"),
            media_server.url("/crash-v2"),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # A fresh process loads about 960 yt-dlp extractor files, which is slow from a cold disk.
        assert req1_sent_half.wait(timeout=60.0)

        def queue_and_part_ready():
            if not os.path.isfile(gui.QUEUE_FILE):
                return False
            try:
                saved = json.loads(open(gui.QUEUE_FILE, "r", encoding="utf-8").read())
            except (OSError, ValueError):
                return False
            items = saved.get("items") or []
            if len(items) != 1 or items[0].get("index") != 2:
                return False
            parts = [dl_dir / n for n in os.listdir(dl_dir) if n.endswith(".part")]
            return any(p.stat().st_size > 0 for p in parts)

        assert _wait_for_condition(queue_and_part_ready, timeout=15.0), "Queue/part not ready before kill"
        child.kill()  # Win32 TerminateProcess
        child.wait(timeout=5.0)
    finally:
        release_req1.set()
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5.0)

    assert media_server.request_count("/crash-v1.mp4") == 1
    assert media_server.request_count("/crash-v2.mp4") == 1

    # New app restores ONLY video 2 and resumes its .part file with HTTP Range
    restored = _make_persistent_app(monkeypatch, save_dir=tmp_path / "other_folder", quality="480p (FFmpeg)", parallel="1")
    try:
        assert len(restored.fetched_entries) == 1
        assert restored.fetched_entries[0]["index"] == 2
        assert restored.job_targets[0][0] == str(dl_dir)
        assert restored.job_targets[0][1].quality == "720p (FFmpeg)"
        assert restored.status_label.cget("text") == "1 unfinished video restored. Click Download to continue."

        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
        restored.check_quality_available = lambda opts, entries: True
        restored.start_download()
        restored.download_thread.join(timeout=15.0)
        _flush_writer(restored)

        assert restored.done_count == 1
        assert restored.failed_videos == []
        assert media_server.request_count("/crash-v1.mp4") == 1  # zero new requests for finished video
        assert media_server.request_count("/crash-v2.mp4") == 2
        assert any(hdr.startswith("bytes=") and not hdr.startswith("bytes=0-") for hdr in range_headers)
        v2_file = next(dl_dir / n for n in os.listdir(dl_dir) if n.startswith("02 - ") and n.endswith(".mp4"))
        assert v2_file.read_bytes() == payload
        assert not os.path.exists(gui.QUEUE_FILE)
    finally:
        restored.destroy()


def test_restore_round_trip_metadata_unticked_no_subdir_and_no_signed_url_or_nan(monkeypatch, tmp_path):
    dl_dir = tmp_path / "saved_dir"
    dl_dir.mkdir()

    app1 = _make_persistent_app(
        monkeypatch,
        save_dir=dl_dir,
        quality="1080p (FFmpeg)",
        subtitles=True,
        auto_subtitles=False,
        embed_subtitles=False,
        sub_lang="Arabic Only",
        thumbnail=True,
    )
    try:
        items = [
            {
                "key": 0,
                "index": 4,
                "playlist": "Single Video",
                "subdir": None,
                "source_url": "https://www.youtube.com/watch?v=single1",
                "entry": {
                    "webpage_url": "https://www.youtube.com/watch?v=single1",
                    "url": "https://rr1---sn-signed.googlevideo.com/secret-token",
                    "title": "Clean Single",
                    "duration": 185,
                    "formats": [{"url": "https://signed-format"}],
                },
            },
            {
                "key": 1,
                "index": 7,
                "playlist": "Course",
                "subdir": "Course",
                "source_url": "https://www.youtube.com/playlist?list=PL1",
                "entry": {
                    "webpage_url": "https://www.youtube.com/watch?v=ep7",
                    "title": "Episode 7",
                    "duration": float("nan"),
                },
            },
        ]
        app1.fetched_entries = items
        app1.populate_video_list(items)
        app1.job_targets[0] = (str(dl_dir), app1.snapshot_download_options())
        app1.video_list_vars[1].set(False)
        app1.on_row_check_toggle()
        _flush_writer(app1)
    finally:
        app1.destroy()

    raw_text = open(gui.QUEUE_FILE, "r", encoding="utf-8").read()
    assert "googlevideo.com" not in raw_text
    assert "formats" not in raw_text
    raw_json = json.loads(raw_text)
    assert raw_json["items"][1]["entry"]["duration"] is None

    # Starting a new app must NOT rewrite or delete queue.json merely because it started
    before_bytes = open(gui.QUEUE_FILE, "rb").read()
    before_mtime = os.path.getmtime(gui.QUEUE_FILE)

    app2 = _make_persistent_app(monkeypatch, save_dir=tmp_path / "different", quality="480p (FFmpeg)")
    try:
        assert open(gui.QUEUE_FILE, "rb").read() == before_bytes
        assert os.path.getmtime(gui.QUEUE_FILE) == before_mtime
        assert len(app2.fetched_entries) == 2
        assert [it["key"] for it in app2.fetched_entries] == [0, 1]
        assert [it["index"] for it in app2.fetched_entries] == [4, 7]
        assert app2.fetched_entries[0]["subdir"] is None
        assert app2.fetched_entries[1]["subdir"] == "Course"
        assert app2.fetched_entries[0]["entry"]["duration"] == 185
        assert app2.fetched_entries[1]["entry"]["duration"] is None
        assert app2.video_list_vars[0].get() is True
        assert app2.video_list_vars[1].get() is False
        assert app2.job_targets[0] == (
            str(dl_dir),
            gui.DownloadOptions(
                quality="1080p (FFmpeg)",
                subtitles=True,
                auto_subtitles=False,
                embed_subtitles=False,
                sub_lang="Arabic Only",
                thumbnails=True,
            ),
        )
        assert 1 not in app2.job_targets
        assert app2.main_action_btn.cget("text") == "Download 1 video"
        assert app2.status_label.cget("text") == "2 unfinished videos restored. Click Download to continue."
        assert app2.is_downloading is False
    finally:
        app2.destroy()


def test_restore_redownload_uses_staging_and_keeps_old_file_until_replaced(
    monkeypatch, tmp_path, media_server, sample_media, fast_retries
):
    old_bytes = b"ORIGINAL-FILE-KEEP-SAFE"
    new_bytes = sample_media["mp4_audio_bytes"]
    dl_dir = tmp_path / "rd_restore"
    dl_dir.mkdir()
    target_file = dl_dir / "01 - Redo Video (1).mp4"
    target_file.write_bytes(old_bytes)

    media_server.add_html_video("/rd-r", "Redo Video", "/rd-r.mp4")
    media_server.add_status_sequence("/rd-r.mp4", [404, 200], payload=new_bytes)

    state = {
        "version": 1,
        "items": [
            {
                **_valid_saved_item(dl_dir, index=1, title="Redo Video", url=media_server.url("/rd-r")),
                "subdir": None,
                "redownload": True,
            }
        ],
        "pending_links": [],
    }
    JsonStateFile(gui.QUEUE_FILE).write(state)

    app = _make_persistent_app(monkeypatch, save_dir=dl_dir, parallel="1")
    try:
        assert 0 in app.completed_keys
        assert 0 in app.redownload_keys
        assert app.main_action_btn.cget("text") == "Download 1 video"
        assert app.redownload_btn.visible is False

        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
        app.check_quality_available = lambda opts, entries: True

        # First attempt returns 404: old file untouched, stays in redownload_keys & queue.json
        app.start_download()
        app.download_thread.join(timeout=10.0)
        _flush_writer(app)
        assert target_file.read_bytes() == old_bytes
        assert 0 in app.redownload_keys
        assert os.path.isfile(gui.QUEUE_FILE)

        # Second attempt succeeds through staging, replaces old file, deletes queue.json
        app.start_download()
        app.download_thread.join(timeout=10.0)
        _flush_writer(app)
        assert target_file.read_bytes() == new_bytes
        assert app.redownload_keys == set()
        assert [n for n in os.listdir(dl_dir) if n.startswith(".rd-")] == []
        assert not os.path.exists(gui.QUEUE_FILE)
    finally:
        app.destroy()


def test_restore_mixed_targets_in_one_start_land_in_own_folders_and_qualities(
    monkeypatch, tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/mix-a", "Video A", "/mix-a.mp4")
    media_server.add_html_video("/mix-b", "Audio B", "/mix-b.mp4")
    media_server.add_static("/mix-a.mp4", payload, "video/mp4")
    media_server.add_static("/mix-b.mp4", payload, "video/mp4")

    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    item_a = _valid_saved_item(dir_a, index=1, title="Video A", url=media_server.url("/mix-a"))
    item_a["subdir"] = None
    item_b = _valid_saved_item(dir_b, index=2, title="Audio B", url=media_server.url("/mix-b"))
    item_b["subdir"] = None
    item_b["target"]["options"]["quality"] = "Audio Only (MP3)"

    JsonStateFile(gui.QUEUE_FILE).write({"version": 1, "items": [item_a, item_b], "pending_links": []})

    app = _make_persistent_app(monkeypatch, save_dir=tmp_path / "unused", quality="480p (FFmpeg)", parallel="1")
    try:
        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
        app.check_quality_available = lambda opts, entries: True
        app.start_download()
        app.download_thread.join(timeout=15.0)
        _flush_writer(app)

        mp4s = [n for n in os.listdir(dir_a) if n.endswith(".mp4")]
        mp3s = [n for n in os.listdir(dir_b) if n.endswith(".mp3")]
        assert len(mp4s) == 1 and mp4s[0].startswith("01 - Video A")
        assert (dir_a / mp4s[0]).read_bytes() == payload
        assert len(mp3s) == 1 and mp3s[0].startswith("02 - Audio B")
        assert (dir_b / mp3s[0]).stat().st_size > 0
        assert not (tmp_path / "unused").exists()
        assert not os.path.exists(gui.QUEUE_FILE)
    finally:
        app.destroy()


def test_restore_numbering_preserved_and_playlist_repaste_rules(monkeypatch, tmp_path):
    dl_dir = tmp_path / "pl"
    dl_dir.mkdir()
    playlist_a = "http://127.0.0.1/pl-a"
    playlist_b = "http://127.0.0.1/pl-b"

    app1 = _make_persistent_app(monkeypatch, save_dir=dl_dir)
    try:
        items = [
            {
                "key": i,
                "index": i + 1,
                "playlist": "Playlist A",
                "subdir": "Playlist A",
                "source_url": playlist_a,
                "entry": {"webpage_url": f"http://127.0.0.1/a{i + 1}", "title": f"Ep {i + 1}"},
            }
            for i in range(8)
        ] + [
            {
                "key": 8,
                "index": 1,
                "playlist": "Playlist B",
                "subdir": "Playlist B",
                "source_url": playlist_b,
                "entry": {"webpage_url": "http://127.0.0.1/b1", "title": "Done B"},
            }
        ]
        app1.fetched_entries = items
        app1.loaded_urls = {playlist_a, playlist_b}
        app1.populate_video_list(items)
        with app1.dl_cond:
            app1.completed_keys.update({0, 1, 2, 3, 4, 5, 8})  # 01..06 of A and all of B finished
        app1.update_video_status(8, "done")
        _flush_writer(app1)
    finally:
        app1.destroy()

    app2 = _make_persistent_app(monkeypatch, save_dir=dl_dir)
    try:
        assert [it["index"] for it in app2.fetched_entries] == [7, 8]
        assert app2.video_list_titles[0] == "07 - Ep 7"
        assert app2.video_list_titles[1] == "08 - Ep 8"

        # Half-finished playlist A pasted again says "Already in the list."
        fetch_calls = []
        app2.fetch_process = lambda urls, *a, **kw: fetch_calls.append(urls)
        app2.load_links([playlist_a])
        assert fetch_calls == []
        assert app2.link_feedback_label.cget("text") == "Already in the list."

        # Finished playlist B CAN be pasted again
        class SyncThread:
            def __init__(self, target, args=(), daemon=True):
                self._target = target
                self._args = args

            def start(self):
                self._target(*self._args)

        monkeypatch.setattr(gui.threading, "Thread", SyncThread)
        app2.load_links([playlist_b])
        assert fetch_calls == [[playlist_b]]
    finally:
        app2.destroy()


def test_clear_and_fresh_list_drop_targets_and_delete_queue_file(monkeypatch, tmp_path):
    dir_old = tmp_path / "old"
    dir_new = tmp_path / "new"
    dir_old.mkdir()
    dir_new.mkdir()

    app = _make_persistent_app(monkeypatch, save_dir=dir_old, quality="1080p (FFmpeg)")
    try:
        item = make_video_item(0, 1, "http://127.0.0.1/v1", title="Old Video")
        app.fetched_entries = [item]
        app.populate_video_list([item])
        app.job_targets[0] = (str(dir_old), gui.DownloadOptions(quality="1080p (FFmpeg)"))
        app.on_row_check_toggle()
        _flush_writer(app)
        assert os.path.isfile(gui.QUEUE_FILE)

        # Clear removes saved file and drops targets
        app.clear_list()
        _flush_writer(app)
        assert not os.path.exists(gui.QUEUE_FILE)
        assert app.job_targets == {}

        # Loading a new list (reusing key 0) uses new controls, never old target
        app.save_dir = str(dir_new)
        app.quality_var.set("480p (FFmpeg)")
        new_item = make_video_item(0, 1, "http://127.0.0.1/v2", title="New Video")
        app.fetched_entries = [new_item]
        app.populate_video_list([new_item], append=False)
        with app.dl_cond:
            app.enqueue_jobs_locked([(0, new_item)], str(dir_new), app.snapshot_download_options())
        assert app.job_targets[0] == (str(dir_new), app.snapshot_download_options())
    finally:
        app.destroy()


def test_pending_links_saved_while_loading_on_failure_after_cancel_and_deleted_when_emptied(
    monkeypatch, tmp_path
):
    dl_dir = tmp_path / "pending"
    dl_dir.mkdir()
    link1 = "https://www.youtube.com/watch?v=abc123"
    link2 = "https://www.youtube.com/watch?v=def456"

    app = _make_persistent_app(monkeypatch, save_dir=dl_dir)
    try:
        # 1) While loading: pending_links reflects _loading_urls
        started = threading.Event()
        release = threading.Event()

        def blocking_fetch(urls, append=False, token=None, existing_entries=None):
            started.set()
            release.wait(timeout=5.0)

        app.fetch_process = blocking_fetch
        app._set_entry_text(link1)
        app.load_links([link1])
        assert started.wait(timeout=5.0)
        _flush_writer(app)
        assert JsonStateFile(gui.QUEUE_FILE).read()["pending_links"] == [link1]

        # 2) After cancel while loading: link stays in url_entry and remains saved
        app.cancel_download()
        release.set()
        _flush_writer(app)
        assert app._loading_urls == []
        assert JsonStateFile(gui.QUEUE_FILE).read()["pending_links"] == [link1]

        # 3) Failed load puts failed_urls into entry and saves them
        app._on_fetch_complete(app._load_token, [], [link2], [], append=False)
        _flush_writer(app)
        assert JsonStateFile(gui.QUEUE_FILE).read()["pending_links"] == [link2]
    finally:
        app.destroy()

    # 4) Restart restores ONLY pending_links: link box filled, hint shown, status stays Ready
    app2 = _make_persistent_app(monkeypatch, save_dir=dl_dir)
    try:
        assert app2.fetched_entries == []
        assert app2.url_entry.get() == link2
        assert "enter" in app2.link_feedback_label.cget("text").lower()
        assert app2.status_label.cget("text") == "Ready"

        # 5) Emptying the box and closing deletes queue.json
        app2._set_entry_text("")
    finally:
        app2.destroy()

    assert not os.path.exists(gui.QUEUE_FILE)


def test_saved_folder_gone_fails_without_silent_redirect(monkeypatch, tmp_path):
    blocker = tmp_path / "gone_folder"
    blocker.write_text("not a directory", encoding="utf-8")
    fallback_dir = tmp_path / "fallback"
    fallback_dir.mkdir()

    item = _valid_saved_item(blocker, index=1, title="Gone Dir Video", url="http://127.0.0.1/gone")
    item["subdir"] = None
    JsonStateFile(gui.QUEUE_FILE).write({"version": 1, "items": [item], "pending_links": []})

    app = _make_persistent_app(monkeypatch, save_dir=fallback_dir, parallel="1")
    try:
        assert app.job_targets[0][0] == str(blocker)
        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
        app.check_quality_available = lambda opts, entries: True

        app.start_download()
        app.download_thread.join(timeout=10.0)
        _flush_writer(app)

        assert app.done_count == 0
        assert [k for k, _ in app.failed_videos] == [0]
        assert os.listdir(fallback_dir) == []
        assert os.path.isfile(gui.QUEUE_FILE)
    finally:
        app.destroy()


def test_targets_change_during_running_session_applies_on_cancel_and_to_new_adds_only(
    monkeypatch, tmp_path
):
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    app = _make_persistent_app(monkeypatch, save_dir=dir_a, quality="1080p (FFmpeg)", parallel="1")
    try:
        items = [
            make_video_item(0, 1, "http://127.0.0.1/v0", title="Running One"),
            make_video_item(1, 2, "http://127.0.0.1/v1", title="Queued Two"),
            make_video_item(2, 3, "http://127.0.0.1/v2", title="Unticked Three"),
            make_video_item(3, 4, "http://127.0.0.1/v3", title="Added Four"),
        ]
        app.fetched_entries = items
        app.populate_video_list(items)
        opts_1080 = gui.DownloadOptions(quality="1080p (FFmpeg)")
        app.job_targets[2] = (str(dir_a), opts_1080)
        app.video_list_vars[2].set(False)
        app.video_list_vars[3].set(False)

        started = threading.Event()
        release = threading.Event()
        checked_qualities = []
        run_targets = []

        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
        app.check_quality_available = lambda opts, entries: checked_qualities.append(opts.quality) or True

        def gated_download(key, item, save_dir, opts):
            run_targets.append((key, save_dir, opts.quality))
            if len(run_targets) == 1:
                started.set()
                release.wait(timeout=5.0)
                return "cancelled"
            return "ok"

        app.download_one = gated_download

        # Session 1 starts at 1080p with videos 0 and 1
        app.start_download()
        assert started.wait(timeout=5.0)
        assert checked_qualities == ["1080p (FFmpeg)"]

        # Change quality to 480p and folder to dir_b while workers are running
        app._on_quality_selected("480p")
        monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **kw: str(dir_b))
        app.browse_directory()

        # Running, queued, and unticked targets must NOT be touched yet
        assert app.job_targets[0] == (str(dir_a), opts_1080)
        assert app.job_targets[1] == (str(dir_a), opts_1080)
        assert app.job_targets[2] == (str(dir_a), opts_1080)

        # Video 3 added afterwards gets the new controls (480p, dir_b)
        app.video_list_vars[3].set(True)
        app.start_download()
        assert app.job_targets[3][0] == str(dir_b)
        assert app.job_targets[3][1].quality == "480p (FFmpeg)"

        # Cancel applies remembered changes to all unfinished session videos (including still-stopping 0)
        # while unticked video 2 (not in session) keeps its saved target
        app.cancel_download()
        assert app.job_targets[0][0] == str(dir_b)
        assert app.job_targets[0][1].quality == "480p (FFmpeg)"
        assert app.job_targets[1][0] == str(dir_b)
        assert app.job_targets[1][1].quality == "480p (FFmpeg)"
        assert app.job_targets[2] == (str(dir_a), opts_1080)
        assert app._session_changed_fields == {}

        release.set()
        app.download_thread.join(timeout=5.0)

        # Next Download runs at 480p in dir_b (fixes regression against origin/main)
        run_targets.clear()
        checked_qualities.clear()
        app.start_download()
        app.download_thread.join(timeout=5.0)
        assert checked_qualities == ["480p (FFmpeg)"]
        assert run_targets == [
            (0, str(dir_b), "480p (FFmpeg)"),
            (1, str(dir_b), "480p (FFmpeg)"),
            (3, str(dir_b), "480p (FFmpeg)"),
        ]
    finally:
        app.destroy()


def test_targets_cancel_without_changes_keeps_target_and_retry_failed_uses_old_target(
    monkeypatch, tmp_path
):
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    app = _make_persistent_app(monkeypatch, save_dir=dir_a, quality="1080p (FFmpeg)", parallel="1")
    try:
        items = [
            make_video_item(0, 1, "http://127.0.0.1/f0", title="Fails First"),
            make_video_item(1, 2, "http://127.0.0.1/f1", title="Slow Second"),
        ]
        app.fetched_entries = items
        app.populate_video_list(items)
        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
        app.check_quality_available = lambda opts, entries: True

        second_started = threading.Event()
        release_second = threading.Event()
        seen_runs = []

        def download_stub(key, item, save_dir, opts):
            seen_runs.append((key, save_dir, opts.quality))
            if key == 0 and len(seen_runs) == 1:
                return "failed"
            if key == 1:
                second_started.set()
                release_second.wait(timeout=5.0)
                return "ok"
            return "ok"

        app.download_one = download_stub
        app.start_download()
        assert second_started.wait(timeout=5.0)

        # Video 0 already failed; changing controls while video 1 runs must NOT change video 0's target
        app._on_quality_selected("480p")
        monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **kw: str(dir_b))
        app.browse_directory()
        assert app.job_targets[0][0] == str(dir_a)
        assert app.job_targets[0][1].quality == "1080p (FFmpeg)"

        release_second.set()
        app.download_thread.join(timeout=5.0)

        # Retry Failed resumes video 0 in its old folder and quality, and empties remembered fields
        seen_runs.clear()
        app.start_download(specific_entries=list(app.failed_videos))
        app.download_thread.join(timeout=5.0)
        assert seen_runs == [(0, str(dir_a), "1080p (FFmpeg)")]
        assert app._session_changed_fields == {}

        # Cancel without changing any control keeps the target so Download resumes in the same place
        item_c = make_video_item(0, 1, "http://127.0.0.1/c0", title="Resume Same")
        app.clear_list()
        app.save_dir = str(dir_a)
        app.quality_var.set("1080p (FFmpeg)")
        app.fetched_entries = [item_c]
        app.populate_video_list([item_c])
        c_started = threading.Event()
        c_release = threading.Event()
        c_runs = []

        def cancel_stub(key, item, save_dir, opts):
            c_runs.append((save_dir, opts.quality))
            if len(c_runs) == 1:
                c_started.set()
                c_release.wait(timeout=5.0)
                return "cancelled"
            return "ok"

        app.download_one = cancel_stub
        app.start_download()
        assert c_started.wait(timeout=5.0)
        app.cancel_download()
        c_release.set()
        app.download_thread.join(timeout=5.0)
        assert app.job_targets[0][0] == str(dir_a)
        assert app.job_targets[0][1].quality == "1080p (FFmpeg)"

        app.start_download()
        app.download_thread.join(timeout=5.0)
        assert c_runs == [(str(dir_a), "1080p (FFmpeg)"), (str(dir_a), "1080p (FFmpeg)")]
    finally:
        app.destroy()


def test_targets_idle_precheck_and_cancelling_update_only_ticked_unfinished_and_redownload(
    monkeypatch, tmp_path
):
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    app = _make_persistent_app(monkeypatch, save_dir=dir_a, quality="1080p (FFmpeg)", parallel="1")
    try:
        items = [
            make_video_item(0, 1, "http://127.0.0.1/t0", title="Ticked"),
            make_video_item(1, 2, "http://127.0.0.1/t1", title="Unticked"),
        ]
        app.fetched_entries = items
        app.populate_video_list(items)
        opts_orig = gui.DownloadOptions(quality="1080p (FFmpeg)")
        app.job_targets = {0: (str(dir_a), opts_orig), 1: (str(dir_a), opts_orig)}
        app.video_list_vars[1].set(False)

        # Idle: every control updates ONLY ticked unfinished key 0; unticked key 1 keeps its target
        app._on_quality_selected("480p")
        app._on_subtitles_selected("English")
        app.auto_subtitles_var.set(False)
        app._on_auto_subtitles_toggled()
        app.embed_subtitles_var.set(False)
        app._on_embed_subtitles_toggled()
        app.thumbnail_var.set(True)
        app._on_thumbnail_toggled()
        monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **kw: str(dir_b))
        app.browse_directory()

        assert app.job_targets[0] == (
            str(dir_b),
            gui.DownloadOptions(
                quality="480p (FFmpeg)",
                subtitles=True,
                auto_subtitles=False,
                embed_subtitles=False,
                sub_lang="English Only",
                thumbnails=True,
            ),
        )
        assert app.job_targets[1] == (str(dir_a), opts_orig)

        # Picking the already-shown value overrides differing ticked target, not unticked
        app.quality_var.set("720p (FFmpeg)")
        app.quality_display_var.set("720p")
        app.job_targets[0] = (str(dir_a), opts_orig)
        app._on_quality_selected("720p")
        assert app.job_targets[0][1].quality == "720p (FFmpeg)"
        assert app.job_targets[1] == (str(dir_a), opts_orig)

        # Pre-check running (is_downloading=True, workers_enabled=False) applies at once to ticked
        with app.dl_cond:
            app.is_downloading = True
            app.workers_enabled = False
            app.cancel_event.clear()
        app._on_quality_selected("480p")
        assert app.job_targets[0][1].quality == "480p (FFmpeg)"
        assert app.job_targets[1] == (str(dir_a), opts_orig)

        # Cancelling (is_downloading=True, workers_enabled=True, cancel_event set) applies at once
        with app.dl_cond:
            app.workers_enabled = True
            app.cancel_event.set()
        app._on_quality_selected("1080p")
        assert app.job_targets[0][1].quality == "1080p (FFmpeg)"
        assert app.job_targets[1] == (str(dir_a), opts_orig)
        with app.dl_cond:
            app.is_downloading = False
            app.workers_enabled = False
            app.cancel_event.clear()

        # Failed quality pre-check -> change quality -> restart uses new quality
        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
        checked = []
        app.check_quality_available = lambda opts, entries: checked.append(opts.quality) or (
            opts.quality != "1080p (FFmpeg)"
        )
        app.download_one = lambda key, it, sdir, opts: "ok"
        app.start_download()
        app.download_thread.join(timeout=5.0)
        assert checked == ["1080p (FFmpeg)"]
        app._on_quality_selected("720p")
        app.start_download()
        app.download_thread.join(timeout=5.0)
        assert checked == ["1080p (FFmpeg)", "720p (FFmpeg)"]

        # "Download again" drops old target and uses current controls
        app.job_targets[0] = (str(dir_a), opts_orig)
        app.save_dir = str(dir_b)
        app.quality_var.set("Audio Only (MP3)")
        with app.dl_cond:
            app.completed_keys = {0}
            app.redownload_keys = set()
        app.video_list_vars[0].set(True)
        monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **kw: True)
        seen_rd = []
        app.download_one = lambda key, it, sdir, opts: seen_rd.append((sdir, opts.quality)) or "ok"
        app.redownload_selected()
        app.download_thread.join(timeout=5.0)
        assert seen_rd == [(str(dir_b), "Audio Only (MP3)")]
    finally:
        app.destroy()


@pytest.mark.parametrize(
    ("mutator_name", "mutate"),
    [
        ("subdir_drive_colon", lambda it: it.__setitem__("subdir", "C:evil")),
        ("subdir_dotdot", lambda it: it.__setitem__("subdir", "..")),
        ("subdir_slash", lambda it: it.__setitem__("subdir", "a/b")),
        ("subdir_backslash", lambda it: it.__setitem__("subdir", "a\\b")),
        ("subdir_ads_stream", lambda it: it.__setitem__("subdir", "x:stream")),
        ("subdir_trailing_dot", lambda it: it.__setitem__("subdir", "folder.")),
        ("subdir_empty", lambda it: it.__setitem__("subdir", "")),
        ("index_bool_true", lambda it: it.__setitem__("index", True)),
        ("index_zero", lambda it: it.__setitem__("index", 0)),
        ("index_negative", lambda it: it.__setitem__("index", -1)),
        ("index_string", lambda it: it.__setitem__("index", "1")),
        ("playlist_unhashable_list", lambda it: it.__setitem__("playlist", ["bad"])),
        ("playlist_empty", lambda it: it.__setitem__("playlist", "")),
        ("url_int", lambda it: it["entry"].__setitem__("webpage_url", 123)),
        ("url_space", lambda it: it["entry"].__setitem__("webpage_url", "https://example.com/a b")),
        ("url_javascript", lambda it: it["entry"].__setitem__("webpage_url", "javascript:alert(1)")),
        ("url_file", lambda it: it["entry"].__setitem__("webpage_url", "file:///C:/Windows/win.ini")),
        ("url_invalid_ipv6_bracket", lambda it: it["entry"].__setitem__("webpage_url", "https://www.youtube.com]")),
        ("duration_nan", lambda it: it["entry"].__setitem__("duration", float("nan"))),
        ("duration_inf", lambda it: it["entry"].__setitem__("duration", float("inf"))),
        ("duration_zero", lambda it: it["entry"].__setitem__("duration", 0)),
        ("duration_negative", lambda it: it["entry"].__setitem__("duration", -5)),
        ("checked_not_bool", lambda it: it.__setitem__("checked", 1)),
        ("redownload_not_bool", lambda it: it.__setitem__("redownload", "false")),
        ("save_dir_relative", lambda it: it["target"].__setitem__("save_dir", "relative/folder")),
        ("unknown_quality", lambda it: it["target"]["options"].__setitem__("quality", "8K Ultra")),
        ("unhashable_quality", lambda it: it["target"]["options"].__setitem__("quality", ["720p"])),
        ("unknown_sub_lang", lambda it: it["target"]["options"].__setitem__("sub_lang", "Klingon")),
        ("source_url_unhashable", lambda it: it.__setitem__("source_url", ["http://127.0.0.1/p"])),
        ("title_int", lambda it: it["entry"].__setitem__("title", 42)),
    ],
)
def test_hostile_queue_json_drops_only_invalid_item(monkeypatch, tmp_path, mutator_name, mutate):
    good = _valid_saved_item(tmp_path, index=2, title="Survivor", url="http://127.0.0.1/survivor")
    good["subdir"] = ("A" * 100) + " (2)"  # > 100 chars with " (2)" must be accepted
    bad = _valid_saved_item(tmp_path, index=1, title="Hostile", url="http://127.0.0.1/hostile")
    mutate(bad)

    # allow_nan=True here only to write adversarial NaN/Infinity fixtures onto disk
    with open(gui.QUEUE_FILE, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "items": [bad, good], "pending_links": []}, f, allow_nan=True)

    app = _make_persistent_app(monkeypatch, save_dir=tmp_path)
    try:
        assert len(app.fetched_entries) == 1, f"{mutator_name} was not dropped"
        assert app.fetched_entries[0]["entry"]["title"] == "Survivor"
        assert app.fetched_entries[0]["subdir"] == ("A" * 100) + " (2)"
        assert any("Skipped 1 invalid item" in line for line in app.log_buffer)
    finally:
        app.destroy()


def test_order_completed_before_after_is_not_saved_and_close_mid_download_keeps_queue_without_false_log(
    monkeypatch, tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    dl_dir = tmp_path / "order"
    dl_dir.mkdir()

    # 1) Real download_worker + download_one with queued after() callbacks:
    #    finished video 0 is already absent from snapshot before any after() callback runs
    v1_started = threading.Event()
    release_v1 = threading.Event()
    media_server.add_html_video("/ord-v0", "Fast Zero", "/ord-v0.mp4")
    media_server.add_static("/ord-v0.mp4", payload, "video/mp4")
    media_server.add_html_video("/ord-v1", "Gated One", "/ord-v1.mp4")

    def serve_v1(req, _count):
        v1_started.set()
        release_v1.wait(timeout=10.0)
        req.send_response(200)
        req.send_header("Content-Type", "video/mp4")
        req.send_header("Content-Length", str(len(payload)))
        req.send_header("Connection", "close")
        req.end_headers()
        try:
            req.wfile.write(payload)
        except OSError:
            pass

    media_server.add_route("/ord-v1.mp4", serve_v1)

    app = _make_persistent_app(monkeypatch, save_dir=dl_dir, parallel="1")
    queued_callbacks = []
    try:
        items = [
            make_video_item(0, 1, media_server.url("/ord-v0"), title="Fast Zero"),
            make_video_item(1, 2, media_server.url("/ord-v1"), title="Gated One"),
        ]
        app.fetched_entries = items
        app.populate_video_list(items)
        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
        app.check_quality_available = lambda opts, entries: True
        app.after = lambda _delay, fn: queued_callbacks.append(fn)

        app.start_download()
        assert v1_started.wait(timeout=10.0)
        # No after() callback has run yet, so row_status[0] is still 'waiting',
        # yet completed_keys already marks video 0 done under dl_cond
        assert app.row_status[0] == "waiting"
        assert len(queued_callbacks) > 0
        snap = app._build_queue_snapshot()
        assert [it["index"] for it in snap["items"]] == [2]
    finally:
        release_v1.set()
        if app.download_thread is not None:
            app.download_thread.join(timeout=10.0)
        app.destroy()

    # 2) Close mid-download saves running item as unfinished and suppresses cut-off worker error logs
    app2 = _make_persistent_app(monkeypatch, save_dir=dl_dir, parallel="1")
    started = threading.Event()
    worker_done = threading.Event()
    item_run = make_video_item(0, 1, "http://127.0.0.1/run", title="Active Video")
    app2.fetched_entries = [item_run]
    app2.populate_video_list([item_run])
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app2.check_quality_available = lambda opts, entries: True

    def blocking_download(key, item, save_dir, options):
        started.set()
        app2.cancel_event.wait(timeout=5.0)
        app2.log_message("Error downloading Active Video: cut off by shutdown")
        worker_done.set()
        return "failed"

    app2.download_one = blocking_download
    app2.start_download()
    assert started.wait(timeout=5.0)

    app2.destroy()
    assert worker_done.wait(timeout=5.0)

    saved = JsonStateFile(gui.QUEUE_FILE).read()
    assert saved is not None
    assert [it["index"] for it in saved["items"]] == [1]
    log_text = open(gui.ACTIVITY_LOG_FILE, "r", encoding="utf-8").read()
    assert "cut off by shutdown" not in log_text


def test_second_window_unreadable_queue_and_unopenable_lock_leave_queue_unchanged(
    monkeypatch, tmp_path
):
    dl_dir = tmp_path / "sec"
    dl_dir.mkdir()
    seed = {"version": 1, "items": [_valid_saved_item(dl_dir)], "pending_links": []}
    JsonStateFile(gui.QUEUE_FILE).write(seed)
    original_bytes = open(gui.QUEUE_FILE, "rb").read()

    # 1) Second window while first holds lock leaves queue.json byte-for-byte unchanged
    app1 = _make_persistent_app(monkeypatch, save_dir=dl_dir)
    app2 = _make_persistent_app(monkeypatch, save_dir=dl_dir)
    try:
        assert len(app1.fetched_entries) == 1
        assert app2.fetched_entries == []
        assert app2._queue_writer is None
        assert "another window" in app2.status_label.cget("text").lower()
        assert any("another window" in line.lower() for line in app2.log_buffer)

        # User actions and close in second window must NOT overwrite queue.json
        app2.clear_list()
        app2.destroy()
        assert open(gui.QUEUE_FILE, "rb").read() == original_bytes
    finally:
        app2.destroy()
        app1.destroy()

    # 2) Unreadable locked queue.json: no restore, no save over it, status line points to Activity log
    monkeypatch.setattr(app_storage, "IO_RETRY_DELAY", 0.005)
    handle = _open_exclusive_windows(gui.QUEUE_FILE)
    try:
        app3 = _make_persistent_app(monkeypatch, save_dir=dl_dir)
        assert app3.fetched_entries == []
        assert app3._queue_writer is None
        assert "activity log" in app3.status_label.cget("text").lower()
        app3.clear_list()
        app3.destroy()
    finally:
        _close_handle_windows(handle)
    assert open(gui.QUEUE_FILE, "rb").read() == original_bytes
    assert not os.path.exists(f"{gui.QUEUE_FILE}.bad")

    # 3) Unopenable lock path: one log line, status line points to Activity log, saving disabled
    blocker = tmp_path / "lock_blocker"
    blocker.write_text("file", encoding="utf-8")
    monkeypatch.setattr(gui, "QUEUE_LOCK_FILE", str(blocker / "queue.lock"))
    app4 = _make_persistent_app(monkeypatch, save_dir=dl_dir)
    try:
        assert app4._queue_writer is None
        assert app4._queue_lock is None
        assert any("queue lock" in line.lower() for line in app4.log_buffer)
        assert "activity log" in app4.status_label.cget("text").lower()
        app4.clear_list()
    finally:
        app4.destroy()
    assert open(gui.QUEUE_FILE, "rb").read() == original_bytes


def test_corrupt_locked_queue_disables_saving_and_does_not_claim_moved(monkeypatch, tmp_path):
    monkeypatch.setattr(app_storage, "IO_RETRY_DELAY", 0.005)
    corrupt_bytes = b"{not json"
    with open(gui.QUEUE_FILE, "wb") as f:
        f.write(corrupt_bytes)

    holder_code = (
        "import sys\n"
        "with open(sys.argv[1], 'rb'):\n"
        "    print('READY', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code, gui.QUEUE_FILE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "READY"
        app = _make_persistent_app(monkeypatch, save_dir=tmp_path)
        try:
            assert app._queue_writer is None
            assert app.fetched_entries == []
            assert "activity log" in app.status_label.cget("text").lower()
            assert any("queue saving is disabled" in line for line in app.log_buffer)
            assert not any("moved to queue.json.bad" in line for line in app.log_buffer)
        finally:
            app.destroy()
    finally:
        proc.stdin.close()
        proc.wait(timeout=5.0)

    assert open(gui.QUEUE_FILE, "rb").read() == corrupt_bytes
    assert not os.path.exists(f"{gui.QUEUE_FILE}.bad")


def test_normalize_link_and_restore_reject_invalid_ipv6_bracket_url_without_raising(monkeypatch, tmp_path):
    assert gui.normalize_link("https://www.youtube.com]") is None
    assert gui.parse_links("[see https://www.youtube.com]") == []
    assert gui.parse_links("[see https://www.youtube.com] https://www.youtube.com/watch?v=ok1") == [
        "https://www.youtube.com/watch?v=ok1"
    ]

    bad_item = _valid_saved_item(tmp_path, index=1, title="Bad IPv6", url="https://www.youtube.com]")
    good_item = _valid_saved_item(tmp_path, index=2, title="Good", url="http://127.0.0.1/ok")
    JsonStateFile(gui.QUEUE_FILE).write(
        {"version": 1, "items": [bad_item, good_item], "pending_links": ["https://www.youtube.com]"]}
    )

    app = _make_persistent_app(monkeypatch, save_dir=tmp_path)
    try:
        assert [it["entry"]["title"] for it in app.fetched_entries] == ["Good"]
        assert app.url_entry.get() == ""
    finally:
        app.destroy()


def test_destroy_runs_cleanup_and_keeps_last_saved_file_when_snapshot_raises(monkeypatch, tmp_path):
    dl_dir = tmp_path / "destroy_err"
    dl_dir.mkdir()
    app = _make_persistent_app(monkeypatch, save_dir=dl_dir)

    item = make_video_item(0, 1, "http://127.0.0.1/v0", title="Keep Saved")
    app.fetched_entries = [item]
    app.populate_video_list([item])
    app.on_row_check_toggle()
    _flush_writer(app)
    saved_before = open(gui.QUEUE_FILE, "rb").read()

    class BrokenVar:
        def get(self):
            raise tk.TclError("widget destroyed")

    super_destroyed = []
    app.tk = object()
    monkeypatch.setattr(gui.ctk.CTk, "destroy", lambda self: super_destroyed.append(True))
    app.video_list_vars[0] = BrokenVar()

    with pytest.raises(tk.TclError):
        app.destroy()

    assert app.cancel_event.is_set() is True
    assert app._queue_writer._closed is True
    assert super_destroyed == [True]
    assert app._queue_lock is None
    probe_lock = InstanceLock(gui.QUEUE_LOCK_FILE)
    assert probe_lock.acquire() is True
    probe_lock.release()
    assert open(gui.QUEUE_FILE, "rb").read() == saved_before


def test_clear_list_empties_link_box_and_deletes_queue_while_loading_and_after_failed_load(
    monkeypatch, tmp_path
):
    dl_dir = tmp_path / "clr_box"
    dl_dir.mkdir()
    link = "https://www.youtube.com/watch?v=clearme1"

    app = _make_persistent_app(monkeypatch, save_dir=dl_dir)
    try:
        started = threading.Event()
        release = threading.Event()
        app.fetch_process = lambda *a, **kw: (started.set(), release.wait(timeout=5.0))
        app._set_entry_text(link)
        app.load_links([link])
        assert started.wait(timeout=5.0)
        _flush_writer(app)
        assert os.path.isfile(gui.QUEUE_FILE)

        # Case 1: Clear while loading empties box and deletes queue.json
        app.clear_list()
        release.set()
        _flush_writer(app)
        assert app.url_entry.get() == ""
        assert not os.path.exists(gui.QUEUE_FILE)

        # Case 2: Clear after a failed load (link sitting in url_entry) empties box and deletes queue.json
        app._on_fetch_complete(app._load_token, [], [link], [], append=False)
        _flush_writer(app)
        assert app.url_entry.get() == link
        assert os.path.isfile(gui.QUEUE_FILE)

        app.clear_list()
        _flush_writer(app)
        assert app.url_entry.get() == ""
        assert not os.path.exists(gui.QUEUE_FILE)
    finally:
        app.destroy()


def test_link_box_key_release_saves_typed_link_and_deletes_queue_when_emptied_while_open(
    monkeypatch, tmp_path
):
    link = "https://www.youtube.com/watch?v=typed99"
    app = _make_persistent_app(monkeypatch, save_dir=tmp_path)
    try:
        app._set_entry_text(link)
        app._on_entry_key_release()
        _flush_writer(app)
        assert JsonStateFile(gui.QUEUE_FILE).read()["pending_links"] == [link]

        # Emptying the box while the app stays open deletes queue.json immediately on KeyRelease
        app._set_entry_text("")
        app._on_entry_key_release()
        _flush_writer(app)
        assert not os.path.exists(gui.QUEUE_FILE)
    finally:
        app.destroy()


def test_restore_pending_links_focuses_link_box(monkeypatch, tmp_path):
    link = "https://www.youtube.com/watch?v=focus1"
    JsonStateFile(gui.QUEUE_FILE).write({"version": 1, "items": [], "pending_links": [link]})

    app = _make_persistent_app(monkeypatch, save_dir=tmp_path)
    try:
        assert app.url_entry.get() == link
        assert app.url_entry.focused is True
    finally:
        app.destroy()


def test_fresh_list_after_finished_session_without_clear_does_not_inherit_targets(
    monkeypatch, tmp_path
):
    dir_old = tmp_path / "dir_old"
    dir_new = tmp_path / "dir_new"
    dir_old.mkdir()
    dir_new.mkdir()

    app = _make_persistent_app(monkeypatch, save_dir=dir_old, quality="1080p (FFmpeg)", parallel="1")
    try:
        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
        app.check_quality_available = lambda opts, entries: True
        seen = []
        app.download_one = lambda key, it, sdir, opts: seen.append((sdir, opts.quality)) or "ok"

        first = make_video_item(0, 1, "http://127.0.0.1/first", title="First")
        app.fetched_entries = [first]
        app.populate_video_list([first])
        app.start_download()
        app.download_thread.join(timeout=5.0)
        assert app.list_finished is True
        assert app.job_targets[0] == (str(dir_old), gui.DownloadOptions(quality="1080p (FFmpeg)"))

        # Change controls and load a fresh list (append=False) WITHOUT calling clear_list()
        app._session_changed_fields["quality"] = "480p (FFmpeg)"
        app.save_dir = str(dir_new)
        app.quality_var.set("480p (FFmpeg)")
        fresh_item = make_video_item(0, 1, "http://127.0.0.1/fresh", title="Fresh")
        app._on_fetch_complete(app._load_token, [fresh_item], [], ["http://127.0.0.1/fresh"], append=False)
        assert app.job_targets == {}
        assert app._session_changed_fields == {}

        seen.clear()
        app.start_download()
        app.download_thread.join(timeout=5.0)
        assert seen == [(str(dir_new), "480p (FFmpeg)")]
    finally:
        app.destroy()


def test_skipped_unavailable_video_is_not_saved_and_all_done_or_skipped_deletes_queue(
    monkeypatch, tmp_path, media_server, sample_media, fast_retries
):
    payload = sample_media["mp4_audio_bytes"]
    dl_dir = tmp_path / "skip_q"
    dl_dir.mkdir()
    media_server.add_html_video("/sk-fail", "Will Fail", "/sk-fail.mp4")
    media_server.add_status_sequence("/sk-fail.mp4", [404])
    media_server.add_html_video("/sk-ok", "Will Succeed", "/sk-ok.mp4")
    media_server.add_static("/sk-ok.mp4", payload, "video/mp4")

    app = _make_persistent_app(monkeypatch, save_dir=dl_dir, parallel="1")
    try:
        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
        app.check_quality_available = lambda opts, entries: True
        orig_download_media = app._download_media

        def media_with_unavailable(key, item, video_dir, options):
            if "private" in item["entry"]["url"]:
                return "unavailable", "Private video"
            return orig_download_media(key, item, video_dir, options)

        app._download_media = media_with_unavailable

        # Part A: 1 skipped + 1 failed -> only failed is saved and restored
        items_a = [
            make_video_item(0, 1, "http://127.0.0.1/private-1", title="Private One"),
            make_video_item(1, 2, media_server.url("/sk-fail"), title="Will Fail"),
        ]
        app.fetched_entries = items_a
        app.populate_video_list(items_a)
        app.start_download()
        app.download_thread.join(timeout=10.0)
        _flush_writer(app)

        saved_a = JsonStateFile(gui.QUEUE_FILE).read()
        assert [it["entry"]["title"] for it in saved_a["items"]] == ["Will Fail"]
    finally:
        app.destroy()

    # Restoring brings back only the failed video, never the skipped one
    app_restored = _make_persistent_app(monkeypatch, save_dir=dl_dir, parallel="1")
    try:
        assert [it["entry"]["title"] for it in app_restored.fetched_entries] == ["Will Fail"]

        # Part B: 1 skipped + 1 done -> queue.json is deleted
        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
        app_restored.check_quality_available = lambda opts, entries: True
        orig_dm2 = app_restored._download_media

        def media_with_unavail2(key, item, video_dir, options):
            if "private" in item["entry"]["url"]:
                return "unavailable", "Private video"
            return orig_dm2(key, item, video_dir, options)

        app_restored._download_media = media_with_unavail2
        items_b = [
            make_video_item(0, 1, "http://127.0.0.1/private-2", title="Private Two"),
            make_video_item(1, 2, media_server.url("/sk-ok"), title="Will Succeed"),
        ]
        app_restored.fetched_entries = items_b
        app_restored.populate_video_list(items_b)
        app_restored.start_download()
        app_restored.download_thread.join(timeout=10.0)
        _flush_writer(app_restored)
        assert not os.path.exists(gui.QUEUE_FILE)
    finally:
        app_restored.destroy()


def test_scale_2000_videos_snapshot_under_half_second_and_debounced_writes(monkeypatch, tmp_path):
    dl_dir = tmp_path / "scale"
    dl_dir.mkdir()
    app = _make_persistent_app(monkeypatch, save_dir=dl_dir)
    try:
        items = [
            make_video_item(i, i + 1, f"http://127.0.0.1/v{i}", title=f"Video {i + 1}", duration=120)
            for i in range(2000)
        ]
        app.fetched_entries = items
        app.populate_video_list(items)

        t0 = time.perf_counter()
        snapshot = app._build_queue_snapshot()
        elapsed = time.perf_counter() - t0
        assert len(snapshot["items"]) == 2000
        assert elapsed < 0.5

        # Simulate Tk timer: after(0) runs immediately, after(250) queues without resetting timer
        debounce_callbacks = []
        write_calls = {"n": 0}
        orig_write = app._queue_writer._state_file.write

        def counting_write(state):
            write_calls["n"] += 1
            return orig_write(state)

        app._queue_writer._state_file.write = counting_write

        def fake_after(delay, fn):
            if delay == 0:
                fn()
                return None
            debounce_callbacks.append((delay, fn))
            return f"timer-{len(debounce_callbacks)}"

        app.after = fake_after

        for i in range(2000):
            with app.dl_cond:
                app.completed_keys.add(i)
            app.update_video_status(i, "done")
            if i in (500, 1000, 1500):
                # Fire the pending 250 ms timer periodically to prove it is never starved
                _, cb = debounce_callbacks.pop(0)
                cb()

        # Exactly one pending timer per burst; never reset on every status update
        assert len(debounce_callbacks) == 1
        assert debounce_callbacks[0][0] == gui.QUEUE_SAVE_DEBOUNCE_MS
        _, final_cb = debounce_callbacks.pop(0)
        final_cb()
        _flush_writer(app)

        assert write_calls["n"] <= 5
        assert not os.path.exists(gui.QUEUE_FILE)
    finally:
        app.destroy()
