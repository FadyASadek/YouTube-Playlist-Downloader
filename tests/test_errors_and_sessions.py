import errno
import io
import os
import sys
import threading
import pytest
import yt_dlp

import youtube_downloader_gui as gui
from conftest import FakeVar, FakeWidget, make_headless_app, make_video_item


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        # Every permanent phrase
        ("ERROR: [youtube] id1: Private video", True),
        ("[youtube] id1: Private video. Sign in if you've been granted access to this video", True),
        ("This video is private", True),
        ("Video unavailable. This video has been removed by the uploader", True),
        ("Video unavailable. This video has been removed for violating YouTube's Terms of Service", True),
        ("This video is no longer available because the YouTube account associated with this video has been terminated.", True),
        ("This video is no longer available due to a copyright claim by Example Corp.", True),
        # Bare "Video unavailable" and the YouTube rate-limit trap
        ("Video unavailable", False),
        ("Video unavailable. This content isn't available, try again later.", False),
        # Every transient exclusion (including when combined with a permanent phrase)
        ("This video has been removed; please try again later", False),
        ("The current session has been rate-limited by YouTube", False),
        ("Sign in to confirm you're not a bot", False),
        ("Please complete the captcha to continue", False),
        ("HTTP Error 403: Forbidden", False),
        ("HTTP Error 429: Too Many Requests", False),
        ("Read timed out", False),
        ("Requested format is not available", False),
        ("Premieres in 45 minutes", False),
        ("HTTP Error 500 while fetching private video", False),
        # Geo / age / members-only are never permanent
        ("The uploader has not made this video available in your country", False),
        ("Sign in to confirm your age. This video may be inappropriate for some users.", False),
        ("Join this channel to get access to members-only content", False),
        # Empty and None-like inputs
        ("", False),
        ("   \r\n  ", False),
        (None, False),
    ],
)
def test_permanent_error_classifier(message, expected):
    assert gui.is_permanent_error(message) is expected


def test_error_collector_cleans_ansi_blanks_prefix_preserves_order_and_handles_none_stderr(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buf)

    collector = gui.YtdlpErrorCollector()
    collector.debug("ignored debug")
    collector.info("ignored info")
    collector.warning("ignored warning")
    collector.error("\r")
    collector.error("\n")
    collector.error("   \r\n  ")
    collector.error("\x1b[0;31mERROR:\x1b[0m   ")
    collector.error("\r\x1b[0;31mERROR:\x1b[0m First real error\r\n")
    collector.error("ERROR: Second real error")
    collector.error(None)

    assert collector.errors == ["First real error", "Second real error"]
    assert buf.getvalue() == "First real error\nSecond real error\n"

    # When running under pythonw / frozen --noconsole, sys.stderr is None
    monkeypatch.setattr(sys, "stderr", None)
    collector.error("ERROR: Third error with no stderr")
    assert collector.errors == ["First real error", "Second real error", "Third error with no stderr"]


@pytest.mark.parametrize(
    ("errors", "expected_kind", "expected_msg"),
    [
        # Precedence: disk_full > unavailable > http_403 > failed; display FIRST substantive error
        (
            ["HTTP Error 403: Forbidden", "There is not enough space on the disk"],
            "disk_full",
            "HTTP Error 403: Forbidden",
        ),
        (
            ["Private video", "[Errno 28] No space left on device"],
            "disk_full",
            "Private video",
        ),
        (
            ["HTTP Error 403: Forbidden", "This video has been removed by the uploader"],
            "unavailable",
            "HTTP Error 403: Forbidden",
        ),
        (
            ["Some video error", "HTTP Error 403: Forbidden"],
            "http_403",
            "Some video error",
        ),
        (
            ["Read timed out", "Audio stream error"],
            "failed",
            "Read timed out",
        ),
        (
            [],
            "failed",
            "Video file was not created (download failed).",
        ),
    ],
)
def test_classify_download_errors_precedence_and_first_message(errors, expected_kind, expected_msg):
    kind, msg = gui.classify_download_errors(errors)
    assert kind == expected_kind
    assert msg == expected_msg


def test_get_ydl_opts_disables_color(tmp_path):
    app = make_headless_app(disable_proxy=False)
    opts = app.get_ydl_opts(gui.DownloadOptions(quality="720p (FFmpeg)"), str(tmp_path), 1)
    assert opts["color"] == "no_color"


def test_http_403_retries_with_fresh_ydl_and_succeeds_on_later_attempt(
    tmp_path, media_server, sample_media, fast_retries
):
    payload = sample_media["mp4_audio_bytes"]
    # Dynamic HTML page pointing to a new media path per fetch, proving a fresh YoutubeDL re-extracts
    page_calls = {"n": 0}

    def serve_page(req, count):
        page_calls["n"] = count
        html = f'<html><head><title>Fresh URL</title></head><body><video src="/media-403-{count}.mp4"></video></body></html>'.encode()
        req.send_response(200)
        req.send_header("Content-Type", "text/html; charset=utf-8")
        req.send_header("Content-Length", str(len(html)))
        req.send_header("Connection", "close")
        req.end_headers()
        req.wfile.write(html)

    media_server.add_route("/page-403-ok", serve_page)
    media_server.add_status_sequence("/media-403-1.mp4", [403])
    media_server.add_status_sequence("/media-403-2.mp4", [403])
    media_server.add_status_sequence("/media-403-3.mp4", [200], payload=payload)

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/page-403-ok"), title="Fresh URL")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "ok"
    assert page_calls["n"] == 3
    assert media_server.request_count("/media-403-1.mp4") == 1
    assert media_server.request_count("/media-403-2.mp4") == 1
    assert media_server.request_count("/media-403-3.mp4") == 1
    mp4s = [f for f in os.listdir(tmp_path) if f.endswith(".mp4")]
    assert len(mp4s) == 1
    assert (tmp_path / mp4s[0]).read_bytes() == payload


def test_persistent_http_403_stops_after_three_attempts_and_reports_real_error(
    tmp_path, media_server, fast_retries
):
    media_server.add_html_video("/page-403-always", "Forbidden Always", "/media-403-always.mp4")
    media_server.add_status_sequence("/media-403-always.mp4", [403])

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/page-403-always"), title="Forbidden Always")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "failed"
    assert media_server.request_count("/media-403-always.mp4") == 1 + gui.FORBIDDEN_EXTRA_RETRIES == 3
    assert any("HTTP Error 403" in line for line in app.logs)


def test_persistent_connection_drops_log_real_ytdlp_error_reason(
    tmp_path, media_server, sample_media, fast_retries
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/page-drop-err", "Drop Reason", "/media-drop-err.mp4")
    media_server.add_flaky_media("/media-drop-err.mp4", payload, drop_attempts=50, bytes_before_drop=256)

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/page-drop-err"), title="Drop Reason")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "failed"
    assert media_server.request_count("/media-drop-err.mp4") == 1 + gui.DOWNLOAD_RETRIES
    error_logs = [line for line in app.logs if line.startswith("Error downloading Drop Reason:")]
    assert len(error_logs) == 1
    assert "Video file was not created" not in error_logs[0]
    assert "Giving up after" in error_logs[0] or "IncompleteRead" in error_logs[0] or "bytes" in error_logs[0]


def test_http_404_is_not_retried_by_403_loop(tmp_path, media_server, fast_retries):
    media_server.add_html_video("/page-404", "Not Found", "/media-404.mp4")
    media_server.add_status_sequence("/media-404.mp4", [404])

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/page-404"), title="Not Found")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "failed"
    assert media_server.request_count("/media-404.mp4") == 1
    assert any("HTTP Error 404" in line for line in app.logs)


def test_http_403_on_sidecar_does_not_retry_when_video_succeeds(
    tmp_path, media_server, sample_media, fast_retries
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video(
        "/page-sub-403", "Good Video Bad Sub", "/media-good.mp4", subtitles=[("en", "/sub-403.vtt")]
    )
    media_server.add_static("/media-good.mp4", payload, "video/mp4")
    media_server.add_status_sequence("/sub-403.vtt", [403])

    app = make_headless_app(
        save_dir=tmp_path, quality="720p (FFmpeg)", subtitles=True, embed_subtitles=False, sub_lang="English Only"
    )
    item = make_video_item(0, 1, media_server.url("/page-sub-403"), title="Good Video Bad Sub")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "ok"
    assert media_server.request_count("/media-good.mp4") == 1


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"_type": "url", "url": "http://ex/watch?v=1", "webpage_url": "http://ex/pl"}, "http://ex/watch?v=1"),
        ({"_type": "url_transparent", "url": "http://ex/watch?v=2", "webpage_url": "http://ex/pl"}, "http://ex/watch?v=2"),
        ({"url": "http://ex/media-expiring.mp4", "webpage_url": "http://ex/page"}, "http://ex/page"),
        ({"_type": "video", "url": "http://ex/media.mp4", "webpage_url": "http://ex/page"}, "http://ex/page"),
        ({"url": "http://ex/only-url"}, "http://ex/only-url"),
        ({}, None),
        (None, None),
    ],
)
def test_get_entry_url_prefers_canonical_page_url(entry, expected):
    assert gui.get_entry_url(entry) == expected


def test_fetch_single_video_then_403_retry_reextracts_webpage_url(
    tmp_path, media_server, sample_media, fast_retries
):
    payload = sample_media["mp4_audio_bytes"]

    def serve_page(req, count):
        html = f'<html><head><title>Rotating</title></head><body><video src="/ephemeral-{count}.mp4"></video></body></html>'.encode()
        req.send_response(200)
        req.send_header("Content-Type", "text/html; charset=utf-8")
        req.send_header("Content-Length", str(len(html)))
        req.send_header("Connection", "close")
        req.end_headers()
        req.wfile.write(html)

    media_server.add_route("/single-video-page", serve_page)
    media_server.add_status_sequence("/ephemeral-1.mp4", [403])
    media_server.add_status_sequence("/ephemeral-2.mp4", [403])
    media_server.add_status_sequence("/ephemeral-3.mp4", [200], payload=payload)

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    app.populate_video_list = lambda items, append=False: None
    app.fetch_process([media_server.url("/single-video-page")])

    assert len(app.fetched_entries) == 1
    fetched_item = app.fetched_entries[0]
    assert fetched_item["entry"]["url"].endswith("/ephemeral-1.mp4")
    assert fetched_item["entry"]["webpage_url"] == media_server.url("/single-video-page")

    outcome = app.download_one(0, fetched_item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "ok"
    assert media_server.request_count("/single-video-page") == 3
    assert media_server.request_count("/ephemeral-2.mp4") == 1
    assert media_server.request_count("/ephemeral-3.mp4") == 1
    mp4s = [f for f in os.listdir(tmp_path) if f.endswith(".mp4")]
    assert len(mp4s) == 1
    assert (tmp_path / mp4s[0]).read_bytes() == payload


def test_http_403_collected_with_valid_output_succeeds_in_one_attempt(monkeypatch, tmp_path):
    attempts = {"n": 0}
    produced = tmp_path / "01 - Video.mkv"

    class OutputPlus403YDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def download(self, urls):
            attempts["n"] += 1
            produced.write_bytes(b"real-video-bytes")
            self.opts["logger"].error("ERROR: HTTP Error 403: Forbidden")
            for hook in self.opts["post_hooks"]:
                hook(str(produced))
            return 0

    monkeypatch.setattr(yt_dlp, "YoutubeDL", OutputPlus403YDL)
    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, "http://127.0.0.1/vid", title="Video")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "ok"
    assert attempts["n"] == 1
    assert produced.read_bytes() == b"real-video-bytes"


def test_http_403_then_404_fails_after_two_attempts_reporting_only_404(
    tmp_path, media_server, fast_retries
):
    def serve_page(req, count):
        html = f'<html><head><title>ShiftErr</title></head><body><video src="/shift-{count}.mp4"></video></body></html>'.encode()
        req.send_response(200)
        req.send_header("Content-Type", "text/html; charset=utf-8")
        req.send_header("Content-Length", str(len(html)))
        req.send_header("Connection", "close")
        req.end_headers()
        req.wfile.write(html)

    media_server.add_route("/page-403-404", serve_page)
    media_server.add_status_sequence("/shift-1.mp4", [403])
    media_server.add_status_sequence("/shift-2.mp4", [404])

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/page-403-404"), title="ShiftErr")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "failed"
    assert media_server.request_count("/page-403-404") == 2
    assert media_server.request_count("/shift-1.mp4") == 1
    assert media_server.request_count("/shift-2.mp4") == 1
    error_logs = [line for line in app.logs if line.startswith("Error downloading ShiftErr:")]
    assert len(error_logs) == 1
    assert "404" in error_logs[0]
    assert "403" not in error_logs[0]


def test_real_update_video_status_renders_skipped_row(monkeypatch, tmp_path):
    class PrivateYDL:
        def __init__(self, opts):
            self.logger = opts["logger"]

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def download(self, urls):
            self.logger.error("ERROR: [youtube] p1: Private video")
            return 1

    monkeypatch.setattr(yt_dlp, "YoutubeDL", PrivateYDL)
    app = make_headless_app(save_dir=tmp_path)
    # Use the real YouTubeDownloaderApp.update_video_status method rather than the harness recorder
    app.update_video_status = gui.YouTubeDownloaderApp.update_video_status.__get__(app, gui.YouTubeDownloaderApp)
    row_label = FakeWidget(text="01 - Private Clip   Waiting")
    row_var = FakeVar(True)
    app.video_list_labels = {0: row_label}
    app.video_list_titles = {0: "01 - Private Clip"}
    app.video_list_vars = {0: row_var}
    item = make_video_item(0, 1, "http://127.0.0.1/private", title="Private Clip")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "unavailable"
    assert row_label.config["text"] == "01 - Private Clip   Skipped"
    assert row_label.config["text_color"] == gui.VIDEO_STATUS_STYLES["skipped"][1]
    assert row_var.get() is False


@pytest.mark.parametrize(
    ("logged_error", "expected_outcome"),
    [
        ("ERROR: [Errno 28] No space left on device", "disk_full"),
        ("ERROR: There is not enough space on the disk", "disk_full"),
        ("ERROR: [youtube] xyz: Private video. Sign in if you've been granted access to this video", "unavailable"),
    ],
)
def test_download_one_maps_collected_ydl_errors_to_disk_full_and_unavailable(
    monkeypatch, tmp_path, logged_error, expected_outcome
):
    class FailingYDL:
        def __init__(self, opts):
            self.logger = opts["logger"]

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def download(self, urls):
            self.logger.error(logged_error)
            return 1

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FailingYDL)
    app = make_headless_app(save_dir=tmp_path)
    item = make_video_item(0, 1, "http://127.0.0.1/vid", title="Test Title")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == expected_outcome
    if expected_outcome == "unavailable":
        assert any(status == "skipped" for _, status, _ in app.status_updates)
        assert any("Skipped (unavailable)" in line for line in app.logs)
    else:
        assert any(status == "failed" for _, status, _ in app.status_updates)
        assert any("Error downloading Test Title:" in line for line in app.logs)


@pytest.mark.parametrize(
    ("outcomes", "expect_retry", "expected_dialog_kind", "forbid_all_ok_text"),
    [
        # All ok: says all downloads completed successfully, no retry prompt
        (["ok", "ok"], False, "showinfo", False),
        # Some ok + some skipped: no retry prompt, reports skipped
        (["ok", "unavailable"], False, "showinfo", True),
        # ALL skipped: must NOT say "All downloads completed successfully!"
        (["unavailable", "unavailable"], False, "showinfo", True),
        # Failed + skipped: retry prompt asks to retry ONLY the failed videos
        (["ok", "failed", "unavailable"], True, "askyesno", True),
        # Failed only: retry prompt asks to retry failed
        (["failed"], True, "askyesno", True),
    ],
)
def test_download_process_session_outcomes_never_delete_foreign_partials(
    monkeypatch,
    tmp_path,
    isolated_env,
    outcomes,
    expect_retry,
    expected_dialog_kind,
    forbid_all_ok_text,
):
    foreign_part = tmp_path / "browser-download.iso.part"
    foreign_bytes = b"foreign-partial-bytes"
    foreign_part.write_bytes(foreign_bytes)

    app = make_headless_app(save_dir=tmp_path, parallel="1")
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda q, entries: True

    items = [
        (idx, make_video_item(idx, idx + 1, f"http://127.0.0.1/v{idx}", title=f"Video {idx + 1}"))
        for idx in range(len(outcomes))
    ]
    outcome_by_key = dict(enumerate(outcomes))
    app.download_one = lambda key, item, save_dir, quality: outcome_by_key[key]

    retried_entries = []

    def capture_retry(specific_entries=None):
        retried_entries.append(specific_entries)

    if expect_retry:
        isolated_env.askyesno_return = True
        app.start_download = capture_retry

    with app.dl_cond:
        app.is_downloading = True
        app.enqueue_jobs_locked(items, str(tmp_path), app.snapshot_download_options())

    app.download_process(app.snapshot_download_options(), items)

    expected_ok_count = sum(1 for o in outcomes if o == "ok")
    assert app.done_count == expected_ok_count
    assert app.playlist_prog_bar.config["value"] == pytest.approx(1.0)
    expected_failed_keys = [k for k, o in outcome_by_key.items() if o == "failed"]
    expected_skipped_keys = [k for k, o in outcome_by_key.items() if o == "unavailable"]
    assert [k for k, _ in app.failed_videos] == expected_failed_keys
    assert [k for k, _ in app.skipped_videos] == expected_skipped_keys

    # Session completion never sweeps foreign .part files regardless of outcome mix
    assert foreign_part.read_bytes() == foreign_bytes

    # Verify dialogs and status label text
    matching_dialogs = [(title, msg) for kind, title, msg in isolated_env.calls if kind == expected_dialog_kind]
    assert len(matching_dialogs) == 1
    dialog_title, dialog_msg = matching_dialogs[0]
    if forbid_all_ok_text:
        assert not any("All downloads completed successfully!" in line for line in app.logs)
        assert app.video_info_label.config["text"] != "Completed!"
    else:
        assert any("All downloads completed successfully!" in line for line in app.logs)
        assert app.video_info_label.config["text"] == "Completed!"

    if expected_skipped_keys and not expected_failed_keys:
        assert "skipped" in app.video_info_label.config["text"].lower()
        assert "skipped" in dialog_msg.lower()
        if len(expected_skipped_keys) == len(outcomes):
            assert dialog_title == "No Videos Downloaded"

    if expect_retry:
        assert len(retried_entries) == 1
        assert [k for k, _ in retried_entries[0]] == expected_failed_keys
        assert f"{len(expected_failed_keys)} video(s) failed" in dialog_msg
    else:
        assert not any(kind == "askyesno" for kind, _, _ in isolated_env.calls)


def test_download_worker_disk_full_cancels_remaining_queue_and_alerts_user(tmp_path, isolated_env):
    app = make_headless_app(save_dir=tmp_path, parallel="1")
    item1 = make_video_item(0, 1, "http://127.0.0.1/v1", title="V1")
    item2 = make_video_item(1, 2, "http://127.0.0.1/v2", title="V2")

    called = []

    def stub_download_one(key, item, save_dir, quality):
        called.append(key)
        return "disk_full"

    app.download_one = stub_download_one

    with app.dl_cond:
        app.job_queue.append((0, item1, str(tmp_path), app.snapshot_download_options()))
        app.job_queue.append((1, item2, str(tmp_path), app.snapshot_download_options()))
        app.worker_count = 1

    app.download_worker()

    assert called == [0]
    assert app.cancel_event.is_set()
    assert len(app.job_queue) == 0
    assert app.failed_videos == []
    assert app.done_count == 0
    assert (1, "cancelled", None) in app.status_updates
    assert any(kind == "showerror" and title == "Disk Error" for kind, title, _ in isolated_env.calls)


def test_concurrent_disk_full_shows_single_dialog_disables_buttons_and_sets_disk_full_label(
    monkeypatch, tmp_path, isolated_env
):
    app = make_headless_app(save_dir=tmp_path, parallel="3")
    items = [
        (i, make_video_item(i, i + 1, f"http://127.0.0.1/v{i}", title=f"V{i}"))
        for i in range(4)
    ]
    app.fetched_entries = [it for _, it in items]
    app.cancel_btn.configure(state="normal")
    app.download_btn.configure(state="normal")
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda q, entries: True

    barrier = threading.Barrier(3, timeout=5.0)
    started = []
    started_lock = threading.Lock()

    def disk_full_download_one(key, item, save_dir, quality):
        with started_lock:
            started.append(key)
        barrier.wait()
        return "disk_full"

    app.download_one = disk_full_download_one

    dialog_button_states = []
    orig_showerror = gui.messagebox.showerror

    def capture_dialog_buttons(title=None, message=None, *args, **kwargs):
        dialog_button_states.append((app.cancel_btn.config["state"], app.download_btn.config["state"]))
        return orig_showerror(title, message, *args, **kwargs)

    monkeypatch.setattr(gui.messagebox, "showerror", capture_dialog_buttons)

    with app.dl_cond:
        app.is_downloading = True
        app.enqueue_jobs_locked(items, str(tmp_path), app.snapshot_download_options())

    app.download_process(app.snapshot_download_options(), items)

    disk_dialogs = [c for c in isolated_env.calls if c[0] == "showerror" and c[1] == "Disk Error"]
    assert len(disk_dialogs) == 1
    assert dialog_button_states == [("disabled", "disabled")]
    assert len(started) == 3
    assert len(app.job_queue) == 0
    assert app.cancel_event.is_set()
    assert "disk" in app.video_info_label.config["text"].lower()
    assert app.video_info_label.config["text"] != "Cancelled"
    assert app.download_btn.config["state"] == "normal"


def test_unusable_save_folder_fails_cleanly_through_start_download(
    monkeypatch, tmp_path, isolated_env
):
    blocker_file = tmp_path / "file_not_dir"
    blocker_file.write_text("not a directory", encoding="utf-8")

    app = make_headless_app(save_dir=blocker_file, parallel="1")
    item = make_video_item(0, 1, "http://127.0.0.1/v1", title="Blocked Dir")
    app.fetched_entries = [item]
    app.video_list_vars = {0: FakeVar(True)}
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda q, entries: True

    app.start_download()
    assert app.download_thread is not None
    app.download_thread.join(timeout=5.0)

    assert app.done_count == 0
    assert [k for k, _ in app.failed_videos] == [0]
    assert app.active_progress == {}
    assert any("Error downloading Blocked Dir:" in line for line in app.logs)
    assert not any("All downloads completed successfully!" in line for line in app.logs)
    assert any(kind == "askyesno" and title == "Retry Failed" for kind, title, _ in isolated_env.calls)


def test_makedirs_enospc_returns_disk_full_and_cleans_active_progress(monkeypatch, tmp_path):
    def fail_enospc(path, exist_ok=False):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(gui.os, "makedirs", fail_enospc)
    app = make_headless_app(save_dir=tmp_path, parallel="1")
    item = make_video_item(0, 1, "http://127.0.0.1/v1", title="No Space Dir")

    with app.dl_cond:
        app.is_downloading = True
        app.job_queue.append((0, item, str(tmp_path), app.snapshot_download_options()))
        app.worker_count = 1

    app.download_worker()

    assert app.active_progress == {}
    assert app.failed_videos == []
    assert app.done_count == 0
    assert app.cancel_event.is_set()
    assert app.disk_full_aborted is True


def test_consecutive_start_download_sessions_reset_failed_and_skipped_lists(
    monkeypatch, tmp_path, isolated_env
):
    app = make_headless_app(save_dir=tmp_path, parallel="1")
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda q, entries: True

    item_fail = make_video_item(0, 1, "http://127.0.0.1/v0", title="Fail Once")
    item_skip = make_video_item(1, 2, "http://127.0.0.1/v1", title="Skip Once")
    item_ok = make_video_item(2, 3, "http://127.0.0.1/v2", title="Succeed Next")
    app.fetched_entries = [item_fail, item_skip, item_ok]

    outcomes = {0: "failed", 1: "unavailable", 2: "ok"}
    app.download_one = lambda key, item, save_dir, quality: outcomes[key]

    # Session 1: 1 failed + 1 unavailable
    app.video_list_vars = {0: FakeVar(True), 1: FakeVar(True), 2: FakeVar(False)}
    app.start_download()
    app.download_thread.join(timeout=5.0)
    assert [k for k, _ in app.failed_videos] == [0]
    assert [k for k, _ in app.skipped_videos] == [1]

    # Session 2: 1 ok -> must start clean without carrying over Session 1's failed or skipped items
    app.logs.clear()
    app.video_list_vars = {0: FakeVar(False), 1: FakeVar(False), 2: FakeVar(True)}
    app.start_download()
    app.download_thread.join(timeout=5.0)

    assert app.failed_videos == []
    assert app.skipped_videos == []
    assert app.done_count == 1
    assert any("All downloads completed successfully!" in line for line in app.logs)


def test_download_options_are_frozen_and_isolated_per_queued_batch(monkeypatch, tmp_path):
    from dataclasses import FrozenInstanceError

    opts = gui.DownloadOptions(quality="1080p (FFmpeg)", subtitles=True, sub_lang="English Only", thumbnails=True)
    with pytest.raises(FrozenInstanceError):
        opts.quality = "480p (FFmpeg)"

    app = make_headless_app(
        save_dir=tmp_path,
        quality="1080p (FFmpeg)",
        subtitles=True,
        auto_subtitles=False,
        embed_subtitles=True,
        sub_lang="English Only",
        thumbnail=True,
        parallel="1",
    )
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda o, entries: True

    item0 = make_video_item(0, 1, "http://127.0.0.1/v0", title="First")
    item1 = make_video_item(1, 2, "http://127.0.0.1/v1", title="Second")
    item2 = make_video_item(2, 3, "http://127.0.0.1/v2", title="Third")
    app.fetched_entries = [item0, item1, item2]
    app.video_list_vars = {0: FakeVar(True), 1: FakeVar(True), 2: FakeVar(False)}

    first_started = threading.Event()
    release_first = threading.Event()
    received_options = {}

    def recording_download_one(key, item, save_dir, options):
        received_options[key] = options
        if key == 0:
            first_started.set()
            release_first.wait(timeout=5.0)
        return "ok"

    app.download_one = recording_download_one

    app.start_download()
    assert first_started.wait(timeout=5.0)

    # Mutate every Tk option while item 1 is still queued, then add item 2 as a second batch
    app.quality_var.set("Audio Only (MP3)")
    app.subtitles_var.set(False)
    app.auto_subtitles_var.set(True)
    app.embed_subtitles_var.set(False)
    app.sub_lang_var.set("Arabic Only")
    app.thumbnail_var.set(False)
    app.video_list_vars[2].set(True)
    app.start_download()

    release_first.set()
    app.download_thread.join(timeout=5.0)

    batch1 = gui.DownloadOptions(
        quality="1080p (FFmpeg)",
        subtitles=True,
        auto_subtitles=False,
        embed_subtitles=True,
        sub_lang="English Only",
        thumbnails=True,
    )
    batch2 = gui.DownloadOptions(
        quality="Audio Only (MP3)",
        subtitles=False,
        auto_subtitles=True,
        embed_subtitles=False,
        sub_lang="Arabic Only",
        thumbnails=False,
    )
    assert received_options[0] == batch1
    assert received_options[1] == batch1
    assert received_options[2] == batch2

    ydl_opts = app.get_ydl_opts(batch1, str(tmp_path), 1)
    assert ydl_opts["writesubtitles"] is True
    assert "writeautomaticsub" not in ydl_opts
    assert ydl_opts["subtitleslangs"] == ["en", "en.*"]
    assert ydl_opts["writethumbnail"] is True
    assert "height<=1080" in ydl_opts["format"]
