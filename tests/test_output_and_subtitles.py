import os
import subprocess
import pytest

import youtube_downloader_gui as gui
from conftest import make_headless_app, make_video_item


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
