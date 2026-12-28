import os
import sys
import errno
import functools
import gc
import math
import secrets
import shutil
import threading
import json
import re
import urllib.request
import urllib.parse
import subprocess
import tempfile
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, replace as dataclass_replace
import tkinter as tk
from tkinter import messagebox, filedialog
import customtkinter as ctk
import yt_dlp

from app_storage import (
    ActivityLogFile,
    CorruptStateError,
    InstanceLock,
    JsonStateFile,
    LatestStateWriter,
    StateReadError,
)

# Support both PyInstaller frozen executable and standard Python script
if getattr(sys, 'frozen', False):
    SCRIPT_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

SETTINGS_FILE = os.path.join(SCRIPT_DIR, 'settings.json')
QUEUE_FILE = os.path.join(SCRIPT_DIR, 'queue.json')
QUEUE_LOCK_FILE = os.path.join(SCRIPT_DIR, 'queue.lock')
ACTIVITY_LOG_FILE = os.path.join(SCRIPT_DIR, 'logs', 'activity.log')

def ensure_ffmpeg_in_path():
    """Auto-detect ffmpeg in script dir, WinGet packages, or standard paths and append to PATH."""
    if shutil.which("ffmpeg"):
        return True
        
    candidate_dirs = [
        SCRIPT_DIR,
        os.path.join(SCRIPT_DIR, 'ffmpeg'),
        os.path.join(SCRIPT_DIR, 'bin'),
        os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Microsoft', 'WinGet', 'Links'),
        r"C:\Program Files\FFmpeg\bin",
        r"C:\ffmpeg\bin"
    ]
    
    # Also search user LocalAppData WinGet packages
    winget_pkgs = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Microsoft', 'WinGet', 'Packages')
    if os.path.exists(winget_pkgs):
        try:
            for root, dirs, files in os.walk(winget_pkgs):
                if 'ffmpeg.exe' in files:
                    candidate_dirs.append(root)
                    break
        except Exception:
            pass
                
    for d in candidate_dirs:
        if d and os.path.exists(os.path.join(d, 'ffmpeg.exe')):
            os.environ['PATH'] = d + os.pathsep + os.environ.get('PATH', '')
            if shutil.which("ffmpeg"):
                return True
    return False

ensure_ffmpeg_in_path()

JS_RUNTIME_ORDER = ('deno', 'node', 'bun')
JS_RUNTIME_DISPLAY_NAMES = {'deno': 'Deno', 'node': 'Node', 'bun': 'Bun'}
FFMPEG_VERSION_TIMEOUT = 5
FFMPEG_VERSION_RE = re.compile(r'^\s*ffmpeg\s+version\s+(\S+)', re.IGNORECASE)
FFMPEG_GYAN_SUFFIX_RE = re.compile(r'-(?:full|essentials|shared)_build.*$', re.IGNORECASE)
_js_runtime_lock = threading.Lock()

def _get_js_runtime_registry():
    globals_mod = getattr(yt_dlp, 'globals', None)
    indirect = getattr(globals_mod, 'supported_js_runtimes', None)
    registry = getattr(indirect, 'value', None)
    return registry if isinstance(registry, dict) else {}

def _has_yt_dlp_ejs():
    deps = getattr(yt_dlp, 'dependencies', None)
    return getattr(deps, 'yt_dlp_ejs', None) is not None

@functools.lru_cache(maxsize=1)
def _probe_js_runtime():
    registry = _get_js_runtime_registry()
    first_unsupported = None
    for name in JS_RUNTIME_ORDER:
        runtime_cls = registry.get(name)
        if runtime_cls is None:
            continue
        try:
            runtime_info = runtime_cls(path=None).info
        except (OSError, AttributeError, TypeError, ValueError):
            continue
        if runtime_info is None:
            continue
        if runtime_info.supported:
            return runtime_info
        if first_unsupported is None:
            first_unsupported = runtime_info
    return first_unsupported

def detect_js_runtime():
    """Return the first supported JS runtime (deno, node, bun), or the first unsupported one found."""
    with _js_runtime_lock:
        return _probe_js_runtime()

def js_runtime_ydl_opts():
    """Return fresh yt-dlp js_runtimes options matching runtime support and yt-dlp-ejs availability."""
    runtime_info = detect_js_runtime()
    if runtime_info is None or not runtime_info.supported:
        return {}
    if not _has_yt_dlp_ejs():
        # yt-dlp enables Deno by default; disable it explicitly when yt-dlp-ejs is missing
        return {'js_runtimes': {}} if runtime_info.name == 'deno' else {}
    if runtime_info.name == 'deno':
        return {}
    return {'js_runtimes': {runtime_info.name: {'path': runtime_info.path}}}

def get_ytdlp_version():
    version_mod = getattr(yt_dlp, 'version', None)
    return getattr(version_mod, '__version__', None) or "Unknown"

def parse_ffmpeg_version(output):
    if not isinstance(output, str):
        return None
    lines = output.strip().splitlines()
    if not lines:
        return None
    match = FFMPEG_VERSION_RE.match(lines[0])
    if not match:
        return None
    version = FFMPEG_GYAN_SUFFIX_RE.sub('', match.group(1)).strip()
    return version or None

def detect_ffmpeg_version():
    if not ensure_ffmpeg_in_path():
        return "Not found"
    try:
        res = subprocess.run(
            ['ffmpeg', '-version'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=FFMPEG_VERSION_TIMEOUT,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except subprocess.TimeoutExpired:
        return "Timed out"
    except OSError:
        return "Not found"
    if res.returncode != 0:
        return "Unknown"
    return parse_ffmpeg_version(res.stdout) or "Unknown"

def _format_min_version(min_version):
    if not isinstance(min_version, (tuple, list)) or not min_version:
        return None
    if not all(isinstance(part, int) and not isinstance(part, bool) for part in min_version):
        return None
    parts = list(min_version)
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return '.'.join(str(part) for part in parts)

def format_js_runtime_status():
    runtime_info = detect_js_runtime()
    if runtime_info is None:
        return "Not found"
    display_name = JS_RUNTIME_DISPLAY_NAMES.get(runtime_info.name, runtime_info.name.capitalize())
    version_text = runtime_info.version if runtime_info.version and runtime_info.version != 'unknown' else ""
    label = f"{display_name} {version_text}".strip()
    if not runtime_info.supported:
        runtime_cls = _get_js_runtime_registry().get(runtime_info.name)
        min_text = _format_min_version(getattr(runtime_cls, 'MIN_SUPPORTED_VERSION', None))
        reason = f"needs version {min_text} or newer" if min_text else "too old"
        return f"{label}, not used: {reason}"
    if not _has_yt_dlp_ejs():
        return f"{label}, not used: yt-dlp-ejs is not installed"
    return label

# Side files yt-dlp downloads besides the video/audio streams
AUX_FILE_EXTS = {'.srt', '.vtt', '.json3', '.srv1', '.srv2', '.srv3', '.ttml', '.ass', '.lrc'}

MEDIA_TEMP_EXTS = ('mp4', 'webm', 'mkv', 'm4a', 'mp3', 'opus', 'ogg', 'aac', 'flv', 'mov', '3gp', 'ts')
_MEDIA_TEMP_EXT_PATTERN = '|'.join(MEDIA_TEMP_EXTS)
_SUBTITLE_TEMP_EXT_PATTERN = '|'.join(re.escape(ext.lstrip('.')) for ext in sorted(AUX_FILE_EXTS))
VIDEO_TEMP_SUFFIX_RE = re.compile(
    rf'(?:(?:f[a-z0-9_-]+\.)?(?:{_MEDIA_TEMP_EXT_PATTERN})|[a-z]{{2,3}}(?:-[a-z0-9_]+)*\.(?:{_SUBTITLE_TEMP_EXT_PATTERN}))'
    rf'\.(?:part(?:-Frag\d+(?:\.part)?)?|ytdl)',
    re.IGNORECASE | re.ASCII,
)

DOWNLOAD_RETRIES = 10
FRAGMENT_RETRIES = 10
SOCKET_TIMEOUT = 30
RETRY_MAX_SLEEP = 10
FORBIDDEN_EXTRA_RETRIES = 2
REPLACE_MAX_RETRIES = 3
REPLACE_RETRY_DELAY = 0.25
STAGING_CLEANUP_RETRIES = 5
STAGING_CLEANUP_RETRY_DELAY = 0.2
LOG_MAX_LINES = 1000
STARTUP_LOG_TAIL_LINES = 200
QUEUE_SCHEMA_VERSION = 1
QUEUE_SAVE_DEBOUNCE_MS = 250
QUEUE_CLOSE_TIMEOUT_S = 2.0
ROW_RENDER_BATCH_SIZE = 5
ROW_HEIGHT = 38

WINDOW_DEFAULT_WIDTH = 780
WINDOW_DEFAULT_HEIGHT = 680
WINDOW_MIN_WIDTH = 640
WINDOW_MIN_HEIGHT = 520
WINDOW_CHROME_WIDTH = 16
WINDOW_CHROME_HEIGHT = 48

COLOR_BG = "#1a1b1e"
COLOR_SURFACE = "#23252a"
COLOR_BORDER = "#2e3138"
COLOR_CONTROL = "#2c2f36"
COLOR_CONTROL_HOVER = "#383c45"
COLOR_ACCENT = "#2b7de9"
COLOR_ACCENT_HOVER = "#1f66c4"
COLOR_DANGER = "#c94a4a"
COLOR_DANGER_HOVER = "#a83838"
COLOR_TEXT = "#f0f2f5"
COLOR_MUTED = "#a8aeb8"
COLOR_ERROR = "#f0716e"
UI_FONT_FAMILY = "Segoe UI" if sys.platform == "win32" else None

SCHEMELESS_LINK_RE = re.compile(
    r'^(?:(?:www|m|music)\.)?(?:youtube\.com|youtu\.be)/\S+$',
    re.IGNORECASE,
)

def normalize_link(token):
    token = token.strip().strip('<>')
    if not token:
        return None
    if re.match(r'^https?://', token, re.IGNORECASE):
        try:
            parsed = urllib.parse.urlparse(token)
        except ValueError:
            return None
        if parsed.scheme.lower() in ('http', 'https') and parsed.netloc:
            return token
        return None
    if SCHEMELESS_LINK_RE.match(token):
        return 'https://' + token
    return None

def parse_links(raw_text):
    """Extract and deduplicate valid HTTP(S) and schemeless YouTube links separated by whitespace."""
    if not raw_text:
        return []
    links = []
    seen = set()
    for token in str(raw_text).split():
        url = normalize_link(token)
        if url and url not in seen:
            seen.add(url)
            links.append(url)
    return links

def shorten_path(path, max_len=66):
    if not path or len(path) <= max_len:
        return path or ""
    sep = "\\" if "\\" in path else "/"
    parts = path.split(sep)
    if len(parts) >= 3:
        head_parts = [parts[0]]
        if parts[0].endswith(":") or parts[0] == "":
            head_parts.append(parts[1])
        if any(head_parts):
            head = sep.join(head_parts)
            tail_parts = [parts[-1]]
            for part in reversed(parts[len(head_parts):-1]):
                candidate = f"{head}{sep}...{sep}{sep.join([part] + tail_parts)}"
                if len(candidate) <= max_len:
                    tail_parts.insert(0, part)
                else:
                    break
            candidate = f"{head}{sep}...{sep}{sep.join(tail_parts)}"
            if len(candidate) <= max_len:
                return candidate
    head_len = max(10, (max_len - 3) // 2)
    tail_len = max(10, max_len - 3 - head_len)
    return f"{path[:head_len]}...{path[-tail_len:]}"

def _ends_with_rtl(text):
    for ch in reversed(text):
        direction = unicodedata.bidirectional(ch)
        if direction in ('R', 'AL'):
            return True
        if direction == 'L':
            return False
    return False

def truncate_text_to_width(text, measure_fn, max_width):
    if not text or max_width <= 0:
        return ""
    if measure_fn(text) <= max_width:
        return text
    ellipsis = "..."
    ellipsis_w = measure_fn(ellipsis)
    if max_width <= ellipsis_w:
        return ellipsis
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if measure_fn(text[:mid]) + ellipsis_w <= max_width:
            lo = mid
        else:
            hi = mid - 1
    prefix = text[:lo].rstrip()
    # Trailing RLM keeps the ellipsis at the truncated end of RTL titles instead of jumping to the start
    suffix = ellipsis + "\u200f" if _ends_with_rtl(prefix) else ellipsis
    return prefix + suffix

def compute_initial_geometry(work_area, scaling=1.0):
    """Return unscaled (width, height) and physical (x, y) fitting within work_area at scaling."""
    work_left, work_top, work_width, work_height = work_area
    scale = scaling if scaling and scaling > 0 else 1.0
    frame_w = int(round(WINDOW_CHROME_WIDTH * scale))
    frame_h = int(round(WINDOW_CHROME_HEIGHT * scale))

    max_unscaled_w = int((work_width - frame_w) // scale)
    max_unscaled_h = int((work_height - frame_h) // scale)

    width = max(WINDOW_MIN_WIDTH, min(WINDOW_DEFAULT_WIDTH, max_unscaled_w))
    height = max(WINDOW_MIN_HEIGHT, min(WINDOW_DEFAULT_HEIGHT, max_unscaled_h))

    phys_w = int(round(width * scale)) + frame_w
    phys_h = int(round(height * scale)) + frame_h

    x = work_left + max(0, (work_width - phys_w) // 2)
    y = work_top + max(0, (work_height - phys_h) // 2)
    return width, height, x, y

def _get_work_area(window):
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            rect = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
        except OSError:
            pass
    return 0, 0, window.winfo_screenwidth(), max(1, window.winfo_screenheight() - WINDOW_CHROME_HEIGHT)

def _video_count_phrase(verb, count):
    if count <= 0:
        return verb
    noun = "video" if count == 1 else "videos"
    return f"{verb} {count} {noun}"

@dataclass(frozen=True)
class ActionButtonState:
    main_text: str
    main_enabled: bool
    main_action: str
    main_danger: bool
    show_add: bool
    add_text: str

def compute_action_buttons(loading, downloading, cancelling, selected_count, unqueued_selected_count):
    """Pure button-state table with priority: cancelling > downloading > loading > idle."""
    if cancelling:
        return ActionButtonState("Cancelling...", False, 'none', False, False, "")
    if downloading:
        show_add = unqueued_selected_count > 0
        add_text = _video_count_phrase("Add", unqueued_selected_count) if show_add else ""
        return ActionButtonState("Cancel", True, 'cancel', True, show_add, add_text)
    if loading:
        return ActionButtonState("Loading...", False, 'none', False, False, "")
    return ActionButtonState(
        _video_count_phrase("Download", selected_count),
        selected_count > 0,
        'download',
        False,
        False,
        "",
    )

DEFAULT_QUALITY = "720p (FFmpeg)"
DEFAULT_SUB_LANG = "Arabic + English"
DEFAULT_PARALLEL = "3"
VALID_PARALLEL_VALUES = ("1", "2", "3", "4", "5")

QUALITY_OPTIONS = (
    ("1080p", "1080p (FFmpeg)"),
    ("720p", "720p (FFmpeg)"),
    ("480p", "480p (FFmpeg)"),
    ("Audio (MP3)", "Audio Only (MP3)"),
)
_QUALITY_LABEL_TO_INTERNAL = dict(QUALITY_OPTIONS)
_QUALITY_INTERNAL_TO_LABEL = {internal: label for label, internal in QUALITY_OPTIONS}
_QUALITY_LEGACY_MAP = {
    "1080p (Requires FFmpeg)": "1080p (FFmpeg)",
    "1080p": "1080p (FFmpeg)",
    "720p": "720p (FFmpeg)",
    "480p": "480p (FFmpeg)",
    "Audio (MP3)": "Audio Only (MP3)",
}

SUBTITLE_OPTIONS = (
    ("Off", (False, None)),
    ("Arabic", (True, "Arabic Only")),
    ("English", (True, "English Only")),
    ("Arabic + English", (True, "Arabic + English")),
    ("All languages", (True, "All Languages")),
)
_SUBTITLE_LABEL_TO_STATE = dict(SUBTITLE_OPTIONS)
_SUB_LANG_INTERNAL_TO_LABEL = {
    internal_lang: label
    for label, (enabled, internal_lang) in SUBTITLE_OPTIONS
    if enabled and internal_lang is not None
}
_SUB_LANG_LOWER_MAP = {internal.lower(): internal for internal in _SUB_LANG_INTERNAL_TO_LABEL}

def default_downloads_dir():
    return os.path.join(os.path.expanduser("~"), "Downloads")

def _coerce_bool(value, default):
    return value if isinstance(value, bool) else default

def normalize_quality(value):
    if not isinstance(value, str):
        return DEFAULT_QUALITY
    if value in _QUALITY_INTERNAL_TO_LABEL:
        return value
    return _QUALITY_LEGACY_MAP.get(value, DEFAULT_QUALITY)

def quality_to_label(internal):
    return _QUALITY_INTERNAL_TO_LABEL.get(normalize_quality(internal), "720p")

def label_to_quality(label):
    if not isinstance(label, str):
        return DEFAULT_QUALITY
    return _QUALITY_LABEL_TO_INTERNAL.get(label, DEFAULT_QUALITY)

def normalize_sub_lang(value):
    if not isinstance(value, str):
        return DEFAULT_SUB_LANG
    return _SUB_LANG_LOWER_MAP.get(value.strip().lower(), DEFAULT_SUB_LANG)

def subtitles_to_label(enabled, sub_lang):
    if not enabled:
        return "Off"
    return _SUB_LANG_INTERNAL_TO_LABEL.get(normalize_sub_lang(sub_lang), "Arabic + English")

def label_to_subtitles(label, current_sub_lang=DEFAULT_SUB_LANG):
    fallback_lang = normalize_sub_lang(current_sub_lang)
    if not isinstance(label, str) or label not in _SUBTITLE_LABEL_TO_STATE:
        return False, fallback_lang
    enabled, lang = _SUBTITLE_LABEL_TO_STATE[label]
    return enabled, (lang if lang is not None else fallback_lang)

def normalize_parallel(value):
    text = str(value) if isinstance(value, (int, str)) and not isinstance(value, bool) else ""
    return text if text in VALID_PARALLEL_VALUES else DEFAULT_PARALLEL

ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
ERROR_PREFIX_RE = re.compile(r'^ERROR:\s*', re.IGNORECASE)
WARNING_PREFIX_RE = re.compile(r'^WARNING:\s*', re.IGNORECASE)
HTTP_403_RE = re.compile(r'\bhttp\s+error\s+403\b', re.IGNORECASE)

DISK_FULL_PHRASES = (
    "no space left on device",
    "disk full",
    "not enough space on the disk",
)

TRANSIENT_ERROR_PHRASES = (
    "try again later",
    "rate-limit",
    "not a bot",
    "captcha",
    "http error",
    "timed out",
    "requested format is not available",
    "premieres in",
)

PERMANENT_ERROR_PHRASES = (
    "private video",
    "video is private",
    "has been removed",
    "account associated with this video has been terminated",
    "copyright claim",
)

def is_disk_full_error(message):
    if not message:
        return False
    lowered = str(message).lower()
    return any(phrase in lowered for phrase in DISK_FULL_PHRASES)

def is_http_403_error(message):
    return bool(message and HTTP_403_RE.search(str(message)))

def get_entry_url(entry):
    """Return the canonical page URL for an extracted entry so retries re-fetch fresh media URLs."""
    if not entry:
        return None
    if entry.get('_type') in ('url', 'url_transparent'):
        return entry.get('url') or entry.get('webpage_url')
    return entry.get('webpage_url') or entry.get('url')

def is_permanent_error(message):
    """Return True only when message identifies a permanently unavailable video."""
    if not message:
        return False
    lowered = str(message).lower()
    if any(phrase in lowered for phrase in TRANSIENT_ERROR_PHRASES):
        return False
    return any(phrase in lowered for phrase in PERMANENT_ERROR_PHRASES)

def classify_download_errors(errors, fallback="Video file was not created (download failed)."):
    """Search all collected errors with precedence disk_full > unavailable > http_403 > failed.
    Returns (kind, first_substantive_error)."""
    user_message = errors[0] if errors else fallback
    if any(is_disk_full_error(err) for err in errors):
        return 'disk_full', user_message
    if any(is_permanent_error(err) for err in errors):
        return 'unavailable', user_message
    if any(is_http_403_error(err) for err in errors):
        return 'http_403', user_message
    return 'failed', user_message

def _clean_ytdlp_message(msg, prefix_re):
    if msg is None:
        return ""
    cleaned = ANSI_ESCAPE_RE.sub('', str(msg).replace('\r', '')).strip()
    if not cleaned:
        return ""
    return prefix_re.sub('', cleaned).strip()

class YtdlpErrorCollector:
    """Per-operation yt-dlp logger that collects cleaned errors and forwards cleaned warnings."""

    def __init__(self, on_warning=None):
        self.errors = []
        self._on_warning = on_warning

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        cleaned = _clean_ytdlp_message(msg, WARNING_PREFIX_RE)
        if cleaned and self._on_warning is not None:
            self._on_warning(cleaned)

    def error(self, msg):
        cleaned = _clean_ytdlp_message(msg, ERROR_PREFIX_RE)
        if not cleaned:
            return
        self.errors.append(cleaned)
        if sys.stderr is not None:
            try:
                sys.stderr.write(f"{cleaned}\n")
            except OSError:
                pass

def parse_srt(srt_text):
    blocks = re.split(r'\n\s*\n', srt_text.strip())
    subtitles = []
    for b in blocks:
        lines = [l.strip() for l in b.strip().split('\n') if l.strip()]
        if len(lines) >= 3:
            idx = lines[0]
            timing = lines[1]
            text = ' '.join(lines[2:])
            subtitles.append({'idx': idx, 'timing': timing, 'text': text})
    return subtitles

def translate_texts(texts, target='ar'):
    combined = ' ||| '.join(texts)
    try:
        url = f'https://translate.googleapis.com/translate_a/single?client=dict-chrome-ex&sl=auto&tl={target}&dt=t&q=' + urllib.parse.quote(combined)
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            full_res = ''.join([part[0] for part in data[0] if part[0]])
            parts = [p.strip() for p in full_res.split('|||')]
            if len(parts) == len(texts):
                return parts
    except Exception:
        pass

    # Fallback line by line
    results = []
    for t in texts:
        try:
            url = f'https://translate.googleapis.com/translate_a/single?client=dict-chrome-ex&sl=auto&tl={target}&dt=t&q=' + urllib.parse.quote(t)
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                results.append(''.join([part[0] for part in data[0] if part[0]]))
        except Exception:
            results.append(t)
    return results

def translate_srt_file(input_srt_path, output_srt_path, target='ar', progress_callback=None):
    try:
        with open(input_srt_path, 'r', encoding='utf-8', errors='ignore') as f:
            srt_content = f.read()

        subs = parse_srt(srt_content)
        if not subs:
            return False

        chunk_size = 30
        total_subs = len(subs)
        translated_subs = []

        for i in range(0, total_subs, chunk_size):
            chunk = subs[i:i+chunk_size]
            texts = [s['text'] for s in chunk]
            trans_texts = translate_texts(texts, target)
            for s, trans in zip(chunk, trans_texts):
                translated_subs.append({'idx': s['idx'], 'timing': s['timing'], 'text': trans})
            
            if progress_callback:
                progress_callback(min(i + chunk_size, total_subs), total_subs)
            time.sleep(0.08)

        output_lines = []
        for s in translated_subs:
            output_lines.append(f"{s['idx']}\n{s['timing']}\n{s['text']}\n")

        with open(output_srt_path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(output_lines))

        return True
    except Exception:
        return False

def extract_subtitle_from_video(video_file, output_srt):
    try:
        cmd = ['ffmpeg', '-y', '-i', video_file, '-map', '0:s:0', '-c:s', 'srt', output_srt]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return res.returncode == 0 and os.path.exists(output_srt) and os.path.getsize(output_srt) > 0
    except Exception:
        return False

INVALID_FOLDER_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _sanitize_folder_chars(text):
    return INVALID_FOLDER_CHARS_RE.sub('_', text).strip().rstrip('. ')


def make_folder_name(title):
    """Turn a playlist title into a valid Windows folder name."""
    name = _sanitize_folder_chars(title)
    if len(name) > 100:
        name = name[:100].rstrip('. ')
    return name or "Playlist"


def _is_valid_subdir(subdir):
    if subdir is None:
        return True
    if not isinstance(subdir, str) or not subdir:
        return False
    return _sanitize_folder_chars(subdir) == subdir

def _create_staging_dir(target_dir):
    # Use os.mkdir instead of tempfile.mkdtemp so Windows inherits the target folder's ACL
    for _ in range(16):
        candidate = os.path.join(target_dir, f".rd-{secrets.token_hex(3)}")
        try:
            os.mkdir(candidate)
            return candidate
        except FileExistsError:
            continue
    raise OSError("Could not create a unique redownload staging folder.")

EMBEDDED_SUBTITLE_SUFFIX_RE = re.compile(r'^(?:(?:ar|en)(?:-[\w-]+)?\.)?(srt|vtt)$', re.IGNORECASE)

def _iter_video_sidecars(video_path):
    video_dir = os.path.dirname(video_path)
    prefix = os.path.splitext(os.path.basename(video_path))[0] + '.'
    try:
        entries = os.listdir(video_dir or '.')
    except OSError:
        return
    for name in entries:
        if not name.startswith(prefix):
            continue
        full_path = os.path.join(video_dir, name) if video_dir else name
        if os.path.isfile(full_path):
            yield name[len(prefix):], full_path

def find_subtitle_files(video_path, lang):
    """Find subtitle files yt-dlp wrote for a video and language, e.g. '<base>.ar.srt', '<base>.ar-orig.vtt'.
    Returns paths ordered by preference: exact code, then '-orig', then other variants; SRT before VTT."""
    suffix_re = re.compile(rf'^{re.escape(lang)}(-[\w-]+)?\.(srt|vtt)$', re.IGNORECASE)
    matches = []
    for suffix, full_path in _iter_video_sidecars(video_path):
        match = suffix_re.match(suffix)
        if not match:
            continue
        variant = (match.group(1) or '').lower()
        ext = match.group(2).lower()
        rank = (0 if not variant else 1 if variant == '-orig' else 2, 0 if ext == 'srt' else 1, suffix)
        matches.append((rank, full_path))
    matches.sort(key=lambda pair: pair[0])
    return [path for _, path in matches]

def find_video_subtitle_files(video_path):
    """Find Arabic, English, and bare sidecar subtitle files belonging to video_path."""
    return sorted(
        full_path
        for suffix, full_path in _iter_video_sidecars(video_path)
        if EMBEDDED_SUBTITLE_SUFFIX_RE.match(suffix)
    )

def embed_subtitles_to_video(video_file, subtitle_tracks):
    if not os.path.exists(video_file) or not subtitle_tracks:
        return False

    valid_tracks = [t for t in subtitle_tracks if os.path.exists(t[0])]
    if not valid_tracks:
        return False

    temp_out = video_file + ".temp_sub.mkv"
    cmd = ['ffmpeg', '-y', '-i', video_file]
    for srt_path, _, _ in valid_tracks:
        cmd.extend(['-i', srt_path])

    # Without explicit -map ffmpeg keeps only one subtitle stream, so map every track.
    # Existing subtitle streams are dropped to avoid duplicates of the tracks we add.
    cmd.extend(['-map', '0', '-map', '-0:s'])
    for idx in range(len(valid_tracks)):
        cmd.extend(['-map', f'{idx + 1}:0'])

    cmd.extend(['-c', 'copy', '-c:s', 'srt'])
    for idx, (_, lang, title) in enumerate(valid_tracks):
        cmd.extend([
            f'-metadata:s:s:{idx}', f'language={lang}',
            f'-metadata:s:s:{idx}', f'title={title}',
            # First track (Arabic when available) is shown by default in players
            f'-disposition:s:{idx}', 'default' if idx == 0 else '0',
        ])
    cmd.append(temp_out)
    
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if res.returncode == 0 and os.path.exists(temp_out) and os.path.getsize(temp_out) > 0:
            os.replace(temp_out, video_file)
            return True
    except Exception:
        pass
    finally:
        if os.path.exists(temp_out):
            try: os.remove(temp_out)
            except: pass
    return False

# Subclasses DownloadCancelled so yt-dlp's ignoreerrors does not swallow cancellation
class CancelDownloadException(yt_dlp.utils.DownloadCancelled):
    pass

@dataclass(frozen=True)
class DownloadOptions:
    quality: str = "720p (FFmpeg)"
    subtitles: bool = False
    auto_subtitles: bool = True
    embed_subtitles: bool = True
    sub_lang: str = "Arabic + English"
    thumbnails: bool = False


@dataclass(frozen=True)
class RestoredQueueItem:
    item: dict
    checked: bool
    redownload: bool
    target: tuple | None


def _clean_duration(seconds):
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


def _validate_saved_duration(seconds):
    if seconds is None:
        return True, None
    cleaned = _clean_duration(seconds)
    return (cleaned is not None), cleaned


def _validate_saved_url(raw_url):
    if not isinstance(raw_url, str) or not raw_url or any(ch.isspace() for ch in raw_url):
        return None
    return normalize_link(raw_url)


def _apply_fields_to_target(target, fields):
    target_dir, options = target
    new_dir = fields.get('save_dir', target_dir)
    option_updates = {k: v for k, v in fields.items() if k != 'save_dir'}
    new_opts = dataclass_replace(options, **option_updates) if option_updates else options
    return (new_dir, new_opts)


def _serialize_target(target):
    save_dir, options = target
    return {
        'save_dir': save_dir,
        'options': {
            'quality': options.quality,
            'subtitles': options.subtitles,
            'auto_subtitles': options.auto_subtitles,
            'embed_subtitles': options.embed_subtitles,
            'sub_lang': options.sub_lang,
            'thumbnails': options.thumbnails,
        },
    }


def _parse_saved_options(raw_opts):
    if not isinstance(raw_opts, dict):
        return None
    raw_quality = raw_opts.get('quality')
    if not isinstance(raw_quality, str) or (
        raw_quality not in _QUALITY_INTERNAL_TO_LABEL and raw_quality not in _QUALITY_LEGACY_MAP
    ):
        return None
    raw_sub_lang = raw_opts.get('sub_lang')
    if not isinstance(raw_sub_lang, str) or raw_sub_lang.strip().lower() not in _SUB_LANG_LOWER_MAP:
        return None
    subtitles = _coerce_bool(raw_opts.get('subtitles'), None)
    auto_subtitles = _coerce_bool(raw_opts.get('auto_subtitles'), None)
    embed_subtitles = _coerce_bool(raw_opts.get('embed_subtitles'), None)
    thumbnails = _coerce_bool(raw_opts.get('thumbnails'), None)
    if None in (subtitles, auto_subtitles, embed_subtitles, thumbnails):
        return None
    return DownloadOptions(
        quality=normalize_quality(raw_quality),
        subtitles=subtitles,
        auto_subtitles=auto_subtitles,
        embed_subtitles=embed_subtitles,
        sub_lang=normalize_sub_lang(raw_sub_lang),
        thumbnails=thumbnails,
    )


def _parse_saved_target(raw_target):
    if raw_target is None:
        return True, None
    if not isinstance(raw_target, dict):
        return False, None
    save_dir = raw_target.get('save_dir')
    if not isinstance(save_dir, str) or not save_dir.strip() or not os.path.isabs(save_dir):
        return False, None
    options = _parse_saved_options(raw_target.get('options'))
    if options is None:
        return False, None
    return True, (save_dir, options)


def _parse_saved_entry(raw_entry):
    if not isinstance(raw_entry, dict):
        return None
    webpage_url = _validate_saved_url(raw_entry.get('webpage_url'))
    if webpage_url is None:
        return None
    title = raw_entry.get('title')
    if title is not None and not isinstance(title, str):
        return None
    duration_ok, duration = _validate_saved_duration(raw_entry.get('duration'))
    if not duration_ok:
        return None
    return {'webpage_url': webpage_url, 'title': title, 'duration': duration}


def _parse_saved_queue_item(raw_item):
    if not isinstance(raw_item, dict):
        return None
    index, playlist, subdir = raw_item.get('index'), raw_item.get('playlist'), raw_item.get('subdir')
    checked, redownload = raw_item.get('checked'), raw_item.get('redownload')
    if (
        type(index) is not int or index < 1
        or not isinstance(playlist, str) or not playlist.strip()
        or not _is_valid_subdir(subdir)
        or type(checked) is not bool or type(redownload) is not bool
    ):
        return None
    raw_source = raw_item.get('source_url')
    source_url = None if raw_source is None else _validate_saved_url(raw_source)
    entry = _parse_saved_entry(raw_item.get('entry'))
    target_ok, target = _parse_saved_target(raw_item.get('target'))
    if (raw_source is not None and source_url is None) or entry is None or not target_ok:
        return None
    restored = {
        'key': 0, 'index': index, 'entry': entry,
        'playlist': playlist, 'subdir': subdir, 'source_url': source_url,
    }
    return RestoredQueueItem(item=restored, checked=checked, redownload=redownload, target=target)


def _parse_saved_pending_links(raw_links):
    if not isinstance(raw_links, list):
        return []
    links = []
    seen = set()
    for raw_url in raw_links:
        url = _validate_saved_url(raw_url)
        if url and url not in seen:
            seen.add(url)
            links.append(url)
    return links

def should_skip_subtitles_for_audio(options):
    return options.subtitles and options.embed_subtitles and "Audio Only" in options.quality

VIDEO_STATUS_STYLES = {
    'waiting': ("Waiting", "#a0a6b0"),
    'downloading': ("Downloading", "#64b5f6"),
    'processing': ("Processing", "#d0d4dc"),
    'translating': ("Translating", "#d0d4dc"),
    'embedding': ("Embedding", "#d0d4dc"),
    'done': ("Done", "#4cd98b"),
    'failed': ("Failed", "#f0716e"),
    'skipped': ("Skipped", "#a0a6b0"),
    'cancelled': ("Cancelled", "#e0b050"),
}

def format_video_status(status, percent=None):
    label, color = VIDEO_STATUS_STYLES[status]
    if status == 'downloading' and percent is not None:
        clamped = max(0, min(100, int(round(percent * 100))))
        return f"{clamped}%", color
    return label, color

def format_duration(seconds):
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return ""
    if not math.isfinite(seconds) or seconds <= 0:
        return ""
    total = int(seconds)
    if total <= 0:
        return ""
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"

def format_speed(speed):
    if not speed:
        return ""
    if speed < 1024:
        return f"{speed:.0f} B/s"
    if speed < 1024 ** 2:
        return f"{speed / 1024:.1f} KB/s"
    return f"{speed / (1024 ** 2):.1f} MB/s"

def format_footer_stats(done, total, failed=0, skipped=0, speed=0, downloading=False):
    parts = [f"{done} of {total} done"]
    if failed > 0:
        parts.append(f"{failed} failed")
    if skipped > 0:
        parts.append(f"{skipped} skipped")
    if downloading and speed > 0:
        parts.append(format_speed(speed))
    return " · ".join(parts)

class YouTubeDownloaderApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.title("YouTube Downloader")
        self.minsize(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT)
        init_w, init_h, init_x, init_y = compute_initial_geometry(
            _get_work_area(self), self._get_scaling('window')
        )
        self.geometry(f"{init_w}x{init_h}+{init_x}+{init_y}")
        self.configure(fg_color=COLOR_BG)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        # State variables
        self.cancel_event = threading.Event()
        self.download_thread = None
        self.save_dir = default_downloads_dir()
        self._stored_save_dir = None
        self.log_buffer = deque(maxlen=LOG_MAX_LINES)
        self._closing = False
        self._activity_log = ActivityLogFile(ACTIVITY_LOG_FILE)
        self.settings_window = None
        self._settings_open = False
        self.settings_log_box = None
        self.settings_close_btn = None
        self._settings_log_lines = 0
        self.version_labels = {}
        self._versions_token = 0

        self.fetched_entries = []
        self.loaded_urls = set()
        self.list_finished = False
        self.is_loading = False
        self._loading_urls = []
        self.job_targets = {}
        self._session_changed_fields = {}
        self._queue_lock = None
        self._queue_writer = None
        self._queue_save_after_id = None
        self._queue_save_pending = False
        self._load_token = 0
        self._render_token = 0
        self._pending_render_items = deque()
        self._render_show_headers = False
        self._render_active = False
        self._render_after_id = None
        self._resize_after_id = None
        self._last_list_width = 0
        self._row_font = None
        self._status_font = None
        self._header_font = None
        self._pending_quality_error = None

        self.video_list_rows = {}
        self.video_list_labels = {}
        self.video_list_duration_labels = {}
        self.video_list_status_labels = {}
        self.video_list_prog_bars = {}
        self.video_list_titles = {}
        self.video_list_vars = {}
        self.video_list_checks = {}
        self.row_status = {}
        self.completed_keys = set()
        self.skipped_keys = set()
        self.redownload_keys = set()
        self.empty_state_label = None

        # Parallel download queue (shared with worker threads, guarded by dl_cond)
        self.dl_cond = threading.Condition()
        self.is_downloading = False
        self.workers_enabled = False
        self.job_queue = deque()
        self.queued_keys = set()
        self.logged_ytdlp_warnings = set()
        self.active_progress = {}
        self.active_speed = {}
        self.failed_videos = []
        self.skipped_videos = []
        self.disk_full_aborted = False
        self.total_selected = 0
        self.done_count = 0
        self.worker_count = 0
        self.max_parallel = 3

        self.setup_ui()
        self.create_context_menu()
        self.load_settings()
        self.update_action_buttons()
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self._load_startup_log()
        self._init_queue_persistence()

    def setup_ui(self):
        # Internal variables keep settings.json schema stable; OptionMenus bind only to display vars
        self.quality_var = ctk.StringVar(value=DEFAULT_QUALITY)
        self.quality_display_var = ctk.StringVar(value=quality_to_label(DEFAULT_QUALITY))
        self.subtitles_var = ctk.BooleanVar(value=False)
        self.sub_lang_var = ctk.StringVar(value=DEFAULT_SUB_LANG)
        self.subtitles_display_var = ctk.StringVar(value=subtitles_to_label(False, DEFAULT_SUB_LANG))
        self.auto_subtitles_var = ctk.BooleanVar(value=True)
        self.embed_subtitles_var = ctk.BooleanVar(value=True)
        self.thumbnail_var = ctk.BooleanVar(value=False)
        self.parallel_var = ctk.StringVar(value=DEFAULT_PARALLEL)
        self.parallel_display_var = ctk.StringVar(value=DEFAULT_PARALLEL)
        self.select_all_var = ctk.BooleanVar(value=False)

        self._row_font = self._ui_font(13)
        self._status_font = self._ui_font(12)
        self._header_font = self._ui_font(12, weight="bold")
        font_body = self._row_font
        font_small = self._status_font
        font_bold = self._ui_font(13, weight="bold")
        font_btn = font_bold

        root = ctk.CTkFrame(self, fg_color="transparent")
        root.grid(row=0, column=0, sticky="nsew", padx=20, pady=16)
        root.grid_columnconfigure(0, weight=1)
        root.grid_rowconfigure(4, weight=1)

        # 1. Link row
        link_row = ctk.CTkFrame(root, fg_color="transparent")
        link_row.grid(row=0, column=0, sticky="ew")
        link_row.grid_columnconfigure(0, weight=1)

        self.url_entry = ctk.CTkEntry(
            link_row,
            placeholder_text="Paste a YouTube link",
            height=38,
            fg_color=COLOR_SURFACE,
            border_color=COLOR_BORDER,
            text_color=COLOR_TEXT,
            placeholder_text_color=COLOR_MUTED,
            font=font_body,
        )
        self.url_entry.grid(row=0, column=0, sticky="ew", padx=(0, 10))
        self.url_entry._entry.bind("<Return>", lambda _e: self.submit_entry_links(), add="+")
        self.url_entry._entry.bind("<<Paste>>", self._on_entry_paste, add="+")
        self.url_entry._entry.bind("<Control-KeyPress>", self._on_entry_control_key, add="+")
        self.url_entry._entry.bind("<KeyRelease>", self._on_entry_key_release, add="+")

        self.paste_btn = ctk.CTkButton(
            link_row,
            text="Paste",
            width=88,
            height=38,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            text_color="#ffffff",
            text_color_disabled=COLOR_MUTED,
            font=font_btn,
            command=self.paste_url,
        )
        self.paste_btn.grid(row=0, column=1)

        self.link_feedback_label = ctk.CTkLabel(
            root, text="", anchor="w", text_color=COLOR_ERROR, font=font_small, height=0
        )
        self.link_feedback_label.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        self.link_feedback_label.grid_remove()

        # 2. Options row
        options_row = ctk.CTkFrame(root, fg_color="transparent")
        options_row.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        options_row.grid_columnconfigure(4, weight=1)

        ctk.CTkLabel(options_row, text="Quality", text_color=COLOR_MUTED, font=font_body).grid(row=0, column=0, padx=(0, 8))
        self.quality_menu = ctk.CTkOptionMenu(
            options_row,
            variable=self.quality_display_var,
            values=[label for label, _ in QUALITY_OPTIONS],
            width=126,
            height=32,
            fg_color=COLOR_CONTROL,
            button_color=COLOR_CONTROL,
            button_hover_color=COLOR_CONTROL_HOVER,
            text_color=COLOR_TEXT,
            font=font_body,
            dropdown_font=font_body,
            command=self._on_quality_selected,
        )
        self.quality_menu.grid(row=0, column=1, padx=(0, 18))

        ctk.CTkLabel(options_row, text="Subtitles", text_color=COLOR_MUTED, font=font_body).grid(row=0, column=2, padx=(0, 8))
        self.subtitles_menu = ctk.CTkOptionMenu(
            options_row,
            variable=self.subtitles_display_var,
            values=[label for label, _ in SUBTITLE_OPTIONS],
            width=152,
            height=32,
            fg_color=COLOR_CONTROL,
            button_color=COLOR_CONTROL,
            button_hover_color=COLOR_CONTROL_HOVER,
            text_color=COLOR_TEXT,
            font=font_body,
            dropdown_font=font_body,
            command=self._on_subtitles_selected,
        )
        self.subtitles_menu.grid(row=0, column=3, padx=(0, 12))

        self.settings_btn = ctk.CTkButton(
            options_row,
            text="Settings",
            width=88,
            height=32,
            fg_color=COLOR_CONTROL,
            hover_color=COLOR_CONTROL_HOVER,
            text_color=COLOR_TEXT,
            font=font_body,
            command=self.open_settings,
        )
        self.settings_btn.grid(row=0, column=5, sticky="e")

        # 3. Folder row
        folder_row = ctk.CTkFrame(root, fg_color="transparent")
        folder_row.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        folder_row.grid_columnconfigure(0, weight=1)

        self.folder_label = ctk.CTkLabel(
            folder_row, text="", anchor="w", text_color=COLOR_MUTED, font=font_small
        )
        self.folder_label.grid(row=0, column=0, sticky="ew", padx=(0, 10))

        self.change_folder_btn = ctk.CTkButton(
            folder_row,
            text="Change",
            width=88,
            height=28,
            fg_color=COLOR_CONTROL,
            hover_color=COLOR_CONTROL_HOVER,
            text_color=COLOR_TEXT,
            font=font_small,
            command=self.browse_directory,
        )
        self.change_folder_btn.grid(row=0, column=1)

        # 4. List card
        list_card = ctk.CTkFrame(
            root, fg_color=COLOR_SURFACE, border_width=1, border_color=COLOR_BORDER, corner_radius=10
        )
        list_card.grid(row=4, column=0, sticky="nsew", pady=(14, 14))
        list_card.grid_columnconfigure(0, weight=1)
        list_card.grid_rowconfigure(2, weight=1)

        list_header = ctk.CTkFrame(list_card, fg_color="transparent")
        list_header.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 8))
        list_header.grid_columnconfigure(0, weight=1)

        self.select_all_check = ctk.CTkCheckBox(
            list_header,
            text="All (0 videos)",
            variable=self.select_all_var,
            text_color=COLOR_TEXT,
            text_color_disabled=COLOR_MUTED,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            font=font_body,
            command=self.toggle_select_all,
        )
        self.select_all_check.grid(row=0, column=0, sticky="w")

        self.redownload_btn = ctk.CTkButton(
            list_header,
            text="",
            width=140,
            height=28,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            text_color="#ffffff",
            text_color_disabled=COLOR_MUTED,
            font=font_small,
            command=self.redownload_selected,
        )
        self.redownload_btn.grid(row=0, column=1, sticky="e", padx=(0, 8))
        self.redownload_btn.grid_remove()

        self.clear_btn = ctk.CTkButton(
            list_header,
            text="Clear",
            width=68,
            height=28,
            fg_color=COLOR_CONTROL,
            hover_color=COLOR_CONTROL_HOVER,
            text_color=COLOR_TEXT,
            text_color_disabled=COLOR_MUTED,
            font=font_small,
            state="disabled",
            command=self.clear_list,
        )
        self.clear_btn.grid(row=0, column=2, sticky="e")

        ctk.CTkFrame(list_card, height=1, fg_color=COLOR_BORDER).grid(row=1, column=0, sticky="ew")

        self.video_list_frame = ctk.CTkScrollableFrame(list_card, fg_color="transparent")
        self.video_list_frame.grid(row=2, column=0, sticky="nsew", padx=4, pady=4)
        self.video_list_frame.grid_columnconfigure(0, weight=1)
        self.video_list_frame.bind("<Configure>", self._on_list_resize, add="+")
        self._show_empty_state()

        # 5. Footer
        footer = ctk.CTkFrame(root, fg_color="transparent")
        footer.grid(row=5, column=0, sticky="ew")
        footer.grid_columnconfigure(0, weight=1)

        status_row = ctk.CTkFrame(footer, fg_color="transparent")
        status_row.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        status_row.grid_columnconfigure(0, weight=1)

        self.status_label = ctk.CTkLabel(
            status_row, text="Ready", anchor="w", text_color=COLOR_TEXT, font=font_bold
        )
        self.status_label.grid(row=0, column=0, sticky="w")

        self.stats_label = ctk.CTkLabel(
            status_row, text="", anchor="e", text_color=COLOR_MUTED, font=font_small
        )
        self.stats_label.grid(row=0, column=1, sticky="e")

        self.playlist_prog_bar = ctk.CTkProgressBar(
            footer, height=8, fg_color=COLOR_CONTROL, progress_color=COLOR_CONTROL
        )
        self.playlist_prog_bar.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        self._set_total_progress(0)

        actions_row = ctk.CTkFrame(footer, fg_color="transparent")
        actions_row.grid(row=2, column=0, sticky="ew")
        actions_row.grid_columnconfigure(2, weight=1)

        self.main_action_btn = ctk.CTkButton(
            actions_row,
            text="Download",
            width=176,
            height=38,
            fg_color=COLOR_CONTROL,
            hover_color=COLOR_CONTROL,
            text_color="#ffffff",
            text_color_disabled=COLOR_MUTED,
            font=font_btn,
            state="disabled",
            command=self._on_main_button_click,
        )
        self.main_action_btn.grid(row=0, column=0, sticky="w")

        self.add_action_btn = ctk.CTkButton(
            actions_row,
            text="",
            width=136,
            height=38,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            text_color="#ffffff",
            font=font_btn,
            command=lambda: self.start_download(),
        )
        self.add_action_btn.grid(row=0, column=1, sticky="w", padx=(10, 0))
        self.add_action_btn.grid_remove()

        self.open_folder_btn = ctk.CTkButton(
            actions_row,
            text="Open folder",
            width=116,
            height=38,
            fg_color=COLOR_CONTROL,
            hover_color=COLOR_CONTROL_HOVER,
            text_color=COLOR_TEXT,
            font=font_body,
            command=self.open_folder,
        )
        self.open_folder_btn.grid(row=0, column=3, sticky="e")

    def _ui_font(self, size=13, weight="normal"):
        if UI_FONT_FAMILY:
            return ctk.CTkFont(family=UI_FONT_FAMILY, size=size, weight=weight)
        return ctk.CTkFont(size=size, weight=weight)

    def _on_quality_selected(self, label):
        quality = label_to_quality(label)
        self.quality_var.set(quality)
        self.save_settings()
        self._on_target_controls_changed(quality=quality)

    def _on_subtitles_selected(self, label):
        enabled, lang = label_to_subtitles(label, self.sub_lang_var.get())
        self.subtitles_var.set(enabled)
        self.sub_lang_var.set(lang)
        self.save_settings()
        self._on_target_controls_changed(subtitles=enabled, sub_lang=lang)

    def _on_auto_subtitles_toggled(self):
        self.save_settings()
        self._on_target_controls_changed(auto_subtitles=bool(self.auto_subtitles_var.get()))

    def _on_embed_subtitles_toggled(self):
        self.save_settings()
        self._on_target_controls_changed(embed_subtitles=bool(self.embed_subtitles_var.get()))

    def _on_thumbnail_toggled(self):
        self.save_settings()
        self._on_target_controls_changed(thumbnails=bool(self.thumbnail_var.get()))

    def _on_parallel_selected(self, value):
        self.parallel_var.set(normalize_parallel(value))
        self.save_settings()

    def _is_row_checked(self, key):
        var = self.video_list_vars.get(key)
        return bool(var is not None and var.get())

    def _apply_target_fields(self, keys, fields):
        changed = False
        for key in keys:
            old_target = self.job_targets.get(key)
            if old_target is None:
                continue
            new_target = _apply_fields_to_target(old_target, fields)
            if new_target != old_target:
                self.job_targets[key] = new_target
                changed = True
        return changed

    def _on_target_controls_changed(self, **fields):
        with self.dl_cond:
            running_session = (
                self.is_downloading
                and self.workers_enabled
                and not self.cancel_event.is_set()
            )
            finished_keys = self._finished_keys_locked()
        if running_session:
            self._session_changed_fields.update(fields)
            return
        target_keys = [
            key
            for key in self.job_targets
            if key not in finished_keys and self._is_row_checked(key)
        ]
        if self._apply_target_fields(target_keys, fields):
            self._schedule_queue_save()

    def _get_scaling(self, kind='widget'):
        # CustomTkinter exposes active scaling factors only via private _get_*_scaling methods
        target = getattr(self, 'video_list_frame', None) if kind == 'widget' else (self if 'tk' in self.__dict__ else None)
        getter = getattr(target, f'_get_{kind}_scaling', None)
        return (getter() or 1.0) if callable(getter) else 1.0

    def _available_folder_chars(self):
        scale = self._get_scaling('widget')
        try:
            width = self.winfo_width() if 'tk' in self.__dict__ else 0
        except tk.TclError:
            width = 0
        unscaled_width = (width / scale) if width >= 200 else float(WINDOW_DEFAULT_WIDTH)
        return max(32, min(80, int((unscaled_width - 210) / 7.5)))

    def _update_folder_label(self):
        self.folder_label.configure(text=f"Save to: {shorten_path(self.save_dir, self._available_folder_chars())}")

    def _set_total_progress(self, value):
        clamped = max(0.0, min(1.0, float(value)))
        self.playlist_prog_bar.configure(
            progress_color=COLOR_CONTROL if clamped <= 0.0 else COLOR_ACCENT
        )
        self.playlist_prog_bar.set(clamped)

    def _set_link_feedback(self, message="", is_error=True):
        if message:
            self.link_feedback_label.configure(
                text=message, text_color=COLOR_ERROR if is_error else COLOR_MUTED
            )
            self.link_feedback_label.grid()
        else:
            self.link_feedback_label.configure(text="")
            self.link_feedback_label.grid_remove()

    def _set_entry_text(self, text):
        was_disabled = self.url_entry.cget("state") == "disabled"
        if was_disabled:
            self.url_entry.configure(state="normal")
        self.url_entry.delete(0, tk.END)
        if text:
            self.url_entry.insert(0, text)
        if was_disabled:
            self.url_entry.configure(state="disabled")

    def _show_empty_state(self):
        if self.empty_state_label is None or not self.empty_state_label.winfo_exists():
            self.empty_state_label = ctk.CTkLabel(
                self.video_list_frame,
                text="Paste a YouTube link above to get started.",
                text_color=COLOR_MUTED,
                font=self._ui_font(13),
            )
            self.empty_state_label.grid(row=0, column=0, pady=80, sticky="ew")

    def _hide_empty_state(self):
        if self.empty_state_label is not None:
            try:
                self.empty_state_label.destroy()
            except tk.TclError:
                pass
            self.empty_state_label = None

    def _measure_title_width(self, text):
        if self._row_font is not None:
            return self._row_font.measure(text)
        return len(text) * 7

    def _available_title_width(self):
        scale = self._get_scaling('widget')
        try:
            list_width = self.video_list_frame.winfo_width()
        except (tk.TclError, AttributeError):
            list_width = 0
        unscaled_list_width = (list_width / scale) if list_width >= 200 else 680.0
        # Reserve space for checkbox, length and status columns, paddings, and scaled-font rounding
        return max(140, int(unscaled_list_width - 250))

    def _format_row_title(self, full_title):
        return truncate_text_to_width(full_title, self._measure_title_width, self._available_title_width())

    def _on_list_resize(self, event=None):
        width = getattr(event, "width", 0)
        if width and width == self._last_list_width:
            return
        if width:
            self._last_list_width = width
        if self._resize_after_id is not None:
            try:
                self.after_cancel(self._resize_after_id)
            except tk.TclError:
                pass
        self._resize_after_id = self.after(40, self._refresh_row_titles)

    def _refresh_row_titles(self):
        self._resize_after_id = None
        self._update_folder_label()
        for key, lbl in list(self.video_list_labels.items()):
            full_title = self.video_list_titles.get(key)
            if full_title is not None:
                try:
                    lbl.configure(text=self._format_row_title(full_title))
                except tk.TclError:
                    pass

    def open_settings(self):
        if self.settings_window is None or not self.settings_window.winfo_exists():
            win = ctk.CTkToplevel(self)
            win.title("Settings")
            win.geometry("520x640")
            win.minsize(460, 580)
            win.configure(fg_color=COLOR_BG)
            win.protocol("WM_DELETE_WINDOW", self.close_settings)
            win.grid_columnconfigure(0, weight=1)
            win.grid_rowconfigure(3, weight=1)

            font_body = self._ui_font(13)
            font_small = self._ui_font(11)

            options_card = ctk.CTkFrame(
                win, fg_color=COLOR_SURFACE, border_width=1, border_color=COLOR_BORDER, corner_radius=10
            )
            options_card.grid(row=0, column=0, sticky="ew", padx=20, pady=(18, 12))
            options_card.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                options_card, text="Download options", text_color=COLOR_TEXT,
                font=self._ui_font(14, weight="bold"), anchor="w"
            ).grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 10))

            parallel_row = ctk.CTkFrame(options_card, fg_color="transparent")
            parallel_row.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 10))
            parallel_row.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(
                parallel_row, text="Download at the same time", text_color=COLOR_TEXT, font=font_body, anchor="w"
            ).grid(row=0, column=0, sticky="w")
            ctk.CTkLabel(
                parallel_row, text="Applies to the next download session", text_color=COLOR_MUTED,
                font=font_small, anchor="w"
            ).grid(row=1, column=0, sticky="w")
            self.parallel_display_var.set(normalize_parallel(self.parallel_var.get()))
            ctk.CTkOptionMenu(
                parallel_row,
                variable=self.parallel_display_var,
                values=list(VALID_PARALLEL_VALUES),
                width=72,
                fg_color=COLOR_CONTROL,
                button_color=COLOR_CONTROL,
                button_hover_color=COLOR_CONTROL_HOVER,
                text_color=COLOR_TEXT,
                font=font_body,
                dropdown_font=font_body,
                command=self._on_parallel_selected,
            ).grid(row=0, column=1, rowspan=2, sticky="e", padx=(12, 0))

            ctk.CTkCheckBox(
                options_card,
                text="Use automatic captions when no others exist",
                variable=self.auto_subtitles_var,
                text_color=COLOR_TEXT,
                fg_color=COLOR_ACCENT,
                hover_color=COLOR_ACCENT_HOVER,
                font=font_body,
                command=self._on_auto_subtitles_toggled,
            ).grid(row=2, column=0, sticky="w", padx=16, pady=6)

            ctk.CTkCheckBox(
                options_card,
                text="Put subtitles inside the video file",
                variable=self.embed_subtitles_var,
                text_color=COLOR_TEXT,
                fg_color=COLOR_ACCENT,
                hover_color=COLOR_ACCENT_HOVER,
                font=font_body,
                command=self._on_embed_subtitles_toggled,
            ).grid(row=3, column=0, sticky="w", padx=16, pady=6)

            ctk.CTkCheckBox(
                options_card,
                text="Add the video's picture to the file",
                variable=self.thumbnail_var,
                text_color=COLOR_TEXT,
                fg_color=COLOR_ACCENT,
                hover_color=COLOR_ACCENT_HOVER,
                font=font_body,
                command=self._on_thumbnail_toggled,
            ).grid(row=4, column=0, sticky="w", padx=16, pady=(6, 14))

            versions_card = ctk.CTkFrame(
                win, fg_color=COLOR_SURFACE, border_width=1, border_color=COLOR_BORDER, corner_radius=10
            )
            versions_card.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 12))
            versions_card.grid_columnconfigure(1, weight=1)

            ctk.CTkLabel(
                versions_card, text="Versions", text_color=COLOR_TEXT,
                font=self._ui_font(14, weight="bold"), anchor="w"
            ).grid(row=0, column=0, columnspan=2, sticky="ew", padx=16, pady=(12, 8))

            self.version_labels = {}
            version_rows = (
                ('yt_dlp', "yt-dlp"),
                ('ffmpeg', "FFmpeg"),
                ('js', "JavaScript"),
            )
            for row_idx, (field_key, label_text) in enumerate(version_rows, start=1):
                bottom_pad = 10 if row_idx == len(version_rows) else 4
                ctk.CTkLabel(
                    versions_card, text=label_text, text_color=COLOR_MUTED,
                    font=font_body, anchor="w", width=84, height=20
                ).grid(row=row_idx, column=0, sticky="nw", padx=(16, 10), pady=(0, bottom_pad))
                val_lbl = ctk.CTkLabel(
                    versions_card,
                    text="Checking...",
                    text_color=COLOR_TEXT,
                    font=font_body,
                    anchor="w",
                    justify="left",
                    height=20,
                    wraplength=280,
                )
                val_lbl.grid(row=row_idx, column=1, sticky="ew", padx=(0, 16), pady=(0, bottom_pad))
                self.version_labels[field_key] = val_lbl

            ctk.CTkLabel(
                win, text="Activity log", text_color=COLOR_TEXT,
                font=self._ui_font(13, weight="bold"), anchor="w"
            ).grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 4))

            self.settings_log_box = ctk.CTkTextbox(
                win, height=80, state="disabled", wrap="word",
                fg_color=COLOR_SURFACE, border_width=1, border_color=COLOR_BORDER,
                text_color=COLOR_MUTED, font=self._ui_font(12)
            )
            self.settings_log_box.grid(row=3, column=0, sticky="nsew", padx=20, pady=(0, 12))

            footer = ctk.CTkFrame(win, fg_color="transparent")
            footer.grid(row=4, column=0, sticky="ew", padx=20, pady=(0, 16))
            self.settings_close_btn = ctk.CTkButton(
                footer, text="Close", width=96,
                fg_color=COLOR_CONTROL, hover_color=COLOR_CONTROL_HOVER, text_color=COLOR_TEXT,
                font=font_body, command=self.close_settings,
            )
            self.settings_close_btn.pack(side="right")

            self.settings_window = win

        self.parallel_display_var.set(normalize_parallel(self.parallel_var.get()))
        self._render_log_buffer()
        self._refresh_settings_versions()
        self._settings_open = True
        self.settings_window.deiconify()
        self.settings_window.lift()
        self.settings_window.focus_force()

    def _refresh_settings_versions(self):
        self._versions_token += 1
        token = self._versions_token
        ffmpeg_lbl = self.version_labels.get('ffmpeg')
        if ffmpeg_lbl is not None:
            ffmpeg_lbl.configure(text="Checking...")

        def _gather():
            ytdlp_ver = get_ytdlp_version()
            ffmpeg_ver = detect_ffmpeg_version()
            js_ver = format_js_runtime_status()

            def _apply():
                if token != self._versions_token or self.settings_window is None:
                    return
                try:
                    if not self.settings_window.winfo_exists():
                        return
                    self.version_labels['yt_dlp'].configure(text=ytdlp_ver)
                    self.version_labels['ffmpeg'].configure(text=ffmpeg_ver)
                    self.version_labels['js'].configure(text=js_ver)
                except (tk.TclError, RuntimeError):
                    pass

            try:
                self.after(0, _apply)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_gather, daemon=True).start()

    def close_settings(self):
        self._settings_open = False
        if self.settings_window is not None and self.settings_window.winfo_exists():
            self.settings_window.withdraw()

    def _render_log_buffer(self):
        if self.settings_log_box is None:
            return
        lines = list(self.log_buffer)
        self.settings_log_box.configure(state="normal")
        self.settings_log_box.delete("1.0", "end")
        if lines:
            self.settings_log_box.insert("end", "\n".join(lines) + "\n")
            self.settings_log_box.see("end")
        self.settings_log_box.configure(state="disabled")
        self._settings_log_lines = len(lines)

    def create_context_menu(self):
        self.context_menu = tk.Menu(self, tearoff=0)
        self.context_menu.add_command(label="Paste", command=self.paste_url)
        self.url_entry._entry.bind("<Button-3>", self.show_context_menu, add="+")

    def show_context_menu(self, event):
        self.context_menu.tk_popup(event.x_root, event.y_root)

    def save_settings(self):
        settings = {
            'save_dir': self._stored_save_dir if self._stored_save_dir is not None else self.save_dir,
            'quality': normalize_quality(self.quality_var.get()),
            'subtitles': bool(self.subtitles_var.get()),
            'auto_subtitles': bool(self.auto_subtitles_var.get()),
            'embed_subtitles': bool(self.embed_subtitles_var.get()),
            'sub_lang': normalize_sub_lang(self.sub_lang_var.get()),
            'thumbnails': bool(self.thumbnail_var.get()),
            'parallel_downloads': normalize_parallel(self.parallel_var.get()),
        }
        settings_dir = os.path.dirname(os.path.abspath(SETTINGS_FILE)) or '.'
        tmp_path = None
        try:
            os.makedirs(settings_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix='.settings.', suffix='.tmp', dir=settings_dir)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(settings, f)
            os.replace(tmp_path, SETTINGS_FILE)
        except OSError:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def load_settings(self):
        self.save_dir = default_downloads_dir()
        self._stored_save_dir = None
        settings = {}
        try:
            if os.path.exists(SETTINGS_FILE):
                with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    settings = loaded
        except (OSError, ValueError):
            settings = {}

        stored_dir = settings.get('save_dir')
        if isinstance(stored_dir, str) and stored_dir.strip():
            self._stored_save_dir = stored_dir.strip()
            if os.path.isdir(self._stored_save_dir):
                self.save_dir = self._stored_save_dir

        quality = normalize_quality(settings.get('quality', DEFAULT_QUALITY))
        subtitles = _coerce_bool(settings.get('subtitles'), False)
        sub_lang = normalize_sub_lang(settings.get('sub_lang', DEFAULT_SUB_LANG))
        parallel = normalize_parallel(settings.get('parallel_downloads', DEFAULT_PARALLEL))

        self.quality_var.set(quality)
        self.quality_display_var.set(quality_to_label(quality))
        self.subtitles_var.set(subtitles)
        self.sub_lang_var.set(sub_lang)
        self.subtitles_display_var.set(subtitles_to_label(subtitles, sub_lang))
        self.auto_subtitles_var.set(_coerce_bool(settings.get('auto_subtitles'), True))
        self.embed_subtitles_var.set(_coerce_bool(settings.get('embed_subtitles'), True))
        self.thumbnail_var.set(_coerce_bool(settings.get('thumbnails'), False))
        self.parallel_var.set(parallel)
        self.parallel_display_var.set(parallel)
        self._update_folder_label()

    def cleanup_temp_files(self, output_path):
        """Remove leftover yt-dlp partial and metadata files belonging to output_path."""
        removed = 0
        for suffix, full_path in _iter_video_sidecars(output_path):
            if not VIDEO_TEMP_SUFFIX_RE.fullmatch(suffix):
                continue
            try:
                os.remove(full_path)
                removed += 1
            except OSError:
                pass
        if removed > 0:
            self.log_message(f"Cleaned up {removed} temporary file(s).")

    def open_folder(self):
        if self.save_dir and os.path.isdir(self.save_dir):
            os.startfile(self.save_dir)
        else:
            messagebox.showerror("Error", "Save folder does not exist.")

    def browse_directory(self):
        dir_path = filedialog.askdirectory(initialdir=self.save_dir if os.path.isdir(self.save_dir) else None)
        if dir_path:
            self.save_dir = dir_path
            self._stored_save_dir = dir_path
            self._update_folder_label()
            self.save_settings()
            self._on_target_controls_changed(save_dir=dir_path)

    def _read_clipboard(self):
        try:
            return self.clipboard_get()
        except tk.TclError:
            return ""

    def _on_entry_key_release(self, _event=None):
        self._schedule_queue_save()

    def _on_entry_control_key(self, event):
        # Support Ctrl+V on non-Latin (e.g. Arabic) keyboard layouts where keysym != 'v'
        if getattr(event, "keycode", None) == 86 and getattr(event, "keysym", "").lower() != "v":
            return self._on_entry_paste(event)
        return None

    def _on_entry_paste(self, _event=None):
        if self.is_loading:
            return "break"
        clip = self._read_clipboard()
        links = parse_links(clip)
        if links:
            self._set_entry_text(" ".join(links))
            self.load_links(links)
            return "break"
        if clip:
            inner = self.url_entry._entry
            try:
                if inner.selection_present():
                    inner.delete("sel.first", "sel.last")
            except tk.TclError:
                pass
            self.url_entry.insert(tk.INSERT, clip)
        return "break"

    def paste_url(self):
        if self.is_loading:
            return
        clip = self._read_clipboard()
        links = parse_links(clip)
        if not links:
            self._set_link_feedback("Clipboard does not contain a valid link.")
            return
        self._set_entry_text(" ".join(links))
        self.load_links(links)

    def submit_entry_links(self):
        if self.is_loading:
            return
        links = parse_links(self.url_entry.get())
        if not links:
            self._set_link_feedback("Please paste a valid YouTube link.")
            return
        self.load_links(links)

    def _finished_keys_locked(self):
        """Keys treated as finished by normal selection and download actions. Caller must hold dl_cond."""
        return (self.completed_keys | self.skipped_keys) - self.redownload_keys

    def toggle_select_all(self):
        target = bool(self.select_all_var.get())
        with self.dl_cond:
            finished = self._finished_keys_locked()
        for item in self.fetched_entries:
            key = item['key']
            if key in finished:
                continue
            var = self.video_list_vars.get(key)
            if var is not None:
                var.set(target)
        self.update_action_buttons()
        self._schedule_queue_save()

    def on_row_check_toggle(self):
        self.update_action_buttons()
        self._schedule_queue_save()

    def _cancel_pending_render(self):
        self._render_token += 1
        self._pending_render_items.clear()
        self._render_active = False
        if self._render_after_id is not None:
            try:
                self.after_cancel(self._render_after_id)
            except (tk.TclError, AttributeError):
                pass
            self._render_after_id = None

    def _clear_list_widgets(self):
        for widget in self.video_list_frame.winfo_children():
            widget.destroy()
        self.video_list_rows.clear()
        self.video_list_labels.clear()
        self.video_list_duration_labels.clear()
        self.video_list_status_labels.clear()
        self.video_list_prog_bars.clear()
        self.video_list_titles.clear()
        self.video_list_vars.clear()
        self.video_list_checks.clear()
        self.row_status.clear()
        self.empty_state_label = None
        canvas = getattr(self.video_list_frame, '_parent_canvas', None)
        if canvas is not None:
            try:
                canvas.yview_moveto(0.0)
                canvas.configure(scrollregion=(0, 0, 0, 0))
            except tk.TclError:
                pass

    def clear_list(self):
        with self.dl_cond:
            if self.is_downloading:
                return
            self.cancel_event.clear()
            self.disk_full_aborted = False
            self.completed_keys.clear()
            self.skipped_keys.clear()
            self.redownload_keys.clear()
            self.queued_keys.clear()
            self.logged_ytdlp_warnings.clear()
            self.failed_videos = []
            self.skipped_videos = []

        self._load_token += 1
        self._cancel_pending_render()
        self._render_show_headers = False
        self.is_loading = False
        self._loading_urls = []
        self.job_targets.clear()
        self._session_changed_fields.clear()
        self.fetched_entries = []
        self.loaded_urls.clear()
        self.list_finished = False

        self._clear_list_widgets()
        self._show_empty_state()

        self._set_entry_text("")
        self._set_link_feedback("")
        self._set_total_progress(0)
        self.status_label.configure(text="Ready")
        self.stats_label.configure(text="")
        self.update_action_buttons()
        self._schedule_queue_save()

    def _compute_current_button_state(self):
        with self.dl_cond:
            downloading = self.is_downloading
            cancelling = downloading and self.cancel_event.is_set()
            finished = self._finished_keys_locked()
            redownloadable = (self.completed_keys - self.redownload_keys) - self.skipped_keys
            queued = set(self.queued_keys)

        selected_count = 0
        unqueued_selected_count = 0
        selectable_count = 0
        redownload_selected_count = 0
        for item in self.fetched_entries:
            key = item['key']
            var = self.video_list_vars.get(key)
            checked = bool(var is not None and var.get())
            if key in finished:
                if checked and key in redownloadable:
                    redownload_selected_count += 1
                continue
            selectable_count += 1
            if checked:
                selected_count += 1
                if key not in queued:
                    unqueued_selected_count += 1

        state = compute_action_buttons(
            self.is_loading, downloading, cancelling, selected_count, unqueued_selected_count
        )
        return state, downloading, cancelling, selectable_count, selected_count, redownload_selected_count

    def update_action_buttons(self):
        (
            state,
            downloading,
            cancelling,
            selectable_count,
            selected_count,
            redownload_selected_count,
        ) = self._compute_current_button_state()
        total_count = len(self.fetched_entries)
        noun = "video" if total_count == 1 else "videos"
        self.select_all_check.configure(
            text=f"All ({total_count} {noun})",
            state="normal" if selectable_count > 0 else "disabled",
        )
        self.select_all_var.set(selectable_count > 0 and selected_count == selectable_count)
        if redownload_selected_count > 0 and not self.is_loading and not cancelling:
            self.redownload_btn.configure(
                text=f"Download again ({redownload_selected_count})",
                state="normal",
            )
            self.redownload_btn.grid()
        else:
            self.redownload_btn.grid_remove()
        self.clear_btn.configure(
            state="normal" if (not downloading and not cancelling and (total_count > 0 or self.is_loading)) else "disabled"
        )

        input_enabled = not (self.is_loading or cancelling)
        input_state = "normal" if input_enabled else "disabled"
        self.url_entry.configure(state=input_state)
        self.paste_btn.configure(
            state=input_state,
            fg_color=COLOR_ACCENT if input_enabled else COLOR_CONTROL,
            hover_color=COLOR_ACCENT_HOVER if input_enabled else COLOR_CONTROL,
        )

        if state.main_enabled:
            main_fg = COLOR_DANGER if state.main_danger else COLOR_ACCENT
            main_hover = COLOR_DANGER_HOVER if state.main_danger else COLOR_ACCENT_HOVER
        else:
            main_fg = COLOR_CONTROL
            main_hover = COLOR_CONTROL
        self.main_action_btn.configure(
            text=state.main_text,
            state="normal" if state.main_enabled else "disabled",
            fg_color=main_fg,
            hover_color=main_hover,
            text_color="#ffffff" if state.main_enabled else COLOR_MUTED,
        )

        if state.show_add:
            self.add_action_btn.configure(text=state.add_text, state="normal")
            self.add_action_btn.grid()
        else:
            self.add_action_btn.grid_remove()

    def _on_main_button_click(self):
        state, *_ = self._compute_current_button_state()
        if state.main_action == 'cancel':
            self.cancel_download()
        elif state.main_action == 'download':
            self.start_download()

    def _load_startup_log(self):
        if self._activity_log is not None:
            self.log_buffer.extend(self._activity_log.tail(STARTUP_LOG_TAIL_LINES))
        self.log_message("--- App started ---")

    def _init_queue_persistence(self):
        lock = InstanceLock(QUEUE_LOCK_FILE)
        try:
            acquired = lock.acquire()
        except OSError as exc:
            self.log_message(f"Could not open queue lock ({exc}); queue saving is disabled.")
            self.status_label.configure(text="Ready (queue saving disabled; see Activity log)")
            return
        if not acquired:
            self.log_message("Another window is already open; queue restore and saving are disabled.")
            self.status_label.configure(text="Ready (another window is open; queue won't be saved)")
            return
        self._queue_lock = lock
        self._load_and_arm_queue_writer(JsonStateFile(QUEUE_FILE))

    def _load_and_arm_queue_writer(self, state_file):
        try:
            saved_state = state_file.read()
        except CorruptStateError:
            self.log_message("Saved queue was corrupted and moved to queue.json.bad.")
            self._queue_writer = LatestStateWriter(state_file)
            return
        except StateReadError as exc:
            self.log_message(f"Could not read saved queue ({exc}); queue saving is disabled.")
            self.status_label.configure(text="Ready (could not read saved queue; see Activity log)")
            return
        self._queue_writer = LatestStateWriter(state_file)
        if saved_state is not None:
            self._restore_queue_state(saved_state)

    def _collect_restored_items(self, raw_items):
        if raw_items is None:
            return [], 0
        if not isinstance(raw_items, list):
            return [], 1
        restored = []
        dropped = 0
        for raw_item in raw_items:
            parsed = _parse_saved_queue_item(raw_item)
            if parsed is None:
                dropped += 1
            else:
                restored.append(parsed)
        return restored, dropped

    def _apply_restored_items(self, restored_records):
        items = [{**record.item, 'key': key} for key, record in enumerate(restored_records)]
        self.fetched_entries = items
        self.loaded_urls = {it['source_url'] for it in items if it.get('source_url')}
        self.list_finished = False
        self.populate_video_list(items)
        redownload_restored = set()
        for key, record in enumerate(restored_records):
            if record.target is not None:
                self.job_targets[key] = record.target
            if not record.checked and key in self.video_list_vars:
                self.video_list_vars[key].set(False)
            if record.redownload:
                redownload_restored.add(key)
        if redownload_restored:
            with self.dl_cond:
                self.completed_keys.update(redownload_restored)
                self.redownload_keys.update(redownload_restored)
        self.update_action_buttons()

    def _focus_restored_entry(self):
        if self._closing:
            return
        try:
            self.url_entry.focus_set()
        except tk.TclError:
            pass

    def _schedule_restored_entry_focus(self):
        if self._closing:
            return
        next_step = self._focus_restored_entry if self.winfo_viewable() else self._schedule_restored_entry_focus
        self.after(20, next_step)

    def _restore_queue_state(self, saved_state):
        restored_records, dropped = self._collect_restored_items(saved_state.get('items'))
        pending_links = _parse_saved_pending_links(saved_state.get('pending_links'))
        if dropped > 0:
            self.log_message(f"Skipped {dropped} invalid item(s) while restoring saved queue.")
        if restored_records:
            self._apply_restored_items(restored_records)
            count = len(restored_records)
            noun = "video" if count == 1 else "videos"
            msg = f"{count} unfinished {noun} restored. Click Download to continue."
            self.status_label.configure(text=msg)
            self.log_message(msg)
        if pending_links:
            self._set_entry_text(" ".join(pending_links))
            noun = "link" if len(pending_links) == 1 else "links"
            self._set_link_feedback(
                f"Restored {len(pending_links)} pending {noun}. Press Enter to load.",
                is_error=False,
            )
            self._focus_restored_entry()
            # CustomTkinter restores focus to root via after(1) when mainloop() maps on Windows
            self.after(0, self._schedule_restored_entry_focus)

    def _current_pending_links(self):
        if self.is_loading:
            return list(self._loading_urls)
        try:
            raw_text = self.url_entry.get()
        except tk.TclError:
            return []
        return parse_links(raw_text)

    def _serialize_queue_item(self, entry_item, redownload_keys):
        key = entry_item['key']
        entry = entry_item['entry']
        var = self.video_list_vars.get(key)
        checked = bool(var.get()) if var is not None else True
        target = self.job_targets.get(key)
        return {
            'index': entry_item['index'],
            'playlist': entry_item['playlist'],
            'subdir': entry_item['subdir'],
            'source_url': entry_item.get('source_url'),
            'entry': {
                'webpage_url': get_entry_url(entry),
                'title': entry.get('title'),
                'duration': _clean_duration(entry.get('duration')),
            },
            'checked': checked,
            'redownload': key in redownload_keys,
            'target': _serialize_target(target) if target is not None else None,
        }

    def _build_queue_snapshot(self):
        with self.dl_cond:
            finished_keys = self._finished_keys_locked()
            redownload_keys = set(self.redownload_keys)
        items = [
            self._serialize_queue_item(entry_item, redownload_keys)
            for entry_item in self.fetched_entries
            if entry_item['key'] not in finished_keys
        ]
        pending_links = self._current_pending_links()
        if not items and not pending_links:
            return None
        return {
            'version': QUEUE_SCHEMA_VERSION,
            'items': items,
            'pending_links': pending_links,
        }

    def _schedule_queue_save(self):
        if self._closing or self._queue_writer is None or self._queue_save_pending:
            return
        self._queue_save_pending = True
        after_id = self.after(QUEUE_SAVE_DEBOUNCE_MS, self._flush_scheduled_queue_save)
        if self._queue_save_pending:
            self._queue_save_after_id = after_id

    def _flush_scheduled_queue_save(self):
        self._queue_save_pending = False
        self._queue_save_after_id = None
        if self._closing or self._queue_writer is None:
            return
        self._queue_writer.submit(self._build_queue_snapshot())

    def _cancel_scheduled_queue_save(self):
        self._queue_save_pending = False
        after_id = self._queue_save_after_id
        self._queue_save_after_id = None
        if after_id is not None:
            try:
                self.after_cancel(after_id)
            except (tk.TclError, AttributeError):
                pass

    def _release_queue_lock(self):
        lock = self._queue_lock
        self._queue_lock = None
        if lock is not None:
            lock.release()

    def _finish_destroy(self, writer):
        try:
            with self.dl_cond:
                self.cancel_event.set()
                self.dl_cond.notify_all()
            if writer is not None:
                writer.close(timeout=QUEUE_CLOSE_TIMEOUT_S)
        finally:
            try:
                if 'tk' in self.__dict__:
                    super().destroy()
            finally:
                self._release_queue_lock()

    def destroy(self):
        if self._closing:
            return
        self._closing = True
        writer = self._queue_writer
        try:
            self._cancel_scheduled_queue_save()
            if writer is not None:
                snapshot = self._build_queue_snapshot()
                writer.submit(snapshot)
        finally:
            self._finish_destroy(writer)

    def log_message(self, message):
        if self._closing:
            return
        if self._activity_log is not None:
            self._activity_log.write(message)
        lines = str(message).splitlines() or [""]

        def _log():
            if self._closing:
                return
            self.log_buffer.extend(lines)
            if not self._settings_open or self.settings_log_box is None:
                return
            try:
                self.settings_log_box.configure(state="normal")
                self.settings_log_box.insert("end", "\n".join(lines) + "\n")
                self._settings_log_lines += len(lines)
                overflow = self._settings_log_lines - LOG_MAX_LINES
                if overflow > 0:
                    self.settings_log_box.delete("1.0", f"{overflow + 1}.0")
                    self._settings_log_lines -= overflow
                self.settings_log_box.see("end")
                self.settings_log_box.configure(state="disabled")
            except tk.TclError:
                pass
        self.after(0, _log)

    def _log_ytdlp_warning(self, text):
        with self.dl_cond:
            if text in self.logged_ytdlp_warnings:
                return
            self.logged_ytdlp_warnings.add(text)
        self.log_message(f"yt-dlp warning: {text}")

    def populate_video_list(self, items, append=False):
        if not append:
            self._cancel_pending_render()
            self._clear_list_widgets()
            with self.dl_cond:
                self.completed_keys.clear()
                self.skipped_keys.clear()
                self.redownload_keys.clear()
            self.job_targets.clear()
            self._session_changed_fields.clear()
            self._list_grid_row = 0
            self._list_last_group = None
            self._render_show_headers = len({(item['playlist'], item['subdir']) for item in items}) > 1
        else:
            self._render_show_headers = True

        if not items:
            if not self.fetched_entries:
                self._show_empty_state()
            self.update_action_buttons()
            return

        self._hide_empty_state()

        # Register selection state for all items up front so counts work before late widget batches finish
        for item in items:
            key, index, entry = item['key'], item['index'], item['entry']
            title = entry.get('title') or f'Video {index}'
            self.video_list_titles[key] = f"{index:02d} - {title}"
            self.video_list_vars[key] = ctk.BooleanVar(value=True)
            self.row_status[key] = 'waiting'

        self._pending_render_items.extend(items)
        self.update_action_buttons()
        if not self._render_active:
            self._render_active = True
            self._render_row_batch(self._render_token)

    def _render_row_batch(self, render_token):
        if render_token != self._render_token:
            self._render_active = False
            self._render_after_id = None
            return

        drawn = 0
        while drawn < ROW_RENDER_BATCH_SIZE and self._pending_render_items:
            item = self._pending_render_items.popleft()
            key = item['key']
            if key not in self.video_list_titles:
                continue

            group = (item['playlist'], item['subdir'])
            if self._render_show_headers and group != self._list_last_group:
                ctk.CTkLabel(
                    self.video_list_frame,
                    text=item['playlist'],
                    anchor="w",
                    text_color=COLOR_MUTED,
                    font=self._header_font,
                ).grid(row=self._list_grid_row, column=0, sticky="ew", pady=(10, 4), padx=10)
                self._list_grid_row += 1
            self._list_last_group = group

            row_frame = ctk.CTkFrame(self.video_list_frame, fg_color="transparent", height=ROW_HEIGHT)
            row_frame.grid(row=self._list_grid_row, column=0, sticky="ew", padx=6, pady=1)
            row_frame.grid_propagate(False)
            row_frame.grid_columnconfigure(1, weight=1)
            row_frame.grid_columnconfigure(2, minsize=68)
            row_frame.grid_columnconfigure(3, minsize=96)
            row_frame.grid_rowconfigure(0, minsize=28)
            row_frame.grid_rowconfigure(1, minsize=6)
            self._list_grid_row += 1

            current_status = self.row_status.get(key, 'waiting')
            chk = ctk.CTkCheckBox(
                row_frame,
                text="",
                variable=self.video_list_vars[key],
                width=24,
                fg_color=COLOR_ACCENT,
                hover_color=COLOR_ACCENT_HOVER,
                state="disabled" if current_status == 'skipped' else "normal",
                command=self.on_row_check_toggle,
            )
            chk.grid(row=0, column=0, sticky="w", padx=(4, 4))

            title_lbl = ctk.CTkLabel(
                row_frame,
                text=self._format_row_title(self.video_list_titles[key]),
                anchor="w",
                text_color=COLOR_TEXT,
                font=self._row_font,
            )
            title_lbl.grid(row=0, column=1, sticky="ew", padx=(2, 8))

            duration_lbl = ctk.CTkLabel(
                row_frame,
                text=format_duration(item['entry'].get('duration')),
                anchor="e",
                width=60,
                text_color=COLOR_MUTED,
                font=self._status_font,
            )
            duration_lbl.grid(row=0, column=2, sticky="e", padx=(0, 10))

            status_text, status_color = format_video_status(current_status)
            status_lbl = ctk.CTkLabel(
                row_frame,
                text=status_text,
                anchor="e",
                width=90,
                text_color=status_color,
                font=self._status_font,
            )
            status_lbl.grid(row=0, column=3, sticky="e", padx=(0, 8))

            self.video_list_rows[key] = row_frame
            self.video_list_checks[key] = chk
            self.video_list_labels[key] = title_lbl
            self.video_list_duration_labels[key] = duration_lbl
            self.video_list_status_labels[key] = status_lbl
            drawn += 1

        if self._pending_render_items:
            self._render_after_id = self.after(1, lambda: self._render_row_batch(render_token))
        else:
            self._render_active = False
            self._render_after_id = None

    def _remove_row_progress_bar(self, key):
        bar = self.video_list_prog_bars.pop(key, None)
        if bar is not None:
            try:
                bar.destroy()
            except tk.TclError:
                pass

    def update_video_status(self, key, status, percent=None):
        status_text, color = format_video_status(status, percent)

        def _update():
            if key not in self.video_list_titles:
                return
            self.row_status[key] = status
            selection_changed = False
            if status in ('done', 'skipped'):
                var = self.video_list_vars.get(key)
                if var is not None and var.get():
                    var.set(False)
                    selection_changed = True
            if status == 'skipped':
                chk = self.video_list_checks.get(key)
                if chk is not None:
                    chk.configure(state="disabled")

            status_lbl = self.video_list_status_labels.get(key)
            if status_lbl is not None:
                status_lbl.configure(text=status_text, text_color=color)

            if status == 'downloading':
                row_frame = self.video_list_rows.get(key)
                if row_frame is not None:
                    clamped = max(0.0, min(1.0, percent or 0.0))
                    bar = self.video_list_prog_bars.get(key)
                    if bar is None:
                        bar = ctk.CTkProgressBar(
                            row_frame,
                            height=4,
                            fg_color=COLOR_CONTROL,
                            progress_color=COLOR_CONTROL if clamped <= 0.0 else COLOR_ACCENT,
                        )
                        bar.grid(row=1, column=1, columnspan=3, sticky="ew", padx=(2, 8), pady=(0, 2))
                        self.video_list_prog_bars[key] = bar
                    else:
                        bar.configure(progress_color=COLOR_CONTROL if clamped <= 0.0 else COLOR_ACCENT)
                    bar.set(clamped)
            elif status in ('done', 'failed', 'skipped', 'cancelled', 'waiting'):
                self._remove_row_progress_bar(key)

            if selection_changed or status in ('done', 'skipped'):
                self.update_action_buttons()
            if status in ('done', 'failed', 'skipped', 'cancelled'):
                self._schedule_queue_save()
        self.after(0, _update)

    def update_ui_safe(self, widget, **kwargs):
        self.after(0, lambda: widget.configure(**kwargs))

    def _has_selected_waiting_rows(self):
        with self.dl_cond:
            finished = self._finished_keys_locked()
        for item in self.fetched_entries:
            key = item['key']
            if key in finished:
                continue
            if self.row_status.get(key) == 'waiting':
                var = self.video_list_vars.get(key)
                if var is not None and var.get():
                    return True
        return False

    def load_links(self, urls):
        urls = [u for u in urls if u]
        if not urls:
            self._set_link_feedback("Please paste a valid YouTube link.")
            return

        with self.dl_cond:
            downloading = self.is_downloading
            cancelling = downloading and self.cancel_event.is_set()
            if not downloading:
                self.cancel_event.clear()
                self.disk_full_aborted = False
                self.logged_ytdlp_warnings.clear()

        if cancelling:
            self._set_link_feedback("Wait for cancellation to finish before adding links.")
            return

        fresh = (not downloading) and (
            not self.fetched_entries or (self.list_finished and not self._has_selected_waiting_rows())
        )
        append = not fresh
        if append:
            urls_to_fetch = [u for u in urls if u not in self.loaded_urls]
            if not urls_to_fetch:
                self._set_entry_text("")
                self._set_link_feedback("Already in the list.", is_error=False)
                return
        else:
            urls_to_fetch = list(urls)

        self._load_token += 1
        token = self._load_token
        self.is_loading = True
        self._loading_urls = list(urls_to_fetch)
        self._set_link_feedback("")
        if not downloading:
            label = "Loading link..." if len(urls_to_fetch) == 1 else f"Loading {len(urls_to_fetch)} links..."
            self.status_label.configure(text=label)
        self.update_action_buttons()

        existing_snapshot = list(self.fetched_entries) if append else []
        threading.Thread(
            target=self.fetch_process,
            args=(urls_to_fetch, append, token, existing_snapshot),
            daemon=True,
        ).start()
        self._schedule_queue_save()

    def fetch_process(self, urls, append=False, token=None, existing_entries=None):
        existing = list(existing_entries) if existing_entries is not None else (list(self.fetched_entries) if append else [])
        # With several URLs (or when adding to an existing list) each playlist gets its own subfolder;
        # a single URL saves directly into the chosen folder
        use_subdirs = append or len(urls) > 1
        items = []
        used_subdirs = {it['subdir'].lower() for it in existing if it['subdir']}
        failed_urls = []
        succeeded_urls = []
        try:
            for url_num, url in enumerate(urls, start=1):
                self.log_message(f"Loading ({url_num}/{len(urls)}): {url}")
                ydl_opts_info = {
                    'extract_flat': 'in_playlist',
                    'quiet': True,
                    'color': 'no_color',
                    'socket_timeout': SOCKET_TIMEOUT,
                    'logger': YtdlpErrorCollector(on_warning=self._log_ytdlp_warning),
                    **js_runtime_ydl_opts(),
                }
                try:
                    with yt_dlp.YoutubeDL(ydl_opts_info) as ydl:
                        info = ydl.extract_info(url, download=False)
                except Exception as e:
                    self.log_message(f"Error loading {url}: {str(e)}")
                    failed_urls.append(url)
                    continue

                if not info:
                    self.log_message(f"Could not load {url}. Check the link or if it is private.")
                    failed_urls.append(url)
                    continue

                entries = [e for e in info['entries'] if e] if 'entries' in info else [info]
                if not entries:
                    self.log_message(f"Playlist is empty or private: {url}")
                    failed_urls.append(url)
                    continue

                playlist_title = info.get('title') or f"Playlist {url_num}"
                subdir = None
                if use_subdirs:
                    subdir = make_folder_name(playlist_title)
                    base_subdir, n = subdir, 2
                    while subdir.lower() in used_subdirs:
                        subdir = f"{base_subdir} ({n})"
                        n += 1
                    used_subdirs.add(subdir.lower())

                for i, entry in enumerate(entries):
                    items.append({'key': len(existing) + len(items), 'index': i + 1, 'entry': entry,
                                  'playlist': playlist_title, 'subdir': subdir, 'source_url': url})
                succeeded_urls.append(url)
                self.log_message(f"Found {len(entries)} video(s) in: {playlist_title}")

            self.after(0, lambda: self._on_fetch_complete(token, items, failed_urls, succeeded_urls, append))
        except Exception as e:
            self.log_message(f"Error loading link: {str(e)}")
            self.after(0, lambda: self._on_fetch_complete(token, [], list(urls), [], append))

    def _on_fetch_complete(self, token, items, failed_urls, succeeded_urls, append):
        if token is not None and token != self._load_token:
            return

        self.is_loading = False
        self._loading_urls = []
        with self.dl_cond:
            downloading = self.is_downloading

        if not items:
            self._set_entry_text(" ".join(failed_urls))
            self._set_link_feedback("Could not load that link. Check the URL or if the playlist is private.")
            if not downloading:
                self.status_label.configure(text="Ready")
            self.update_action_buttons()
            self._schedule_queue_save()
            return

        if not append:
            self.fetched_entries = []
            self.loaded_urls.clear()
            self.list_finished = False
            self._set_total_progress(0)
            self.stats_label.configure(text="")

        base_key = len(self.fetched_entries)
        for offset, item in enumerate(items):
            item['key'] = base_key + offset

        self.fetched_entries.extend(items)
        self.loaded_urls.update(succeeded_urls)

        if failed_urls:
            self._set_entry_text(" ".join(failed_urls))
            self._set_link_feedback(
                f"Loaded {len(items)} video(s), but {len(failed_urls)} link(s) could not be loaded."
            )
        else:
            self._set_entry_text("")
            self._set_link_feedback("")

        if not downloading:
            noun = "video" if len(self.fetched_entries) == 1 else "videos"
            self.status_label.configure(text=f"Ready ({len(self.fetched_entries)} {noun})")

        self.populate_video_list(items, append=append)
        self.update_action_buttons()
        self._schedule_queue_save()

    def _init_new_session_locked(self, max_parallel):
        """Reset per-session download counters for a new session. Caller must hold self.dl_cond."""
        self.cancel_event.clear()
        self.is_downloading = True
        self.workers_enabled = False
        self.list_finished = False
        self._session_changed_fields.clear()
        self.job_queue.clear()
        self.queued_keys = set()
        self.logged_ytdlp_warnings.clear()
        self.active_progress = {}
        self.active_speed = {}
        self.failed_videos = []
        self.skipped_videos = []
        self.disk_full_aborted = False
        self.total_selected = 0
        self.done_count = 0
        self.worker_count = 0
        self.max_parallel = max_parallel

    def _valid_save_dir(self):
        save_dir = self.save_dir.strip() if isinstance(self.save_dir, str) else ""
        if not save_dir:
            messagebox.showerror("Error", "Please select a save directory.")
            return None
        return save_dir

    def _start_or_join_session(self, save_dir, prepare_entries_locked):
        """Start a new session or add to the running one using entries finalized under dl_cond."""
        options = self.snapshot_download_options()
        max_parallel = int(normalize_parallel(self.parallel_var.get()))
        with self.dl_cond:
            if self.is_downloading and self.cancel_event.is_set():
                return
            entries_to_download = prepare_entries_locked()
            if not entries_to_download:
                return
            if self.is_downloading:
                self.enqueue_jobs_locked(entries_to_download, save_dir, options)
                action = 'joined'
            else:
                self._init_new_session_locked(max_parallel)
                self.enqueue_jobs_locked(entries_to_download, save_dir, options)
                action = 'started'

        for key, _ in entries_to_download:
            self.update_video_status(key, 'waiting')

        if action == 'joined':
            self.log_message(f"Added {len(entries_to_download)} video(s) to the download queue.")
            self.update_action_buttons()
            self.refresh_progress()
            self._schedule_queue_save()
            return

        self._set_total_progress(0)
        self.status_label.configure(text="Starting download...")
        self.stats_label.configure(text=format_footer_stats(0, len(entries_to_download)))
        self.update_action_buttons()
        self.reset_ui()

        self.download_thread = threading.Thread(
            target=self.download_process, args=(options, entries_to_download), daemon=True
        )
        self.download_thread.start()
        self._schedule_queue_save()

    def start_download(self, specific_entries=None):
        save_dir = self._valid_save_dir()
        if not save_dir:
            return

        if specific_entries is None:
            if not self.fetched_entries:
                return
            candidates = [
                (item['key'], item)
                for item in self.fetched_entries
                if self.video_list_vars.get(item['key']) is not None
                and self.video_list_vars[item['key']].get()
            ]
            skip_queued = True
        else:
            candidates = list(specific_entries)
            skip_queued = False

        if not candidates:
            return

        def select_normal_locked():
            finished_keys = self._finished_keys_locked()
            return [
                (key, item)
                for key, item in candidates
                if key not in finished_keys
                and not (skip_queued and self.is_downloading and key in self.queued_keys)
            ]

        self._start_or_join_session(save_dir, select_normal_locked)

    def redownload_selected(self):
        if self.is_loading:
            return
        if not self._valid_save_dir():
            return

        load_token = self._load_token
        with self.dl_cond:
            if self.is_downloading and self.cancel_event.is_set():
                return
            eligible_keys = (self.completed_keys - self.redownload_keys) - self.skipped_keys

        target_keys = [
            item['key']
            for item in self.fetched_entries
            if item['key'] in eligible_keys
            and self.video_list_vars.get(item['key']) is not None
            and self.video_list_vars[item['key']].get()
        ]
        if not target_keys:
            return

        count = len(target_keys)
        noun = "video" if count == 1 else "videos"
        if not messagebox.askyesno(
            "Download Again",
            f"Download {count} finished {noun} again?\n\n"
            "Each old file is kept until its new copy is ready, then replaced.",
        ):
            return

        if self._load_token != load_token or self.is_loading:
            return
        save_dir = self._valid_save_dir()
        if not save_dir:
            return

        items_by_key = {item['key']: item for item in self.fetched_entries}
        candidates = [(key, items_by_key[key]) for key in target_keys if key in items_by_key]
        if not candidates:
            return

        def select_redownload_locked():
            ready = [
                (key, item)
                for key, item in candidates
                if key in self.completed_keys
                and key not in self.skipped_keys
                and key not in self.redownload_keys
            ]
            if ready:
                for key, _ in ready:
                    self.job_targets.pop(key, None)
                self.redownload_keys.update(key for key, _ in ready)
            return ready

        self._start_or_join_session(save_dir, select_redownload_locked)

    def snapshot_download_options(self):
        return DownloadOptions(
            quality=self.quality_var.get(),
            subtitles=bool(self.subtitles_var.get()),
            auto_subtitles=bool(self.auto_subtitles_var.get()),
            embed_subtitles=bool(self.embed_subtitles_var.get()),
            sub_lang=self.sub_lang_var.get(),
            thumbnails=bool(self.thumbnail_var.get()),
        )

    def enqueue_jobs_locked(self, entries, save_dir, options):
        """Add jobs to the shared queue. Caller must hold self.dl_cond."""
        for key, item in entries:
            job_save_dir, job_options = self.job_targets.setdefault(key, (save_dir, options))
            self.job_queue.append((key, item, job_save_dir, job_options))
            self.queued_keys.add(key)
            self.total_selected += 1
        if self.workers_enabled:
            self.spawn_workers_locked()

    def spawn_workers_locked(self):
        """Start workers up to the parallel limit. Caller must hold self.dl_cond."""
        needed = min(self.max_parallel - self.worker_count, len(self.job_queue))
        spawned = max(0, needed)
        for _ in range(spawned):
            self.worker_count += 1
            threading.Thread(target=self.download_worker, daemon=True).start()
        return spawned

    def cancel_download(self):
        with self.dl_cond:
            was_downloading = self.is_downloading
            self.cancel_event.set()
            cancelled_keys = [key for key, *_ in self.job_queue]
            session_unfinished = (
                self.queued_keys - self._finished_keys_locked() if was_downloading else set()
            )
            self.job_queue.clear()
            self.dl_cond.notify_all()
        remembered = dict(self._session_changed_fields)
        self._session_changed_fields.clear()
        if remembered:
            self._apply_target_fields(session_unfinished, remembered)
        self._load_token += 1
        self.is_loading = False
        self._loading_urls = []
        for key in cancelled_keys:
            self.update_video_status(key, 'cancelled')
        self.status_label.configure(text="Cancelling...")
        self.update_action_buttons()
        self.log_message("Cancelling download... Please wait.")
        self._schedule_queue_save()

    def wait_before_retry(self, n):
        delay = min(2 ** n, RETRY_MAX_SLEEP)
        if self.cancel_event.wait(delay):
            raise CancelDownloadException("Download cancelled by user.")
        # Wait already elapsed above; returning 0 stops yt-dlp from sleeping a second time uninterruptibly
        return 0

    def get_ydl_opts(self, options, save_dir, video_index):
        index_str = str(video_index).zfill(2)
        quality = options.quality
        opts = {
            'outtmpl': os.path.join(save_dir, f'{index_str} - %(title)s.%(ext)s'),
            'ignoreerrors': True,
            'continuedl': True,
            'quiet': True,
            'color': 'no_color',
            'logger': YtdlpErrorCollector(on_warning=self._log_ytdlp_warning),
            'retries': DOWNLOAD_RETRIES,
            'fragment_retries': FRAGMENT_RETRIES,
            'skip_unavailable_fragments': False,
            'socket_timeout': SOCKET_TIMEOUT,
            'retry_sleep_functions': {
                'http': self.wait_before_retry,
                'fragment': self.wait_before_retry,
                'extractor': self.wait_before_retry,
            },
            **js_runtime_ydl_opts(),
        }

        if "1080p" in quality:
            opts['format'] = 'bestvideo[height<=1080]+bestaudio/best[height<=1080]/best'
            opts['merge_output_format'] = 'mkv'
        elif "720p" in quality:
            opts['format'] = 'bestvideo[height<=720]+bestaudio/best[height<=720]/best'
            opts['merge_output_format'] = 'mkv'
        elif "480p" in quality:
            opts['format'] = 'bestvideo[height<=480]+bestaudio/best[height<=480]/best'
            opts['merge_output_format'] = 'mkv'
        elif "Audio Only" in quality:
            opts['format'] = 'bestaudio/best'
            opts['final_ext'] = 'mp3'
            opts['postprocessors'] = [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }]

        if options.subtitles and not should_skip_subtitles_for_audio(options):
            opts['writesubtitles'] = True
            if options.auto_subtitles:
                opts['writeautomaticsub'] = True

            lang_val = options.sub_lang
            if "Arabic Only" in lang_val:
                # Request Arabic and English fallback so we can translate if Arabic isn't uploaded
                opts['subtitleslangs'] = ['ar', 'ar.*', 'en', 'en.*']
            elif "English Only" in lang_val:
                opts['subtitleslangs'] = ['en', 'en.*']
            elif "All" in lang_val:
                opts['subtitleslangs'] = ['all']
            else: # Default: Arabic + English
                opts['subtitleslangs'] = ['ar', 'ar.*', 'en', 'en.*']

            opts['subtitlesformat'] = 'srt/best'

            if 'postprocessors' not in opts:
                opts['postprocessors'] = []

            # Convert downloaded subtitles to SRT for universal compatibility
            opts['postprocessors'].append({'key': 'FFmpegSubtitlesConvertor', 'format': 'srt'})

        if options.thumbnails:
            opts['writethumbnail'] = True
            if 'postprocessors' not in opts:
                opts['postprocessors'] = []
            opts['postprocessors'].append({'key': 'EmbedThumbnail'})
            opts['postprocessors'].append({'key': 'FFmpegMetadata'})

        return opts

    def make_progress_hook(self, key, is_multi_stream):
        """Build a progress hook with its own state, so parallel downloads don't share counters."""
        state = {'streams': 0, 'last_ui': 0.0}

        def hook(d):
            if self.cancel_event.is_set():
                raise CancelDownloadException("Download cancelled by user.")

            filename = d.get('filename') or ''
            # Subtitle downloads also report progress; they must not count as video/audio streams
            if os.path.splitext(filename)[1].lower() in AUX_FILE_EXTS:
                return

            if d['status'] == 'downloading':
                total_bytes = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
                downloaded = d.get('downloaded_bytes', 0)
                if total_bytes <= 0:
                    return
                raw_percent = downloaded / total_bytes

                # For bestvideo+bestaudio, yt-dlp downloads two streams sequentially.
                # Weight video stream as 80% and audio as 20% so progress never jumps backwards.
                if is_multi_stream:
                    percent = raw_percent * 0.8 if state['streams'] == 0 else 0.8 + raw_percent * 0.2
                else:
                    percent = raw_percent

                with self.dl_cond:
                    self.active_progress[key] = percent
                    self.active_speed[key] = d.get('speed') or 0

                # Throttle UI updates; several downloads report progress many times per second
                now = time.monotonic()
                if now - state['last_ui'] >= 0.3:
                    state['last_ui'] = now
                    self.update_video_status(key, 'downloading', percent=percent)
                    self.refresh_progress()

            elif d['status'] == 'finished':
                state['streams'] += 1
                if is_multi_stream and state['streams'] == 1:
                    return  # video stream done, audio stream comes next
                with self.dl_cond:
                    self.active_progress[key] = 1.0
                    self.active_speed[key] = 0
                self.log_message(f"Finished downloading: {os.path.basename(filename)}")
                self.update_video_status(key, 'processing')
                self.refresh_progress()

        return hook

    def refresh_progress(self):
        def _update():
            with self.dl_cond:
                active = dict(self.active_progress)
                speed = sum(self.active_speed.values())
                total = self.total_selected
                done = self.done_count
                failed = len(self.failed_videos)
                skipped = len(self.skipped_videos)
                downloading = self.is_downloading and not self.cancel_event.is_set()

            finished = done + failed + skipped
            overall = min(1.0, (finished + sum(active.values())) / total) if total else 0.0
            stats_text = format_footer_stats(
                done, total, failed=failed, skipped=skipped, speed=speed, downloading=downloading
            )
            self._set_total_progress(overall)
            self.stats_label.configure(text=stats_text)
            if downloading:
                self.status_label.configure(text="Downloading...")
        self.after(0, _update)

    def _close_session_locked(self):
        """End the session once no workers remain. Caller must hold self.dl_cond."""
        self.is_downloading = False
        self.workers_enabled = False
        self.job_queue.clear()

    def _rollback_queued_redownloads_locked(self):
        """Drop queued redownloads when a session stops before workers run. Caller must hold self.dl_cond."""
        restored = [key for key, *_ in self.job_queue if key in self.redownload_keys]
        for key in restored:
            self.redownload_keys.discard(key)
        return restored

    def _show_dialog_after_reset(self, show_fn):
        def _run():
            self.update_action_buttons()
            if 'tk' in self.__dict__:
                try:
                    self.update_idletasks()
                except tk.TclError:
                    pass
            show_fn()
        self.after(0, _run)

    def download_process(self, options, entries_to_dl):
        """Session controller: runs the pre-checks, then lets worker threads drain the queue."""
        session_closed = False
        try:
            if not ensure_ffmpeg_in_path():
                err = ("FFmpeg is not installed or not in PATH!\n\n"
                       "FFmpeg is required for downloading and merging video+audio streams.\n"
                       "Please install FFmpeg or place ffmpeg.exe next to the program.")
                with self.dl_cond:
                    restored_keys = self._rollback_queued_redownloads_locked()
                    self._close_session_locked()
                    session_closed = True
                for key in restored_keys:
                    self.update_video_status(key, 'done')
                self.update_ui_safe(self.status_label, text="Stopped: FFmpeg is missing")
                self.reset_ui()
                self._show_dialog_after_reset(lambda: messagebox.showerror("FFmpeg Missing", err))
                return

            with self.dl_cond:
                precheck_options = self.job_queue[0][3] if self.job_queue else options
            self._pending_quality_error = None
            quality_ok = self.check_quality_available(precheck_options, entries_to_dl)
            pending_quality_error = self._pending_quality_error

            if not quality_ok:
                with self.dl_cond:
                    cancelled = self.cancel_event.is_set()
                    restored_keys = [] if cancelled else self._rollback_queued_redownloads_locked()
                    self._close_session_locked()
                    session_closed = True
                for key in restored_keys:
                    self.update_video_status(key, 'done')
                if pending_quality_error and not cancelled:
                    self.update_ui_safe(self.status_label, text="Selected quality not available")
                self.reset_ui()
                if pending_quality_error and not cancelled:
                    self._show_dialog_after_reset(
                        lambda msg=pending_quality_error: messagebox.showwarning("Quality Not Available", msg)
                    )
                return

            workers_ran = False
            with self.dl_cond:
                if self.cancel_event.is_set():
                    return
                self.workers_enabled = True
                if self.spawn_workers_locked() > 0:
                    workers_ran = True
            if workers_ran:
                self.refresh_progress()
            with self.dl_cond:
                # Wait until the queue is drained; jobs may keep being added while we wait
                while self.worker_count > 0 or (self.job_queue and not self.cancel_event.is_set()):
                    if self.job_queue and self.worker_count == 0:
                        if self.spawn_workers_locked() > 0:
                            workers_ran = True
                    self.dl_cond.wait(timeout=0.5)
                # Ending the session under the lock means nothing can be queued into a finished session
                self._close_session_locked()
                session_closed = True
                cancelled = self.cancel_event.is_set()
                if workers_ran and not cancelled:
                    self.list_finished = True
                failed_videos = list(self.failed_videos)
                skipped_videos = list(self.skipped_videos)
                total_selected = self.total_selected

            self.refresh_progress()
            self.reset_ui()

            if not cancelled:
                self._report_session_completion(failed_videos, skipped_videos, total_selected)

        except Exception as e:
            err_text = str(e)
            self.log_message(f"A fatal error occurred: {err_text}")
            if not session_closed:
                with self.dl_cond:
                    self.cancel_event.set()
                    self.job_queue.clear()
                    self.dl_cond.notify_all()
                    while self.worker_count > 0:
                        self.dl_cond.wait(timeout=0.5)
                    self._close_session_locked()
                    session_closed = True
            self.reset_ui()
            self._show_dialog_after_reset(
                lambda msg=err_text: messagebox.showerror("Error", f"A fatal error occurred:\n{msg}")
            )
        finally:
            if not session_closed:
                with self.dl_cond:
                    self._close_session_locked()
                self.reset_ui()

    def _report_session_completion(self, failed_videos, skipped_videos, total_selected):
        n_failed = len(failed_videos)
        n_skipped = len(skipped_videos)
        n_ok = max(0, total_selected - n_failed - n_skipped)

        if n_failed:
            if n_skipped:
                self.log_message(f"Completed with {n_failed} error(s) and {n_skipped} unavailable skipped.")
                self.update_ui_safe(self.status_label, text=f"Finished with {n_failed} failed and {n_skipped} skipped")
                prompt_msg = (
                    f"{n_failed} video(s) failed to download ({n_skipped} unavailable video(s) skipped).\n"
                    f"Do you want to retry downloading the failed video(s)?"
                )
            else:
                self.log_message(f"Completed with {n_failed} errors.")
                self.update_ui_safe(self.status_label, text=f"Finished with {n_failed} failed")
                prompt_msg = f"{n_failed} video(s) failed to download.\nDo you want to retry downloading them?"

            def prompt_retry():
                if messagebox.askyesno("Retry Failed", prompt_msg):
                    self.start_download(specific_entries=failed_videos)
                else:
                    self.reset_ui()
            self._show_dialog_after_reset(prompt_retry)
            return

        if n_skipped:
            if n_ok == 0:
                self.log_message(f"No videos downloaded; all {n_skipped} unavailable video(s) were skipped.")
                self.update_ui_safe(self.status_label, text=f"No videos downloaded ({n_skipped} skipped)")
            else:
                self.log_message(f"Completed: {n_ok} downloaded, {n_skipped} unavailable skipped.")
                self.update_ui_safe(self.status_label, text=f"Finished ({n_skipped} skipped)")
            return

        self.log_message("All downloads completed successfully!")
        self.update_ui_safe(self.status_label, text="All downloads finished")

    def check_quality_available(self, options, entries_to_dl):
        """Before downloading, check if the requested quality actually exists. Returns False to stop."""
        quality = options.quality
        requested_height = None
        if "1080p" in quality:
            requested_height = 1080
        elif "720p" in quality:
            requested_height = 720
        elif "480p" in quality:
            requested_height = 480

        if not requested_height or "Audio Only" in quality:
            return True

        self.update_ui_safe(self.status_label, text="Checking available quality...")
        self.log_message("Checking available video quality...")

        # Pick the first valid video to check
        check_url = None
        for _, item in entries_to_dl:
            check_url = get_entry_url(item['entry'])
            if check_url:
                break

        if not check_url:
            return True

        if self.cancel_event.is_set():
            return False

        quality_opts = {
            'quiet': True,
            'color': 'no_color',
            'socket_timeout': SOCKET_TIMEOUT,
            'retry_sleep_functions': {'extractor': self.wait_before_retry},
            'logger': YtdlpErrorCollector(on_warning=self._log_ytdlp_warning),
            **js_runtime_ydl_opts(),
        }
        try:
            with yt_dlp.YoutubeDL(quality_opts) as ydl:
                info = ydl.extract_info(check_url, download=False)
                if self.cancel_event.is_set():
                    return False
                formats = (info or {}).get('formats', [])

                # Find max available video height
                max_height = 0
                available_heights = set()
                for f in formats:
                    h = f.get('height')
                    if h and h > 0:
                        available_heights.add(h)
                        if h > max_height:
                            max_height = h

                # Use a tolerance (10%) because YouTube often encodes at
                # non-standard heights (e.g. 1020p instead of 1080p).
                # yt-dlp's format selector uses <=, so 1020p satisfies height<=1080.
                tolerance = requested_height * 0.10
                if max_height > 0 and max_height < (requested_height - tolerance):
                    sorted_heights = sorted(available_heights, reverse=True)
                    available_str = ", ".join([f"{h}p" for h in sorted_heights[:5]])
                    err_msg = (
                        f"The quality you selected ({requested_height}p) is NOT available for this playlist.\n\n"
                        f"Maximum available quality: {max_height}p\n"
                        f"Available qualities: {available_str}\n\n"
                        f"Please go back and select a different quality."
                    )
                    self._pending_quality_error = err_msg
                    self.log_message(f"⚠️ {requested_height}p not available. Max: {max_height}p. Download stopped.")
                    return False
                self.log_message(f"✅ Quality check passed: {max_height}p available.")
        except CancelDownloadException:
            return False
        except Exception as e:
            self.log_message(f"Could not verify quality: {str(e)}. Proceeding anyway...")
        return True

    def download_worker(self):
        """Take jobs from the shared queue until it is empty or the session is cancelled."""
        try:
            while True:
                with self.dl_cond:
                    if self.cancel_event.is_set() or not self.job_queue:
                        break
                    key, item, save_dir, options = self.job_queue.popleft()
                    self.active_progress[key] = 0.0

                result = self.download_one(key, item, save_dir, options)

                show_disk_full = False
                cancelled_keys = []
                with self.dl_cond:
                    self.active_progress.pop(key, None)
                    self.active_speed.pop(key, None)
                    if result == 'ok':
                        self.done_count += 1
                        self.completed_keys.add(key)
                    elif result == 'failed':
                        self.failed_videos.append((key, item))
                    elif result == 'unavailable':
                        self.skipped_videos.append((key, item))
                        self.skipped_keys.add(key)
                    elif result == 'disk_full':
                        if not self.disk_full_aborted:
                            self.disk_full_aborted = True
                            show_disk_full = True
                        self.cancel_event.set()
                        cancelled_keys = [queued_key for queued_key, *_ in self.job_queue]
                        self.job_queue.clear()
                        self.dl_cond.notify_all()
                for queued_key in cancelled_keys:
                    self.update_video_status(queued_key, 'cancelled')
                if show_disk_full:
                    def _notify_disk_full():
                        self.update_action_buttons()
                        messagebox.showerror("Disk Error", "Insufficient disk space to continue.")
                    self.after(0, _notify_disk_full)
                self.refresh_progress()
        finally:
            with self.dl_cond:
                self.worker_count -= 1
                self.dl_cond.notify_all()

    def _download_media(self, key, item, video_dir, options):
        """Run yt-dlp with fresh-URL retries on HTTP 403.
        Returns ('ok', output_path) or (failure_kind, error_message)."""
        entry = item['entry']
        video_url = get_entry_url(entry)
        video_index = item['index']
        title = entry.get('title') or f'Video {video_index}'

        for attempt in range(FORBIDDEN_EXTRA_RETRIES + 1):
            if self.cancel_event.is_set():
                raise CancelDownloadException("Download cancelled by user.")

            # YoutubeDL mutates its options dict, so every attempt builds fresh options, hooks, and logger
            output_paths = []
            ydl_opts = self.get_ydl_opts(options, video_dir, video_index)
            error_collector = ydl_opts['logger']
            ydl_opts['progress_hooks'] = [self.make_progress_hook(key, '+' in ydl_opts.get('format', ''))]
            ydl_opts['post_hooks'] = [output_paths.append]

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([video_url])

            if self.cancel_event.is_set():
                raise CancelDownloadException("Download cancelled by user.")

            output_path = output_paths[-1] if output_paths else None
            if output_path and os.path.isfile(output_path):
                if "Audio Only" not in options.quality or output_path.lower().endswith('.mp3'):
                    return 'ok', output_path
                fallback = "Audio conversion to MP3 failed."
            else:
                fallback = "Video file was not created (download failed)."

            failure_kind, err_msg = classify_download_errors(error_collector.errors, fallback=fallback)
            if failure_kind == 'http_403' and attempt < FORBIDDEN_EXTRA_RETRIES:
                self.log_message(
                    f"HTTP 403 for {title}; retrying with fresh URL ({attempt + 1}/{FORBIDDEN_EXTRA_RETRIES})..."
                )
                self.wait_before_retry(attempt)
                continue

            return ('failed' if failure_kind == 'http_403' else failure_kind), err_msg

    def _remove_staging_dir(self, staging_dir):
        """Remove a redownload staging folder, retrying after gc.collect() for open-handle cycles."""
        for attempt in range(STAGING_CLEANUP_RETRIES + 1):
            try:
                shutil.rmtree(staging_dir)
                return
            except FileNotFoundError:
                return
            except OSError:
                if attempt >= STAGING_CLEANUP_RETRIES:
                    self.log_message(f"Could not remove temporary folder: {staging_dir}")
                    return
                gc.collect()
                time.sleep(STAGING_CLEANUP_RETRY_DELAY)

    def _replace_media_file(self, src_path, dst_path):
        for attempt in range(REPLACE_MAX_RETRIES + 1):
            if self.cancel_event.is_set():
                raise CancelDownloadException("Download cancelled by user.")
            try:
                os.replace(src_path, dst_path)
                return
            except PermissionError:
                if attempt >= REPLACE_MAX_RETRIES:
                    raise
                if self.cancel_event.wait(REPLACE_RETRY_DELAY):
                    raise CancelDownloadException("Download cancelled by user.")

    def _replace_sidecar_file(self, src_path, dst_path):
        for attempt in range(REPLACE_MAX_RETRIES + 1):
            try:
                os.replace(src_path, dst_path)
                return
            except PermissionError:
                if attempt >= REPLACE_MAX_RETRIES:
                    raise
                time.sleep(REPLACE_RETRY_DELAY)

    def _move_staged_outputs(self, staged_media_path, target_dir, title):
        """Move staged media file first, then valid subtitle sidecars. Returns False if media replace fails."""
        media_dst = os.path.join(target_dir, os.path.basename(staged_media_path))
        sidecars = [
            full_path
            for _suffix, full_path in _iter_video_sidecars(staged_media_path)
            if os.path.splitext(full_path)[1].lower() in AUX_FILE_EXTS
        ]
        try:
            self._replace_media_file(staged_media_path, media_dst)
        except PermissionError:
            self.log_message(
                f"Could not replace {os.path.basename(media_dst)} for {title}: "
                "the old file was kept because it may be open in another program."
            )
            return False

        for sidecar_src in sidecars:
            sidecar_dst = os.path.join(target_dir, os.path.basename(sidecar_src))
            try:
                self._replace_sidecar_file(sidecar_src, sidecar_dst)
            except OSError as exc:
                self.log_message(
                    f"Could not move subtitle file {os.path.basename(sidecar_src)} for {title}: {exc}"
                )
        return True

    def download_one(self, key, item, save_dir, options):
        """Download and post-process one video. Returns 'ok', 'failed', 'unavailable', 'cancelled' or 'disk_full'."""
        entry = item['entry']
        video_url = get_entry_url(entry)
        if not video_url:
            self.update_video_status(key, 'failed')
            return 'failed'

        video_index = item['index']
        title = entry.get('title') or f'Video {video_index}'
        with self.dl_cond:
            is_redownload = key in self.redownload_keys
        self.log_message(f"Starting: {title}")
        self.update_video_status(key, 'downloading', percent=0.0)

        staging_dir = None
        try:
            # Each queued playlist downloads into its own subfolder
            video_dir = os.path.join(save_dir, item['subdir']) if item['subdir'] else save_dir
            os.makedirs(video_dir, exist_ok=True)
            work_dir = video_dir
            if is_redownload:
                staging_dir = _create_staging_dir(video_dir)
                work_dir = staging_dir

            outcome, detail = self._download_media(key, item, work_dir, options)
            if outcome == 'unavailable':
                with self.dl_cond:
                    self.skipped_keys.add(key)
                    self.completed_keys.discard(key)
                    self.redownload_keys.discard(key)
                self.log_message(f"Skipped (unavailable): {title} — {detail}")
                self.update_video_status(key, 'skipped')
                return 'unavailable'
            if outcome != 'ok':
                self.log_message(f"Error downloading {title}: {detail}")
                self.update_video_status(key, 'failed')
                return outcome
            output_path = detail
            # Audio Only skips cleanup so a paused video download of the same title stays resumable
            if "Audio Only" not in options.quality:
                self.cleanup_temp_files(output_path)

            if should_skip_subtitles_for_audio(options):
                self.log_message(
                    f"Subtitles skipped for MP3: {title}. "
                    "To save them as separate files, turn off 'Put subtitles inside the video file' in Settings."
                )
            # Process subtitles & auto-translate to Arabic if requested
            elif options.subtitles and output_path.lower().endswith(('.mkv', '.mp4')):
                video_file = output_path
                base_no_ext = os.path.splitext(video_file)[0]

                ar_subs = find_subtitle_files(video_file, 'ar')
                en_subs = find_subtitle_files(video_file, 'en')

                # If no en_subs file on disk, extract from video stream if already embedded
                if not en_subs and not ar_subs:
                    temp_extracted = f"{base_no_ext}.en.srt"
                    if extract_subtitle_from_video(video_file, temp_extracted):
                        en_subs = [temp_extracted]

                # Auto-translate to Arabic if requested and no native Arabic
                target_ar_srt = f"{base_no_ext}.ar.srt"
                if ("Arabic" in options.sub_lang) and not ar_subs and en_subs:
                    if self.cancel_event.is_set():
                        raise CancelDownloadException("Download cancelled by user.")
                    self.log_message(f"Auto-translating subtitles to Arabic for {title}...")
                    self.update_video_status(key, 'translating')

                    if translate_srt_file(en_subs[0], target_ar_srt, target='ar'):
                        self.log_message(f"✅ Arabic subtitles created: {os.path.basename(target_ar_srt)}")
                        ar_subs = [target_ar_srt]
                        # Also keep a default .srt copy matching video name
                        try:
                            shutil.copyfile(target_ar_srt, f"{base_no_ext}.srt")
                        except Exception:
                            pass
                    else:
                        if is_redownload:
                            self.log_message(f"Arabic translation failed for {title}; the old file was kept.")
                            self.update_video_status(key, 'failed')
                            return 'failed'
                        self.log_message(f"⚠️ Arabic translation failed for {title}.")
                if "Arabic" in options.sub_lang and not ar_subs:
                    self.log_message(f"⚠️ No Arabic subtitles available for {title} (no Arabic or English captions found).")

                # Embed subtitles into the video container
                if options.embed_subtitles and "Audio Only" not in options.quality:
                    tracks = []
                    if ar_subs:
                        tracks.append((ar_subs[0], 'ara', 'Arabic (ترجمة عربية)'))
                    if "Arabic Only" not in options.sub_lang and en_subs:
                        tracks.append((en_subs[0], 'eng', 'English (Original)'))

                    if tracks:
                        if self.cancel_event.is_set():
                            raise CancelDownloadException("Download cancelled by user.")
                        self.update_video_status(key, 'embedding')
                        if embed_subtitles_to_video(video_file, tracks):
                            self.log_message(f"✅ Subtitles embedded into: {os.path.basename(video_file)}")
                            # Tracks now live inside the video, so drop only this video's sidecar subtitle files
                            for sub_file in find_video_subtitle_files(video_file):
                                try:
                                    os.remove(sub_file)
                                except OSError:
                                    pass
                        else:
                            if is_redownload:
                                self.log_message(f"Failed to embed subtitles for {title}; the old file was kept.")
                                self.update_video_status(key, 'failed')
                                return 'failed'
                            self.log_message(f"⚠️ Failed to embed subtitles for {title}; keeping separate subtitle files.")

            if staging_dir is not None:
                if not self._move_staged_outputs(output_path, video_dir, title):
                    self.update_video_status(key, 'failed')
                    return 'failed'

            with self.dl_cond:
                self.completed_keys.add(key)
                self.redownload_keys.discard(key)
            self.update_video_status(key, 'done')
            return 'ok'
        except CancelDownloadException:
            self.update_video_status(key, 'cancelled')
            self.log_message(f"Cancelled: {title}")
            return 'cancelled'
        except Exception as e:
            err_msg = str(e)
            self.log_message(f"Error downloading {title}: {err_msg}")
            self.update_video_status(key, 'failed')
            if (isinstance(e, OSError) and e.errno == errno.ENOSPC) or is_disk_full_error(err_msg):
                return 'disk_full'
            return 'failed'
        finally:
            if staging_dir is not None:
                self._remove_staging_dir(staging_dir)

    def reset_ui(self):
        def _reset():
            with self.dl_cond:
                downloading = self.is_downloading
                disk_full_done = not downloading and self.disk_full_aborted
                cancelled_done = not downloading and self.cancel_event.is_set() and not self.disk_full_aborted
            self.update_action_buttons()
            if disk_full_done:
                self.status_label.configure(text="Stopped: Disk is full")
            elif cancelled_done:
                self.status_label.configure(text="Cancelled")
        self.after(0, _reset)


if __name__ == "__main__":
    ctk.set_appearance_mode("Dark")
    ctk.set_default_color_theme("blue")
    app = YouTubeDownloaderApp()
    app.mainloop()
