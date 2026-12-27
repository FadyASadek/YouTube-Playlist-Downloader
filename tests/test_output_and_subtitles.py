import errno
import gc
import os
import subprocess
import threading
import time
import pytest

import youtube_downloader_gui as gui
from conftest import FakeVar, FakeWidget, make_headless_app, make_video_item


def _extract_subtitle_text(video_path, tmp_dir, stream_index=0):
    os.makedirs(str(tmp_dir), exist_ok=True)
    out_srt = os.path.join(str(tmp_dir), f"extracted_{stream_index}.srt")
    res = subprocess.run(
        ["ffmpeg", "-y", "-i", str(video_path), "-map", f"0:s:{stream_index}", "-c:s", "srt", out_srt],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if res.returncode != 0 or not os.path.isfile(out_srt):
        return None
    return open(out_srt, encoding="utf-8").read()


@pytest.mark.parametrize(
    "base_title",
    [
        "01 - Foo",
        "01 - Lesson [Part 1] (HD)",
        "01 - شرح عربي [2026]｜الجزء الأول",
        "01 - Title with +parens(1) and $chars",
    ],
)
def test_find_subtitle_files_matches_literal_basename_and_excludes_similar_names(tmp_path, base_title):
    video = tmp_path / f"{base_title}.mkv"
    video.write_bytes(b"video")

    own_sub = tmp_path / f"{base_title}.en.srt"
    own_sub.write_text("own", encoding="utf-8")

    # Sibling / decoy files that share the same index or prefix
    for decoy in (
        f"{base_title}.bar.en.srt",
        f"{base_title} 2.en.srt",
        f"{base_title}.english.srt",
        f"{base_title}.ar.srt",
        f"{base_title}.srt",
        "01 - Completely Different.en.srt",
    ):
        (tmp_path / decoy).write_text("decoy", encoding="utf-8")

    # Directory whose name mimics a subtitle must also be ignored
    (tmp_path / f"{base_title}.en-US.srt").mkdir()

    found = gui.find_subtitle_files(str(video), "en")

    assert found == [str(own_sub)]


def test_find_subtitle_files_preserves_variant_and_format_preference_order(tmp_path):
    video = tmp_path / "01 - Pref [Test].mkv"
    video.write_bytes(b"video")

    candidates = [
        "01 - Pref [Test].ar-SA.vtt",
        "01 - Pref [Test].ar-SA.srt",
        "01 - Pref [Test].ar-orig.vtt",
        "01 - Pref [Test].ar-orig.srt",
        "01 - Pref [Test].ar.vtt",
        "01 - Pref [Test].ar.srt",
    ]
    for name in candidates:
        (tmp_path / name).write_text("sub", encoding="utf-8")

    found = gui.find_subtitle_files(str(video), "ar")

    assert [os.path.basename(p) for p in found] == [
        "01 - Pref [Test].ar.srt",
        "01 - Pref [Test].ar.vtt",
        "01 - Pref [Test].ar-orig.srt",
        "01 - Pref [Test].ar-orig.vtt",
        "01 - Pref [Test].ar-SA.srt",
        "01 - Pref [Test].ar-SA.vtt",
    ]


def test_find_subtitle_files_missing_directory_returns_empty(tmp_path):
    missing_video = tmp_path / "does_not_exist" / "01 - Video.mkv"
    assert gui.find_subtitle_files(str(missing_video), "en") == []
    assert gui.find_video_subtitle_files(str(missing_video)) == []


def test_find_video_subtitle_files_includes_bare_srt_and_protects_siblings(tmp_path):
    video = tmp_path / "01 - Foo [HD].mkv"
    video.write_bytes(b"video")

    owned = [
        "01 - Foo [HD].srt",
        "01 - Foo [HD].vtt",
        "01 - Foo [HD].ar.srt",
        "01 - Foo [HD].en-orig.vtt",
    ]
    protected = [
        "01 - Foo [HD].fr.srt",
        "01 - Foo [HD].es-419.vtt",
        "01 - Foo [HD].de.srt",
        "01 - Foo [HD].bar.en.srt",
        "01 - Foo [HD] 2.en.srt",
        "01 - Other.ar.srt",
    ]
    for name in owned + protected:
        (tmp_path / name).write_text("sub", encoding="utf-8")

    found = [os.path.basename(p) for p in gui.find_video_subtitle_files(str(video))]

    assert found == sorted(owned)


def test_audio_only_outtmpl_uses_ext_placeholder(tmp_path):
    app = make_headless_app(disable_proxy=False)
    opts = app.get_ydl_opts(gui.DownloadOptions(quality="Audio Only (MP3)"), str(tmp_path), 1)
    assert opts["outtmpl"].endswith("01 - %(title)s.%(ext)s")
    assert not opts["outtmpl"].endswith(".mp3")
    assert opts["final_ext"] == "mp3"


def test_stale_same_index_video_does_not_mask_failed_download_and_stays_untouched(
    tmp_path, media_server
):
    stale = tmp_path / "01 - Other.mkv"
    stale_bytes = b"STALE-PREEXISTING-VIDEO-BYTES"
    stale.write_bytes(stale_bytes)

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/missing-video"), title="Missing Video")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "failed"
    assert stale.read_bytes() == stale_bytes


def test_already_downloaded_video_triggers_post_hook_and_succeeds(
    tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/page-reuse", "Reusable", "/media-reuse.mp4")
    media_server.add_static("/media-reuse.mp4", payload, "video/mp4")

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/page-reuse"), title="Reusable")

    assert app.download_one(0, item, str(tmp_path), app.snapshot_download_options()) == "ok"
    assert app.download_one(0, item, str(tmp_path), app.snapshot_download_options()) == "ok"
    assert media_server.request_count("/media-reuse.mp4") == 1


def test_two_same_index_videos_in_one_folder_keep_only_their_own_subtitles(
    tmp_path, media_server, sample_media
):
    """Regression: two '01 - ...' videos in one folder previously stole and deleted each other's subtitles."""
    payload = sample_media["mp4_audio_bytes"]
    vtt_a = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nSUBTITLE_FOR_ALPHA_ONLY\n"
    vtt_b = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nSUBTITLE_FOR_BETA_ONLY\n"

    media_server.add_html_video("/vid-a", "Alpha [01]", "/media-a.mp4", subtitles=[("en", "/sub-a.vtt")])
    media_server.add_html_video("/vid-b", "Beta [01]", "/media-b.mp4", subtitles=[("en", "/sub-b.vtt")])
    media_server.add_static("/media-a.mp4", payload, "video/mp4")
    media_server.add_static("/media-b.mp4", payload, "video/mp4")
    media_server.add_static("/sub-a.vtt", vtt_a, "text/vtt")
    media_server.add_static("/sub-b.vtt", vtt_b, "text/vtt")

    dl_dir = tmp_path / "shared"
    dl_dir.mkdir()

    # Download Alpha without embedding so its sidecar .en.srt sits in the shared folder
    app_no_embed = make_headless_app(
        save_dir=dl_dir,
        quality="720p (FFmpeg)",
        subtitles=True,
        embed_subtitles=False,
        sub_lang="English Only",
    )
    item_a = make_video_item(0, 1, media_server.url("/vid-a"), title="Alpha [01]")
    assert app_no_embed.download_one(0, item_a, str(dl_dir), app_no_embed.snapshot_download_options()) == "ok"

    alpha_subs = [dl_dir / f for f in os.listdir(dl_dir) if f.endswith(".en.srt")]
    assert len(alpha_subs) == 1
    alpha_sub_bytes = alpha_subs[0].read_bytes()
    assert b"SUBTITLE_FOR_ALPHA_ONLY" in alpha_sub_bytes

    # Download Beta (also index 1) into the SAME folder with embedding enabled
    app_embed = make_headless_app(
        save_dir=dl_dir,
        quality="720p (FFmpeg)",
        subtitles=True,
        embed_subtitles=True,
        sub_lang="English Only",
    )
    item_b = make_video_item(1, 1, media_server.url("/vid-b"), title="Beta [01]")
    assert app_embed.download_one(1, item_b, str(dl_dir), app_embed.snapshot_download_options()) == "ok"

    # Alpha's sidecar subtitle survived untouched; Beta's own sidecar was cleaned up after embed
    remaining_subs = [f for f in os.listdir(dl_dir) if f.endswith((".srt", ".vtt"))]
    assert remaining_subs == [alpha_subs[0].name]
    assert alpha_subs[0].read_bytes() == alpha_sub_bytes

    beta_video = next(dl_dir / f for f in os.listdir(dl_dir) if "Beta" in f and f.endswith(".mp4"))
    beta_sub_text = _extract_subtitle_text(beta_video, tmp_path / "ext_b")
    assert beta_sub_text is not None and "SUBTITLE_FOR_BETA_ONLY" in beta_sub_text
    assert "SUBTITLE_FOR_ALPHA_ONLY" not in beta_sub_text

    # Now re-run Alpha with embedding enabled: embeds only Alpha's subtitle and removes only Alpha's sidecar
    assert app_embed.download_one(0, item_a, str(dl_dir), app_embed.snapshot_download_options()) == "ok"
    assert [f for f in os.listdir(dl_dir) if f.endswith((".srt", ".vtt"))] == []

    alpha_video = next(dl_dir / f for f in os.listdir(dl_dir) if "Alpha" in f and f.endswith(".mp4"))
    alpha_sub_text = _extract_subtitle_text(alpha_video, tmp_path / "ext_a")
    assert alpha_sub_text is not None and "SUBTITLE_FOR_ALPHA_ONLY" in alpha_sub_text
    assert "SUBTITLE_FOR_BETA_ONLY" not in alpha_sub_text


def test_auto_translate_keeps_bare_srt_copy_when_not_embedding(
    monkeypatch, tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    vtt = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nEnglish line\n"
    media_server.add_html_video("/trans-vid", "Translate [01]", "/trans.mp4", subtitles=[("en", "/trans.vtt")])
    media_server.add_static("/trans.mp4", payload, "video/mp4")
    media_server.add_static("/trans.vtt", vtt, "text/vtt")

    def fake_translate(src, dst, target="ar", progress_callback=None):
        with open(dst, "w", encoding="utf-8") as f:
            f.write("1\n00:00:00,000 --> 00:00:01,000\nسطر مترجم\n")
        return True

    monkeypatch.setattr(gui, "translate_srt_file", fake_translate)

    dl_dir = tmp_path / "keep_srt"
    app = make_headless_app(
        save_dir=dl_dir,
        quality="720p (FFmpeg)",
        subtitles=True,
        embed_subtitles=False,
        sub_lang="Arabic + English",
    )
    item = make_video_item(0, 1, media_server.url("/trans-vid"), title="Translate [01]")

    assert app.download_one(0, item, str(dl_dir), app.snapshot_download_options()) == "ok"
    video_file = next(dl_dir / f for f in os.listdir(dl_dir) if f.endswith(".mp4"))
    base = video_file.with_suffix("")
    assert (base.with_suffix(".ar.srt")).is_file()
    assert (base.with_suffix(".srt")).is_file()
    assert "سطر مترجم" in base.with_suffix(".srt").read_text(encoding="utf-8")


def test_embedded_subtitle_extraction_translate_and_bare_srt_cleanup_keep_working(
    monkeypatch, tmp_path, media_server, sample_media
):
    mkv_payload = sample_media["mkv_with_sub_bytes"]
    media_server.add_html_video("/emb-vid", "Course [01]", "/emb-vid.mkv")
    media_server.add_static("/emb-vid.mkv", mkv_payload, "video/x-matroska")

    def fake_translate(src, dst, target="ar", progress_callback=None):
        src_text = open(src, encoding="utf-8").read()
        assert "Embedded hello line" in src_text
        with open(dst, "w", encoding="utf-8") as f:
            f.write("1\n00:00:00,000 --> 00:00:00,500\nترجمة عربية تجريبية\n")
        return True

    monkeypatch.setattr(gui, "translate_srt_file", fake_translate)

    dl_dir = tmp_path / "fallback"
    dl_dir.mkdir()
    unrelated_sub = dl_dir / "01 - Unrelated.ar.srt"
    unrelated_sub.write_text("keep me", encoding="utf-8")

    app = make_headless_app(
        save_dir=dl_dir,
        quality="720p (FFmpeg)",
        subtitles=True,
        embed_subtitles=True,
        sub_lang="Arabic + English",
    )
    item = make_video_item(0, 1, media_server.url("/emb-vid"), title="Course [01]")

    outcome = app.download_one(0, item, str(dl_dir), app.snapshot_download_options())

    assert outcome == "ok"
    # Own .srt (bare), .ar.srt, and .en.srt were cleaned up after embed; unrelated survived
    remaining_subs = [f for f in os.listdir(dl_dir) if f.endswith((".srt", ".vtt"))]
    assert remaining_subs == ["01 - Unrelated.ar.srt"]

    mkv_files = [dl_dir / f for f in os.listdir(dl_dir) if f.endswith(".mkv")]
    assert len(mkv_files) == 1
    track0 = _extract_subtitle_text(mkv_files[0], tmp_path / "t0", stream_index=0)
    track1 = _extract_subtitle_text(mkv_files[0], tmp_path / "t1", stream_index=1)
    assert track0 is not None and "ترجمة عربية تجريبية" in track0
    assert track1 is not None and "Embedded hello line" in track1


def test_audio_only_conversion_succeeds_for_audio_and_fails_when_mp3_conversion_fails(
    tmp_path, media_server, sample_media
):
    media_server.add_html_video("/good-audio", "Good Song", "/good.mp4")
    media_server.add_static("/good.mp4", sample_media["mp4_audio_bytes"], "video/mp4")

    media_server.add_html_video("/bad-audio", "Silent Video", "/silent.mp4")
    media_server.add_static("/silent.mp4", sample_media["mp4_no_audio_bytes"], "video/mp4")

    ok_dir = tmp_path / "ok_mp3"
    fail_dir = tmp_path / "fail_mp3"

    app = make_headless_app(save_dir=ok_dir, quality="Audio Only (MP3)")
    ok_item = make_video_item(0, 1, media_server.url("/good-audio"), title="Good Song")
    fail_item = make_video_item(1, 1, media_server.url("/bad-audio"), title="Silent Video")

    assert app.download_one(0, ok_item, str(ok_dir), app.snapshot_download_options()) == "ok"
    mp3s = [f for f in os.listdir(ok_dir) if f.endswith(".mp3")]
    assert len(mp3s) == 1
    assert (ok_dir / mp3s[0]).stat().st_size > 0
    assert not any("Subtitles skipped for MP3" in line for line in app.logs)

    assert app.download_one(1, fail_item, str(fail_dir), app.snapshot_download_options()) == "failed"
    assert [f for f in os.listdir(fail_dir) if f.endswith(".mp3")] == []


def test_audio_only_second_run_reuses_existing_mp3_without_redownloading(
    tmp_path, media_server, sample_media
):
    media_server.add_html_video("/reuse-audio", "Cached Song", "/reuse-audio.mp4")
    media_server.add_static("/reuse-audio.mp4", sample_media["mp4_audio_bytes"], "video/mp4")

    app = make_headless_app(save_dir=tmp_path, quality="Audio Only (MP3)")
    item = make_video_item(0, 1, media_server.url("/reuse-audio"), title="Cached Song")

    assert app.download_one(0, item, str(tmp_path), app.snapshot_download_options()) == "ok"
    assert media_server.request_count("/reuse-audio.mp4") == 1
    mp3_files = [tmp_path / f for f in os.listdir(tmp_path) if f.endswith(".mp3")]
    assert len(mp3_files) == 1
    original_bytes = mp3_files[0].read_bytes()

    assert app.download_one(0, item, str(tmp_path), app.snapshot_download_options()) == "ok"
    assert media_server.request_count("/reuse-audio.mp4") == 1
    assert mp3_files[0].read_bytes() == original_bytes


def test_embed_subtitles_preserves_unembedded_language_sidecars(
    tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    vtt_en = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nEnglish embedded track\n"
    vtt_fr = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nSous-titre francais\n"
    media_server.add_html_video(
        "/all-lang-vid",
        "Polyglot",
        "/polyglot.mp4",
        subtitles=[("en", "/poly-en.vtt"), ("fr", "/poly-fr.vtt")],
    )
    media_server.add_static("/polyglot.mp4", payload, "video/mp4")
    media_server.add_static("/poly-en.vtt", vtt_en, "text/vtt")
    media_server.add_static("/poly-fr.vtt", vtt_fr, "text/vtt")

    dl_dir = tmp_path / "all_langs"
    app = make_headless_app(
        save_dir=dl_dir,
        quality="720p (FFmpeg)",
        subtitles=True,
        embed_subtitles=True,
        sub_lang="All Languages",
    )
    item = make_video_item(0, 1, media_server.url("/all-lang-vid"), title="Polyglot")

    assert app.download_one(0, item, str(dl_dir), app.snapshot_download_options()) == "ok"
    remaining_subs = sorted(f for f in os.listdir(dl_dir) if f.endswith((".srt", ".vtt")))
    assert len(remaining_subs) == 1
    assert remaining_subs[0].endswith(".fr.srt")
    assert "Sous-titre francais" in (dl_dir / remaining_subs[0]).read_text(encoding="utf-8")


def _staging_dirs_in(directory):
    return [name for name in os.listdir(directory) if name.startswith(".rd-")]


def test_redownload_replaces_existing_file_and_cleans_staging_and_blocks_next_normal_session(
    monkeypatch, tmp_path, media_server, sample_media
):
    old_payload = sample_media["mp4_no_audio_bytes"]
    new_payload = sample_media["mp4_audio_bytes"]
    assert old_payload != new_payload

    current_payload = {"data": old_payload}

    def serve_media(req, _count):
        body = current_payload["data"]
        req.send_response(200)
        req.send_header("Content-Type", "video/mp4")
        req.send_header("Content-Length", str(len(body)))
        req.send_header("Connection", "close")
        req.end_headers()
        req.wfile.write(body)

    media_server.add_html_video("/rd-vid", "Replace Me", "/rd-vid.mp4")
    media_server.add_route("/rd-vid.mp4", serve_media)

    dl_dir = tmp_path / "rd_ok"
    dl_dir.mkdir()
    app = make_headless_app(save_dir=dl_dir, quality="720p (FFmpeg)", parallel="1")
    app.update_video_status = gui.YouTubeDownloaderApp.update_video_status.__get__(app, gui.YouTubeDownloaderApp)
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda opts, entries: True
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)

    item = make_video_item(0, 1, media_server.url("/rd-vid"), title="Replace Me")
    app.fetched_entries = [item]
    app.video_list_titles = {0: "01 - Replace Me"}
    app.video_list_vars = {0: FakeVar(True)}
    app.video_list_checks = {0: FakeWidget(state="normal")}
    app.video_list_status_labels = {0: FakeWidget()}

    # Session 1: initial download writes old_payload
    app.start_download()
    app.download_thread.join(timeout=10.0)
    mp4s = [dl_dir / f for f in os.listdir(dl_dir) if f.endswith(".mp4")]
    assert len(mp4s) == 1
    target_file = mp4s[0]
    assert target_file.read_bytes() == old_payload
    assert media_server.request_count("/rd-vid.mp4") == 1
    assert app.video_list_vars[0].get() is False
    assert app.video_list_checks[0].config["state"] == "normal"

    # Server now returns updated payload; tick finished row and confirm redownload
    current_payload["data"] = new_payload
    app.video_list_vars[0].set(True)
    app.redownload_selected()
    app.download_thread.join(timeout=10.0)

    assert [f for f in os.listdir(dl_dir) if f.endswith(".mp4")] == [target_file.name]
    assert target_file.read_bytes() == new_payload
    assert media_server.request_count("/rd-vid.mp4") == 2
    assert _staging_dirs_in(dl_dir) == []
    assert app.redownload_keys == set()
    assert app.video_list_vars[0].get() is False

    # Second normal session makes ZERO new requests even if var is forced True
    app.video_list_vars[0].set(True)
    app.start_download()
    assert media_server.request_count("/rd-vid.mp4") == 2


def test_redownload_failures_preserve_old_file_byte_for_byte_and_remove_staging(
    monkeypatch, tmp_path, media_server, sample_media, fast_retries
):
    old_bytes = b"ORIGINAL-GOOD-VIDEO-CONTENT-MUST-SURVIVE"
    dl_dir = tmp_path / "safe"
    dl_dir.mkdir()
    existing = dl_dir / "01 - Protected (1).mp4"
    existing.write_bytes(old_bytes)

    # Case 1: HTTP failure keeps old bytes, removes staging, keeps key in redownload_keys
    media_server.add_html_video("/rd-404", "Protected", "/rd-404.mp4")
    media_server.add_status_sequence("/rd-404.mp4", [404])
    app1 = make_headless_app(save_dir=dl_dir, quality="720p (FFmpeg)")
    with app1.dl_cond:
        app1.completed_keys = {0}
        app1.redownload_keys = {0}
    item1 = make_video_item(0, 1, media_server.url("/rd-404"), title="Protected")
    assert app1.download_one(0, item1, str(dl_dir), app1.snapshot_download_options()) == "failed"
    assert existing.read_bytes() == old_bytes
    assert _staging_dirs_in(dl_dir) == []
    assert 0 in app1.redownload_keys

    # Case 2: Cancel mid-download keeps old bytes, removes staging, keeps key in redownload_keys
    first_drop = threading.Event()
    media_server.add_html_video("/rd-cancel", "Protected", "/rd-cancel.mp4")
    media_server.add_flaky_media(
        "/rd-cancel.mp4",
        sample_media["mp4_audio_bytes"],
        drop_attempts=50,
        bytes_before_drop=512,
        on_attempt=lambda n: first_drop.set() if n == 1 else None,
    )
    app2 = make_headless_app(save_dir=dl_dir, quality="720p (FFmpeg)")
    with app2.dl_cond:
        app2.completed_keys = {0}
        app2.redownload_keys = {0}
    item2 = make_video_item(0, 1, media_server.url("/rd-cancel"), title="Protected")

    orig_max_sleep = gui.RETRY_MAX_SLEEP
    gui.RETRY_MAX_SLEEP = 10
    try:
        def cancel_soon():
            assert first_drop.wait(timeout=5.0)
            time.sleep(0.05)
            app2.cancel_event.set()

        stopper = threading.Thread(target=cancel_soon, daemon=True)
        stopper.start()
        outcome2 = app2.download_one(0, item2, str(dl_dir), app2.snapshot_download_options())
        stopper.join(timeout=2.0)
    finally:
        gui.RETRY_MAX_SLEEP = orig_max_sleep

    assert outcome2 == "cancelled"
    assert existing.read_bytes() == old_bytes
    assert _staging_dirs_in(dl_dir) == []
    assert 0 in app2.redownload_keys

    # Case 3: Disk full (ENOSPC) during redownload keeps old bytes and removes staging
    app3 = make_headless_app(save_dir=dl_dir, quality="720p (FFmpeg)")
    with app3.dl_cond:
        app3.completed_keys = {0}
        app3.redownload_keys = {0}

    def fail_enospc(key, item, work_dir, options):
        # Write a partial file inside staging to prove finally cleans it too
        (tmp_path / "safe" / os.path.basename(work_dir) / "partial.part").write_bytes(b"half")
        raise OSError(errno.ENOSPC, "No space left on device")

    app3._download_media = fail_enospc
    assert app3.download_one(0, item1, str(dl_dir), app3.snapshot_download_options()) == "disk_full"
    assert existing.read_bytes() == old_bytes
    assert _staging_dirs_in(dl_dir) == []
    assert 0 in app3.redownload_keys


def test_redownload_locked_target_retries_then_keeps_old_file_and_handles_cancel_and_sidecars(
    monkeypatch, tmp_path, media_server, sample_media
):
    old_bytes = b"LOCKED-OLD-VIDEO"
    new_bytes = sample_media["mp4_audio_bytes"]
    vtt = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nNew subtitle line\n"
    media_server.add_html_video("/rd-lock", "Locked", "/rd-lock.mp4", subtitles=[("en", "/rd-lock.vtt")])
    media_server.add_static("/rd-lock.mp4", new_bytes, "video/mp4")
    media_server.add_static("/rd-lock.vtt", vtt, "text/vtt")

    dl_dir = tmp_path / "locked_dir"
    dl_dir.mkdir()
    target = dl_dir / "01 - Locked (1).mp4"
    target.write_bytes(old_bytes)

    # Case 1: Persistent PermissionError on the target file exhausts retries, keeps old file, moves no sidecars
    monkeypatch.setattr(gui, "REPLACE_RETRY_DELAY", 0.0)
    replace_attempts = {"n": 0}
    real_replace = os.replace
    target_abs = os.path.abspath(str(target))

    def always_locked(src, dst):
        if os.path.abspath(dst) == target_abs:
            replace_attempts["n"] += 1
            raise PermissionError("file open in another program")
        return real_replace(src, dst)

    monkeypatch.setattr(gui.os, "replace", always_locked)
    app1 = make_headless_app(
        save_dir=dl_dir, quality="720p (FFmpeg)", subtitles=True, embed_subtitles=False, sub_lang="English Only"
    )
    with app1.dl_cond:
        app1.completed_keys = {0}
        app1.redownload_keys = {0}
    item = make_video_item(0, 1, media_server.url("/rd-lock"), title="Locked")

    assert app1.download_one(0, item, str(dl_dir), app1.snapshot_download_options()) == "failed"
    assert replace_attempts["n"] == 1 + gui.REPLACE_MAX_RETRIES == 4
    assert target.read_bytes() == old_bytes
    assert [f for f in os.listdir(dl_dir) if f.endswith(".srt")] == []
    assert _staging_dirs_in(dl_dir) == []
    assert any("open in another program" in line.lower() for line in app1.logs)
    assert 0 in app1.redownload_keys

    # Case 2: Cancel interrupts PermissionError retry wait promptly
    monkeypatch.setattr(gui, "REPLACE_RETRY_DELAY", 10.0)
    first_try = threading.Event()

    def locked_then_signal(src, dst):
        if os.path.abspath(dst) == target_abs:
            first_try.set()
            raise PermissionError("still open")
        return real_replace(src, dst)

    monkeypatch.setattr(gui.os, "replace", locked_then_signal)
    app2 = make_headless_app(save_dir=dl_dir, quality="720p (FFmpeg)")
    with app2.dl_cond:
        app2.completed_keys = {0}
        app2.redownload_keys = {0}

    def trigger_cancel():
        assert first_try.wait(timeout=5.0)
        time.sleep(0.05)
        app2.cancel_event.set()

    canceller = threading.Thread(target=trigger_cancel, daemon=True)
    canceller.start()
    start = time.monotonic()
    outcome2 = app2.download_one(0, item, str(dl_dir), app2.snapshot_download_options())
    elapsed = time.monotonic() - start
    canceller.join(timeout=2.0)

    assert outcome2 == "cancelled"
    assert elapsed < 2.0
    assert target.read_bytes() == old_bytes
    assert _staging_dirs_in(dl_dir) == []

    # Case 3: Transient PermissionError on media succeeds on retry; locked sidecar logs and does NOT fail video;
    # partial files in staging are never moved
    monkeypatch.setattr(gui, "REPLACE_RETRY_DELAY", 0.0)
    media_tries = {"n": 0}
    dl_dir_abs = os.path.abspath(str(dl_dir))

    def flaky_replace(src, dst):
        dst_abs = os.path.abspath(dst)
        if dst_abs == target_abs:
            media_tries["n"] += 1
            if media_tries["n"] < 3:
                raise PermissionError("transient lock")
            return real_replace(src, dst)
        if os.path.dirname(dst_abs) == dl_dir_abs and dst_abs.endswith(".srt"):
            raise PermissionError("sidecar locked")
        return real_replace(src, dst)

    monkeypatch.setattr(gui.os, "replace", flaky_replace)
    app3 = make_headless_app(
        save_dir=dl_dir, quality="720p (FFmpeg)", subtitles=True, embed_subtitles=False, sub_lang="English Only"
    )
    orig_download_media = app3._download_media

    def download_plus_junk(key, it, work_dir, opts):
        outcome, path = orig_download_media(key, it, work_dir, opts)
        # Drop a fake .part file in staging to verify it is NOT moved into target_dir
        (tmp_path / "locked_dir" / os.path.basename(work_dir) / "01 - Locked (1).en.vtt.part").write_bytes(b"junk")
        return outcome, path

    app3._download_media = download_plus_junk
    with app3.dl_cond:
        app3.completed_keys = {0}
        app3.redownload_keys = {0}

    assert app3.download_one(0, item, str(dl_dir), app3.snapshot_download_options()) == "ok"
    assert media_tries["n"] == 3
    assert target.read_bytes() == new_bytes
    assert not any(name.endswith(".part") for name in os.listdir(dl_dir))
    assert any("could not move subtitle file" in line.lower() for line in app3.logs)
    assert _staging_dirs_in(dl_dir) == []
    assert app3.redownload_keys == set()


def test_redownload_subtitles_and_embedding_work_through_staging(
    tmp_path, media_server, sample_media
):
    old_bytes = sample_media["mp4_no_audio_bytes"]
    new_bytes = sample_media["mp4_audio_bytes"]
    vtt_en = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nSTAGED_EMBED_SUBTITLE\n"
    vtt_fr = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nSTAGED_FRENCH_SIDECAR\n"

    media_server.add_html_video(
        "/rd-sub",
        "Sub Staged",
        "/rd-sub.mp4",
        subtitles=[("en", "/rd-en.vtt"), ("fr", "/rd-fr.vtt")],
    )
    media_server.add_static("/rd-sub.mp4", new_bytes, "video/mp4")
    media_server.add_static("/rd-en.vtt", vtt_en, "text/vtt")
    media_server.add_static("/rd-fr.vtt", vtt_fr, "text/vtt")

    dl_dir = tmp_path / "staged_sub"
    dl_dir.mkdir()
    existing = dl_dir / "01 - Sub Staged (1).mp4"
    existing.write_bytes(old_bytes)

    app = make_headless_app(
        save_dir=dl_dir,
        quality="720p (FFmpeg)",
        subtitles=True,
        embed_subtitles=True,
        sub_lang="All Languages",
    )
    with app.dl_cond:
        app.completed_keys = {0}
        app.redownload_keys = {0}
    item = make_video_item(0, 1, media_server.url("/rd-sub"), title="Sub Staged")

    assert app.download_one(0, item, str(dl_dir), app.snapshot_download_options()) == "ok"
    assert _staging_dirs_in(dl_dir) == []
    assert existing.read_bytes() != old_bytes

    embedded = _extract_subtitle_text(existing, tmp_path / "ext_staged")
    assert embedded is not None and "STAGED_EMBED_SUBTITLE" in embedded
    # English sidecar was cleaned after embedding; French sidecar moved from staging to target
    remaining_subs = sorted(f for f in os.listdir(dl_dir) if f.endswith((".srt", ".vtt")))
    assert remaining_subs == ["01 - Sub Staged (1).fr.srt"]
    assert "STAGED_FRENCH_SIDECAR" in (dl_dir / remaining_subs[0]).read_text(encoding="utf-8")


def test_redownload_staging_cleanup_collects_handle_cycle_and_logs_unclosable_handle(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(gui, "STAGING_CLEANUP_RETRY_DELAY", 0.01, raising=False)
    old_bytes = b"KEEP-OLD-BYTES"
    dl_dir = tmp_path / "cleanup_cycles"
    dl_dir.mkdir()
    existing = dl_dir / "01 - Cycle.mp4"
    existing.write_bytes(old_bytes)
    item = make_video_item(0, 1, "http://127.0.0.1/cycle", title="Cycle")

    # 1) Real open file handle held in a reference cycle is released via gc.collect() and folder is removed
    app1 = make_headless_app(save_dir=dl_dir, quality="720p (FFmpeg)")
    with app1.dl_cond:
        app1.completed_keys = {0}
        app1.redownload_keys = {0}

    def cancel_with_handle_cycle(key, it, work_dir, opts):
        part_path = os.path.join(work_dir, "01 - Cycle.mp4.part")
        handle = open(part_path, "wb")
        handle.write(b"partial-hls-bytes")
        handle.flush()
        cycle = []
        cycle.append(cycle)
        cycle.append(handle)
        del handle, cycle
        raise gui.CancelDownloadException("Download cancelled by user.")

    app1._download_media = cancel_with_handle_cycle
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        outcome1 = app1.download_one(0, item, str(dl_dir), app1.snapshot_download_options())
    finally:
        if gc_was_enabled:
            gc.enable()

    assert outcome1 == "cancelled"
    assert existing.read_bytes() == old_bytes
    assert _staging_dirs_in(dl_dir) == []

    # 2) Handle that never closes logs one line with the folder path and never raises or alters result
    app2 = make_headless_app(save_dir=dl_dir, quality="720p (FFmpeg)")
    with app2.dl_cond:
        app2.completed_keys = {0}
        app2.redownload_keys = {0}

    kept_open = []
    seen_staging = []

    def fail_with_live_handle(key, it, work_dir, opts):
        seen_staging.append(work_dir)
        handle = open(os.path.join(work_dir, "still_open.part"), "wb")
        handle.write(b"locked")
        handle.flush()
        kept_open.append(handle)
        return "failed", "simulated failure"

    app2._download_media = fail_with_live_handle
    try:
        outcome2 = app2.download_one(0, item, str(dl_dir), app2.snapshot_download_options())
        assert outcome2 == "failed"
        assert existing.read_bytes() == old_bytes
        matching_logs = [line for line in app2.logs if seen_staging[0] in line]
        assert len(matching_logs) == 1
    finally:
        for h in kept_open:
            h.close()


def test_redownload_cancelled_hls_removes_staging_and_preserves_old_file(
    tmp_path, media_server, sample_media
):
    seg_path = tmp_path / "seg.ts"
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(sample_media["mp4_audio_path"]),
            "-c", "copy", "-f", "mpegts",
            str(seg_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    seg_bytes = seg_path.read_bytes()

    playlist = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:2\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        "#EXTINF:1.5,\n/hls/seg0.ts\n"
        "#EXTINF:1.5,\n/hls/seg1.ts\n"
        "#EXTINF:1.5,\n/hls/seg2.ts\n"
        "#EXTINF:1.5,\n/hls/seg3.ts\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")

    dl_dir = tmp_path / "hls_rd"
    dl_dir.mkdir()
    old_bytes = b"ORIGINAL-HLS-VIDEO-BYTES"
    existing = dl_dir / "01 - index.mp4"
    existing.write_bytes(old_bytes)

    app = make_headless_app(save_dir=dl_dir, quality="720p (FFmpeg)")
    with app.dl_cond:
        app.completed_keys = {0}
        app.redownload_keys = {0}

    def serve_seg_and_cancel(req, _count):
        app.cancel_event.set()
        req.send_response(200)
        req.send_header("Content-Type", "video/mp2t")
        req.send_header("Content-Length", str(len(seg_bytes)))
        req.send_header("Connection", "close")
        req.end_headers()
        try:
            req.wfile.write(seg_bytes)
        except OSError:
            pass

    media_server.add_static("/hls/index.m3u8", playlist, "application/vnd.apple.mpegurl")
    media_server.add_static("/hls/seg0.ts", seg_bytes, "video/mp2t")
    media_server.add_route("/hls/seg1.ts", serve_seg_and_cancel)
    media_server.add_static("/hls/seg2.ts", seg_bytes, "video/mp2t")
    media_server.add_static("/hls/seg3.ts", seg_bytes, "video/mp2t")

    item = make_video_item(0, 1, media_server.url("/hls/index.m3u8"), title="index")
    outcome = app.download_one(0, item, str(dl_dir), app.snapshot_download_options())

    assert outcome == "cancelled"
    assert media_server.request_count("/hls/seg0.ts") >= 1
    assert media_server.request_count("/hls/seg1.ts") >= 1
    assert existing.read_bytes() == old_bytes
    assert _staging_dirs_in(dl_dir) == []


def test_redownload_keeps_old_file_when_translation_or_embedding_fails_but_allows_no_subtitles(
    monkeypatch, tmp_path, media_server, sample_media
):
    old_bytes = b"EXISTING-GOOD-VIDEO-BEFORE-SUB-FAIL"
    new_bytes = sample_media["mp4_audio_bytes"]
    vtt_en = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nEnglish line\n"
    media_server.add_html_video("/subfail", "SubFail", "/subfail.mp4", subtitles=[("en", "/subfail.vtt")])
    media_server.add_static("/subfail.mp4", new_bytes, "video/mp4")
    media_server.add_static("/subfail.vtt", vtt_en, "text/vtt")
    media_server.add_html_video("/nosub", "NoSub", "/nosub.mp4")
    media_server.add_static("/nosub.mp4", new_bytes, "video/mp4")

    # 1) Redownload fails and keeps old file when subtitle translation fails
    dl_trans = tmp_path / "rd_trans_fail"
    dl_trans.mkdir()
    old_trans = dl_trans / "01 - SubFail (1).mp4"
    old_trans.write_bytes(old_bytes)
    monkeypatch.setattr(gui, "translate_srt_file", lambda *a, **kw: False)
    app_trans = make_headless_app(
        save_dir=dl_trans, quality="720p (FFmpeg)", subtitles=True, embed_subtitles=False, sub_lang="Arabic + English"
    )
    with app_trans.dl_cond:
        app_trans.completed_keys = {0}
        app_trans.redownload_keys = {0}
    item_sub = make_video_item(0, 1, media_server.url("/subfail"), title="SubFail")
    assert app_trans.download_one(0, item_sub, str(dl_trans), app_trans.snapshot_download_options()) == "failed"
    assert old_trans.read_bytes() == old_bytes
    assert [f for f in os.listdir(dl_trans) if f.endswith(".srt")] == []
    assert _staging_dirs_in(dl_trans) == []
    assert 0 in app_trans.redownload_keys
    assert (0, "failed", None) in app_trans.status_updates
    assert any("old file" in line.lower() for line in app_trans.logs)

    # 2) Redownload fails and keeps old file when subtitle embedding fails
    dl_embed = tmp_path / "rd_embed_fail"
    dl_embed.mkdir()
    old_embed = dl_embed / "01 - SubFail (1).mp4"
    old_embed.write_bytes(old_bytes)
    monkeypatch.setattr(gui, "embed_subtitles_to_video", lambda *a, **kw: False)
    app_embed = make_headless_app(
        save_dir=dl_embed, quality="720p (FFmpeg)", subtitles=True, embed_subtitles=True, sub_lang="English Only"
    )
    with app_embed.dl_cond:
        app_embed.completed_keys = {0}
        app_embed.redownload_keys = {0}
    assert app_embed.download_one(0, item_sub, str(dl_embed), app_embed.snapshot_download_options()) == "failed"
    assert old_embed.read_bytes() == old_bytes
    assert [f for f in os.listdir(dl_embed) if f.endswith(".srt")] == []
    assert _staging_dirs_in(dl_embed) == []
    assert 0 in app_embed.redownload_keys
    assert (0, "failed", None) in app_embed.status_updates
    assert any("old file" in line.lower() for line in app_embed.logs)

    # 3) Normal downloads still succeed and keep the video when translation or embedding fails
    dl_norm = tmp_path / "normal_sub_fail"
    dl_norm.mkdir()
    app_norm = make_headless_app(
        save_dir=dl_norm, quality="720p (FFmpeg)", subtitles=True, embed_subtitles=True, sub_lang="Arabic + English"
    )
    assert app_norm.download_one(0, item_sub, str(dl_norm), app_norm.snapshot_download_options()) == "ok"
    assert (dl_norm / "01 - SubFail (1).mp4").read_bytes() == new_bytes

    # 4) "No subtitles exist for this video" is NOT a failure for a redownload
    dl_nosub = tmp_path / "rd_nosub"
    dl_nosub.mkdir()
    old_nosub = dl_nosub / "01 - NoSub (1).mp4"
    old_nosub.write_bytes(old_bytes)
    app_nosub = make_headless_app(
        save_dir=dl_nosub, quality="720p (FFmpeg)", subtitles=True, embed_subtitles=True, sub_lang="Arabic + English"
    )
    with app_nosub.dl_cond:
        app_nosub.completed_keys = {0}
        app_nosub.redownload_keys = {0}
    item_nosub = make_video_item(0, 1, media_server.url("/nosub"), title="NoSub")
    assert app_nosub.download_one(0, item_nosub, str(dl_nosub), app_nosub.snapshot_download_options()) == "ok"
    assert old_nosub.read_bytes() == new_bytes
    assert app_nosub.redownload_keys == set()
    assert _staging_dirs_in(dl_nosub) == []


def test_redownload_finishes_moving_sidecars_and_returns_ok_when_cancelled_after_media_replace(
    monkeypatch, tmp_path, media_server, sample_media
):
    old_bytes = b"OLD-VIDEO-BEFORE-SIDE-CANCEL"
    new_bytes = sample_media["mp4_audio_bytes"]
    vtt_en = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nEnglish sidecar\n"
    vtt_fr = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nFrench sidecar\n"
    media_server.add_html_video(
        "/rd-postcancel",
        "PostCancel",
        "/rd-postcancel.mp4",
        subtitles=[("en", "/pc-en.vtt"), ("fr", "/pc-fr.vtt")],
    )
    media_server.add_static("/rd-postcancel.mp4", new_bytes, "video/mp4")
    media_server.add_static("/pc-en.vtt", vtt_en, "text/vtt")
    media_server.add_static("/pc-fr.vtt", vtt_fr, "text/vtt")

    dl_dir = tmp_path / "post_cancel"
    dl_dir.mkdir()
    target = dl_dir / "01 - PostCancel (1).mp4"
    target.write_bytes(old_bytes)
    target_abs = os.path.abspath(str(target))
    real_replace = os.replace

    # Cancel right AFTER media file has been replaced: all sidecars still move and outcome is 'ok'
    app1 = make_headless_app(
        save_dir=dl_dir, quality="720p (FFmpeg)", subtitles=True, embed_subtitles=False, sub_lang="All Languages"
    )
    with app1.dl_cond:
        app1.completed_keys = {0}
        app1.redownload_keys = {0}

    def replace_then_cancel(src, dst):
        real_replace(src, dst)
        if os.path.abspath(dst) == target_abs:
            app1.cancel_event.set()

    monkeypatch.setattr(gui.os, "replace", replace_then_cancel)
    item = make_video_item(0, 1, media_server.url("/rd-postcancel"), title="PostCancel")
    outcome1 = app1.download_one(0, item, str(dl_dir), app1.snapshot_download_options())

    assert outcome1 == "ok"
    assert target.read_bytes() == new_bytes
    assert sorted(f for f in os.listdir(dl_dir) if f.endswith(".srt")) == [
        "01 - PostCancel (1).en.srt",
        "01 - PostCancel (1).fr.srt",
    ]
    assert app1.redownload_keys == set()
    assert 0 in app1.completed_keys
    assert _staging_dirs_in(dl_dir) == []

    # Cancel BEFORE media file is replaced still aborts and keeps old file untouched
    dl_dir2 = tmp_path / "pre_cancel"
    dl_dir2.mkdir()
    target2 = dl_dir2 / "01 - PostCancel (1).mp4"
    target2.write_bytes(old_bytes)
    app2 = make_headless_app(
        save_dir=dl_dir2, quality="720p (FFmpeg)", subtitles=True, embed_subtitles=False, sub_lang="All Languages"
    )
    with app2.dl_cond:
        app2.completed_keys = {0}
        app2.redownload_keys = {0}

    monkeypatch.setattr(gui.os, "replace", real_replace)
    orig_move = app2._move_staged_outputs

    def cancel_before_move(staged_path, tdir, title):
        app2.cancel_event.set()
        return orig_move(staged_path, tdir, title)

    app2._move_staged_outputs = cancel_before_move
    outcome2 = app2.download_one(0, item, str(dl_dir2), app2.snapshot_download_options())

    assert outcome2 == "cancelled"
    assert target2.read_bytes() == old_bytes
    assert [f for f in os.listdir(dl_dir2) if f.endswith(".srt")] == []
    assert 0 in app2.redownload_keys
    assert _staging_dirs_in(dl_dir2) == []


def test_retry_after_failed_redownload_replaces_file_without_repeating_finished_sibling(
    monkeypatch, tmp_path, media_server, sample_media, fast_retries
):
    old_bytes = sample_media["mp4_no_audio_bytes"]
    new_bytes = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/s-keep", "Keep Done", "/s-keep.mp4")
    media_server.add_static("/s-keep.mp4", old_bytes, "video/mp4")
    media_server.add_html_video("/s-redo", "Redo Flaky", "/s-redo.mp4")
    media_server.add_status_sequence("/s-redo.mp4", [200, 404, 200], payload=new_bytes)

    dl_dir = tmp_path / "retry_rd"
    dl_dir.mkdir()
    app = make_headless_app(save_dir=dl_dir, quality="720p (FFmpeg)", parallel="1")
    app.update_video_status = gui.YouTubeDownloaderApp.update_video_status.__get__(app, gui.YouTubeDownloaderApp)
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda opts, entries: True

    items = [
        make_video_item(0, 1, media_server.url("/s-keep"), title="Keep Done"),
        make_video_item(1, 2, media_server.url("/s-redo"), title="Redo Flaky"),
    ]
    app.fetched_entries = items
    app.video_list_titles = {0: "01 - Keep Done", 1: "02 - Redo Flaky"}
    app.video_list_vars = {0: FakeVar(True), 1: FakeVar(True)}
    app.video_list_checks = {0: FakeWidget(state="normal"), 1: FakeWidget(state="normal")}
    app.video_list_status_labels = {0: FakeWidget(), 1: FakeWidget()}

    # Session 1: both succeed; replace file 1 on disk with old marker bytes to prove replacement
    app.start_download()
    app.download_thread.join(timeout=10.0)
    redo_file = next(dl_dir / f for f in os.listdir(dl_dir) if "Redo Flaky" in f and f.endswith(".mp4"))
    redo_file.write_bytes(old_bytes)
    assert media_server.request_count("/s-keep.mp4") == 1
    assert media_server.request_count("/s-redo.mp4") == 1

    # Redownload item 1 -> hits 404 -> fails, old bytes preserved, stays in redownload_keys
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda title=None, *a, **kw: title == "Download Again")
    app.video_list_vars[1].set(True)
    app.redownload_selected()
    app.download_thread.join(timeout=10.0)
    assert redo_file.read_bytes() == old_bytes
    assert 1 in app.redownload_keys
    assert [k for k, _ in app.failed_videos] == [1]
    assert media_server.request_count("/s-keep.mp4") == 1
    assert media_server.request_count("/s-redo.mp4") == 2

    # Retry (normal Download or Retry prompt) repeats item 1 as a redownload and replaces bytes,
    # while finished sibling item 0 gets zero requests
    app.start_download(specific_entries=list(app.failed_videos))
    app.download_thread.join(timeout=10.0)
    assert redo_file.read_bytes() == new_bytes
    assert media_server.request_count("/s-keep.mp4") == 1
    assert media_server.request_count("/s-redo.mp4") == 3
    assert app.redownload_keys == set()
    assert _staging_dirs_in(dl_dir) == []


def test_redownload_joins_running_session_and_replaces_earlier_finished_file(
    monkeypatch, tmp_path, media_server, sample_media
):
    old_bytes = sample_media["mp4_no_audio_bytes"]
    new_bytes = sample_media["mp4_audio_bytes"]
    v1_started = threading.Event()
    release_v1 = threading.Event()
    v0_payload = {"data": old_bytes}

    def serve_v0(req, _count):
        body = v0_payload["data"]
        req.send_response(200)
        req.send_header("Content-Type", "video/mp4")
        req.send_header("Content-Length", str(len(body)))
        req.send_header("Connection", "close")
        req.end_headers()
        req.wfile.write(body)

    def serve_v1(req, _count):
        v1_started.set()
        release_v1.wait(timeout=10.0)
        req.send_response(200)
        req.send_header("Content-Type", "video/mp4")
        req.send_header("Content-Length", str(len(new_bytes)))
        req.send_header("Connection", "close")
        req.end_headers()
        req.wfile.write(new_bytes)

    media_server.add_html_video("/join-v0", "First Done", "/join-v0.mp4")
    media_server.add_route("/join-v0.mp4", serve_v0)
    media_server.add_html_video("/join-v1", "Slow Second", "/join-v1.mp4")
    media_server.add_route("/join-v1.mp4", serve_v1)

    dl_dir = tmp_path / "join_rd"
    dl_dir.mkdir()
    app = make_headless_app(save_dir=dl_dir, quality="720p (FFmpeg)", parallel="1")
    app.update_video_status = gui.YouTubeDownloaderApp.update_video_status.__get__(app, gui.YouTubeDownloaderApp)
    monkeypatch.setattr(gui, "ensure_ffmpeg_in_path", lambda: True)
    app.check_quality_available = lambda opts, entries: True
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)

    items = [
        make_video_item(0, 1, media_server.url("/join-v0"), title="First Done"),
        make_video_item(1, 2, media_server.url("/join-v1"), title="Slow Second"),
    ]
    app.fetched_entries = items
    app.video_list_titles = {0: "01 - First Done", 1: "02 - Slow Second"}
    app.video_list_vars = {0: FakeVar(True), 1: FakeVar(True)}
    app.video_list_checks = {0: FakeWidget(state="normal"), 1: FakeWidget(state="normal")}
    app.video_list_status_labels = {0: FakeWidget(), 1: FakeWidget()}

    # Start session: v0 finishes quickly, then worker blocks on v1
    app.start_download()
    assert v1_started.wait(timeout=10.0)
    v0_file = next(dl_dir / f for f in os.listdir(dl_dir) if "First Done" in f and f.endswith(".mp4"))
    assert v0_file.read_bytes() == old_bytes
    assert 0 in app.completed_keys

    # While v1 is still running in the SAME session, update v0 payload and redownload v0
    v0_payload["data"] = new_bytes
    app.video_list_vars[0].set(True)
    app.update_action_buttons()
    assert app.redownload_btn.visible is True
    assert app.redownload_btn.cget("text") == "Download again (1)"

    app.redownload_selected()
    # Immediately hidden even while joining a running session
    assert app.redownload_btn.visible is False
    assert 0 in app.redownload_keys

    release_v1.set()
    app.download_thread.join(timeout=10.0)

    v1_file = next(dl_dir / f for f in os.listdir(dl_dir) if "Slow Second" in f and f.endswith(".mp4"))
    assert v0_file.read_bytes() == new_bytes
    assert v1_file.read_bytes() == new_bytes
    assert media_server.request_count("/join-v0.mp4") == 2
    assert app.redownload_keys == set()
    assert _staging_dirs_in(dl_dir) == []


BRACKETED_ARABIC_TITLE = "[1] ترتيل سفر المزامير بالكامل ｜ الجزء الأول"
SUBTITLE_KEYS = ("writesubtitles", "writeautomaticsub", "subtitleslangs", "subtitlesformat")


def _expected_skip_log(title):
    return (
        f"Subtitles skipped for MP3: {title}. "
        "To save them as separate files, turn off 'Put subtitles inside the video file' in Settings."
    )


def _has_subtitle_convertor(opts):
    return any(pp.get("key") == "FFmpegSubtitlesConvertor" for pp in opts.get("postprocessors", []))


@pytest.mark.parametrize(
    "sub_lang",
    [lang for _, (enabled, lang) in gui.SUBTITLE_OPTIONS if enabled],
)
@pytest.mark.parametrize("auto_subtitles", [False, True])
def test_audio_only_ydl_opts_omit_subtitles_only_when_embed_is_on(tmp_path, sub_lang, auto_subtitles):
    # Regression (2026-12-27): leftover .srt files next to an MP3 when embed_subtitles is on.
    app = make_headless_app(disable_proxy=False)

    mp3_embed_on = app.get_ydl_opts(
        gui.DownloadOptions(
            quality="Audio Only (MP3)",
            subtitles=True,
            auto_subtitles=auto_subtitles,
            embed_subtitles=True,
            sub_lang=sub_lang,
        ),
        str(tmp_path),
        1,
    )
    for key in SUBTITLE_KEYS:
        assert key not in mp3_embed_on
    assert not _has_subtitle_convertor(mp3_embed_on)
    assert any(pp.get("key") == "FFmpegExtractAudio" for pp in mp3_embed_on["postprocessors"])

    mp3_subs_off = app.get_ydl_opts(
        gui.DownloadOptions(
            quality="Audio Only (MP3)",
            subtitles=False,
            auto_subtitles=auto_subtitles,
            embed_subtitles=True,
            sub_lang=sub_lang,
        ),
        str(tmp_path),
        1,
    )
    for key in SUBTITLE_KEYS:
        assert key not in mp3_subs_off
    assert not _has_subtitle_convertor(mp3_subs_off)

    mp3_embed_off = app.get_ydl_opts(
        gui.DownloadOptions(
            quality="Audio Only (MP3)",
            subtitles=True,
            auto_subtitles=auto_subtitles,
            embed_subtitles=False,
            sub_lang=sub_lang,
        ),
        str(tmp_path),
        1,
    )
    assert mp3_embed_off["writesubtitles"] is True
    assert ("writeautomaticsub" in mp3_embed_off) is auto_subtitles
    assert "subtitleslangs" in mp3_embed_off
    assert mp3_embed_off["subtitlesformat"] == "srt/best"
    assert _has_subtitle_convertor(mp3_embed_off)

    video_embed_on = app.get_ydl_opts(
        gui.DownloadOptions(
            quality="720p (FFmpeg)",
            subtitles=True,
            auto_subtitles=auto_subtitles,
            embed_subtitles=True,
            sub_lang=sub_lang,
        ),
        str(tmp_path),
        1,
    )
    assert video_embed_on["writesubtitles"] is True
    assert ("writeautomaticsub" in video_embed_on) is auto_subtitles
    assert video_embed_on["subtitleslangs"] == mp3_embed_off["subtitleslangs"]
    assert video_embed_on["subtitlesformat"] == "srt/best"
    assert _has_subtitle_convertor(video_embed_on)


def test_audio_only_with_embed_skips_subtitles_and_requests_zero_subtitle_urls(
    tmp_path, media_server, sample_media
):
    vtt_ar = "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nالمزمور\n".encode("utf-8")
    media_server.add_html_video(
        "/psalms-embed",
        BRACKETED_ARABIC_TITLE,
        "/psalms-embed.mp4",
        subtitles=[("ar", "/psalms-ar.vtt"), ("ar-orig", "/psalms-ar-orig.vtt")],
    )
    media_server.add_static("/psalms-embed.mp4", sample_media["mp4_audio_bytes"], "video/mp4")
    media_server.add_static("/psalms-ar.vtt", vtt_ar, "text/vtt; charset=utf-8")
    media_server.add_static("/psalms-ar-orig.vtt", vtt_ar, "text/vtt; charset=utf-8")

    dl_dir = tmp_path / "mp3_embed"
    app = make_headless_app(
        save_dir=dl_dir,
        quality="Audio Only (MP3)",
        subtitles=True,
        embed_subtitles=True,
        sub_lang="Arabic Only",
    )
    item = make_video_item(0, 1, media_server.url("/psalms-embed"), title=BRACKETED_ARABIC_TITLE)

    assert app.download_one(0, item, str(dl_dir), app.snapshot_download_options()) == "ok"
    files = os.listdir(dl_dir)
    assert len(files) == 1
    assert files[0].endswith(".mp3")
    assert BRACKETED_ARABIC_TITLE in files[0]
    assert (dl_dir / files[0]).stat().st_size > 0
    assert media_server.request_count("/psalms-ar.vtt") == 0
    assert media_server.request_count("/psalms-ar-orig.vtt") == 0
    assert app.logs.count(_expected_skip_log(BRACKETED_ARABIC_TITLE)) == 1


def test_audio_only_with_embed_leaves_existing_subtitle_files_untouched(
    tmp_path, media_server, sample_media
):
    vtt_ar = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nNew subtitle\n"
    media_server.add_html_video(
        "/psalms-existing",
        BRACKETED_ARABIC_TITLE,
        "/psalms-existing.mp4",
        subtitles=[("ar", "/psalms-existing-ar.vtt")],
    )
    media_server.add_static("/psalms-existing.mp4", sample_media["mp4_audio_bytes"], "video/mp4")
    media_server.add_static("/psalms-existing-ar.vtt", vtt_ar, "text/vtt; charset=utf-8")

    dl_dir = tmp_path / "existing_subs"
    dl_dir.mkdir()
    unrelated_sub = dl_dir / "01 - User Notes.ar.srt"
    unrelated_bytes = b"1\n00:00:00,000 --> 00:00:01,000\nKeep unrelated subtitle\n"
    unrelated_sub.write_bytes(unrelated_bytes)

    same_base_sub = dl_dir / f"01 - {BRACKETED_ARABIC_TITLE}.ar.srt"
    same_base_bytes = b"1\n00:00:00,000 --> 00:00:01,000\nKeep preexisting subtitle\n"
    same_base_sub.write_bytes(same_base_bytes)

    app = make_headless_app(
        save_dir=dl_dir,
        quality="Audio Only (MP3)",
        subtitles=True,
        embed_subtitles=True,
        sub_lang="Arabic Only",
    )
    item = make_video_item(0, 1, media_server.url("/psalms-existing"), title=BRACKETED_ARABIC_TITLE)

    assert app.download_one(0, item, str(dl_dir), app.snapshot_download_options()) == "ok"
    assert len([f for f in os.listdir(dl_dir) if f.endswith(".mp3")]) == 1
    assert media_server.request_count("/psalms-existing-ar.vtt") == 0
    assert unrelated_sub.read_bytes() == unrelated_bytes
    assert same_base_sub.read_bytes() == same_base_bytes


def test_audio_only_without_embed_downloads_and_keeps_srt_files(
    tmp_path, media_server, sample_media
):
    vtt_ar = "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nالمزمور الأول\n".encode("utf-8")
    vtt_orig = "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nالنص الأصلي\n".encode("utf-8")
    media_server.add_html_video(
        "/psalms-separate",
        BRACKETED_ARABIC_TITLE,
        "/psalms-separate.mp4",
        subtitles=[("ar", "/sep-ar.vtt"), ("ar-orig", "/sep-ar-orig.vtt")],
    )
    media_server.add_static("/psalms-separate.mp4", sample_media["mp4_audio_bytes"], "video/mp4")
    media_server.add_static("/sep-ar.vtt", vtt_ar, "text/vtt; charset=utf-8")
    media_server.add_static("/sep-ar-orig.vtt", vtt_orig, "text/vtt; charset=utf-8")

    dl_dir = tmp_path / "mp3_separate"
    app = make_headless_app(
        save_dir=dl_dir,
        quality="Audio Only (MP3)",
        subtitles=True,
        embed_subtitles=False,
        sub_lang="Arabic Only",
    )
    item = make_video_item(0, 1, media_server.url("/psalms-separate"), title=BRACKETED_ARABIC_TITLE)

    assert app.download_one(0, item, str(dl_dir), app.snapshot_download_options()) == "ok"
    files = os.listdir(dl_dir)
    mp3s = [f for f in files if f.endswith(".mp3")]
    srts = sorted(f for f in files if f.endswith(".srt"))
    assert len(mp3s) == 1
    assert any(f.endswith(".ar.srt") for f in srts)
    assert any(f.endswith(".ar-orig.srt") for f in srts)
    ar_srt = next(dl_dir / f for f in srts if f.endswith(".ar.srt"))
    ar_orig_srt = next(dl_dir / f for f in srts if f.endswith(".ar-orig.srt"))
    assert "المزمور الأول" in ar_srt.read_text(encoding="utf-8")
    assert "النص الأصلي" in ar_orig_srt.read_text(encoding="utf-8")
    assert media_server.request_count("/sep-ar.vtt") >= 1
    assert media_server.request_count("/sep-ar-orig.vtt") >= 1
    assert not any("Subtitles skipped for MP3" in line for line in app.logs)


def test_video_quality_with_embed_still_requests_subtitles_and_cleans_sidecars(
    tmp_path, media_server, sample_media
):
    vtt_ar = "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nترجمة مضمنة\n".encode("utf-8")
    media_server.add_html_video(
        "/psalms-video",
        BRACKETED_ARABIC_TITLE,
        "/psalms-video.mp4",
        subtitles=[("ar", "/vid-ar.vtt")],
    )
    media_server.add_static("/psalms-video.mp4", sample_media["mp4_audio_bytes"], "video/mp4")
    media_server.add_static("/vid-ar.vtt", vtt_ar, "text/vtt; charset=utf-8")

    dl_dir = tmp_path / "video_embed"
    app = make_headless_app(
        save_dir=dl_dir,
        quality="720p (FFmpeg)",
        subtitles=True,
        embed_subtitles=True,
        sub_lang="Arabic Only",
    )
    item = make_video_item(0, 1, media_server.url("/psalms-video"), title=BRACKETED_ARABIC_TITLE)

    assert app.download_one(0, item, str(dl_dir), app.snapshot_download_options()) == "ok"
    assert media_server.request_count("/vid-ar.vtt") >= 1
    assert [f for f in os.listdir(dl_dir) if f.endswith((".srt", ".vtt"))] == []
    video_file = next(dl_dir / f for f in os.listdir(dl_dir) if f.endswith((".mp4", ".mkv")))
    sub_text = _extract_subtitle_text(video_file, tmp_path / "ext_psalms")
    assert sub_text is not None and "ترجمة مضمنة" in sub_text
    assert not any("Subtitles skipped for MP3" in line for line in app.logs)


def test_cleanup_and_find_subtitle_files_handle_bracketed_arabic_title(tmp_path):
    base = f"01 - {BRACKETED_ARABIC_TITLE}"
    video = tmp_path / f"{base}.mkv"
    video.write_bytes(b"video")

    ar_sub = tmp_path / f"{base}.ar.srt"
    ar_orig_sub = tmp_path / f"{base}.ar-orig.srt"
    decoy_sub = tmp_path / f"{base} 2.ar.srt"
    unrelated_sub = tmp_path / "01 - Other.ar.srt"
    own_temp = tmp_path / f"{base}.f137.mp4.part"
    other_temp = tmp_path / "01 - Other.f137.mp4.part"
    for p in (ar_sub, ar_orig_sub, decoy_sub, unrelated_sub, own_temp, other_temp):
        p.write_text("data", encoding="utf-8")

    assert gui.find_subtitle_files(str(video), "ar") == [str(ar_sub), str(ar_orig_sub)]

    app = make_headless_app(save_dir=tmp_path)
    app.cleanup_temp_files(str(video))
    assert not own_temp.exists()
    assert other_temp.exists()
    assert ar_sub.exists()
    assert ar_orig_sub.exists()
    assert decoy_sub.exists()
    assert unrelated_sub.exists()
