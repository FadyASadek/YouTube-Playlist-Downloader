import gc
import os
import threading
import time
import tkinter as tk
import pytest

import youtube_downloader_gui as gui
from conftest import make_video_item


@pytest.fixture(scope="module")
def e2e_app(tmp_path_factory):
    """Create one real withdrawn YouTubeDownloaderApp for E2E tests.
    Using a single CTk root avoids CustomTkinter multi-root ScalingTracker TclErrors
    while keeping memory usage low."""
    mp = pytest.MonkeyPatch()
    settings_path = tmp_path_factory.mktemp("e2e_settings") / "settings.json"
    mp.setattr(gui, "SETTINGS_FILE", str(settings_path))

    try:
        app = gui.YouTubeDownloaderApp()
    except tk.TclError as exc:
        mp.undo()
        pytest.skip(f"Tk display unavailable: {exc}")

    app.withdraw()
    orig_get_ydl_opts = app.get_ydl_opts

    def get_ydl_opts_no_proxy(options, sdir, idx):
        opts = orig_get_ydl_opts(options, sdir, idx)
        opts["proxy"] = ""
        return opts

    app.get_ydl_opts = get_ydl_opts_no_proxy
    yield app

    if app.download_thread is not None and app.download_thread.is_alive():
        app.cancel_download()
        app.download_thread.join(timeout=5.0)
    app.video_list_vars.clear()
    try:
        app.destroy()
    except tk.TclError:
        pass
    del app
    gc.collect()
    mp.undo()


def _configure_app(app, save_dir):
    app.cancel_event.clear()
    app.save_dir = str(save_dir)
    app._stored_save_dir = str(save_dir)
    app.dir_entry.configure(state="normal")
    app.dir_entry.delete(0, tk.END)
    app.dir_entry.insert(0, str(save_dir))
    app.dir_entry.configure(state="readonly")
    app.quality_var.set("720p (FFmpeg)")
    app.parallel_var.set("1")
    app.subtitles_var.set(False)
    app.thumbnail_var.set(False)


def _run_app_download(app, item, timeout_ms=20000, on_start=None):
    app.fetched_entries = [item]
    app.populate_video_list([item])
    app.update_idletasks()

    timed_out = False

    def poll_done():
        if not app.is_downloading and app.download_thread is not None and not app.download_thread.is_alive():
            app.after(60, app.quit)
            return
        app.after(40, poll_done)

    def watchdog():
        nonlocal timed_out
        timed_out = True
        app.cancel_download()
        app.quit()

    watchdog_id = app.after(timeout_ms, watchdog)
    app.after(40, poll_done)
    app.start_download()
    if on_start is not None:
        on_start(app)

    try:
        app.mainloop()
    finally:
        try:
            app.after_cancel(watchdog_id)
        except tk.TclError:
            pass
        if app.download_thread is not None and app.download_thread.is_alive():
            app.cancel_download()
            app.download_thread.join(timeout=5.0)
        try:
            app.update()
        except tk.TclError:
            pass

    return timed_out


def test_e2e_app_download_success(e2e_app, tmp_path, media_server, sample_media, isolated_env):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/e2e-ok", "E2E Clean Video", "/e2e-ok.mp4")
    media_server.add_static("/e2e-ok.mp4", payload, "video/mp4")

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _configure_app(e2e_app, out_dir)

    item = make_video_item(0, 1, media_server.url("/e2e-ok"), title="E2E Clean Video")
    timed_out = _run_app_download(e2e_app, item)

    assert timed_out is False
    assert e2e_app.done_count == 1
    assert e2e_app.failed_videos == []
    assert e2e_app.video_info_label.cget("text") == "Completed!"
    assert any(kind == "showinfo" and title == "Success" for kind, title, _ in isolated_env.calls)

    mp4s = [f for f in os.listdir(out_dir) if f.endswith(".mp4")]
    assert len(mp4s) == 1
    assert (out_dir / mp4s[0]).read_bytes() == payload


def test_e2e_app_flaky_connection_recovers(e2e_app, tmp_path, media_server, sample_media, fast_retries):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/e2e-flaky", "E2E Flaky Video", "/e2e-flaky.mp4")
    media_server.add_flaky_media("/e2e-flaky.mp4", payload, drop_attempts=2)

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _configure_app(e2e_app, out_dir)

    item = make_video_item(0, 1, media_server.url("/e2e-flaky"), title="E2E Flaky Video")
    timed_out = _run_app_download(e2e_app, item)

    assert timed_out is False
    assert media_server.request_count("/e2e-flaky.mp4") == 3
    assert e2e_app.done_count == 1
    assert e2e_app.failed_videos == []

    mp4s = [f for f in os.listdir(out_dir) if f.endswith(".mp4")]
    assert len(mp4s) == 1
    assert (out_dir / mp4s[0]).read_bytes() == payload


def test_e2e_app_cancel_during_retry_wait_re_enables_download(
    e2e_app, tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    first_drop_done = threading.Event()

    def on_attempt(attempt_num):
        if attempt_num == 1:
            first_drop_done.set()

    media_server.add_html_video("/e2e-cancel", "E2E Cancel Video", "/e2e-cancel.mp4")
    media_server.add_flaky_media(
        "/e2e-cancel.mp4", payload, drop_attempts=50, bytes_before_drop=256, on_attempt=on_attempt
    )

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _configure_app(e2e_app, out_dir)

    def trigger_cancel_on_first_drop(live_app):
        def waiter():
            if first_drop_done.wait(timeout=10.0):
                time.sleep(0.05)
                live_app.after(0, live_app.cancel_download)
        threading.Thread(target=waiter, daemon=True).start()

    item = make_video_item(0, 1, media_server.url("/e2e-cancel"), title="E2E Cancel Video")
    start = time.monotonic()
    timed_out = _run_app_download(e2e_app, item, on_start=trigger_cancel_on_first_drop)
    elapsed = time.monotonic() - start

    assert timed_out is False
    assert elapsed < 5.0
    assert e2e_app.cancel_event.is_set()
    assert e2e_app.failed_videos == []
    assert media_server.request_count("/e2e-cancel.mp4") == 1
    assert e2e_app.video_info_label.cget("text") == "Cancelled"
    assert e2e_app.download_btn.cget("state") == "normal"
    assert [f for f in os.listdir(out_dir) if f.endswith((".mp4", ".mkv"))] == []


def test_e2e_settings_window_reuses_toplevel_and_trims_log_to_1000_lines(e2e_app):
    e2e_app.log_buffer.clear()
    e2e_app.log_message("before-open")
    e2e_app.update()

    e2e_app.open_settings()
    e2e_app.update()
    first_window = e2e_app.settings_window
    assert first_window is not None
    assert "before-open" in e2e_app.settings_log_box.get("1.0", "end")

    e2e_app.log_message("while-open")
    e2e_app.update()
    assert "while-open" in e2e_app.settings_log_box.get("1.0", "end")

    e2e_app.close_settings()
    e2e_app.update()
    assert first_window.winfo_exists()
    assert first_window.state() == "withdrawn"

    for i in range(1050):
        e2e_app.log_message(f"closed-{i}")
    e2e_app.update()

    e2e_app.open_settings()
    e2e_app.update()
    assert e2e_app.settings_window is first_window

    e2e_app.log_message("after-reopen")
    e2e_app.update()
    box_lines = [line for line in e2e_app.settings_log_box.get("1.0", "end").splitlines() if line]
    assert len(box_lines) == gui.LOG_MAX_LINES == 1000
    assert box_lines[-1] == "after-reopen"
    assert "before-open" not in box_lines
    assert "closed-51" in box_lines

    e2e_app.close_settings()
    e2e_app.update()
