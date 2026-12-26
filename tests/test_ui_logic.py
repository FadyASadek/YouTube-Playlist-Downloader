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
    assert chk_done.config["state"] == "disabled"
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
    assert app.video_list_checks[0].config["state"] == "disabled"
    assert app.video_list_vars[2].get() is False

    # Select all must NOT re-check done or skipped rows
    app.select_all()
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
