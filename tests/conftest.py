from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import subprocess
import threading
from tkinter import messagebox
import pytest

import youtube_downloader_gui as gui


class FakeVar:
    """Minimal Tk variable stand-in for headless unit/integration tests."""

    def __init__(self, value):
        self._value = value

    def get(self):
        return self._value

    def set(self, value):
        self._value = value


class FakeWidget:
    """Records configure() and grid visibility updates at the Tk widget boundary."""

    def __init__(self, **initial):
        self.config = dict(initial)
        self.visible = True

    def configure(self, **kwargs):
        self.config.update(kwargs)

    def cget(self, key):
        return self.config.get(key)

    def set(self, value):
        self.config['value'] = value

    def grid(self, *args, **kwargs):
        self.visible = True

    def grid_remove(self):
        self.visible = False

    def destroy(self):
        self.visible = False


class FakeEntry(FakeWidget):
    def __init__(self, text=""):
        super().__init__(state="normal")
        self._text = text
        self._cursor = len(text)
        self.focused = False

    def focus_set(self):
        self.focused = True

    def _resolve_index(self, index):
        if index in ("end", "END"):
            return len(self._text)
        if index in ("insert", "INSERT"):
            return self._cursor
        return max(0, min(len(self._text), int(index)))

    def get(self):
        return self._text

    def delete(self, start, end=None):
        s = self._resolve_index(start)
        e = self._resolve_index(end) if end is not None else min(len(self._text), s + 1)
        self._text = self._text[:s] + self._text[e:]
        self._cursor = min(self._cursor, len(self._text))

    def insert(self, index, text):
        pos = self._resolve_index(index)
        self._text = self._text[:pos] + text + self._text[pos:]
        self._cursor = pos + len(text)


class FakeScrollableFrame(FakeWidget):
    def winfo_children(self):
        return []

    def winfo_width(self):
        return 680


class DialogRecorder:
    """Captures all tkinter.messagebox calls without opening OS dialogs."""

    def __init__(self, askyesno_return=False):
        self.calls = []
        self.askyesno_return = askyesno_return

    def _record(self, kind, title, message, *args, **kwargs):
        self.calls.append((kind, title, message))
        if kind == 'askyesno':
            return self.askyesno_return
        return True

    def make_handler(self, kind):
        def handler(title=None, message=None, *args, **kwargs):
            return self._record(kind, title, message, *args, **kwargs)
        return handler


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Isolate persisted app files and suppress all tkinter.messagebox popups."""
    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(gui, "SETTINGS_FILE", str(settings_path))
    monkeypatch.setattr(gui, "QUEUE_FILE", str(tmp_path / "queue.json"))
    monkeypatch.setattr(gui, "QUEUE_LOCK_FILE", str(tmp_path / "queue.lock"))
    monkeypatch.setattr(gui, "ACTIVITY_LOG_FILE", str(tmp_path / "logs" / "activity.log"))

    recorder = DialogRecorder()
    for name in (
        "showerror",
        "showwarning",
        "showinfo",
        "askyesno",
        "askokcancel",
        "askquestion",
        "askretrycancel",
        "askyesnocancel",
    ):
        monkeypatch.setattr(messagebox, name, recorder.make_handler(name))
    return recorder


@pytest.fixture
def fast_retries(monkeypatch):
    """Zero out retry backoff cap so retry-loop tests run without sleeping."""
    monkeypatch.setattr(gui, "RETRY_MAX_SLEEP", 0)


@pytest.fixture(scope="session")
def sample_media(tmp_path_factory):
    """Generate tiny real media fixtures via ffmpeg once per test session."""
    media_dir = tmp_path_factory.mktemp("media")

    mp4_audio = media_dir / "sample_av.mp4"
    # Use testsrc2 with 1.5s duration so the file is ~25-40 KB for reliable mid-body truncation tests
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15:duration=1.5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(mp4_audio),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    mp4_no_audio = media_dir / "sample_video_only.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.5",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
            str(mp4_no_audio),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    srt_file = media_dir / "embedded.srt"
    srt_file.write_text("1\n00:00:00,000 --> 00:00:00,500\nEmbedded hello line\n", encoding="utf-8")

    mkv_with_sub = media_dir / "sample_with_sub.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(mp4_audio),
            "-i", str(srt_file),
            "-map", "0:v", "-map", "0:a", "-map", "1:0",
            "-c:v", "copy", "-c:a", "copy", "-c:s", "srt",
            str(mkv_with_sub),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    return {
        "mp4_audio_path": mp4_audio,
        "mp4_audio_bytes": mp4_audio.read_bytes(),
        "mp4_no_audio_path": mp4_no_audio,
        "mp4_no_audio_bytes": mp4_no_audio.read_bytes(),
        "mkv_with_sub_path": mkv_with_sub,
        "mkv_with_sub_bytes": mkv_with_sub.read_bytes(),
    }


class LocalMediaServer:
    """Configurable localhost HTTP server for real yt-dlp integration tests."""

    def __init__(self):
        self.routes = {}
        self.requests = {}
        self._lock = threading.Lock()
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                with server_ref._lock:
                    count = server_ref.requests.get(path, 0) + 1
                    server_ref.requests[path] = count
                    route = server_ref.routes.get(path)

                if route is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "9")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b"Not Found")
                    return

                route(self, count)

            def log_message(self, format, *args):
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}"

    def url(self, path):
        return f"{self.base_url}{path}"

    def request_count(self, path):
        with self._lock:
            return self.requests.get(path, 0)

    def add_route(self, path, handler):
        with self._lock:
            self.routes[path] = handler

    def add_html_video(self, page_path, title, media_path, subtitles=None):
        tracks = "".join(
            f'<track kind="subtitles" srclang="{lang}" src="{sub_path}">'
            for lang, sub_path in (subtitles or [])
        )
        html = (
            f"<html><head><title>{title}</title></head>"
            f'<body><video src="{media_path}">{tracks}</video></body></html>'
        ).encode("utf-8")

        def serve(req, _count):
            req.send_response(200)
            req.send_header("Content-Type", "text/html; charset=utf-8")
            req.send_header("Content-Length", str(len(html)))
            req.send_header("Connection", "close")
            req.end_headers()
            req.wfile.write(html)

        self.add_route(page_path, serve)

    def add_static(self, path, body, content_type="application/octet-stream"):
        def serve(req, _count):
            req.send_response(200)
            req.send_header("Content-Type", content_type)
            req.send_header("Content-Length", str(len(body)))
            req.send_header("Connection", "close")
            req.end_headers()
            try:
                req.wfile.write(body)
            except OSError:
                pass

        self.add_route(path, serve)

    def add_flaky_media(
        self,
        path,
        payload,
        drop_attempts,
        content_type="video/mp4",
        bytes_before_drop=512,
        direct_url_probe=False,
        on_attempt=None,
    ):
        """Serve media that drops mid-body for `drop_attempts` media requests, then succeeds.
        When `direct_url_probe=True`, request #1 sends good headers (GenericIE probe) and
        drops start on request #2 (first HttpFD media request)."""

        def serve(req, count):
            if direct_url_probe and count == 1:
                req.send_response(200)
                req.send_header("Content-Type", content_type)
                req.send_header("Content-Length", str(len(payload)))
                req.send_header("Accept-Ranges", "bytes")
                req.send_header("Connection", "close")
                req.end_headers()
                try:
                    req.wfile.write(payload[:1024])
                except OSError:
                    pass
                return

            media_attempt = count - 1 if direct_url_probe else count
            if on_attempt is not None:
                on_attempt(media_attempt)

            start = 0
            range_hdr = req.headers.get("Range")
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
            req.send_header("Content-Type", content_type)
            req.send_header("Content-Length", str(len(remaining)))
            req.send_header("Accept-Ranges", "bytes")
            req.send_header("Connection", "close")
            req.end_headers()

            if media_attempt <= drop_attempts:
                chunk = remaining[: min(bytes_before_drop, max(0, len(remaining) - 1))]
                try:
                    if chunk:
                        req.wfile.write(chunk)
                        req.wfile.flush()
                except OSError:
                    pass
                req.close_connection = True
                return

            try:
                req.wfile.write(remaining)
                req.wfile.flush()
            except OSError:
                pass

        self.add_route(path, serve)

    def add_status_sequence(self, path, statuses, payload=b"", content_type="video/mp4"):
        """Return HTTP status codes from `statuses` per request (repeating the last one);
        status 200 sends `payload`."""

        def serve(req, count):
            code = statuses[min(count - 1, len(statuses) - 1)]
            if code == 200:
                req.send_response(200)
                req.send_header("Content-Type", content_type)
                req.send_header("Content-Length", str(len(payload)))
                req.send_header("Connection", "close")
                req.end_headers()
                try:
                    req.wfile.write(payload)
                except OSError:
                    pass
                return
            body = f"HTTP {code}".encode("ascii")
            req.send_response(code)
            req.send_header("Content-Type", "text/plain")
            req.send_header("Content-Length", str(len(body)))
            req.send_header("Connection", "close")
            req.end_headers()
            try:
                req.wfile.write(body)
            except OSError:
                pass

        self.add_route(path, serve)

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def media_server():
    server = LocalMediaServer()
    yield server
    server.close()


def make_headless_app(save_dir="", quality="720p (FFmpeg)", subtitles=False, auto_subtitles=True,
                      embed_subtitles=True, sub_lang="Arabic + English", thumbnail=False, parallel="1",
                      disable_proxy=True):
    """Construct a real YouTubeDownloaderApp without opening a Tk window.
    All synchronization primitives and queue/session containers are real objects;
    only Tk widgets/variables at the UI boundary are lightweight stand-ins."""
    app = object.__new__(gui.YouTubeDownloaderApp)

    app.cancel_event = threading.Event()
    app.download_thread = None
    app.save_dir = str(save_dir)
    app._stored_save_dir = str(save_dir) if save_dir else None
    app.log_buffer = deque(maxlen=gui.LOG_MAX_LINES)
    app._closing = False
    app._activity_log = None
    app.settings_window = None
    app._settings_open = False
    app.settings_log_box = None
    app.settings_close_btn = None
    app._settings_log_lines = 0
    app.version_labels = {}
    app._versions_token = 0
    app.fetched_entries = []
    app.loaded_urls = set()
    app.list_finished = False
    app.is_loading = False
    app._loading_urls = []
    app.job_targets = {}
    app._session_changed_fields = {}
    app._queue_lock = None
    app._queue_writer = None
    app._queue_save_after_id = None
    app._queue_save_pending = False
    app._load_token = 0
    app._render_token = 0
    app._pending_render_items = deque()
    app._render_show_headers = False
    app._render_active = False
    app._render_after_id = None
    app._resize_after_id = None
    app._last_list_width = 0
    app._row_font = None
    app._status_font = None
    app._header_font = None
    app._pending_quality_error = None

    app.video_list_rows = {}
    app.video_list_labels = {}
    app.video_list_duration_labels = {}
    app.video_list_status_labels = {}
    app.video_list_prog_bars = {}
    app.video_list_titles = {}
    app.video_list_vars = {}
    app.video_list_checks = {}
    app.row_status = {}
    app.completed_keys = set()
    app.skipped_keys = set()
    app.redownload_keys = set()
    app.empty_state_label = None

    app.dl_cond = threading.Condition()
    app.is_downloading = False
    app.workers_enabled = False
    app.job_queue = deque()
    app.queued_keys = set()
    app.logged_ytdlp_warnings = set()
    app.active_progress = {}
    app.active_speed = {}
    app.failed_videos = []
    app.skipped_videos = []
    app.disk_full_aborted = False
    app.total_selected = 0
    app.done_count = 0
    app.worker_count = 0
    app.max_parallel = int(parallel)

    app.url_entry = FakeEntry()
    app.paste_btn = FakeWidget(state="normal")
    app.link_feedback_label = FakeWidget(text="")
    app.link_feedback_label.visible = False
    app.folder_label = FakeWidget(text="")
    app.quality_var = FakeVar(quality)
    app.quality_display_var = FakeVar(gui.quality_to_label(quality))
    app.subtitles_var = FakeVar(subtitles)
    app.auto_subtitles_var = FakeVar(auto_subtitles)
    app.embed_subtitles_var = FakeVar(embed_subtitles)
    app.sub_lang_var = FakeVar(sub_lang)
    app.subtitles_display_var = FakeVar(gui.subtitles_to_label(subtitles, sub_lang))
    app.thumbnail_var = FakeVar(thumbnail)
    app.parallel_var = FakeVar(str(parallel))
    app.parallel_display_var = FakeVar(str(parallel))
    app.select_all_var = FakeVar(False)

    app.select_all_check = FakeWidget(text="All (0 videos)", state="disabled")
    app.redownload_btn = FakeWidget(state="normal", text="")
    app.redownload_btn.visible = False
    app.clear_btn = FakeWidget(state="disabled")
    app.video_list_frame = FakeScrollableFrame()
    app.status_label = FakeWidget(text="Ready")
    app.stats_label = FakeWidget(text="")
    app.playlist_prog_bar = FakeWidget(value=0)
    app.main_action_btn = FakeWidget(state="disabled", text="Download")
    app.add_action_btn = FakeWidget(state="disabled", text="")
    app.add_action_btn.visible = False
    app.open_folder_btn = FakeWidget(state="normal", text="Open folder")

    app.logs = []
    app.status_updates = []
    app.scheduled_callbacks = []

    def after(_delay, fn):
        app.scheduled_callbacks.append(fn)
        fn()

    app.after = after
    app.winfo_viewable = lambda: True

    def log_message(msg):
        app.logs.append(msg)

    app.log_message = log_message

    def update_video_status(key, status, percent=None):
        app.status_updates.append((key, status, percent))

    app.update_video_status = update_video_status
    app._show_empty_state = lambda: None

    if disable_proxy:
        orig_get_ydl_opts = app.get_ydl_opts

        def get_ydl_opts_no_proxy(options, sdir, idx):
            opts = orig_get_ydl_opts(options, sdir, idx)
            opts["proxy"] = ""
            return opts

        app.get_ydl_opts = get_ydl_opts_no_proxy

    return app


def make_video_item(key, index, url, title="Test Video", playlist="Test Playlist", subdir=None, duration=None):
    entry = {"url": url, "title": title}
    if duration is not None:
        entry["duration"] = duration
    return {
        "key": key,
        "index": index,
        "entry": entry,
        "playlist": playlist,
        "subdir": subdir,
    }
