import os
import pytest

import youtube_downloader_gui as gui
from conftest import make_headless_app, make_video_item


@pytest.mark.parametrize(
    "base_title",
    [
        "01 - Foo",
        "01 - شرح عربي [HD] (1)",
    ],
)
@pytest.mark.parametrize(
    ("filename_template", "should_delete", "is_dir"),
    [
        # Media leftovers: removed
        ("{base}.mp4.part", True, False),
        ("{base}.mkv.ytdl", True, False),
        ("{base}.f137.mp4.part", True, False),
        ("{base}.f251.webm.part-Frag12", True, False),
        ("{base}.f251-drc.webm.part-Frag3.part", True, False),
        ("{base}.f140.m4a.ytdl", True, False),
        ("{base}.f251.OPUS.PART", True, False),
        ("{base}.ts.part-Frag0.part", True, False),
        ("{base}.3gp.part", True, False),
        # Subtitle leftovers (derived from AUX_FILE_EXTS): removed
        ("{base}.en.vtt.part", True, False),
        ("{base}.ar-orig.srt.part", True, False),
        ("{base}.es-419.json3.part-Frag1.part", True, False),
        ("{base}.en-us_1.ttml.ytdl", True, False),
        ("{base}.fil.srv3.part", True, False),
        # Must survive: foreign, sibling, different ext, non-temp, or directory
        ("{base}.bar.webm.part", False, False),
        ("{base}.es.mp4.part", False, False),
        ("{base}.zip.part", False, False),
        ("{base} 2.mp4.part", False, False),
        ("01 - Other Video.f137.mp4.part", False, False),
        ("big-download.iso.part", False, False),
        ("archive.tar.gz.ytdl", False, False),
        ("{base}.mkv", False, False),
        ("{base}.en.srt", False, False),
        ("{base}.part", False, False),
        ("{base}.ytdl", False, False),
        ("{base}.f137.mp4", False, False),
        ("{base}.live_chat.json.part", False, False),
        ("{base}.f137.mp4.frag.urls", False, False),
        ("{base}.f137.mp4.part-Frag.part", False, False),
        ("{base}.f137.mp4.part", False, True),
    ],
)
def test_cleanup_temp_files_matches_only_own_temp_files(
    tmp_path, base_title, filename_template, should_delete, is_dir
):
    video = tmp_path / f"{base_title}.mkv"
    video.write_bytes(b"finished-video")

    target = tmp_path / filename_template.format(base=base_title)
    if is_dir:
        target.mkdir()
    elif target != video:
        target.write_bytes(b"payload")

    app = make_headless_app(save_dir=tmp_path)
    app.cleanup_temp_files(str(video))

    assert target.exists() is (not should_delete)
    assert video.read_bytes() == b"finished-video"
    if should_delete:
        assert "Cleaned up 1 temporary file(s)." in app.logs
    else:
        assert app.logs == []


def test_download_one_cleans_own_stale_partial_and_preserves_foreign_partials(
    tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_static("/CleanTarget.mp4", payload, "video/mp4")

    own_partial = tmp_path / "01 - CleanTarget.f137.mp4.part"
    own_partial.write_bytes(b"stale-own-partial")

    foreign_partial = tmp_path / "big-download.iso.part"
    foreign_bytes = b"browser-download-in-progress"
    foreign_partial.write_bytes(foreign_bytes)

    other_video_partial = tmp_path / "01 - Other Video.f137.mp4.part"
    other_bytes = b"other-video-resumable-stream"
    other_video_partial.write_bytes(other_bytes)

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/CleanTarget.mp4"), title="CleanTarget")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "ok"
    assert (tmp_path / "01 - CleanTarget.mp4").read_bytes() == payload
    assert not own_partial.exists()
    assert foreign_partial.read_bytes() == foreign_bytes
    assert other_video_partial.read_bytes() == other_bytes
    assert "Cleaned up 1 temporary file(s)." in app.logs


def test_audio_only_download_preserves_same_title_video_partial(
    tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_static("/DualFormat.mp4", payload, "video/mp4")

    paused_video_partial = tmp_path / "01 - DualFormat.f137.mp4.part"
    paused_bytes = b"paused-1080p-video-stream"
    paused_video_partial.write_bytes(paused_bytes)

    app = make_headless_app(save_dir=tmp_path, quality="Audio Only (MP3)")
    item = make_video_item(0, 1, media_server.url("/DualFormat.mp4"), title="DualFormat")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "ok"
    assert (tmp_path / "01 - DualFormat.mp3").is_file()
    assert paused_video_partial.read_bytes() == paused_bytes


def test_failed_download_keeps_own_partial_for_resuming(
    tmp_path, media_server, sample_media, fast_retries
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_html_video("/page-resume", "ResumeMe", "/resume-media.mp4")
    # Send >1 KiB per drop (still < payload across 11 tries) so yt-dlp flushes real bytes into .part
    media_server.add_flaky_media("/resume-media.mp4", payload, drop_attempts=50, bytes_before_drop=2048)

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/page-resume"), title="ResumeMe")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "failed"
    part_files = [tmp_path / f for f in os.listdir(tmp_path) if f.endswith(".part")]
    assert len(part_files) == 1
    assert part_files[0].stat().st_size > 0


def test_download_one_succeeds_when_temp_file_is_locked(
    monkeypatch, tmp_path, media_server, sample_media
):
    payload = sample_media["mp4_audio_bytes"]
    media_server.add_static("/LockedTemp.mp4", payload, "video/mp4")

    locked_partial = tmp_path / "01 - LockedTemp.f137.mp4.part"
    locked_partial.write_bytes(b"locked-bytes")

    real_remove = os.remove

    def remove_with_lock(path, *args, **kwargs):
        if os.path.abspath(path) == os.path.abspath(str(locked_partial)):
            raise PermissionError("file in use")
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(gui.os, "remove", remove_with_lock)

    app = make_headless_app(save_dir=tmp_path, quality="720p (FFmpeg)")
    item = make_video_item(0, 1, media_server.url("/LockedTemp.mp4"), title="LockedTemp")

    outcome = app.download_one(0, item, str(tmp_path), app.snapshot_download_options())

    assert outcome == "ok"
    assert (tmp_path / "01 - LockedTemp.mp4").read_bytes() == payload
    assert locked_partial.read_bytes() == b"locked-bytes"
