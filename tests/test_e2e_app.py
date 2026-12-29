import gc
import json
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from types import SimpleNamespace
import customtkinter as ctk
import pytest

import youtube_downloader_gui as gui
from conftest import make_video_item


@pytest.fixture(scope="module")
def e2e_app(tmp_path_factory):
    """Create one real off-screen YouTubeDownloaderApp for E2E tests.
    Parking it off-screen keeps it invisible while allowing real Tk layout, scrolling,
    scaling, and event_generate delivery of virtual events without OS focus."""
    mp = pytest.MonkeyPatch()
    e2e_dir = tmp_path_factory.mktemp("e2e_settings")
    mp.setattr(gui, "SETTINGS_FILE", str(e2e_dir / "settings.json"))
    mp.setattr(gui, "QUEUE_FILE", str(e2e_dir / "queue.json"))
    mp.setattr(gui, "QUEUE_LOCK_FILE", str(e2e_dir / "queue.lock"))
    mp.setattr(gui, "ACTIVITY_LOG_FILE", str(e2e_dir / "logs" / "activity.log"))

    try:
        app = gui.YouTubeDownloaderApp()
    except tk.TclError as exc:
        mp.undo()
        pytest.skip(f"Tk display unavailable: {exc}")

    app.geometry("780x680+30000+30000")
    app.update()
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


def _reset_app(app, save_dir, parallel="1", quality="720p (FFmpeg)", subtitles=False):
    if app.download_thread is not None and app.download_thread.is_alive():
        app.cancel_download()
        app.download_thread.join(timeout=5.0)
    app.clear_list()
    app.save_dir = str(save_dir)
    app._stored_save_dir = str(save_dir)
    app._update_folder_label()
    app.quality_var.set(quality)
    app.quality_display_var.set(gui.quality_to_label(quality))
    app.subtitles_var.set(subtitles)
    app.subtitles_display_var.set(gui.subtitles_to_label(subtitles, app.sub_lang_var.get()))
    app.parallel_var.set(str(parallel))
    app.parallel_display_var.set(str(parallel))
    app.thumbnail_var.set(False)
    app._set_entry_text("")
    app._set_link_feedback("")
    app.update()


def _run_until(app, predicate, timeout_ms=15000):
    """Run app.mainloop() until predicate() is True or timeout_ms expires."""
    timed_out = False

    def poll():
        if predicate():
            app.after(40, app.quit)
            return
        app.after(30, poll)

    def watchdog():
        nonlocal timed_out
        timed_out = True
        app.cancel_download()
        app.quit()

    watchdog_id = app.after(timeout_ms, watchdog)
    app.after(30, poll)
    try:
        app.mainloop()
    finally:
        try:
            app.after_cancel(watchdog_id)
        except tk.TclError:
            pass
        try:
            app.update()
        except tk.TclError:
            pass
    return timed_out


def _run_app_download(app, timeout_ms=20000, on_start=None):
    app.start_download()
    if on_start is not None:
        on_start(app)

    timed_out = _run_until(
        app,
        lambda: not app.is_downloading and app.download_thread is not None and not app.download_thread.is_alive(),
        timeout_ms=timeout_ms,
    )
    if app.download_thread is not None and app.download_thread.is_alive():
        app.cancel_download()
        app.download_thread.join(timeout=5.0)
    app.update()
    return timed_out


def test_e2e_app_download_success(e2e_app, tmp_path, media_server, sample_media, isolated_env):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/e2e-ok", "E2E Clean Video", "/e2e-ok.mp4")
    media_server.add_static("/e2e-ok.mp4", payload, "video/mp4")

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    item = make_video_item(0, 1, media_server.url("/e2e-ok"), title="E2E Clean Video")
    e2e_app.fetched_entries = [item]
    e2e_app.populate_video_list([item])
    e2e_app.update()

    timed_out = _run_app_download(e2e_app)

    assert timed_out is False
    assert e2e_app.done_count == 1
    assert e2e_app.failed_videos == []
    assert e2e_app.status_label.cget("text") == "All downloads finished"
    assert e2e_app.stats_label.cget("text") == "1 of 1 done"
    assert not any(kind == "showinfo" for kind, _, _ in isolated_env.calls)

    mp4s = [f for f in os.listdir(out_dir) if f.endswith(".mp4")]
    assert len(mp4s) == 1
    assert (out_dir / mp4s[0]).read_bytes() == payload


def test_e2e_app_flaky_connection_recovers(e2e_app, tmp_path, media_server, sample_media, fast_retries):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/e2e-flaky", "E2E Flaky Video", "/e2e-flaky.mp4")
    media_server.add_flaky_media("/e2e-flaky.mp4", payload, drop_attempts=2)

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    item = make_video_item(0, 1, media_server.url("/e2e-flaky"), title="E2E Flaky Video")
    e2e_app.fetched_entries = [item]
    e2e_app.populate_video_list([item])
    e2e_app.update()

    timed_out = _run_app_download(e2e_app)

    assert timed_out is False
    assert media_server.request_count("/e2e-flaky.mp4") == 3
    assert e2e_app.done_count == 1
    assert e2e_app.failed_videos == []

    mp4s = [f for f in os.listdir(out_dir) if f.endswith(".mp4")]
    assert len(mp4s) == 1
    assert (out_dir / mp4s[0]).read_bytes() == payload


def test_e2e_app_cancel_marks_queued_cancelled_and_second_download_resumes(
    e2e_app, tmp_path, media_server, sample_media, fast_retries
):
    payload = sample_media["mp4_audio_bytes"]
    first_drop_done = threading.Event()
    fail_first = {"drop": True}

    def on_attempt(attempt_num):
        if attempt_num == 1 and fail_first["drop"]:
            first_drop_done.set()

    media_server.add_html_video("/e2e-c1", "First Video", "/e2e-c1.mp4")
    media_server.add_html_video("/e2e-c2", "Second Video", "/e2e-c2.mp4")
    media_server.add_static("/e2e-c2.mp4", payload, "video/mp4")

    # Serve drops while fail_first['drop'] is True; full payload on resume
    def serve_c1(req, count):
        if fail_first["drop"]:
            on_attempt(count)
            req.send_response(200)
            req.send_header("Content-Type", "video/mp4")
            req.send_header("Content-Length", str(len(payload)))
            req.send_header("Connection", "close")
            req.end_headers()
            try:
                req.wfile.write(payload[:256])
                req.wfile.flush()
            except OSError:
                pass
            req.close_connection = True
            return
        req.send_response(200)
        req.send_header("Content-Type", "video/mp4")
        req.send_header("Content-Length", str(len(payload)))
        req.send_header("Connection", "close")
        req.end_headers()
        req.wfile.write(payload)

    media_server.add_route("/e2e-c1.mp4", serve_c1)

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    item1 = make_video_item(0, 1, media_server.url("/e2e-c1"), title="First Video")
    item2 = make_video_item(1, 2, media_server.url("/e2e-c2"), title="Second Video")
    e2e_app.fetched_entries = [item1, item2]
    e2e_app.populate_video_list([item1, item2])
    e2e_app.update()

    # Use a real retry wait for the cancel step so cancel interrupts cleanly
    orig_max_sleep = gui.RETRY_MAX_SLEEP
    gui.RETRY_MAX_SLEEP = 10
    try:
        def trigger_cancel(live_app):
            def waiter():
                if first_drop_done.wait(timeout=10.0):
                    time.sleep(0.05)
                    live_app.after(0, live_app.cancel_download)
            threading.Thread(target=waiter, daemon=True).start()

        start = time.monotonic()
        timed_out = _run_app_download(e2e_app, on_start=trigger_cancel)
        elapsed = time.monotonic() - start
    finally:
        gui.RETRY_MAX_SLEEP = orig_max_sleep

    assert timed_out is False
    assert elapsed < 5.0
    assert e2e_app.cancel_event.is_set()
    assert e2e_app.failed_videos == []
    assert e2e_app.list_finished is False
    assert e2e_app.row_status[1] == "cancelled"
    assert e2e_app.video_list_status_labels[1].cget("text") == "Cancelled"
    assert e2e_app.status_label.cget("text") == "Cancelled"
    assert e2e_app.main_action_btn.cget("state") == "normal"
    assert e2e_app.main_action_btn.cget("text") == "Download 2 videos"

    # Clicking Download again resumes and finishes both videos
    fail_first["drop"] = False
    timed_out2 = _run_app_download(e2e_app)
    assert timed_out2 is False
    assert e2e_app.done_count == 2
    assert e2e_app.list_finished is True
    assert len([f for f in os.listdir(out_dir) if f.endswith(".mp4")]) == 2


def _focus_for_key_event(app, widget):
    # Tk drops generated key events while another program's window holds the OS focus
    widget.focus_force()
    app.update()


def test_e2e_paste_flows_dedup_plain_text_and_fresh_list_after_session(
    e2e_app, tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/p-one", "Paste One", "/p-one.mp4")
    media_server.add_html_video("/p-two", "Paste Two", "/p-two.mp4")
    media_server.add_html_video("/p-ctrlv", "Paste CtrlV", "/p-ctrlv.mp4")
    media_server.add_html_video("/p-three", "Paste Three", "/p-three.mp4")
    media_server.add_html_video("/p-arabic", "Arabic Paste", "/p-arabic.mp4")
    for p in ("/p-one.mp4", "/p-two.mp4", "/p-ctrlv.mp4", "/p-three.mp4", "/p-arabic.mp4"):
        media_server.add_static(p, payload, "video/mp4")

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)
    inner = e2e_app.url_entry._entry
    inner.focus_set()
    e2e_app.update()

    # Plain text via real <<Paste>> event inserts text normally and loads nothing
    e2e_app.clipboard_clear()
    e2e_app.clipboard_append("hello plain text")
    e2e_app.update()
    inner.event_generate("<<Paste>>", when="now")
    e2e_app.update()
    assert e2e_app.is_loading is False
    assert e2e_app.fetched_entries == []
    assert e2e_app.url_entry.get() == "hello plain text"

    # Paste button with plain text shows inline feedback and loads nothing
    e2e_app.paste_url()
    e2e_app.update()
    assert e2e_app.fetched_entries == []
    assert e2e_app.link_feedback_label.cget("text") != ""

    # 1) Paste button loads link 1 once
    url1 = media_server.url("/p-one")
    e2e_app.clipboard_clear()
    e2e_app.clipboard_append(url1)
    e2e_app.update()
    e2e_app.paste_url()
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 1)
    assert media_server.request_count("/p-one") == 1
    assert e2e_app.url_entry.get() == ""

    # Duplicate link is ignored
    e2e_app.paste_url()
    e2e_app.update()
    assert e2e_app.is_loading is False
    assert len(e2e_app.fetched_entries) == 1
    assert media_server.request_count("/p-one") == 1

    # 2) Real <<Paste>> event adds link 2 to the existing list and loads once
    url2 = media_server.url("/p-two")
    e2e_app.clipboard_clear()
    e2e_app.clipboard_append(url2)
    e2e_app.update()
    inner.event_generate("<<Paste>>", when="now")
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 2)
    assert media_server.request_count("/p-two") == 1
    assert e2e_app.main_action_btn.cget("text") == "Download 2 videos"

    # 3) Real <Control-KeyPress> keycode=86 (English Ctrl+V) loads link once, never twice
    url_ctrlv = media_server.url("/p-ctrlv")
    e2e_app.clipboard_clear()
    e2e_app.clipboard_append(url_ctrlv)
    e2e_app.update()
    _focus_for_key_event(e2e_app, inner)
    inner.event_generate("<Control-KeyPress>", keycode=86, when="now")
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 3)
    assert media_server.request_count("/p-ctrlv") == 1

    # 4) Arabic-layout Ctrl+V (keycode=86 with non-'v' keysym): Windows English layout rejects
    #    event_generate(..., keysym='Arabic_ra') with TclError, so verify binding + handler directly
    assert inner.bind("<Control-KeyPress>")
    url_ar = media_server.url("/p-arabic")
    e2e_app.clipboard_clear()
    e2e_app.clipboard_append(url_ar)
    e2e_app.update()
    assert e2e_app._on_entry_control_key(SimpleNamespace(keycode=86, keysym="Arabic_ra")) == "break"
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 4)
    assert media_server.request_count("/p-arabic") == 1

    # Download all 4 videos -> session finishes -> list_finished becomes True
    assert not _run_app_download(e2e_app)
    assert e2e_app.done_count == 4
    assert e2e_app.list_finished is True

    # 5) Real <Return> event with one good + one bad link after finished session starts a FRESH list
    #    and keeps only the failed link in the entry with an inline message
    url3 = media_server.url("/p-three")
    bad_url = media_server.url("/no-such-video")
    e2e_app._set_entry_text(f"{url3} {bad_url}")
    _focus_for_key_event(e2e_app, inner)
    e2e_app.update()
    inner.event_generate("<Return>", when="now")
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 1)
    assert media_server.request_count("/p-three") == 1
    assert "Paste Three" in e2e_app.fetched_entries[0]["entry"]["title"]
    assert e2e_app.url_entry.get() == bad_url
    assert "could not be loaded" in e2e_app.link_feedback_label.cget("text").lower()


def test_e2e_add_while_downloading_and_settings_isolation(
    e2e_app, tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    first_in_flight = threading.Event()
    release_first = threading.Event()

    def serve_slow_first(req, _count):
        first_in_flight.set()
        release_first.wait(timeout=10.0)
        req.send_response(200)
        req.send_header("Content-Type", "video/mp4")
        req.send_header("Content-Length", str(len(payload)))
        req.send_header("Connection", "close")
        req.end_headers()
        req.wfile.write(payload)

    media_server.add_html_video("/add-v1", "Slow First", "/add-v1.mp4")
    media_server.add_html_video("/add-v2", "Queued Second", "/add-v2.mp4")
    media_server.add_html_video("/add-v3", "Added Mid Run", "/add-v3.mp4")
    media_server.add_route("/add-v1.mp4", serve_slow_first)
    media_server.add_static("/add-v2.mp4", payload, "video/mp4")
    media_server.add_static("/add-v3.mp4", payload, "video/mp4")

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir, parallel="1", quality="720p (FFmpeg)")

    item1 = make_video_item(0, 1, media_server.url("/add-v1"), title="Slow First")
    item2 = make_video_item(1, 2, media_server.url("/add-v2"), title="Queued Second")
    e2e_app.fetched_entries = [item1, item2]
    e2e_app.loaded_urls = {media_server.url("/add-v1"), media_server.url("/add-v2")}
    e2e_app.populate_video_list([item1, item2])
    e2e_app.update()

    e2e_app.start_download()
    assert not _run_until(e2e_app, first_in_flight.is_set)

    # Change quality to Audio Only while item2 is still queued: item2 must stay 720p (.mp4, NOT .mp3)
    e2e_app._on_quality_selected("Audio (MP3)")

    # Load link 3 while downloading: Cancel stays visible, and "Add 1 video" appears
    e2e_app.load_links([media_server.url("/add-v3")])
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 3)
    assert e2e_app.main_action_btn.cget("text") == "Cancel"
    assert e2e_app.add_action_btn.winfo_manager() != ""
    assert e2e_app.add_action_btn.cget("text") == "Add 1 video"

    # Click Add -> enqueues item3 with Audio Only snapshot; Add button hides
    e2e_app.start_download()
    e2e_app.update()
    assert e2e_app.add_action_btn.winfo_manager() == ""

    release_first.set()
    assert not _run_until(
        e2e_app,
        lambda: not e2e_app.is_downloading and not e2e_app.download_thread.is_alive(),
    )

    assert e2e_app.done_count == 3
    # item1 and item2 stayed video (.mp4), item3 (added after quality change) converted to .mp3
    top_mp4s = [f for f in os.listdir(out_dir) if f.endswith(".mp4")]
    assert len(top_mp4s) == 2
    sub_mp3s = [
        f
        for root_dir, _, files in os.walk(out_dir)
        for f in files
        if f.endswith(".mp3")
    ]
    assert len(sub_mp3s) == 1


def test_e2e_stale_load_discarded_after_clear_and_after_cancel(
    monkeypatch, e2e_app, tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    page_hit = threading.Event()
    release_page = threading.Event()

    def serve_slow_page(req, _count):
        page_hit.set()
        release_page.wait(timeout=10.0)
        html = b'<html><head><title>Late Arrival</title></head><body><video src="/late.mp4"></video></body></html>'
        req.send_response(200)
        req.send_header("Content-Type", "text/html; charset=utf-8")
        req.send_header("Content-Length", str(len(html)))
        req.send_header("Connection", "close")
        req.end_headers()
        req.wfile.write(html)

    media_server.add_route("/slow-load-clear", serve_slow_page)
    media_server.add_route("/slow-load-cancel", serve_slow_page)
    media_server.add_static("/late.mp4", payload, "video/mp4")

    spawned = []
    real_thread = threading.Thread

    def tracking_thread(*args, **kwargs):
        t = real_thread(*args, **kwargs)
        spawned.append(t)
        return t

    monkeypatch.setattr(gui.threading, "Thread", tracking_thread)

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    # Case 1: Clear while load is in flight -> wait for fetch thread to end, stale load is discarded
    e2e_app.load_links([media_server.url("/slow-load-clear")])
    assert not _run_until(e2e_app, page_hit.is_set)
    fetch_t1 = spawned[-1]
    e2e_app.clear_list()
    release_page.set()
    fetch_t1.join(timeout=10.0)
    assert not fetch_t1.is_alive()
    e2e_app.update()
    assert e2e_app.fetched_entries == []

    # Case 2: Cancel while load is in flight -> wait for fetch thread to end, stale load is discarded
    page_hit.clear()
    release_page.clear()
    item = make_video_item(0, 1, media_server.url("/late.mp4"), title="Existing")
    e2e_app.fetched_entries = [item]
    e2e_app.populate_video_list([item])
    with e2e_app.dl_cond:
        e2e_app.is_downloading = True
    e2e_app.load_links([media_server.url("/slow-load-cancel")])
    assert not _run_until(e2e_app, page_hit.is_set)
    fetch_t2 = spawned[-1]
    e2e_app.cancel_download()
    with e2e_app.dl_cond:
        e2e_app.is_downloading = False
    release_page.set()
    fetch_t2.join(timeout=10.0)
    assert not fetch_t2.is_alive()
    e2e_app.update()
    assert len(e2e_app.fetched_entries) == 1


def test_e2e_300_rows_render_in_batches_and_clear_midway_leaves_empty_list(e2e_app, tmp_path):
    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    items = [
        make_video_item(i, i + 1, f"http://127.0.0.1/v{i}", title=f"Batch Video {i + 1}")
        for i in range(300)
    ]
    e2e_app.fetched_entries = list(items)
    e2e_app.populate_video_list(items)

    # Only first batch of widgets exists immediately, while all 300 vars/counts are already ready
    assert gui.ROW_RENDER_BATCH_SIZE <= 5
    assert len(e2e_app.video_list_rows) == gui.ROW_RENDER_BATCH_SIZE
    assert len(e2e_app.video_list_vars) == 300
    assert e2e_app.main_action_btn.cget("text") == "Download 300 videos"

    # Clear mid-way through batch rendering -> remaining batches stop immediately and leave empty list
    e2e_app.clear_list()
    assert e2e_app._render_active is False
    assert len(e2e_app._pending_render_items) == 0
    assert not _run_until(e2e_app, lambda: not e2e_app._render_active)
    e2e_app.update()

    assert e2e_app.fetched_entries == []
    assert e2e_app.video_list_rows == {}
    assert e2e_app.video_list_vars == {}
    assert e2e_app.empty_state_label is not None
    assert e2e_app.main_action_btn.cget("text") == "Download"


def test_e2e_append_while_rendering_large_list_draws_every_row_in_order(e2e_app, tmp_path):
    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    first = [
        make_video_item(i, i + 1, f"http://127.0.0.1/la{i}", title=f"First {i + 1}", playlist="Playlist One")
        for i in range(120)
    ]
    second = [
        make_video_item(
            120 + i, i + 1, f"http://127.0.0.1/lb{i}", title=f"Second {i + 1}",
            playlist="Playlist Two", subdir="Playlist Two",
        )
        for i in range(5)
    ]

    e2e_app.fetched_entries = list(first)
    e2e_app.populate_video_list(first, append=False)
    # First batch drew while remaining rows of Playlist One are still pending
    assert len(e2e_app.video_list_rows) < 120

    # Append second list mid-render: none of Playlist One's remaining rows may be dropped
    e2e_app.fetched_entries.extend(second)
    e2e_app.populate_video_list(second, append=True)

    assert not _run_until(
        e2e_app,
        lambda: not e2e_app._render_active and len(e2e_app.video_list_rows) == 125,
        timeout_ms=20000,
    )
    assert len(e2e_app.video_list_rows) == 125
    assert list(e2e_app.video_list_rows.keys()) == list(range(125))

    grid_rows = [int(e2e_app.video_list_rows[k].grid_info()["row"]) for k in range(125)]
    assert grid_rows == sorted(grid_rows)
    assert len(set(grid_rows)) == 125

    header_texts = [
        w.cget("text")
        for w in e2e_app.video_list_frame.winfo_children()
        if isinstance(w, ctk.CTkLabel)
    ]
    assert "Playlist Two" in header_texts


def test_e2e_list_scrolls_with_scrollbar_and_mousewheel_over_row(e2e_app, tmp_path):
    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    items = [
        make_video_item(i, i + 1, f"http://127.0.0.1/sc{i}", title=f"Scroll Item {i + 1}")
        for i in range(40)
    ]
    e2e_app.fetched_entries = list(items)
    e2e_app.populate_video_list(items)
    assert not _run_until(
        e2e_app,
        lambda: not e2e_app._render_active and len(e2e_app.video_list_rows) == 40,
        timeout_ms=15000,
    )
    e2e_app.update_idletasks()
    e2e_app.update()

    canvas = e2e_app.video_list_frame._parent_canvas
    scrollregion = canvas.cget("scrollregion")
    assert scrollregion != ""

    canvas.yview_moveto(1.0)
    e2e_app.update()
    top_end, bottom_end = canvas.yview()
    assert top_end > 0.0
    assert bottom_end == pytest.approx(1.0)

    # Scrolling via mouse wheel while pointer is over a row moves the canvas
    canvas.yview_moveto(0.0)
    e2e_app.update()
    assert canvas.yview()[0] == pytest.approx(0.0)
    e2e_app.video_list_labels[0]._label.event_generate("<MouseWheel>", delta=-120)
    e2e_app.update()
    assert canvas.yview()[0] > 0.0


def test_e2e_paste_after_session_preserves_waiting_rows_both_orders(
    e2e_app, tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    v1_started = threading.Event()
    release_v1 = threading.Event()
    v4_started = threading.Event()
    release_v4 = threading.Event()
    v5_page_hit = threading.Event()
    release_v5_page = threading.Event()

    def make_gated_media(started_ev, release_ev):
        def serve(req, _count):
            started_ev.set()
            release_ev.wait(timeout=10.0)
            req.send_response(200)
            req.send_header("Content-Type", "video/mp4")
            req.send_header("Content-Length", str(len(payload)))
            req.send_header("Connection", "close")
            req.end_headers()
            req.wfile.write(payload)
        return serve

    def serve_v5_page(req, _count):
        v5_page_hit.set()
        release_v5_page.wait(timeout=10.0)
        html = b'<html><head><title>Late Waiting</title></head><body><video src="/w5.mp4"></video></body></html>'
        req.send_response(200)
        req.send_header("Content-Type", "text/html; charset=utf-8")
        req.send_header("Content-Length", str(len(html)))
        req.send_header("Connection", "close")
        req.end_headers()
        req.wfile.write(html)

    media_server.add_html_video("/w1", "Order1 First", "/w1.mp4")
    media_server.add_route("/w1.mp4", make_gated_media(v1_started, release_v1))
    media_server.add_html_video("/w2", "Order1 MidLoad", "/w2.mp4")
    media_server.add_static("/w2.mp4", payload, "video/mp4")
    media_server.add_html_video("/w3", "Order1 NextPaste", "/w3.mp4")
    media_server.add_static("/w3.mp4", payload, "video/mp4")

    media_server.add_html_video("/w4", "Order2 First", "/w4.mp4")
    media_server.add_route("/w4.mp4", make_gated_media(v4_started, release_v4))
    media_server.add_route("/w5", serve_v5_page)
    media_server.add_static("/w5.mp4", payload, "video/mp4")
    media_server.add_html_video("/w6", "Order2 NextPaste", "/w6.mp4")
    media_server.add_static("/w6.mp4", payload, "video/mp4")

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    # Order 1: load completes BEFORE the session ends (row stays waiting & ticked, never added)
    e2e_app.load_links([media_server.url("/w1")])
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 1)
    e2e_app.start_download()
    assert not _run_until(e2e_app, v1_started.is_set)

    e2e_app.load_links([media_server.url("/w2")])
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 2)
    release_v1.set()
    assert not _run_until(
        e2e_app, lambda: not e2e_app.is_downloading and not e2e_app.download_thread.is_alive()
    )
    assert e2e_app.list_finished is True
    assert e2e_app.row_status[1] == "waiting"

    e2e_app.load_links([media_server.url("/w3")])
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 3)
    titles1 = [it["entry"]["title"] for it in e2e_app.fetched_entries]
    assert any("Order1 MidLoad" in t for t in titles1)
    assert any("Order1 NextPaste" in t for t in titles1)

    # Order 2: load starts during session and completes AFTER the session ends
    _reset_app(e2e_app, out_dir)
    e2e_app.load_links([media_server.url("/w4")])
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 1)
    e2e_app.start_download()
    assert not _run_until(e2e_app, v4_started.is_set)

    e2e_app.load_links([media_server.url("/w5")])
    assert not _run_until(e2e_app, v5_page_hit.is_set)

    release_v4.set()
    assert not _run_until(
        e2e_app, lambda: not e2e_app.is_downloading and not e2e_app.download_thread.is_alive()
    )
    assert e2e_app.list_finished is True

    release_v5_page.set()
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 2)
    assert e2e_app.row_status[1] == "waiting"

    e2e_app.load_links([media_server.url("/w6")])
    assert not _run_until(e2e_app, lambda: not e2e_app.is_loading and len(e2e_app.fetched_entries) == 3)
    titles2 = [it["entry"]["title"] for it in e2e_app.fetched_entries]
    assert any("Late Waiting" in t for t in titles2)
    assert any("Order2 NextPaste" in t for t in titles2)


def test_e2e_option_menus_row_progress_bar_and_late_skipped_checkbox(e2e_app, tmp_path):
    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    # Exercise CTkOptionMenu's own command callback path for Quality and Subtitles
    e2e_app.quality_menu._dropdown_callback("1080p")
    e2e_app.subtitles_menu._dropdown_callback("Arabic")
    e2e_app.update()
    assert e2e_app.quality_var.get() == "1080p (FFmpeg)"
    assert e2e_app.subtitles_var.get() is True
    assert e2e_app.sub_lang_var.get() == "Arabic Only"
    with open(gui.SETTINGS_FILE, "r", encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["quality"] == "1080p (FFmpeg)"
    assert saved["subtitles"] is True
    assert saved["sub_lang"] == "Arabic Only"

    # Populate 10 rows so rows 5..9 are still pending when row 8 is marked skipped
    items = [make_video_item(i, i + 1, f"http://127.0.0.1/m{i}", title=f"Item {i + 1}") for i in range(10)]
    e2e_app.fetched_entries = list(items)
    e2e_app.populate_video_list(items)
    assert 0 in e2e_app.video_list_checks
    assert 8 not in e2e_app.video_list_checks

    e2e_app.update_video_status(0, "skipped")
    e2e_app.update_video_status(8, "skipped")
    assert not _run_until(
        e2e_app,
        lambda: not e2e_app._render_active and len(e2e_app.video_list_rows) == 10,
        timeout_ms=10000,
    )
    e2e_app.update()
    assert e2e_app.video_list_checks[0].cget("state") == "disabled"
    assert e2e_app.video_list_checks[8].cget("state") == "disabled"
    assert e2e_app.video_list_vars[0].get() is False
    assert e2e_app.video_list_vars[8].get() is False

    # Row progress bar is created on 'downloading' and removed on done/failed/skipped/cancelled/waiting
    for end_status in ("done", "failed", "skipped", "cancelled", "waiting"):
        e2e_app.update_video_status(1, "downloading", percent=0.45)
        e2e_app.update()
        assert 1 in e2e_app.video_list_prog_bars
        e2e_app.update_video_status(1, end_status)
        e2e_app.update()
        assert 1 not in e2e_app.video_list_prog_bars


def test_e2e_150_percent_scaling_truncates_titles_and_folder_to_fit(e2e_app, tmp_path):
    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    try:
        ctk.set_widget_scaling(1.5)
        ctk.set_window_scaling(1.5)
        e2e_app._set_scaled_min_max()
        e2e_app.update_idletasks()
        e2e_app.update()

        # Verify initial geometry calculation fits a 1680x1050 screen at 150% scaling with Download visible
        win_scale = e2e_app._get_scaling("window")
        assert win_scale == pytest.approx(1.5)
        init_w, init_h, _, init_y = gui.compute_initial_geometry((0, 0, 1680, 1050), scaling=win_scale)
        e2e_app.geometry(f"{init_w}x{init_h}+30000+30000")
        e2e_app.update_idletasks()
        e2e_app.update()
        frame_h = int(round(gui.WINDOW_CHROME_HEIGHT * win_scale))
        btn = e2e_app.main_action_btn
        btn_bottom = (btn.winfo_rooty() - e2e_app.winfo_rooty()) + btn.winfo_height()
        assert init_y >= 0
        assert e2e_app.winfo_height() + frame_h <= 1050
        assert btn_bottom <= e2e_app.winfo_height()

        # Verify 640x520 minimum size at 150% scaling truncates English & Arabic titles to fit
        e2e_app.geometry("640x520+30000+30000")
        e2e_app.update_idletasks()
        e2e_app.update()
        assert e2e_app.winfo_width() == int(round(640 * win_scale))

        en_item = make_video_item(
            0, 1, "http://127.0.0.1/en",
            title="System Design #01 - What Is Distributed System Architecture and Scalability Fundamentals in Modern Cloud Systems",
            duration=5025,
        )
        ar_item = make_video_item(
            1, 2, "http://127.0.0.1/ar",
            title="شرح تصميم الأنظمة الموزعة وقواعد البيانات العلائقية وغير العلائقية بالتفصيل الكامل للمبتدئين والمحترفين",
            duration=360000,
        )
        e2e_app.fetched_entries = [en_item, ar_item]
        e2e_app.populate_video_list([en_item, ar_item])
        e2e_app.update_idletasks()
        e2e_app.update()
        e2e_app._refresh_row_titles()
        e2e_app.update()

        scale = e2e_app._get_scaling("widget")
        assert scale == pytest.approx(1.5)
        scaled_font = tkfont.Font(family="Segoe UI", size=round(-13 * scale))

        en_lbl = e2e_app.video_list_labels[0]
        ar_lbl = e2e_app.video_list_labels[1]
        en_text = en_lbl.cget("text")
        ar_text = ar_lbl.cget("text")

        assert en_text.endswith("...")
        assert ar_text.endswith("...\u200f")
        assert scaled_font.measure(en_text) <= en_lbl.winfo_width()
        assert scaled_font.measure(ar_text) <= ar_lbl.winfo_width()
        for key in (0, 1):
            title_w = e2e_app.video_list_labels[key]
            dur_w = e2e_app.video_list_duration_labels[key]
            status_w = e2e_app.video_list_status_labels[key]
            assert title_w.winfo_rootx() + title_w.winfo_width() <= dur_w.winfo_rootx()
            assert dur_w.winfo_rootx() + dur_w.winfo_width() <= status_w.winfo_rootx()
        assert e2e_app._available_folder_chars() <= 60
    finally:
        ctk.set_widget_scaling(1.0)
        ctk.set_window_scaling(1.0)
        e2e_app._set_scaled_min_max()
        e2e_app.geometry("780x680+30000+30000")
        e2e_app.update()


def test_e2e_settings_window_reuses_toplevel_and_trims_log_to_1000_lines(e2e_app):
    e2e_app.log_buffer.clear()
    e2e_app.log_message("before-open")
    e2e_app.update()

    e2e_app.open_settings()
    e2e_app.settings_window.geometry("+30000+30000")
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


def test_e2e_retry_does_not_redownload_finished_videos(
    e2e_app, tmp_path, media_server, sample_media, isolated_env, fast_retries
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/retry-ok", "Retry Ok", "/retry-ok.mp4")
    media_server.add_static("/retry-ok.mp4", payload, "video/mp4")

    media_server.add_html_video("/retry-flaky", "Retry Flaky", "/retry-flaky.mp4")
    media_server.add_status_sequence("/retry-flaky.mp4", [404, 200], payload=payload)

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    item_ok = make_video_item(0, 1, media_server.url("/retry-ok"), title="Retry Ok")
    item_fail = make_video_item(1, 2, media_server.url("/retry-flaky"), title="Retry Flaky")
    e2e_app.fetched_entries = [item_ok, item_fail]
    e2e_app.populate_video_list([item_ok, item_fail])
    e2e_app.update()

    isolated_env.askyesno_return = False
    assert not _run_app_download(e2e_app)

    assert media_server.request_count("/retry-ok.mp4") == 1
    assert media_server.request_count("/retry-flaky.mp4") == 1
    assert e2e_app.done_count == 1
    assert len(e2e_app.failed_videos) == 1
    assert any(kind == "askyesno" and title == "Retry Failed" for kind, title, _ in isolated_env.calls)
    assert e2e_app.video_list_vars[0].get() is False
    assert e2e_app.video_list_checks[0].cget("state") == "normal"
    assert e2e_app.video_list_vars[1].get() is True
    assert e2e_app.main_action_btn.cget("text") == "Download 1 video"

    # Clicking Select All must keep finished row 0 unchecked
    e2e_app.select_all_var.set(True)
    e2e_app.toggle_select_all()
    e2e_app.update()
    assert e2e_app.video_list_vars[0].get() is False

    # Retry downloads only item 1; item 0 receives zero additional media requests
    assert not _run_app_download(e2e_app)
    assert media_server.request_count("/retry-ok.mp4") == 1
    assert media_server.request_count("/retry-flaky.mp4") == 2
    assert e2e_app.done_count == 1
    assert e2e_app.failed_videos == []
    assert len([f for f in os.listdir(out_dir) if f.endswith(".mp4")]) == 2


def test_e2e_length_column_renders_and_progress_bar_spans_three_columns(e2e_app, tmp_path):
    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    items = [
        make_video_item(0, 1, "http://127.0.0.1/d0", title="No Length", duration=None),
        make_video_item(1, 2, "http://127.0.0.1/d1", title="Short Clip", duration=65.8),
        make_video_item(2, 3, "http://127.0.0.1/d2", title="Long Talk", duration=5025),
    ]
    e2e_app.fetched_entries = list(items)
    e2e_app.populate_video_list(items)
    e2e_app.update_idletasks()
    e2e_app.update()

    assert e2e_app.video_list_duration_labels[0].cget("text") == ""
    assert e2e_app.video_list_duration_labels[1].cget("text") == "1:05"
    assert e2e_app.video_list_duration_labels[2].cget("text") == "1:23:45"

    for key in (0, 1, 2):
        title_w = e2e_app.video_list_labels[key]
        dur_w = e2e_app.video_list_duration_labels[key]
        status_w = e2e_app.video_list_status_labels[key]
        assert title_w.winfo_rootx() + title_w.winfo_width() <= dur_w.winfo_rootx()
        assert dur_w.winfo_rootx() + dur_w.winfo_width() <= status_w.winfo_rootx()

    e2e_app.update_video_status(1, "downloading", percent=0.5)
    e2e_app.update()
    bar_info = e2e_app.video_list_prog_bars[1].grid_info()
    assert int(bar_info["column"]) == 1
    assert int(bar_info["columnspan"]) == 3


def test_e2e_redownload_flow_replaces_file_in_real_window(
    e2e_app, tmp_path, media_server, sample_media, isolated_env
):
    old_bytes = sample_media["mp4_no_audio_bytes"]
    new_bytes = sample_media["mp4_audio_bytes"]
    payload_state = {"data": old_bytes}

    def serve_media(req, _count):
        body = payload_state["data"]
        req.send_response(200)
        req.send_header("Content-Type", "video/mp4")
        req.send_header("Content-Length", str(len(body)))
        req.send_header("Connection", "close")
        req.end_headers()
        req.wfile.write(body)

    media_server.add_html_video("/e2e-rd", "E2E Redownload", "/e2e-rd.mp4")
    media_server.add_route("/e2e-rd.mp4", serve_media)

    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    _reset_app(e2e_app, out_dir)

    item = make_video_item(0, 1, media_server.url("/e2e-rd"), title="E2E Redownload", duration=95)
    e2e_app.fetched_entries = [item]
    e2e_app.populate_video_list([item])
    e2e_app.update()

    # Initial download succeeds; done row keeps an enabled, unticked checkbox and hides Download again
    assert not _run_app_download(e2e_app)
    mp4s = [out_dir / f for f in os.listdir(out_dir) if f.endswith(".mp4")]
    assert len(mp4s) == 1
    out_file = mp4s[0]
    assert out_file.read_bytes() == old_bytes
    assert e2e_app.video_list_vars[0].get() is False
    assert e2e_app.video_list_checks[0].cget("state") == "normal"
    assert e2e_app.redownload_btn.winfo_manager() == ""

    # Ticking the done row reveals "Download again (1)" while main Download stays disabled
    e2e_app.video_list_vars[0].set(True)
    e2e_app.on_row_check_toggle()
    e2e_app.update()
    assert e2e_app.redownload_btn.winfo_manager() != ""
    assert e2e_app.redownload_btn.cget("text") == "Download again (1)"
    assert e2e_app.main_action_btn.cget("state") == "disabled"

    # Confirming redownload hides button, fetches updated payload, replaces file bytes, cleans staging
    payload_state["data"] = new_bytes
    isolated_env.askyesno_return = True
    e2e_app.redownload_selected()
    e2e_app.update()
    assert e2e_app.redownload_btn.winfo_manager() == ""
    assert not _run_until(
        e2e_app,
        lambda: not e2e_app.is_downloading
        and e2e_app.download_thread is not None
        and not e2e_app.download_thread.is_alive(),
        timeout_ms=20000,
    )
    e2e_app.update()

    assert out_file.read_bytes() == new_bytes
    assert media_server.request_count("/e2e-rd.mp4") == 2
    assert e2e_app.row_status[0] == "done"
    assert e2e_app.video_list_vars[0].get() is False
    assert e2e_app.video_list_checks[0].cget("state") == "normal"
    assert e2e_app.redownload_btn.winfo_manager() == ""
    assert [n for n in os.listdir(out_dir) if n.startswith(".rd-")] == []


def test_e2e_settings_versions_card_populates_rechecks_ffmpeg_and_fits_min_size(
    monkeypatch, e2e_app
):
    ffmpeg_calls = {"n": 0}
    ffmpeg_gate = threading.Event()

    def fake_ffmpeg():
        ffmpeg_calls["n"] += 1
        ffmpeg_gate.wait(timeout=5.0)
        return f"9.0.{ffmpeg_calls['n']}"

    monkeypatch.setattr(gui, "detect_ffmpeg_version", fake_ffmpeg)
    monkeypatch.setattr(
        gui,
        "format_js_runtime_status",
        lambda: "Node 24.14.1, not used: yt-dlp-ejs is not installed",
    )

    e2e_app.open_settings()
    win = e2e_app.settings_window
    win.geometry("+30000+30000")
    e2e_app.update()

    # Shows "Checking..." while background thread is still running
    assert e2e_app.version_labels["ffmpeg"].cget("text") == "Checking..."

    ffmpeg_gate.set()
    assert not _run_until(
        e2e_app,
        lambda: e2e_app.version_labels["ffmpeg"].cget("text") == "9.0.1",
        timeout_ms=5000,
    )
    assert e2e_app.version_labels["yt_dlp"].cget("text") == gui.get_ytdlp_version()
    assert e2e_app.version_labels["js"].cget("text") == "Node 24.14.1, not used: yt-dlp-ejs is not installed"

    # At minimum size (460x580), Activity log and Close button remain visible inside the window
    win.geometry("460x580+30000+30000")
    e2e_app.update_idletasks()
    e2e_app.update()
    log_box = e2e_app.settings_log_box
    close_btn = e2e_app.settings_close_btn
    assert log_box.winfo_height() >= 60
    close_bottom = (close_btn.winfo_rooty() - win.winfo_rooty()) + close_btn.winfo_height()
    assert close_bottom <= win.winfo_height()

    # Closing and reopening Settings checks FFmpeg again
    e2e_app.close_settings()
    e2e_app.update()
    e2e_app.open_settings()
    win.geometry("+30000+30000")
    assert not _run_until(
        e2e_app,
        lambda: e2e_app.version_labels["ffmpeg"].cget("text") == "9.0.2",
        timeout_ms=5000,
    )
    assert ffmpeg_calls["n"] == 2

    e2e_app.close_settings()
    e2e_app.update()


def test_e2e_settings_shows_earlier_log_after_restart(tmp_path):
    state_dir = tmp_path / "restart_log_state"
    state_dir.mkdir()
    settings_file = state_dir / "settings.json"
    queue_file = state_dir / "queue.json"
    lock_file = state_dir / "queue.lock"
    log_file = state_dir / "logs" / "activity.log"
    repo_dir = os.path.dirname(os.path.abspath(gui.__file__))

    first_run = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import youtube_downloader_gui as gui\n"
        "gui.SETTINGS_FILE = sys.argv[2]\n"
        "gui.QUEUE_FILE = sys.argv[3]\n"
        "gui.QUEUE_LOCK_FILE = sys.argv[4]\n"
        "gui.ACTIVITY_LOG_FILE = sys.argv[5]\n"
        "app = gui.YouTubeDownloaderApp()\n"
        "app.geometry('780x680+30000+30000')\n"
        "app.update()\n"
        "app.log_message('previous-session-marker')\n"
        "app.update()\n"
        "handler = app.protocol('WM_DELETE_WINDOW')\n"
        "assert handler, 'WM_DELETE_WINDOW handler not registered'\n"
        "app.tk.call(handler)\n"
    )
    second_run = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import youtube_downloader_gui as gui\n"
        "gui.SETTINGS_FILE = sys.argv[2]\n"
        "gui.QUEUE_FILE = sys.argv[3]\n"
        "gui.QUEUE_LOCK_FILE = sys.argv[4]\n"
        "gui.ACTIVITY_LOG_FILE = sys.argv[5]\n"
        "app = gui.YouTubeDownloaderApp()\n"
        "app.geometry('780x680+30000+30000')\n"
        "app.update()\n"
        "app.open_settings()\n"
        "app.settings_window.geometry('+30000+30000')\n"
        "app.update()\n"
        "text = app.settings_log_box.get('1.0', 'end')\n"
        "print(json.dumps(text))\n"
        "app.tk.call(app.protocol('WM_DELETE_WINDOW'))\n"
    )

    common = [repo_dir, str(settings_file), str(queue_file), str(lock_file), str(log_file)]
    r1 = subprocess.run(
        [sys.executable, "-c", first_run, *common],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r1.returncode == 0, r1.stderr

    r2 = subprocess.run(
        [sys.executable, "-c", second_run, *common],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r2.returncode == 0, r2.stderr
    log_text = json.loads(r2.stdout.strip().splitlines()[-1])
    assert "previous-session-marker" in log_text
    assert "--- App started ---" in log_text
    assert log_text.index("previous-session-marker") < log_text.rindex("--- App started ---")


def test_e2e_wm_delete_window_saves_and_reopen_restores_rows_ticks_button_and_status(tmp_path):
    state_dir = tmp_path / "restart_queue_state"
    state_dir.mkdir()
    dl_dir = state_dir / "downloads"
    dl_dir.mkdir()
    settings_file = state_dir / "settings.json"
    queue_file = state_dir / "queue.json"
    lock_file = state_dir / "queue.lock"
    log_file = state_dir / "logs" / "activity.log"
    repo_dir = os.path.dirname(os.path.abspath(gui.__file__))

    first_window = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import youtube_downloader_gui as gui\n"
        "gui.SETTINGS_FILE = sys.argv[2]\n"
        "gui.QUEUE_FILE = sys.argv[3]\n"
        "gui.QUEUE_LOCK_FILE = sys.argv[4]\n"
        "gui.ACTIVITY_LOG_FILE = sys.argv[5]\n"
        "app = gui.YouTubeDownloaderApp()\n"
        "app.geometry('780x680+30000+30000')\n"
        "app.update()\n"
        "items = [\n"
        "    {'key': 0, 'index': 1, 'playlist': 'P', 'subdir': 'P', 'source_url': 'http://127.0.0.1/pl',\n"
        "     'entry': {'webpage_url': 'http://127.0.0.1/v1', 'title': 'Done One', 'duration': 60}},\n"
        "    {'key': 1, 'index': 2, 'playlist': 'P', 'subdir': 'P', 'source_url': 'http://127.0.0.1/pl',\n"
        "     'entry': {'webpage_url': 'http://127.0.0.1/v2', 'title': 'Keep Ticked', 'duration': 125}},\n"
        "    {'key': 2, 'index': 3, 'playlist': 'P', 'subdir': 'P', 'source_url': 'http://127.0.0.1/pl',\n"
        "     'entry': {'webpage_url': 'http://127.0.0.1/v3', 'title': 'Keep Unticked', 'duration': 200}},\n"
        "]\n"
        "app.fetched_entries = items\n"
        "app.populate_video_list(items)\n"
        "with app.dl_cond:\n"
        "    app.completed_keys.add(0)\n"
        "app.video_list_vars[2].set(False)\n"
        "app.job_targets[1] = (sys.argv[6], gui.DownloadOptions(quality='1080p (FFmpeg)'))\n"
        "app.update()\n"
        "handler = app.protocol('WM_DELETE_WINDOW')\n"
        "assert handler, 'WM_DELETE_WINDOW handler not registered'\n"
        "app.tk.call(handler)\n"
    )
    second_window = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import youtube_downloader_gui as gui\n"
        "gui.SETTINGS_FILE = sys.argv[2]\n"
        "gui.QUEUE_FILE = sys.argv[3]\n"
        "gui.QUEUE_LOCK_FILE = sys.argv[4]\n"
        "gui.ACTIVITY_LOG_FILE = sys.argv[5]\n"
        "app = gui.YouTubeDownloaderApp()\n"
        "app.geometry('780x680+30000+30000')\n"
        "app.update()\n"
        "result = {\n"
        "    'titles': [app.video_list_titles[k] for k in sorted(app.video_list_titles)],\n"
        "    'ticks': [app.video_list_vars[k].get() for k in sorted(app.video_list_vars)],\n"
        "    'button_text': app.main_action_btn.cget('text'),\n"
        "    'status_text': app.status_label.cget('text'),\n"
        "    'target_quality': app.job_targets[0][1].quality,\n"
        "    'target_dir': app.job_targets[0][0],\n"
        "}\n"
        "print(json.dumps(result))\n"
        "app.tk.call(app.protocol('WM_DELETE_WINDOW'))\n"
    )

    common = [repo_dir, str(settings_file), str(queue_file), str(lock_file), str(log_file)]
    r1 = subprocess.run(
        [sys.executable, "-c", first_window, *common, str(dl_dir)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r1.returncode == 0, r1.stderr
    assert queue_file.is_file()

    r2 = subprocess.run(
        [sys.executable, "-c", second_window, *common],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r2.returncode == 0, r2.stderr
    observed = json.loads(r2.stdout.strip().splitlines()[-1])
    assert observed["titles"] == ["02 - Keep Ticked", "03 - Keep Unticked"]
    assert observed["ticks"] == [True, False]
    assert observed["button_text"] == "Download 1 video"
    assert observed["status_text"] == "2 unfinished videos restored. Click Download to continue."
    assert observed["target_quality"] == "1080p (FFmpeg)"
    assert observed["target_dir"] == str(dl_dir)


def test_e2e_wm_delete_window_mid_real_download_keeps_video_saved(
    tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    half = len(payload) // 2
    in_flight = threading.Event()
    release_media = threading.Event()

    media_server.add_html_video("/e2e-mid", "Mid Close Video", "/e2e-mid.mp4")

    def serve_slow(req, _count):
        req.send_response(200)
        req.send_header("Content-Type", "video/mp4")
        req.send_header("Content-Length", str(len(payload)))
        req.send_header("Connection", "close")
        req.end_headers()
        try:
            req.wfile.write(payload[:half])
            req.wfile.flush()
        except OSError:
            return
        in_flight.set()
        release_media.wait(timeout=15.0)

    media_server.add_route("/e2e-mid.mp4", serve_slow)

    state_dir = tmp_path / "mid_dl_close"
    dl_dir = state_dir / "dl"
    dl_dir.mkdir(parents=True)
    settings_file = state_dir / "settings.json"
    queue_file = state_dir / "queue.json"
    lock_file = state_dir / "queue.lock"
    log_file = state_dir / "logs" / "activity.log"
    repo_dir = os.path.dirname(os.path.abspath(gui.__file__))

    child_code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import youtube_downloader_gui as gui\n"
        "gui.SETTINGS_FILE = sys.argv[2]\n"
        "gui.QUEUE_FILE = sys.argv[3]\n"
        "gui.QUEUE_LOCK_FILE = sys.argv[4]\n"
        "gui.ACTIVITY_LOG_FILE = sys.argv[5]\n"
        "app = gui.YouTubeDownloaderApp()\n"
        "app.geometry('780x680+80+80')\n"
        "app.save_dir = sys.argv[6]\n"
        "orig_opts = app.get_ydl_opts\n"
        "def no_proxy(opts, sdir, idx):\n"
        "    d = orig_opts(opts, sdir, idx)\n"
        "    d['proxy'] = ''\n"
        "    return d\n"
        "app.get_ydl_opts = no_proxy\n"
        "app.check_quality_available = lambda opts, entries: True\n"
        "item = {'key': 0, 'index': 1, 'playlist': 'Mid', 'subdir': None,\n"
        "        'source_url': sys.argv[7],\n"
        "        'entry': {'webpage_url': sys.argv[7], 'title': 'Mid Close Video', 'duration': 15}}\n"
        "app.fetched_entries = [item]\n"
        "app.populate_video_list([item])\n"
        "def begin():\n"
        "    app.start_download()\n"
        "    poll()\n"
        "def poll():\n"
        "    with app.dl_cond:\n"
        "        pct = app.active_progress.get(0, 0.0)\n"
        "    if pct > 0.0 and app.winfo_viewable():\n"
        "        app.tk.call(app.protocol('WM_DELETE_WINDOW'))\n"
        "        return\n"
        "    app.after(30, poll)\n"
        "app.after(100, begin)\n"
        "app.after(15000, app.destroy)\n"
        "app.mainloop()\n"
    )

    try:
        res = subprocess.run(
            [
                sys.executable, "-c", child_code,
                repo_dir, str(settings_file), str(queue_file), str(lock_file), str(log_file),
                str(dl_dir), media_server.url("/e2e-mid"),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        release_media.set()

    assert res.returncode == 0, res.stderr
    assert in_flight.is_set()
    assert queue_file.is_file()
    saved = json.loads(queue_file.read_text(encoding="utf-8"))
    assert [it["entry"]["title"] for it in saved["items"]] == ["Mid Close Video"]
    assert saved["items"][0]["target"]["save_dir"] == str(dl_dir)
    assert "Error downloading Mid Close Video" not in log_file.read_text(encoding="utf-8")


def test_e2e_restore_three_playlists_seven_rows_draws_headers_and_checkbox_widgets(tmp_path):
    state_dir = tmp_path / "three_pl"
    dl_dir = state_dir / "dl"
    dl_dir.mkdir(parents=True)
    settings_file = state_dir / "settings.json"
    queue_file = state_dir / "queue.json"
    lock_file = state_dir / "queue.lock"
    log_file = state_dir / "logs" / "activity.log"
    repo_dir = os.path.dirname(os.path.abspath(gui.__file__))

    spec = [
        ("Playlist Alpha", "Playlist Alpha", 1, True),
        ("Playlist Alpha", "Playlist Alpha", 2, False),
        ("Playlist Beta", "Playlist Beta", 1, True),
        ("Playlist Beta", "Playlist Beta", 2, True),
        ("Playlist Beta", "Playlist Beta", 3, False),
        ("Playlist Gamma", "Playlist Gamma", 1, False),
        ("Playlist Gamma", "Playlist Gamma", 2, True),
    ]
    queue_items = [
        {
            "index": idx,
            "playlist": pl,
            "subdir": sub,
            "source_url": f"http://127.0.0.1/{sub.replace(' ', '_')}",
            "entry": {
                "webpage_url": f"http://127.0.0.1/v{n}",
                "title": f"Row {n}",
                "duration": 60 + n,
            },
            "checked": checked,
            "redownload": False,
            "target": None,
        }
        for n, (pl, sub, idx, checked) in enumerate(spec, start=1)
    ]
    queue_file.write_text(
        json.dumps({"version": 1, "items": queue_items, "pending_links": []}),
        encoding="utf-8",
    )

    child_code = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import customtkinter as ctk\n"
        "import youtube_downloader_gui as gui\n"
        "gui.SETTINGS_FILE = sys.argv[2]\n"
        "gui.QUEUE_FILE = sys.argv[3]\n"
        "gui.QUEUE_LOCK_FILE = sys.argv[4]\n"
        "gui.ACTIVITY_LOG_FILE = sys.argv[5]\n"
        "app = gui.YouTubeDownloaderApp()\n"
        "app.geometry('780x680+80+80')\n"
        "def check():\n"
        "    if app.winfo_viewable() and not app._render_active and len(app.video_list_rows) == 7:\n"
        "        children = app.video_list_frame.winfo_children()\n"
        "        headers = [w.cget('text') for w in children if isinstance(w, ctk.CTkLabel)]\n"
        "        row_frames = [w for w in children if isinstance(w, ctk.CTkFrame)]\n"
        "        checkbox_states = []\n"
        "        for rf in row_frames:\n"
        "            cbs = [c for c in rf.winfo_children() if isinstance(c, ctk.CTkCheckBox)]\n"
        "            assert len(cbs) == 1\n"
        "            checkbox_states.append(bool(cbs[0].get()))\n"
        "        out = {\n"
        "            'headers': headers,\n"
        "            'row_count': len(row_frames),\n"
        "            'checkbox_states': checkbox_states,\n"
        "            'button_text': app.main_action_btn.cget('text'),\n"
        "            'status_text': app.status_label.cget('text'),\n"
        "        }\n"
        "        print(json.dumps(out), flush=True)\n"
        "        app.tk.call(app.protocol('WM_DELETE_WINDOW'))\n"
        "        return\n"
        "    app.after(30, check)\n"
        "app.after(120, check)\n"
        "app.after(10000, app.destroy)\n"
        "app.mainloop()\n"
    )

    res = subprocess.run(
        [
            sys.executable, "-c", child_code,
            repo_dir, str(settings_file), str(queue_file), str(lock_file), str(log_file),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    observed = json.loads(res.stdout.strip().splitlines()[-1])
    assert observed["headers"] == ["Playlist Alpha", "Playlist Beta", "Playlist Gamma"]
    assert observed["row_count"] == 7
    assert observed["checkbox_states"] == [True, False, True, True, False, False, True]
    assert observed["button_text"] == "Download 4 videos"
    assert observed["status_text"] == "7 unfinished videos restored. Click Download to continue."


@pytest.mark.parametrize("window_open_delay_s", [0, 0.2], ids=["normal_start", "slow_window_open"])
def test_e2e_restore_pending_link_enter_loads_and_key_release_emptying_deletes_queue(
    tmp_path, media_server, sample_media, window_open_delay_s
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/e2e-enter", "Enter Loaded Video", "/e2e-enter.mp4")
    media_server.add_static("/e2e-enter.mp4", payload, "video/mp4")

    state_dir = tmp_path / "enter_restore"
    state_dir.mkdir()
    settings_file = state_dir / "settings.json"
    queue_file = state_dir / "queue.json"
    lock_file = state_dir / "queue.lock"
    log_file = state_dir / "logs" / "activity.log"
    repo_dir = os.path.dirname(os.path.abspath(gui.__file__))
    link_url = media_server.url("/e2e-enter")

    queue_file.write_text(
        json.dumps({"version": 1, "items": [], "pending_links": [link_url]}),
        encoding="utf-8",
    )

    child_code = (
        "import json, os, sys, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import youtube_downloader_gui as gui\n"
        "gui.SETTINGS_FILE = sys.argv[2]\n"
        "gui.QUEUE_FILE = sys.argv[3]\n"
        "gui.QUEUE_LOCK_FILE = sys.argv[4]\n"
        "gui.ACTIVITY_LOG_FILE = sys.argv[5]\n"
        "app = gui.YouTubeDownloaderApp()\n"
        "app.geometry('780x680+80+80')\n"
        "inner = app.url_entry._entry\n"
        "state = {'phase': 'init', 'has_key_release': False, 'focused_before_enter': False,\n"
        "         'deleted_while_open': False, 'titles': []}\n"
        "def start_enter():\n"
        "    if not app.winfo_viewable():\n"
        "        app.after(150, start_enter)\n"
        "        return\n"
        "    state['has_key_release'] = bool(inner.bind('<KeyRelease>'))\n"
        "    focused = app.focus_get()\n"
        "    state['focused_before_enter'] = (focused == inner)\n"
        "    focused.event_generate('<Return>', when='now')\n"
        "    state['phase'] = 'loading'\n"
        "    poll()\n"
        "def poll():\n"
        "    if state['phase'] == 'loading':\n"
        "        if not app.is_loading and len(app.fetched_entries) == 1:\n"
        "            state['titles'] = [it['entry']['title'] for it in app.fetched_entries]\n"
        "            app.clear_list()\n"
        "            state['phase'] = 'wait_cleared'\n"
        "    elif state['phase'] == 'wait_cleared':\n"
        "        if not os.path.exists(gui.QUEUE_FILE) and not app._queue_save_pending:\n"
        "            app._set_entry_text(sys.argv[6])\n"
        "            inner.event_generate('<KeyRelease>', when='now')\n"
        "            state['phase'] = 'wait_saved'\n"
        "    elif state['phase'] == 'wait_saved':\n"
        "        if os.path.isfile(gui.QUEUE_FILE) and not app._queue_save_pending:\n"
        "            app._set_entry_text('')\n"
        "            inner.event_generate('<KeyRelease>', when='now')\n"
        "            state['phase'] = 'wait_deleted'\n"
        "    elif state['phase'] == 'wait_deleted':\n"
        "        if not os.path.exists(gui.QUEUE_FILE) and app.winfo_viewable():\n"
        "            state['deleted_while_open'] = True\n"
        "            print(json.dumps(state), flush=True)\n"
        "            app.tk.call(app.protocol('WM_DELETE_WINDOW'))\n"
        "            return\n"
        "    app.after(30, poll)\n"
        "def timeout_dump():\n"
        "    print(json.dumps({**state, 'timed_out': True, 'focus': str(app.focus_get()),\n"
        "                      'is_loading': app.is_loading, 'entry': app.url_entry.get()}), flush=True)\n"
        "    app.destroy()\n"
        "app.after(150, start_enter)\n"
        "app.after(15000, timeout_dump)\n"
        "app.after(0, time.sleep, float(sys.argv[7]))\n"
        "app.mainloop()\n"
    )

    res = subprocess.run(
        [
            sys.executable, "-c", child_code,
            repo_dir, str(settings_file), str(queue_file), str(lock_file), str(log_file), link_url,
            str(window_open_delay_s),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    observed = json.loads(res.stdout.strip().splitlines()[-1])
    assert observed.get("timed_out") is not True, f"Timed out: {observed}"
    assert observed["has_key_release"] is True
    assert observed["focused_before_enter"] is True
    assert len(observed["titles"]) == 1
    assert "Enter Loaded Video" in observed["titles"][0]
    assert observed["deleted_while_open"] is True
