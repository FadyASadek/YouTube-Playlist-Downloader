import json
import os
import threading
import pytest

import youtube_downloader_gui as gui
from conftest import FakeVar, FakeWidget, make_headless_app, make_video_item


@pytest.mark.parametrize(
    ("status", "percent", "expected_text"),
    [
        ("waiting", None, "Waiting"),
        ("downloading", None, "Downloading"),
        ("downloading", 0.0, "0%"),
        ("downloading", 0.424, "42%"),
        ("downloading", 1.0, "100%"),
        ("downloading", -0.5, "0%"),
        ("downloading", 1.5, "100%"),
        ("processing", None, "Processing"),
        ("translating", None, "Translating"),
        ("embedding", None, "Embedding"),
        ("done", None, "Done"),
        ("failed", None, "Failed"),
        ("skipped", None, "Skipped"),
        ("cancelled", None, "Cancelled"),
    ],
)
def test_format_video_status_maps_named_status_and_clamps_percent(status, percent, expected_text):
    text, color = gui.format_video_status(status, percent)
    assert text == expected_text
    assert color == gui.VIDEO_STATUS_STYLES[status][1]


@pytest.mark.parametrize(
    ("done", "total", "failed", "skipped", "speed", "downloading", "expected"),
    [
        (0, 4, 0, 0, 0, False, "0 of 4 done"),
        (1, 4, 0, 0, 3 * 1024 * 1024, True, "1 of 4 done · 3.0 MB/s"),
        (1, 4, 0, 0, 512 * 1024, True, "1 of 4 done · 512.0 KB/s"),
        (1, 4, 0, 0, 800, True, "1 of 4 done · 800 B/s"),
        (1, 4, 0, 0, 3 * 1024 * 1024, False, "1 of 4 done"),
        (3, 4, 1, 0, 0, False, "3 of 4 done · 1 failed"),
        (2, 4, 0, 2, 0, False, "2 of 4 done · 2 skipped"),
        (2, 5, 1, 2, 2 * 1024 * 1024, True, "2 of 5 done · 1 failed · 2 skipped · 2.0 MB/s"),
    ],
)
def test_format_footer_stats(done, total, failed, skipped, speed, downloading, expected):
    assert gui.format_footer_stats(done, total, failed, skipped, speed, downloading) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, ""),
        (0.0, ""),
        (0.2, ""),
        (0.999, ""),
        (1, "0:01"),
        (1.9, "0:01"),
        (59, "0:59"),
        (59.6, "0:59"),
        (60, "1:00"),
        (65, "1:05"),
        (3599, "59:59"),
        (3599.9, "59:59"),
        (3600, "1:00:00"),
        (3661, "1:01:01"),
        (100 * 3600, "100:00:00"),
        (100 * 3600 + 5 * 60 + 9, "100:05:09"),
        (None, ""),
        (True, ""),
        (False, ""),
        ("12", ""),
        (float("nan"), ""),
        (float("inf"), ""),
        (float("-inf"), ""),
        (-1, ""),
        (-0.5, ""),
    ],
)
def test_format_duration_formats_whole_seconds_and_rejects_invalid_inputs(seconds, expected):
    assert gui.format_duration(seconds) == expected


def test_update_video_status_disables_done_unchecks_skipped_and_ignores_removed_rows(tmp_path):
    app = make_headless_app(save_dir=tmp_path)
    app.update_video_status = gui.YouTubeDownloaderApp.update_video_status.__get__(app, gui.YouTubeDownloaderApp)

    var_done, chk_done, lbl_done = FakeVar(True), FakeWidget(state="normal"), FakeWidget()
    var_skip, chk_skip, lbl_skip = FakeVar(True), FakeWidget(state="normal"), FakeWidget()
    app.video_list_titles = {0: "01 - First", 1: "02 - Second"}
    app.video_list_vars = {0: var_done, 1: var_skip}
    app.video_list_checks = {0: chk_done, 1: chk_skip}
    app.video_list_labels = {0: lbl_done, 1: lbl_skip}

    app.update_video_status(0, "done")
    app.update_video_status(1, "skipped")
    # Update for a row that no longer exists must be silently ignored
    app.update_video_status(999, "failed")

    assert var_done.get() is False
    assert chk_done.config["state"] == "normal"
    assert var_skip.get() is False
    assert chk_skip.config["state"] == "disabled"
    assert app.row_status[0] == "done"
    assert app.row_status[1] == "skipped"
    assert 999 not in app.row_status


@pytest.mark.parametrize(
    ("media_outcome", "expected_status", "key_set_attr"),
    [
        ("ok", "done", "completed_keys"),
        ("unavailable", "skipped", "skipped_keys"),
    ],
)
def test_download_one_records_finished_key_before_publishing_status(
    tmp_path, media_outcome, expected_status, key_set_attr
):
    app = make_headless_app(save_dir=tmp_path)
    out_file = tmp_path / "01 - Track.mp4"
    out_file.write_bytes(b"data")
    app._download_media = lambda key, item, video_dir, options: (
        media_outcome,
        str(out_file) if media_outcome == "ok" else "Private video",
    )

    observed = {}
    status_reached = threading.Event()
    allow_return = threading.Event()

    def intercept_status(key, status, percent=None):
        if status == expected_status:
            with app.dl_cond:
                observed["in_key_set"] = key in getattr(app, key_set_attr)
            status_reached.set()
            allow_return.wait(timeout=5.0)

    app.update_video_status = intercept_status
    item = make_video_item(0, 1, "http://127.0.0.1/0", title="Track")

    worker = threading.Thread(
        target=app.download_one,
        args=(0, item, str(tmp_path), app.snapshot_download_options()),
        daemon=True,
    )
    worker.start()
    assert status_reached.wait(timeout=5.0)
    allow_return.set()
    worker.join(timeout=5.0)

    assert observed == {"in_key_set": True}


def test_done_and_skipped_videos_are_never_redownloaded_on_retry_or_second_session(
    monkeypatch, tmp_path, media_server, sample_media, fast_retries
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/ok-vid", "Ok Vid", "/ok-vid.mp4")
    media_server.add_static("/ok-vid.mp4", payload, "video/mp4")

    media_server.add_html_video("/flaky-vid", "Fail Once", "/flaky-vid.mp4")
    media_server.add_status_sequence("/flaky-vid.mp4", [404, 200], payload=payload)

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)", parallel="1")
    app.update_video_status = gui.YouTubeDownloaderApp.update_video_status.__get__(app, gui.YouTubeDownloaderApp)
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda opts, entries: True

    item_ok = make_video_item(0, 1, media_server.url("/ok-vid"), title="Ok Vid")
    item_fail = make_video_item(1, 2, media_server.url("/flaky-vid"), title="Fail Once")
    item_skip = make_video_item(2, 3, "http://127.0.0.1/private", title="Private Vid")

    orig_download_one = app.download_one

    def download_with_private(key, item, save_dir, options):
        if key == 2:
            app.update_video_status(2, "skipped")
            return "unavailable"
        return orig_download_one(key, item, save_dir, options)

    app.download_one = download_with_private
    app.fetched_entries = [item_ok, item_fail, item_skip]
    for it in app.fetched_entries:
        k = it["key"]
        app.video_list_titles[k] = f"{it['index']:02d} - {it['entry']['title']}"
        app.video_list_vars[k] = FakeVar(True)
        app.video_list_checks[k] = FakeWidget(state="normal")
        app.video_list_labels[k] = FakeWidget()

    # Session 1: item 0 succeeds, item 1 fails (404), item 2 is skipped
    app.start_download()
    app.download_thread.join(timeout=10.0)
    assert app.done_count == 1
    assert media_server.request_count("/ok-vid.mp4") == 1
    assert media_server.request_count("/flaky-vid.mp4") == 1
    assert app.video_list_vars[0].get() is False
    assert app.video_list_checks[0].config["state"] == "normal"
    assert app.video_list_vars[2].get() is False

    # Select all via header checkbox must NOT re-check done or skipped rows
    app.select_all_var.set(True)
    app.toggle_select_all()
    assert app.video_list_vars[0].get() is False
    assert app.video_list_vars[1].get() is True
    assert app.video_list_vars[2].get() is False

    # Even if someone forces item 0 & 2 vars True, second session downloads ONLY item 1
    app.video_list_vars[0].set(True)
    app.video_list_vars[2].set(True)
    app.start_download()
    app.download_thread.join(timeout=10.0)
    assert media_server.request_count("/ok-vid.mp4") == 1
    assert media_server.request_count("/flaky-vid.mp4") == 2
    assert app.done_count == 1
    assert app.failed_videos == []


@pytest.mark.parametrize(
    ("raw_quality", "expected_internal", "expected_label"),
    [
        ("1080p (FFmpeg)", "1080p (FFmpeg)", "1080p"),
        ("720p (FFmpeg)", "720p (FFmpeg)", "720p"),
        ("480p (FFmpeg)", "480p (FFmpeg)", "480p"),
        ("Audio Only (MP3)", "Audio Only (MP3)", "Audio (MP3)"),
        ("1080p (Requires FFmpeg)", "1080p (FFmpeg)", "1080p"),
        ("1080p", "1080p (FFmpeg)", "1080p"),
        ("720p", "720p (FFmpeg)", "720p"),
        ("480p", "480p (FFmpeg)", "480p"),
        ("Audio (MP3)", "Audio Only (MP3)", "Audio (MP3)"),
        ("4K Ultra", "720p (FFmpeg)", "720p"),
        ("", "720p (FFmpeg)", "720p"),
        (None, "720p (FFmpeg)", "720p"),
        (1080, "720p (FFmpeg)", "720p"),
    ],
)
def test_quality_label_mapping_both_ways_with_legacy_and_unknown_values(
    raw_quality, expected_internal, expected_label
):
    assert gui.normalize_quality(raw_quality) == expected_internal
    assert gui.quality_to_label(raw_quality) == expected_label
    assert gui.label_to_quality(expected_label) == expected_internal
    assert gui.label_to_quality("Unknown Label") == gui.DEFAULT_QUALITY
    assert gui.label_to_quality(None) == gui.DEFAULT_QUALITY


@pytest.mark.parametrize(
    ("enabled", "sub_lang", "expected_label"),
    [
        (False, "Arabic + English", "Off"),
        (False, "English Only", "Off"),
        (True, "Arabic Only", "Arabic"),
        (True, "English Only", "English"),
        (True, "Arabic + English", "Arabic + English"),
        (True, "All Languages", "All languages"),
        (True, "All languages", "All languages"),
        (True, "Klingon", "Arabic + English"),
        (True, None, "Arabic + English"),
    ],
)
def test_subtitle_label_mapping_both_ways_with_unknown_values(enabled, sub_lang, expected_label):
    assert gui.subtitles_to_label(enabled, sub_lang) == expected_label
    mapped_enabled, mapped_lang = gui.label_to_subtitles(expected_label, current_sub_lang="English Only")
    assert mapped_enabled is enabled
    if enabled:
        assert mapped_lang == gui.normalize_sub_lang(sub_lang)
    else:
        assert mapped_lang == "English Only"
    assert gui.label_to_subtitles("Unknown Option", current_sub_lang="Arabic Only") == (False, "Arabic Only")


@pytest.mark.parametrize(
    ("stored_payload", "expected_quality", "expected_subtitles", "expected_sub_lang", "expected_parallel"),
    [
        # Legacy schema with old quality names
        (
            {
                "quality": "1080p (Requires FFmpeg)",
                "subtitles": True,
                "auto_subtitles": False,
                "embed_subtitles": False,
                "sub_lang": "Arabic Only",
                "thumbnails": True,
                "parallel_downloads": "5",
            },
            "1080p (FFmpeg)",
            True,
            "Arabic Only",
            "5",
        ),
        # Older short quality label
        (
            {"quality": "480p", "subtitles": False, "sub_lang": "English Only", "parallel_downloads": "2"},
            "480p (FFmpeg)",
            False,
            "English Only",
            "2",
        ),
        # Unknown/invalid types fall back cleanly to defaults
        (
            {
                "quality": "8K",
                "subtitles": "yes",
                "auto_subtitles": 123,
                "embed_subtitles": None,
                "sub_lang": "Mars",
                "thumbnails": "nope",
                "parallel_downloads": "99",
            },
            "720p (FFmpeg)",
            False,
            "Arabic + English",
            "3",
        ),
    ],
)
def test_settings_load_and_round_trip_preserves_schema(
    tmp_path, stored_payload, expected_quality, expected_subtitles, expected_sub_lang, expected_parallel
):
    existing_dir = tmp_path / "videos"
    existing_dir.mkdir()
    payload = dict(stored_payload)
    payload["save_dir"] = str(existing_dir)
    with open(gui.SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f)

    app = make_headless_app()
    app.load_settings()

    assert app.save_dir == str(existing_dir)
    assert app.quality_var.get() == expected_quality
    assert app.subtitles_var.get() is expected_subtitles
    assert app.sub_lang_var.get() == expected_sub_lang
    assert app.parallel_var.get() == expected_parallel

    app.save_settings()
    with open(gui.SETTINGS_FILE, "r", encoding="utf-8") as f:
        saved = json.load(f)
    assert set(saved.keys()) == {
        "save_dir",
        "quality",
        "subtitles",
        "auto_subtitles",
        "embed_subtitles",
        "sub_lang",
        "thumbnails",
        "parallel_downloads",
    }
    assert saved["save_dir"] == str(existing_dir)
    assert saved["quality"] == expected_quality
    assert saved["sub_lang"] == expected_sub_lang
    assert saved["parallel_downloads"] == expected_parallel
    # Atomic save must not leave temp files behind
    settings_dir = os.path.dirname(gui.SETTINGS_FILE)
    assert [n for n in os.listdir(settings_dir) if n.endswith(".tmp")] == []


def test_settings_missing_drive_uses_downloads_in_memory_but_keeps_stored_path_on_disk(
    monkeypatch, tmp_path
):
    missing_dir = str(tmp_path / "unplugged_drive" / "Videos")
    with open(gui.SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump({"save_dir": missing_dir, "quality": "720p (FFmpeg)"}, f)

    app = make_headless_app()
    app.load_settings()

    assert app.save_dir == gui.default_downloads_dir()
    # Saving another setting keeps the unplugged drive path stored in settings.json
    app.thumbnail_var.set(True)
    app.save_settings()
    with open(gui.SETTINGS_FILE, "r", encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["save_dir"] == missing_dir
    assert saved["thumbnails"] is True

    # Choosing a new folder updates both memory and settings.json
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **kwargs: str(chosen))
    app.browse_directory()
    assert app.save_dir == str(chosen)
    with open(gui.SETTINGS_FILE, "r", encoding="utf-8") as f:
        saved_after = json.load(f)
    assert saved_after["save_dir"] == str(chosen)


@pytest.mark.parametrize("bad_content", ["{not valid json", "[]", '"just a string"'])
def test_corrupt_settings_file_falls_back_to_defaults(bad_content):
    with open(gui.SETTINGS_FILE, "w", encoding="utf-8") as f:
        f.write(bad_content)

    app = make_headless_app()
    app.load_settings()

    assert app.save_dir == gui.default_downloads_dir()
    assert app.quality_var.get() == gui.DEFAULT_QUALITY
    assert app.subtitles_var.get() is False
    assert app.sub_lang_var.get() == gui.DEFAULT_SUB_LANG
    assert app.parallel_var.get() == gui.DEFAULT_PARALLEL


def test_log_buffer_bounds_to_1000_lines_without_settings_window():
    app = make_headless_app()
    app.log_message = gui.YouTubeDownloaderApp.log_message.__get__(app, gui.YouTubeDownloaderApp)

    for i in range(1150):
        app.log_message(f"line-{i}")

    assert len(app.log_buffer) == gui.LOG_MAX_LINES == 1000
    assert app.log_buffer[0] == "line-150"
    assert app.log_buffer[-1] == "line-1149"


def test_log_message_writes_file_before_after_keeps_buffer_untimestamped_and_stops_on_closing(tmp_path):
    from app_storage import ActivityLogFile

    log_path = tmp_path / "logs" / "activity.log"
    app = make_headless_app()
    app._activity_log = ActivityLogFile(log_path)
    app.log_message = gui.YouTubeDownloaderApp.log_message.__get__(app, gui.YouTubeDownloaderApp)

    deferred = []
    app.after = lambda _delay, fn: deferred.append(fn)

    app.log_message("written synchronously")

    # File write happens in the calling thread before after() callbacks run
    assert log_path.is_file()
    disk_lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(disk_lines) == 1
    assert disk_lines[0].endswith("  written synchronously")
    assert list(app.log_buffer) == []

    for fn in deferred:
        fn()
    assert list(app.log_buffer) == ["written synchronously"]

    # Once closing, log_message returns at once without touching disk or scheduling after()
    deferred.clear()
    app._closing = True
    app.log_message("Error downloading cut-off worker")
    assert deferred == []
    assert len(log_path.read_text(encoding="utf-8").splitlines()) == 1
    assert list(app.log_buffer) == ["written synchronously"]


def test_startup_log_loads_last_200_lines_before_app_started(tmp_path):
    from app_storage import ActivityLogFile

    log_path = tmp_path / "logs" / "activity.log"
    log_path.parent.mkdir(parents=True)
    prior_lines = [f"2026-01-01 00:00:00  old-{i}" for i in range(250)]
    log_path.write_text("\n".join(prior_lines) + "\n", encoding="utf-8")

    app = make_headless_app()
    app._activity_log = ActivityLogFile(log_path)
    app.log_message = gui.YouTubeDownloaderApp.log_message.__get__(app, gui.YouTubeDownloaderApp)

    app._load_startup_log()

    buf = list(app.log_buffer)
    assert len(buf) == 201
    assert buf[0] == "2026-01-01 00:00:00  old-50"
    assert buf[-2] == "2026-01-01 00:00:00  old-249"
    assert buf[-1] == "--- App started ---"
    assert log_path.read_text(encoding="utf-8").splitlines()[-1].endswith("  --- App started ---")


@pytest.mark.parametrize(
    (
        "loading",
        "downloading",
        "cancelling",
        "selected",
        "unqueued",
        "main_text",
        "main_enabled",
        "main_action",
        "main_danger",
        "show_add",
        "add_text",
    ),
    [
        # Priority 1: cancelling beats downloading, loading, and selection counts
        (False, True, True, 3, 2, "Cancelling...", False, "none", False, False, ""),
        (True, True, True, 0, 0, "Cancelling...", False, "none", False, False, ""),
        # Priority 2: downloading beats loading (loading never hides Cancel)
        (False, True, False, 3, 0, "Cancel", True, "cancel", True, False, ""),
        (True, True, False, 3, 0, "Cancel", True, "cancel", True, False, ""),
        (False, True, False, 3, 1, "Cancel", True, "cancel", True, True, "Add 1 video"),
        (True, True, False, 5, 3, "Cancel", True, "cancel", True, True, "Add 3 videos"),
        # Priority 3: loading beats idle
        (True, False, False, 0, 0, "Loading...", False, "none", False, False, ""),
        (True, False, False, 4, 4, "Loading...", False, "none", False, False, ""),
        # Priority 4: idle
        (False, False, False, 0, 0, "Download", False, "download", False, False, ""),
        (False, False, False, 1, 1, "Download 1 video", True, "download", False, False, ""),
        (False, False, False, 5, 5, "Download 5 videos", True, "download", False, False, ""),
    ],
)
def test_compute_action_buttons_full_priority_table(
    loading,
    downloading,
    cancelling,
    selected,
    unqueued,
    main_text,
    main_enabled,
    main_action,
    main_danger,
    show_add,
    add_text,
):
    state = gui.compute_action_buttons(loading, downloading, cancelling, selected, unqueued)
    assert state == gui.ActionButtonState(
        main_text=main_text,
        main_enabled=main_enabled,
        main_action=main_action,
        main_danger=main_danger,
        show_add=show_add,
        add_text=add_text,
    )


@pytest.mark.parametrize(
    ("raw_text", "expected"),
    [
        ("https://www.youtube.com/watch?v=abc", ["https://www.youtube.com/watch?v=abc"]),
        ("http://127.0.0.1:8080/page", ["http://127.0.0.1:8080/page"]),
        ("youtube.com/watch?v=abc", ["https://youtube.com/watch?v=abc"]),
        ("www.youtube.com/playlist?list=PL1", ["https://www.youtube.com/playlist?list=PL1"]),
        ("youtu.be/xyz123", ["https://youtu.be/xyz123"]),
        ("m.youtube.com/watch?v=m1", ["https://m.youtube.com/watch?v=m1"]),
        (
            "youtube.com/watch?v=1\nhttps://youtu.be/2  https://youtube.com/watch?v=1",
            ["https://youtube.com/watch?v=1", "https://youtu.be/2"],
        ),
        (
            "https://example.com/a https://example.com/b\r\nhttps://example.com/a",
            ["https://example.com/a", "https://example.com/b"],
        ),
        ("just some plain text", []),
        ("youtube.com", []),
        ("01 - My Video.mp4", []),
        ("http://", []),
        ("ftp://example.com/video", []),
        ("", []),
        (None, []),
    ],
)
def test_parse_links_handles_schemes_separators_duplicates_and_non_links(raw_text, expected):
    assert gui.parse_links(raw_text) == expected


def test_shorten_path_and_truncate_text_to_width():
    short = r"C:\Users\Me\Downloads"
    assert gui.shorten_path(short, max_len=52) == short

    long_path = r"C:\Users\VeryLongUserName\Documents\Playlists\Archive\Course2026\Downloads"
    shortened = gui.shorten_path(long_path, max_len=40)
    assert len(shortened) <= 40
    assert shortened == r"C:\Users\...\Course2026\Downloads"

    huge_segment = r"C:\VeryLongSingleFolderNameThatExceedsTheMaxLength\AnotherHugeFolder"
    fallback = gui.shorten_path(huge_segment, max_len=36)
    assert len(fallback) <= 36
    assert "..." in fallback

    # Pixel-width truncation with 10px per character
    measure = lambda s: len(s) * 10
    assert gui.truncate_text_to_width("Short", measure, 100) == "Short"
    truncated = gui.truncate_text_to_width("A very long video title that overflows", measure, 120)
    assert measure(truncated) <= 120
    assert truncated.endswith("...")
    assert not truncated.endswith("\u200f")

    arabic_truncated = gui.truncate_text_to_width(
        "02 - شرح تصميم الأنظمة الموزعة وقواعد البيانات", measure, 160
    )
    assert arabic_truncated.endswith("...\u200f")


def test_aborted_prechecks_keep_list_unfinished_and_clear_loading_status(monkeypatch, tmp_path):
    app = make_headless_app(save_dir=tmp_path, quality="1080p (FFmpeg)")
    item = make_video_item(0, 1, "http://127.0.0.1/v", title="Low Res")
    app.fetched_entries = [item]
    app.video_list_vars[0] = FakeVar(True)

    # 1) Missing FFmpeg leaves list_finished False and sets clear status text
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: False)
    app.start_download()
    app.download_thread.join(timeout=5.0)
    assert app.list_finished is False
    assert app.status_label.cget("text") == "Stopped: FFmpeg is missing"

    # 2) Quality check failure leaves list_finished False and updates status text
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)

    class LowResYDL:
        def __init__(self, opts):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=False):
            return {"formats": [{"height": 480}]}

    monkeypatch.setattr(gui.yt_dlp, "YoutubeDL", LowResYDL)
    app.start_download()
    app.download_thread.join(timeout=5.0)
    assert app.list_finished is False
    assert app.status_label.cget("text") == "Selected quality not available"


@pytest.mark.parametrize(
    ("list_finished", "row_status", "ticked", "expected_append"),
    [
        # Waiting + ticked row from during/after session must NOT be dropped
        (True, "waiting", True, True),
        # Unticked waiting row keeps fresh-list behavior
        (True, "waiting", False, False),
        # Done / skipped / failed / cancelled rows keep fresh-list behavior after a finished session
        (True, "done", False, False),
        (True, "skipped", False, False),
        (True, "failed", True, False),
        (True, "cancelled", True, False),
        # Unfinished (e.g. cancelled) session always appends
        (False, "cancelled", True, True),
    ],
)
def test_load_links_preserves_ticked_waiting_rows_and_replaces_finished_or_unticked_rows(
    monkeypatch, tmp_path, list_finished, row_status, ticked, expected_append
):
    app = make_headless_app(save_dir=tmp_path)
    app.list_finished = list_finished
    item0 = make_video_item(0, 1, "http://127.0.0.1/old", title="Old")
    app.fetched_entries = [item0]
    app.loaded_urls = {"http://127.0.0.1/old"}
    app.row_status = {0: row_status}
    app.video_list_vars = {0: FakeVar(ticked)}
    if row_status == "done":
        app.completed_keys = {0}
    elif row_status == "skipped":
        app.skipped_keys = {0}

    captured = {}

    def fake_fetch(urls, append=False, token=None, existing_entries=None):
        captured["append"] = append
        captured["urls"] = urls

    app.fetch_process = fake_fetch

    class SyncThread:
        def __init__(self, target, args=(), daemon=True):
            self._target = target
            self._args = args

        def start(self):
            self._target(*self._args)

    monkeypatch.setattr(gui.threading, "Thread", SyncThread)
    app.load_links(["http://127.0.0.1/next"])

    assert captured["append"] is expected_append
    assert captured["urls"] == ["http://127.0.0.1/next"]


def test_refresh_progress_rechecks_cancel_state_on_main_thread(tmp_path):
    app = make_headless_app(save_dir=tmp_path)
    pending = []
    app.after = lambda _delay, fn: pending.append(fn)

    with app.dl_cond:
        app.is_downloading = True
        app.total_selected = 2
        app.active_progress = {0: 0.4}
        app.active_speed = {0: 2 * 1024 * 1024}

    # Scheduled while still downloading
    app.refresh_progress()
    # User cancels before the queued main-thread callback executes
    app.cancel_download()
    assert app.status_label.cget("text") == "Cancelling..."

    for fn in list(pending):
        fn()
    assert app.status_label.cget("text") == "Cancelling..."
    assert "MB/s" not in app.stats_label.cget("text")


@pytest.mark.parametrize(
    ("work_area", "scaling", "expected_w", "expected_h"),
    [
        ((0, 0, 1920, 1040), 1.0, 780, 680),
        ((0, 0, 1680, 1050), 1.5, 780, 652),
        ((0, 0, 1920, 1040), 1.5, 780, 645),
        ((0, 0, 1024, 900), 1.5, 666, 552),
        # Tiny display must never shrink below minimum size (640x520)
        ((0, 0, 800, 600), 1.5, 640, 520),
        # Secondary monitor with non-zero work-area origin
        ((1920, 40, 1680, 1010), 1.5, 780, 625),
    ],
)
def test_compute_initial_geometry_boundaries(work_area, scaling, expected_w, expected_h):
    left, top, work_w, work_h = work_area
    width, height, x, y = gui.compute_initial_geometry(work_area, scaling=scaling)

    assert width == expected_w
    assert height == expected_h
    assert width >= gui.WINDOW_MIN_WIDTH
    assert height >= gui.WINDOW_MIN_HEIGHT
    assert x >= left
    assert y >= top
    frame_h = int(round(gui.WINDOW_CHROME_HEIGHT * scaling))
    if work_h >= int(round(gui.WINDOW_MIN_HEIGHT * scaling)) + frame_h:
        assert y + int(round(height * scaling)) + frame_h <= top + work_h


def test_status_switches_to_downloading_when_workers_start_without_overwriting_cancelling(
    monkeypatch, tmp_path
):
    app = make_headless_app(save_dir=tmp_path)
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)

    worker_entered = threading.Event()
    downloading_shown = threading.Event()
    release_worker = threading.Event()

    def fake_quality(opts, entries):
        app.status_label.configure(text="Checking available quality...")
        return True

    def blocking_download_one(key, item, save_dir, options):
        worker_entered.set()
        release_worker.wait(timeout=5.0)
        return "ok"

    orig_refresh = app.refresh_progress

    def tracking_refresh():
        orig_refresh()
        if app.status_label.cget("text") == "Downloading...":
            downloading_shown.set()

    app.check_quality_available = fake_quality
    app.download_one = blocking_download_one
    app.refresh_progress = tracking_refresh
    item = make_video_item(0, 1, "http://127.0.0.1/slow", title="Slow Start")
    app.fetched_entries = [item]
    app.video_list_vars = {0: FakeVar(True)}

    app.start_download()
    assert worker_entered.wait(timeout=5.0)
    assert downloading_shown.wait(timeout=5.0)
    assert app.status_label.cget("text") == "Downloading..."

    # Cancelling must not be overwritten if another refresh_progress arrives
    app.cancel_download()
    app.refresh_progress()
    assert app.status_label.cget("text") == "Cancelling..."

    release_worker.set()
    app.download_thread.join(timeout=5.0)


@pytest.mark.parametrize(
    ("media_outcome", "expected_status"),
    [("ok", "done"), ("unavailable", "skipped")],
)
def test_all_checkbox_stays_checked_when_done_or_skipped_races_worker(
    tmp_path, media_outcome, expected_status
):
    app = make_headless_app(save_dir=tmp_path)
    real_update = gui.YouTubeDownloaderApp.update_video_status.__get__(app, gui.YouTubeDownloaderApp)
    out_file = tmp_path / "01 - First.mp4"
    out_file.write_bytes(b"data")
    app._download_media = lambda key, item, video_dir, options: (
        media_outcome,
        str(out_file) if media_outcome == "ok" else "Private video",
    )

    race_checked = threading.Event()
    allow_worker_continue = threading.Event()
    select_all_during_race = []

    def intercept_update(key, status, percent=None):
        real_update(key, status, percent)
        if status == expected_status:
            # Fires while download_worker is still blocked inside download_one
            select_all_during_race.append(app.select_all_var.get())
            race_checked.set()
            allow_worker_continue.wait(timeout=5.0)

    app.update_video_status = intercept_update
    item0 = make_video_item(0, 1, "http://127.0.0.1/0", title="First")
    item1 = make_video_item(1, 2, "http://127.0.0.1/1", title="Second")
    app.fetched_entries = [item0, item1]
    app.video_list_titles = {0: "01 - First", 1: "02 - Second"}
    app.video_list_vars = {0: FakeVar(True), 1: FakeVar(True)}
    app.video_list_checks = {0: FakeWidget(state="normal"), 1: FakeWidget(state="normal")}
    app.video_list_status_labels = {0: FakeWidget(), 1: FakeWidget()}
    app.update_action_buttons()
    assert app.select_all_var.get() is True

    t = threading.Thread(
        target=app.download_one,
        args=(0, item0, str(tmp_path), app.snapshot_download_options()),
        daemon=True,
    )
    t.start()
    assert race_checked.wait(timeout=5.0)
    allow_worker_continue.set()
    t.join(timeout=5.0)

    assert select_all_during_race == [True]


def test_buttons_not_cancel_when_session_dialogs_open(monkeypatch, tmp_path):
    app = make_headless_app(save_dir=tmp_path, quality="1080p (FFmpeg)")
    snapshots = []

    def record_dialog(title=None, message=None, *args, **kwargs):
        snapshots.append((title, app.is_downloading, app.main_action_btn.cget("text")))
        return False

    monkeypatch.setattr(gui.messagebox, "showerror", record_dialog)
    monkeypatch.setattr(gui.messagebox, "showwarning", record_dialog)
    monkeypatch.setattr(gui.messagebox, "askyesno", record_dialog)

    item = make_video_item(0, 1, "http://127.0.0.1/v", title="Dialog Target")
    app.fetched_entries = [item]
    app.video_list_vars = {0: FakeVar(True)}

    # 1. FFmpeg Missing
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: False)
    app.start_download()
    app.download_thread.join(timeout=5.0)

    # 2. Quality Not Available
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)

    class LowResYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            return {"formats": [{"height": 480}]}

    monkeypatch.setattr(gui.yt_dlp, "YoutubeDL", LowResYDL)
    app.start_download()
    app.download_thread.join(timeout=5.0)

    # 3. Retry Failed
    app.check_quality_available = lambda opts, entries: True
    app.download_one = lambda key, item, save_dir, options: "failed"
    app.start_download()
    app.download_thread.join(timeout=5.0)

    # 4. Fatal Error
    def boom(opts, entries):
        raise RuntimeError("boom")

    app.check_quality_available = boom
    app.start_download()
    app.download_thread.join(timeout=5.0)

    assert [title for title, _, _ in snapshots] == [
        "FFmpeg Missing",
        "Quality Not Available",
        "Retry Failed",
        "Error",
    ]
    for title, still_downloading, btn_text in snapshots:
        assert still_downloading is False, f"{title}: session still active"
        assert btn_text != "Cancel", f"{title}: button still says Cancel"


def test_fatal_error_waits_for_active_workers_before_ending_session(monkeypatch, tmp_path):
    app = make_headless_app(save_dir=tmp_path)
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda opts, entries: True

    worker_started = threading.Event()
    release_worker = threading.Event()
    dialog_seen = threading.Event()
    state_at_dialog = []

    def blocking_download_one(key, item, save_dir, options):
        worker_started.set()
        release_worker.wait(timeout=5.0)
        return "cancelled"

    def capture_error(title=None, message=None, *args, **kwargs):
        state_at_dialog.append((app.is_downloading, app.worker_count, app.main_action_btn.cget("text")))
        dialog_seen.set()
        return True

    app.download_one = blocking_download_one
    monkeypatch.setattr(gui.messagebox, "showerror", capture_error)

    orig_wait = app.dl_cond.wait
    failed_once = {"done": False}

    def wait_wrapper(timeout=None):
        if not failed_once["done"]:
            failed_once["done"] = True
            app.dl_cond.release()
            try:
                assert worker_started.wait(timeout=5.0)
            finally:
                app.dl_cond.acquire()
            raise RuntimeError("unexpected wait failure")
        return orig_wait(timeout=timeout)

    monkeypatch.setattr(app.dl_cond, "wait", wait_wrapper)

    item = make_video_item(0, 1, "http://127.0.0.1/fatal", title="Active Worker")
    app.fetched_entries = [item]
    app.video_list_vars = {0: FakeVar(True)}
    app.start_download()
    assert worker_started.wait(timeout=5.0)

    # While worker is still alive, session must NOT have ended or opened the dialog yet
    assert app.is_downloading is True
    assert not dialog_seen.is_set()

    release_worker.set()
    app.download_thread.join(timeout=5.0)
    assert dialog_seen.is_set()
    assert state_at_dialog == [(False, 0, "Download 1 video")]


def test_fake_entry_insert_respects_index():
    from conftest import FakeEntry

    entry = FakeEntry("world")
    entry.insert(0, "hello ")
    assert entry.get() == "hello world"
    entry.insert("end", "!")
    assert entry.get() == "hello world!"
    entry.delete(5, 11)
    assert entry.get() == "hello!"
    entry.insert("insert", " there")
    assert entry.get() == "hello! there"


def test_redownload_button_visibility_and_ignored_by_all_download_add_and_skipped(tmp_path):
    app = make_headless_app(save_dir=tmp_path)
    items = [
        make_video_item(0, 1, "http://127.0.0.1/v0", title="Done One"),
        make_video_item(1, 2, "http://127.0.0.1/v1", title="Waiting Two"),
        make_video_item(2, 3, "http://127.0.0.1/v2", title="Skipped Three"),
    ]
    app.fetched_entries = list(items)
    app.video_list_titles = {it["key"]: f"{it['index']:02d} - {it['entry']['title']}" for it in items}
    app.video_list_vars = {0: FakeVar(False), 1: FakeVar(False), 2: FakeVar(False)}
    app.video_list_checks = {
        0: FakeWidget(state="normal"),
        1: FakeWidget(state="normal"),
        2: FakeWidget(state="disabled"),
    }
    with app.dl_cond:
        app.completed_keys = {0}
        app.skipped_keys = {2}

    app.update_action_buttons()
    assert app.redownload_btn.visible is False
    assert app.main_action_btn.cget("text") == "Download"
    assert app.main_action_btn.cget("state") == "disabled"

    # Tick done row 0 and even force skipped row 2 True: only done row 0 counts for Download again
    app.video_list_vars[0].set(True)
    app.video_list_vars[2].set(True)
    app.update_action_buttons()
    assert app.redownload_btn.visible is True
    assert app.redownload_btn.cget("text") == "Download again (1)"
    # Main Download button and Select All still ignore finished rows
    assert app.main_action_btn.cget("text") == "Download"
    assert app.main_action_btn.cget("state") == "disabled"
    assert app.select_all_var.get() is False

    # While downloading, Add button ignores ticked finished rows, while Download again stays visible
    with app.dl_cond:
        app.is_downloading = True
    app.update_action_buttons()
    assert app.add_action_btn.visible is False
    assert app.redownload_btn.visible is True
    assert app.redownload_btn.cget("text") == "Download again (1)"

    # Hidden while cancelling
    with app.dl_cond:
        app.cancel_event.set()
    app.update_action_buttons()
    assert app.redownload_btn.visible is False

    # Hidden while loading
    with app.dl_cond:
        app.is_downloading = False
        app.cancel_event.clear()
    app.is_loading = True
    app.update_action_buttons()
    assert app.redownload_btn.visible is False

    # Select All leaves done and skipped rows untouched
    app.is_loading = False
    app.video_list_vars[0].set(False)
    app.video_list_vars[2].set(False)
    app.select_all_var.set(True)
    app.toggle_select_all()
    assert app.video_list_vars[0].get() is False
    assert app.video_list_vars[1].get() is True
    assert app.video_list_vars[2].get() is False


def test_redownload_declined_dialog_and_dialog_races_and_double_click_and_list_reset(
    monkeypatch, tmp_path, isolated_env
):
    app = make_headless_app(save_dir=tmp_path)
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda opts, entries: True

    item0 = make_video_item(0, 1, "http://127.0.0.1/v0", title="Done Video")
    item1 = make_video_item(1, 2, "http://127.0.0.1/v1", title="Skipped Video")
    app.fetched_entries = [item0, item1]
    app.video_list_titles = {0: "01 - Done Video", 1: "02 - Skipped Video"}
    app.video_list_vars = {0: FakeVar(True), 1: FakeVar(True)}
    with app.dl_cond:
        app.completed_keys = {0}
        app.skipped_keys = {1}

    # 1) Declined confirmation changes nothing
    isolated_env.askyesno_return = False
    app.redownload_selected()
    assert app.redownload_keys == set()
    assert len(app.job_queue) == 0
    assert app.is_downloading is False
    assert any(kind == "askyesno" and title == "Download Again" for kind, title, _ in isolated_env.calls)

    # 2) If list changes (_load_token bumps) while confirm dialog is open, Yes does nothing
    def confirm_after_list_reload(title=None, message=None, *args, **kwargs):
        app._load_token += 1
        return True

    monkeypatch.setattr(gui.messagebox, "askyesno", confirm_after_list_reload)
    app.redownload_selected()
    assert app.redownload_keys == set()
    assert app.is_downloading is False

    # 3) If session enters cancelling while confirm dialog is open, Yes does nothing
    def confirm_while_cancelling(title=None, message=None, *args, **kwargs):
        with app.dl_cond:
            app.is_downloading = True
            app.cancel_event.set()
        return True

    monkeypatch.setattr(gui.messagebox, "askyesno", confirm_while_cancelling)
    app.redownload_selected()
    assert app.redownload_keys == set()
    assert len(app.job_queue) == 0
    with app.dl_cond:
        app.is_downloading = False
        app.cancel_event.clear()

    # 4) Double click while redownload is queued/running does not queue the video twice
    started = threading.Event()
    release = threading.Event()
    download_calls = []

    def blocking_download(key, item, save_dir, options):
        download_calls.append(key)
        started.set()
        release.wait(timeout=5.0)
        with app.dl_cond:
            app.completed_keys.add(key)
            app.redownload_keys.discard(key)
        return "ok"

    app.download_one = blocking_download
    confirm_count = {"n": 0}

    def always_yes(title=None, message=None, *args, **kwargs):
        confirm_count["n"] += 1
        return True

    monkeypatch.setattr(gui.messagebox, "askyesno", always_yes)
    app.redownload_selected()
    assert started.wait(timeout=5.0)
    assert app.redownload_btn.visible is False
    # Second click while queued/running is a no-op (does not even prompt or enqueue again)
    app.redownload_selected()
    assert confirm_count["n"] == 1
    assert app.total_selected == 1
    release.set()
    app.download_thread.join(timeout=5.0)
    assert download_calls == [0]
    assert app.redownload_keys == set()

    # 5) Skipped row alone cannot be redownloaded
    app.video_list_vars[0].set(False)
    app.video_list_vars[1].set(True)
    app.redownload_selected()
    assert confirm_count["n"] == 1

    # 6) clear_list and replacing list reset pending redownload_keys
    with app.dl_cond:
        app.redownload_keys = {0}
    app.clear_list()
    assert app.redownload_keys == set()

    with app.dl_cond:
        app.completed_keys = {0}
        app.redownload_keys = {0}
    app.populate_video_list([], append=False)
    assert app.redownload_keys == set()


@pytest.mark.parametrize("stop_reason", ["missing_ffmpeg", "unavailable_quality"])
def test_download_process_rolls_back_queued_redownloads_on_precheck_stop(
    monkeypatch, tmp_path, stop_reason
):
    app = make_headless_app(save_dir=tmp_path, quality="1080p (FFmpeg)", parallel="1")
    real_update = gui.YouTubeDownloaderApp.update_video_status.__get__(app, gui.YouTubeDownloaderApp)
    lock_held_calls = []

    def assert_unlocked():
        acquired = []

        def probe():
            got = app.dl_cond.acquire(blocking=False)
            if got:
                app.dl_cond.release()
            acquired.append(got)

        t = threading.Thread(target=probe, daemon=True)
        t.start()
        t.join(timeout=5.0)
        lock_held_calls.append(not acquired[0])

    def checked_update(key, status, percent=None):
        assert_unlocked()
        real_update(key, status, percent)

    app.update_video_status = checked_update

    item_done = make_video_item(0, 1, "http://127.0.0.1/v0", title="Already Done")
    item_wait = make_video_item(1, 2, "http://127.0.0.1/v1", title="Still Waiting")
    app.fetched_entries = [item_done, item_wait]
    app.video_list_titles = {0: "01 - Already Done", 1: "02 - Still Waiting"}
    app.video_list_vars = {0: FakeVar(True), 1: FakeVar(True)}
    app.video_list_checks = {0: FakeWidget(state="normal"), 1: FakeWidget(state="normal")}
    app.video_list_status_labels = {0: FakeWidget(text="Waiting"), 1: FakeWidget(text="Waiting")}
    app.row_status = {0: "waiting", 1: "waiting"}

    with app.dl_cond:
        app.is_downloading = True
        app.completed_keys = {0}
        app.redownload_keys = {0}
        app.enqueue_jobs_locked([(0, item_done), (1, item_wait)], str(tmp_path), app.snapshot_download_options())

    if stop_reason == "missing_ffmpeg":
        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: False)
    else:
        monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)

        class LowResYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                return {"formats": [{"height": 480}]}

        monkeypatch.setattr(gui.yt_dlp, "YoutubeDL", LowResYDL)

    app.download_process(app.snapshot_download_options(), [(0, item_done), (1, item_wait)])

    assert lock_held_calls and all(not held for held in lock_held_calls)
    assert app.redownload_keys == set()
    assert 0 in app.completed_keys
    assert app.row_status[0] == "done"
    assert app.video_list_status_labels[0].cget("text") == "Done"
    assert app.video_list_vars[0].get() is False
    assert app.video_list_checks[0].cget("state") == "normal"
    # Non-redownload row stays waiting and checked
    assert app.row_status[1] == "waiting"
    assert app.video_list_vars[1].get() is True

    # Selecting All and clicking Download must NOT repeat row 0
    app.select_all_var.set(True)
    app.toggle_select_all()
    assert app.video_list_vars[0].get() is False
    assert app.video_list_vars[1].get() is True

    downloaded = []
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda opts, entries: True
    app.download_one = lambda key, it, sdir, opts: downloaded.append(key) or "ok"
    app.start_download()
    app.download_thread.join(timeout=5.0)
    assert downloaded == [1]


def test_download_one_clears_redownload_key_before_publishing_done_or_skipped(tmp_path):
    for media_outcome, expected_status in (("ok", "done"), ("unavailable", "skipped")):
        app = make_headless_app(save_dir=tmp_path)
        app._download_media = lambda key, item, video_dir, options, out=media_outcome: (
            (out, _write_file(os.path.join(video_dir, "01 - Track.mp4"), b"new"))
            if out == "ok"
            else (out, "Private video")
        )
        with app.dl_cond:
            app.completed_keys = {0}
            app.redownload_keys = {0}

        observed = {}

        def intercept_status(key, status, percent=None):
            if status == expected_status:
                with app.dl_cond:
                    observed["in_redownload"] = key in app.redownload_keys
                    observed["in_completed"] = key in app.completed_keys
                    observed["in_skipped"] = key in app.skipped_keys

        app.update_video_status = intercept_status
        item = make_video_item(0, 1, "http://127.0.0.1/0", title="Track")
        app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

        assert observed["in_redownload"] is False
        if expected_status == "done":
            assert observed["in_completed"] is True
            assert observed["in_skipped"] is False
        else:
            assert observed["in_skipped"] is True
            assert observed["in_completed"] is False


def _write_file(path, data):
    with open(path, "wb") as f:
        f.write(data)
    return path


@pytest.mark.parametrize(
    ("raw_output", "expected"),
    [
        ("ffmpeg version 9.0.2-full_build-www.gyan.dev Copyright (c) 2000-2026", "9.0.2"),
        ("ffmpeg version 7.1-essentials_build-www.gyan.dev Copyright (c) 2000-2024", "7.1"),
        ("ffmpeg version 8.0-shared_build-www.gyan.dev Copyright (c) 2000-2025", "8.0"),
        ("ffmpeg version 2026-01-15-git-abc1234-full_build-www.gyan.dev Copyright", "2026-01-15-git-abc1234"),
        ("ffmpeg version N-118234-g1234567890 Copyright (c) 2000-2025\nbuilt with gcc", "N-118234-g1234567890"),
        ("ffmpeg version 6.1.1 Copyright (c) 2000-2023", "6.1.1"),
        ("ffmpeg version 6.1.1-3ubuntu5 Copyright (c) 2000-2023", "6.1.1-3ubuntu5"),
        ("ffmpeg version -full_build-www.gyan.dev Copyright", None),
        ("totally unrelated garbage", None),
        ("", None),
        ("   \n  ", None),
        (None, None),
    ],
)
def test_parse_ffmpeg_version_handles_gyan_git_plain_and_garbage(raw_output, expected):
    assert gui.parse_ffmpeg_version(raw_output) == expected


def test_detect_ffmpeg_version_handles_missing_hanging_garbage_and_passes_flags(monkeypatch):
    import subprocess
    from types import SimpleNamespace

    # 1) Missing FFmpeg does not invoke subprocess
    called = []
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: False)
    monkeypatch.setattr(gui.subprocess, "run", lambda *a, **kw: called.append((a, kw)))
    assert gui.detect_ffmpeg_version() == "Not found"
    assert called == []

    # 2) Valid FFmpeg checks CREATE_NO_WINDOW and 5s timeout
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    seen_kwargs = {}

    def fake_ok(cmd, **kwargs):
        seen_kwargs.update(kwargs)
        return SimpleNamespace(returncode=0, stdout="ffmpeg version 9.0.2-full_build-www.gyan.dev Copyright")

    monkeypatch.setattr(gui.subprocess, "run", fake_ok)
    assert gui.detect_ffmpeg_version() == "9.0.2"
    assert seen_kwargs["timeout"] == gui.FFMPEG_VERSION_TIMEOUT == 5
    assert seen_kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)

    # 3) Hanging FFmpeg times out cleanly
    def fake_hang(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(gui.subprocess, "run", fake_hang)
    assert gui.detect_ffmpeg_version() == "Timed out"

    # 4) Broken executable / OSError
    def fake_oserror(cmd, **kwargs):
        raise OSError("exec failed")

    monkeypatch.setattr(gui.subprocess, "run", fake_oserror)
    assert gui.detect_ffmpeg_version() == "Not found"

    # 5) Garbage stdout or non-zero returncode
    monkeypatch.setattr(
        gui.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="nonsense")
    )
    assert gui.detect_ffmpeg_version() == "Unknown"
    monkeypatch.setattr(
        gui.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1, stdout="ffmpeg version 9.0.2")
    )
    assert gui.detect_ffmpeg_version() == "Unknown"


def test_detect_ffmpeg_version_decodes_odd_bytes_with_utf8_replace(monkeypatch):
    import subprocess
    import sys

    real_run = subprocess.run
    seen_kwargs = {}
    # Bytes invalid in both UTF-8 and Windows-1252/1256 must not raise UnicodeDecodeError
    emit_script = (
        "import sys; "
        "sys.stdout.buffer.write(b'ffmpeg version 9.0.2-full_build-www.gyan.dev \\x81\\x8d\\xff\\xfe\\n')"
    )

    def run_odd_bytes(_cmd, **kwargs):
        seen_kwargs.update(kwargs)
        return real_run([sys.executable, "-c", emit_script], **kwargs)

    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    monkeypatch.setattr(gui.subprocess, "run", run_odd_bytes)

    assert gui.detect_ffmpeg_version() == "9.0.2"
    assert seen_kwargs["encoding"] == "utf-8"
    assert seen_kwargs["errors"] == "replace"


@pytest.mark.parametrize(
    ("runtime_info", "min_version", "ejs_installed", "expected_text"),
    [
        (None, None, True, "Not found"),
        (None, None, False, "Not found"),
        (("deno", "2.5.0", True), (2, 3, 0), True, "Deno 2.5.0"),
        (("deno", "2.5.0", True), (2, 3, 0), False, "Deno 2.5.0, not used: yt-dlp-ejs is not installed"),
        (("node", "24.14.1", True), (22, 0, 0), True, "Node 24.14.1"),
        (("node", "24.14.1", True), (22, 0, 0), False, "Node 24.14.1, not used: yt-dlp-ejs is not installed"),
        (("bun", "1.2.11", True), (1, 2, 11), True, "Bun 1.2.11"),
        (("bun", "1.2.11", True), (1, 2, 11), False, "Bun 1.2.11, not used: yt-dlp-ejs is not installed"),
        (("node", "20.11.0", False), (22, 0, 0), True, "Node 20.11.0, not used: needs version 22 or newer"),
        (("node", "20.11.0", False), (22, 0, 0), False, "Node 20.11.0, not used: needs version 22 or newer"),
        (("deno", "1.9.0", False), (2, 3, 0), True, "Deno 1.9.0, not used: needs version 2.3 or newer"),
        (("bun", "1.1.0", False), (1, 2, 11), True, "Bun 1.1.0, not used: needs version 1.2.11 or newer"),
        (("node", "18.0.0", False), None, True, "Node 18.0.0, not used: too old"),
    ],
)
def test_format_js_runtime_status_covers_every_usable_and_unusable_case(
    monkeypatch, runtime_info, min_version, ejs_installed, expected_text
):
    import yt_dlp
    from yt_dlp.utils._jsruntime import JsRuntimeInfo

    registry = {}
    if runtime_info is not None:
        name, version, supported = runtime_info
        info_obj = JsRuntimeInfo(name, rf"C:\{name}.exe", version, (0,), supported=supported)

        class FakeRuntime:
            def __init__(self, path=None):
                pass

            @property
            def info(self):
                return info_obj

        if min_version is not None:
            FakeRuntime.MIN_SUPPORTED_VERSION = min_version
        registry[name] = FakeRuntime

    monkeypatch.setattr(yt_dlp.globals.supported_js_runtimes, "value", registry)
    monkeypatch.setattr(yt_dlp.dependencies, "yt_dlp_ejs", object() if ejs_installed else None)
    gui._probe_js_runtime.cache_clear()
    try:
        assert gui.format_js_runtime_status() == expected_text
    finally:
        gui._probe_js_runtime.cache_clear()


@pytest.mark.parametrize("failure_mode", ["after_tcl_error", "after_runtime_error", "destroyed_window"])
def test_refresh_settings_versions_handles_destroyed_window_and_app_without_errors(
    monkeypatch, tmp_path, failure_mode
):
    import tkinter as tk

    app = make_headless_app(save_dir=tmp_path)
    app.version_labels = {
        "yt_dlp": FakeWidget(text="Checking..."),
        "ffmpeg": FakeWidget(text="Checking..."),
        "js": FakeWidget(text="Checking..."),
    }

    class FakeWin:
        def __init__(self, exists):
            self._exists = exists

        def winfo_exists(self):
            return self._exists

    app.settings_window = FakeWin(exists=(failure_mode != "destroyed_window"))

    gate = threading.Event()
    done = threading.Event()
    uncaught = []

    monkeypatch.setattr(gui, "detect_ffmpeg_version", lambda: (gate.wait(5.0), "9.0.2")[1])
    monkeypatch.setattr(gui, "format_js_runtime_status", lambda: "Node 24.14.1")

    def fake_after(_delay, fn):
        try:
            if failure_mode == "after_tcl_error":
                raise tk.TclError("application has been destroyed")
            if failure_mode == "after_runtime_error":
                raise RuntimeError("main thread is not in main loop")
            fn()
        finally:
            done.set()

    app.after = fake_after

    orig_thread = threading.Thread

    def tracked_thread(target, daemon=True):
        def wrapped():
            try:
                target()
            except BaseException as exc:
                uncaught.append(exc)
            finally:
                done.set()

        return orig_thread(target=wrapped, daemon=daemon)

    monkeypatch.setattr(gui.threading, "Thread", tracked_thread)

    app._refresh_settings_versions()
    assert app.version_labels["ffmpeg"].cget("text") == "Checking..."
    gate.set()
    assert done.wait(timeout=5.0)
    assert uncaught == []
    # When window/app was gone before delivery, labels were not updated
    assert app.version_labels["ffmpeg"].cget("text") == "Checking..."
