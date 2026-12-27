import os
import threading
import time
import pytest
import yt_dlp

import youtube_downloader_gui as gui
from conftest import FakeVar, make_headless_app, make_video_item


class RecordingWaitEvent(threading.Event):
    """Real Event that records wait timeouts without sleeping unless configured."""

    def __init__(self):
        super().__init__()
        self.recorded_waits = []

    def wait(self, timeout=None):
        self.recorded_waits.append(timeout)
        return self.is_set()


@pytest.mark.parametrize(
    ("attempt", "expected_delay"),
    [
        (0, 1),
        (3, 8),
        (4, 10),
        (50, 10),
    ],
)
def test_wait_before_retry_caps_exponential_delay_and_returns_zero(attempt, expected_delay):
    app = make_headless_app()
    event = RecordingWaitEvent()
    app.cancel_event = event

    result = app.wait_before_retry(attempt)

    assert result == 0
    assert event.recorded_waits == [expected_delay]


def test_wait_before_retry_raises_download_cancelled_when_already_cancelled():
    app = make_headless_app()
    app.cancel_event.set()

    with pytest.raises(gui.CancelDownloadException) as exc_info:
        app.wait_before_retry(0)

    assert isinstance(exc_info.value, yt_dlp.utils.DownloadCancelled)


def test_wait_before_retry_interrupts_real_sleep_promptly_on_cancel():
    app = make_headless_app()

    def trigger_cancel():
        time.sleep(0.05)
        app.cancel_event.set()

    stopper = threading.Thread(target=trigger_cancel, daemon=True)
    stopper.start()

    start = time.monotonic()
    with pytest.raises(gui.CancelDownloadException):
        app.wait_before_retry(4)  # 10s real wait if not interrupted
    elapsed = time.monotonic() - start
    stopper.join(timeout=1.0)

    assert elapsed < 1.0


@pytest.mark.parametrize(
    "quality",
    [
        "1080p (FFmpeg)",
        "720p (FFmpeg)",
        "480p (FFmpeg)",
        "Audio Only (MP3)",
    ],
)
def test_get_ydl_opts_sets_retry_timeout_and_sleep_functions_for_every_quality(tmp_path, quality):
    app = make_headless_app(disable_proxy=False)

    opts = app.get_ydl_opts(gui.DownloadOptions(quality=quality), str(tmp_path), 1)

    assert opts["retries"] == gui.DOWNLOAD_RETRIES == 10
    assert opts["fragment_retries"] == gui.FRAGMENT_RETRIES == 10
    assert opts["skip_unavailable_fragments"] is False
    assert opts["socket_timeout"] == gui.SOCKET_TIMEOUT == 30
    assert opts["retry_sleep_functions"] == {
        "http": app.wait_before_retry,
        "fragment": app.wait_before_retry,
        "extractor": app.wait_before_retry,
    }


@pytest.mark.parametrize(
    "quality",
    [internal for _, internal in gui.QUALITY_OPTIONS],
)
def test_download_ydl_keeps_tls_certificate_verification_enabled(tmp_path, quality):
    app = make_headless_app(disable_proxy=False)
    opts = app.get_ydl_opts(gui.DownloadOptions(quality=quality, subtitles=True), str(tmp_path), 1)

    with yt_dlp.YoutubeDL(opts) as ydl:
        assert not ydl.params.get("nocheckcertificate")
        assert not ydl.params.get("prefer_insecure")
        assert not ydl.params.get("legacyserverconnect")


def test_metadata_ydl_instances_use_socket_timeout(monkeypatch, tmp_path):
    seen_opts = []

    class CapturingYDL:
        def __init__(self, opts):
            seen_opts.append(dict(opts))

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url, download=False):
            return {"title": "Playlist", "entries": [{"url": url, "title": "V1"}], "formats": [{"height": 1080}]}

    monkeypatch.setattr(yt_dlp, "YoutubeDL", CapturingYDL)
    app = make_headless_app(save_dir=tmp_path)
    app.populate_video_list = lambda items, append=False: None

    app.fetch_process(["http://127.0.0.1/playlist"])
    entries = [(0, make_video_item(0, 1, "http://127.0.0.1/video"))]
    assert app.check_quality_available(gui.DownloadOptions(quality="720p (FFmpeg)"), entries) is True

    assert len(seen_opts) == 2
    assert all(opts["socket_timeout"] == gui.SOCKET_TIMEOUT == 30 for opts in seen_opts)


def test_connection_drops_then_recovers_produces_complete_file(tmp_path, media_server, sample_media, fast_retries):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_flaky_media("/flaky.mp4", payload, drop_attempts=2, direct_url_probe=True)

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/flaky.mp4"), title="Flaky Video")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "ok"
    # 1 GenericIE probe + 2 dropped media attempts + 1 successful media attempt
    assert media_server.request_count("/flaky.mp4") == 4
    output_files = [f for f in os.listdir(tmp_path) if f.endswith(".mp4")]
    assert len(output_files) == 1
    assert (tmp_path / output_files[0]).read_bytes() == payload


def test_persistent_connection_drops_exhaust_exact_retries_and_fail(tmp_path, media_server, sample_media, fast_retries):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/page-drop", "Always Drops", "/media-drop.mp4")
    media_server.add_flaky_media("/media-drop.mp4", payload, drop_attempts=50, bytes_before_drop=256)

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/page-drop"), title="Always Drops")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "failed"
    assert media_server.request_count("/media-drop.mp4") == 1 + gui.DOWNLOAD_RETRIES
    assert [f for f in os.listdir(tmp_path) if f.endswith((".mp4", ".mkv"))] == []


def test_cancel_during_retry_wait_returns_cancelled_promptly_and_stays_out_of_failed(
    tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    first_drop_done = threading.Event()

    def on_attempt(attempt_num):
        if attempt_num == 1:
            first_drop_done.set()

    media_server.add_html_video("/page-cancel", "Cancel Mid Retry", "/media-cancel.mp4")
    media_server.add_flaky_media(
        "/media-cancel.mp4",
        payload,
        drop_attempts=50,
        bytes_before_drop=256,
        on_attempt=on_attempt,
    )

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/page-cancel"), title="Cancel Mid Retry")

    with app.dl_cond:
        app.job_queue.append((0, item, str(tmp_path), app.snapshot_download_options()))
        app.worker_count = 1

    def cancel_after_first_drop():
        assert first_drop_done.wait(timeout=5.0)
        time.sleep(0.05)
        app.cancel_download()

    canceller = threading.Thread(target=cancel_after_first_drop, daemon=True)
    canceller.start()

    start = time.monotonic()
    app.download_worker()
    elapsed = time.monotonic() - start
    canceller.join(timeout=2.0)

    assert elapsed < 2.0
    assert media_server.request_count("/media-cancel.mp4") == 1
    assert app.failed_videos == []
    assert app.done_count == 0
    assert any("Cancelled:" in line for line in app.logs)


def test_cancel_download_disables_buttons_and_blocks_enqueue_until_wound_down(tmp_path):
    app = make_headless_app(save_dir=tmp_path)
    item1 = make_video_item(0, 1, "http://127.0.0.1/v1", title="V1")
    item2 = make_video_item(1, 2, "http://127.0.0.1/v2", title="V2")
    app.fetched_entries = [item1, item2]
    app.video_list_vars = {0: FakeVar(True), 1: FakeVar(True)}

    with app.dl_cond:
        app.is_downloading = True
        app.queued_keys = {0}
        app.total_selected = 1
        app.job_queue.append((0, item1, str(tmp_path), app.snapshot_download_options()))
    app.update_action_buttons()
    assert app.main_action_btn.config["text"] == "Cancel"
    assert app.add_action_btn.visible is True

    app.cancel_download()

    assert app.cancel_event.is_set()
    assert len(app.job_queue) == 0
    assert (0, "cancelled", None) in app.status_updates
    assert app.main_action_btn.config["text"] == "Cancelling..."
    assert app.main_action_btn.config["state"] == "disabled"
    assert app.add_action_btn.visible is False

    # Attempt to enqueue a new video while cancelled session is winding down must be refused
    app.start_download(specific_entries=[(1, item2)])
    assert len(app.job_queue) == 0
    assert 1 not in app.queued_keys
    assert app.total_selected == 1

    # reset_ui while still winding down must keep main_action_btn disabled as Cancelling...
    app.reset_ui()
    assert app.main_action_btn.config["text"] == "Cancelling..."
    assert app.main_action_btn.config["state"] == "disabled"
    assert app.add_action_btn.visible is False

    # Once session finishes winding down, reset_ui re-enables Download and shows Cancelled
    with app.dl_cond:
        app.is_downloading = False
    app.reset_ui()
    assert app.main_action_btn.config["state"] == "normal"
    assert app.main_action_btn.config["text"] == "Download 2 videos"
    assert app.status_label.config["text"] == "Cancelled"


def test_cancel_checked_before_translating_and_before_embedding(
    monkeypatch, tmp_path, media_server, sample_media
):
    mkv_payload = sample_media["mkv_with_sub_bytes"]
    media_server.add_html_video("/page-emb", "Embedded Sub", "/media-emb.mkv")
    media_server.add_static("/media-emb.mkv", mkv_payload, "video/x-matroska")

    translate_called = False
    embed_called = False

    def spy_translate(*args, **kwargs):
        nonlocal translate_called
        translate_called = True
        return True

    def spy_embed(*args, **kwargs):
        nonlocal embed_called
        embed_called = True
        return True

    monkeypatch.setattr(gui, "translate_srt_file", spy_translate)
    monkeypatch.setattr(gui, "embed_subtitles_to_video", spy_embed)

    # Case 1: cancel set right after ffmpeg extracts embedded subtitle, before translation
    app1 = make_headless_app(save_dir=tmp_path / "c1", subtitles=True, embed_subtitles=True, sub_lang="Arabic + English")
    orig_extract = gui.extract_subtitle_from_video

    def extract_then_cancel(video_file, output_srt):
        ok = orig_extract(video_file, output_srt)
        app1.cancel_event.set()
        return ok

    monkeypatch.setattr(gui, "extract_subtitle_from_video", extract_then_cancel)
    item = make_video_item(0, 1, media_server.url("/page-emb"), title="Embedded Sub")
    outcome1 = app1.download_one(0, item, str(tmp_path / "c1"), app1.snapshot_download_options())
    assert outcome1 == "cancelled"
    assert translate_called is False
    assert embed_called is False

    # Case 2: cancel set after translation completes, before ffmpeg embeds subtitles
    monkeypatch.setattr(gui, "extract_subtitle_from_video", orig_extract)
    app2 = make_headless_app(save_dir=tmp_path / "c2", subtitles=True, embed_subtitles=True, sub_lang="Arabic + English")

    def translate_then_cancel(src, dst, target="ar", progress_callback=None):
        with open(dst, "w", encoding="utf-8") as f:
            f.write("1\n00:00:00,000 --> 00:00:00,500\nمرحبا\n")
        app2.cancel_event.set()
        return True

    monkeypatch.setattr(gui, "translate_srt_file", translate_then_cancel)
    outcome2 = app2.download_one(0, item, str(tmp_path / "c2"), app2.snapshot_download_options())
    assert outcome2 == "cancelled"
    assert embed_called is False


def test_download_process_finally_does_not_clobber_retry_session_started_from_prompt(
    monkeypatch, tmp_path, isolated_env
):
    app = make_headless_app(save_dir=tmp_path, parallel="1")
    item = make_video_item(0, 1, "http://127.0.0.1/v1", title="Retry Me")
    app.fetched_entries = [item]
    app.video_list_vars = {0: FakeVar(True)}
    app.check_quality_available = lambda q, entries: True
    app.download_one = lambda key, it, sdir, q: "failed"

    second_entered = threading.Event()
    release_second = threading.Event()
    ffmpeg_calls = {"n": 0}

    def gated_ffmpeg():
        ffmpeg_calls["n"] += 1
        if ffmpeg_calls["n"] == 1:
            return True
        second_entered.set()
        release_second.wait(timeout=5.0)
        return False

    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", gated_ffmpeg)
    isolated_env.askyesno_return = True

    with app.dl_cond:
        app.is_downloading = True
        app.enqueue_jobs_locked([(0, item)], str(tmp_path), app.snapshot_download_options())

    app.download_process(app.snapshot_download_options(), [(0, item)])

    try:
        assert second_entered.wait(timeout=5.0)
        assert app.is_downloading is True
        assert len(app.job_queue) == 1
        assert app.job_queue[0][0] == 0
    finally:
        release_second.set()
        if app.download_thread is not None:
            app.download_thread.join(timeout=5.0)

    # After the second session exits early (ensure_ffmpeg_in_path returned False), finally cleans it up
    assert app.is_downloading is False
    assert len(app.job_queue) == 0


def test_load_links_clears_cancel_event_only_when_no_session_is_running(
    monkeypatch, tmp_path, media_server, sample_media
):
    media_server.add_html_video("/fetch-after-cancel", "Fetched Video", "/fetch-media.mp4")
    media_server.add_static("/fetch-media.mp4", sample_media["mp4_audio_bytes"], "video/mp4")

    app = make_headless_app(save_dir=tmp_path)
    app.populate_video_list = lambda items, append=False: None
    url = media_server.url("/fetch-after-cancel")

    spawned = []
    real_thread = threading.Thread

    def tracking_thread(*args, **kwargs):
        t = real_thread(*args, **kwargs)
        spawned.append(t)
        return t

    monkeypatch.setattr(gui.threading, "Thread", tracking_thread)

    # Case 1: previous cancelled session has ended -> load_links clears cancel_event and status shows Ready
    app.cancel_event.set()
    app.is_downloading = False
    app.load_links([url])
    assert not app.cancel_event.is_set()
    spawned[-1].join(timeout=10.0)
    assert app.status_label.config["text"] == "Ready (1 video)"
    assert app.status_label.config["text"] != "Cancelled"

    # Case 2: cancelled session is still winding down -> load_links must NOT clear cancel_event
    app.cancel_event.set()
    app.is_downloading = True
    prev_spawned = len(spawned)
    app.load_links([media_server.url("/second")])
    assert app.cancel_event.is_set()
    assert len(spawned) == prev_spawned
    app.update_action_buttons()
    assert app.main_action_btn.config["state"] == "disabled"
    assert app.main_action_btn.config["text"] == "Cancelling..."


@pytest.mark.parametrize("cancel_mode", ["via_retry_sleep", "during_extract_low_res"])
def test_cancel_during_check_quality_available_aborts_without_dialog_or_workers(
    monkeypatch, tmp_path, isolated_env, cancel_mode
):
    app = make_headless_app(save_dir=tmp_path, quality="1080p (FFmpeg)", parallel="1")
    item = make_video_item(0, 1, "http://127.0.0.1/vid", title="Low Res")
    seen_opts = []
    worker_started = []

    class QualityCheckYDL:
        def __init__(self, opts):
            seen_opts.append(dict(opts))

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url, download=False):
            app.cancel_event.set()
            if cancel_mode == "via_retry_sleep":
                sleep_fn = seen_opts[-1]["retry_sleep_functions"]["extractor"]
                sleep_fn(0)
                return {"formats": [{"height": 1080}]}
            return {"formats": [{"height": 360}]}

    monkeypatch.setattr(yt_dlp, "YoutubeDL", QualityCheckYDL)
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.download_one = lambda *args, **kwargs: worker_started.append(args) or "ok"

    with app.dl_cond:
        app.is_downloading = True
        app.enqueue_jobs_locked([(0, item)], str(tmp_path), app.snapshot_download_options())

    app.download_process(app.snapshot_download_options(), [(0, item)])

    assert len(seen_opts) == 1
    assert seen_opts[0]["retry_sleep_functions"] == {"extractor": app.wait_before_retry}
    assert worker_started == []
    assert not any(title == "Quality Not Available" for _, title, _ in isolated_env.calls)
    assert app.is_downloading is False
    assert len(app.job_queue) == 0
