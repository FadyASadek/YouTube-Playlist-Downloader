import os
import sys
import errno
import shutil
import threading
import json
import re
import urllib.request
import urllib.parse
import subprocess
import tempfile
import time
from collections import deque
from dataclasses import dataclass
import tkinter as tk
from tkinter import messagebox, filedialog
import customtkinter as ctk
import yt_dlp

# Support both PyInstaller frozen executable and standard Python script
if getattr(sys, 'frozen', False):
    SCRIPT_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

SETTINGS_FILE = os.path.join(SCRIPT_DIR, 'settings.json')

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
LOG_MAX_LINES = 1000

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

class YtdlpErrorCollector:
    """Per-download yt-dlp logger that collects cleaned errors and mirrors them to stderr."""

    def __init__(self):
        self.errors = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        if msg is None:
            return
        cleaned = ANSI_ESCAPE_RE.sub('', str(msg).replace('\r', '')).strip()
        if not cleaned:
            return
        cleaned = ERROR_PREFIX_RE.sub('', cleaned).strip()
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

def make_folder_name(title):
    """Turn a playlist title into a valid Windows folder name."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', title).strip().rstrip('. ')
    if len(name) > 100:
        name = name[:100].rstrip('. ')
    return name or "Playlist"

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

        self.title("YouTube Playlist Dashboard")
        self.geometry("1000x750")
        self.minsize(900, 650)
        
        # Grid Configuration
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        
        # State variables
        self.cancel_event = threading.Event()
        self.download_thread = None
        self.save_dir = default_downloads_dir()
        self._stored_save_dir = None
        self.log_buffer = deque(maxlen=LOG_MAX_LINES)
        self.settings_window = None
        self._settings_open = False
        self.settings_log_box = None
        self._settings_log_lines = 0
        self.fetched_entries = []
        self.total_videos = 0
        self.video_list_labels = {}
        self.video_list_titles = {}
        self.video_list_vars = {}
        self.video_list_checks = {}
        self.row_status = {}
        self.completed_keys = set()
        self.skipped_keys = set()

        # Parallel download queue (shared with worker threads, guarded by dl_cond)
        self.dl_cond = threading.Condition()
        self.is_downloading = False
        self.workers_enabled = False
        self.job_queue = deque()
        self.queued_keys = set()
        self.active_progress = {}
        self.active_speed = {}
        self.failed_videos = []
        self.skipped_videos = []
        self.disk_full_aborted = False
        self.total_selected = 0
        self.done_count = 0
        self.worker_count = 0
        self.max_parallel = 3

        # Build UI
        self.setup_ui()
        self.create_context_menu()
        
        # Load Settings
        self.load_settings()

    def setup_ui(self):
        # --- Sidebar Frame (Left) ---
        self.sidebar_frame = ctk.CTkFrame(self, width=280, corner_radius=0)
        self.sidebar_frame.grid(row=0, column=0, sticky="nsew")
        self.sidebar_frame.grid_columnconfigure(0, weight=1)
        
        # 1. Header
        header_lbl = ctk.CTkLabel(self.sidebar_frame, text="YT Downloader", font=ctk.CTkFont(size=24, weight="bold"))
        header_lbl.grid(row=0, column=0, padx=20, pady=(30, 20))

        # 2. URL Input
        ctk.CTkLabel(self.sidebar_frame, text="Playlist URLs (one per line):").grid(row=1, column=0, sticky="w", padx=20)
        self.url_entry = ctk.CTkTextbox(self.sidebar_frame, height=70, wrap="none")
        self.url_entry.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 5))
        
        self.paste_btn = ctk.CTkButton(self.sidebar_frame, text="Paste URL", command=self.paste_url)
        self.paste_btn.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 20))

        # 3. Directory
        ctk.CTkLabel(self.sidebar_frame, text="Save Directory:").grid(row=4, column=0, sticky="w", padx=20)
        self.dir_entry = ctk.CTkEntry(self.sidebar_frame, state="readonly")
        self.dir_entry.grid(row=5, column=0, sticky="ew", padx=20, pady=(0, 5))
        
        self.browse_btn = ctk.CTkButton(self.sidebar_frame, text="Browse Folder", command=self.browse_directory)
        self.browse_btn.grid(row=6, column=0, sticky="ew", padx=20, pady=(0, 20))

        # 4. Settings
        ctk.CTkLabel(self.sidebar_frame, text="Settings", font=ctk.CTkFont(weight="bold")).grid(row=7, column=0, sticky="w", padx=20, pady=(10, 5))
        
        self.quality_var = ctk.StringVar(value=DEFAULT_QUALITY)
        self.quality_menu = ctk.CTkOptionMenu(self.sidebar_frame, variable=self.quality_var, 
                                              values=["1080p (FFmpeg)", "720p (FFmpeg)", "480p (FFmpeg)", "Audio Only (MP3)"],
                                              command=lambda _: self.save_settings())
        self.quality_menu.grid(row=8, column=0, sticky="ew", padx=20, pady=(0, 10))
        
        self.subtitles_var = ctk.BooleanVar(value=False)
        self.subs_check = ctk.CTkCheckBox(self.sidebar_frame, text="Download Subtitles (CC)", variable=self.subtitles_var, command=self.on_subs_toggle)
        self.subs_check.grid(row=9, column=0, sticky="w", padx=20, pady=(5, 2))
        
        self.auto_subtitles_var = ctk.BooleanVar(value=True)
        self.embed_subtitles_var = ctk.BooleanVar(value=True)

        self.sub_lang_var = ctk.StringVar(value=DEFAULT_SUB_LANG)
        self.sub_lang_menu = ctk.CTkOptionMenu(self.sidebar_frame, variable=self.sub_lang_var,
                                               values=["Arabic + English", "Arabic Only", "English Only", "All Languages"],
                                               height=26, font=ctk.CTkFont(size=12),
                                               command=lambda _: self.save_settings())
        self.sub_lang_menu.grid(row=10, column=0, sticky="ew", padx=(35, 20), pady=(2, 8))
        
        self.thumbnail_var = ctk.BooleanVar(value=False)
        self.parallel_var = ctk.StringVar(value=DEFAULT_PARALLEL)
        self.parallel_display_var = ctk.StringVar(value=DEFAULT_PARALLEL)

        self.settings_btn = ctk.CTkButton(self.sidebar_frame, text="Settings", command=self.open_settings)
        self.settings_btn.grid(row=11, column=0, sticky="ew", padx=20, pady=(6, 15))

        self.sidebar_frame.grid_rowconfigure(12, weight=1) # Spacer
        
        # 5. Open Folder Button
        self.open_folder_btn = ctk.CTkButton(self.sidebar_frame, text="Open folder", command=self.open_folder, fg_color="#2fa572", hover_color="#23855a")
        self.open_folder_btn.grid(row=13, column=0, sticky="ew", padx=20, pady=(0, 20))

        # --- Main Workspace Frame (Right) ---
        self.main_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.main_frame.grid(row=0, column=1, sticky="nsew", padx=20, pady=20)
        self.main_frame.grid_rowconfigure(2, weight=1) # Expand video list
        self.main_frame.grid_columnconfigure(0, weight=1)

        # Top Action Bar
        self.action_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        self.action_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        
        self.fetch_btn = ctk.CTkButton(self.action_frame, text="1. Fetch Info", command=self.start_fetch, width=120)
        self.fetch_btn.pack(side="left", padx=(0, 10))
        
        self.download_btn = ctk.CTkButton(self.action_frame, text="2. Download Selected", command=lambda: self.start_download(), state="disabled", width=150)
        self.download_btn.pack(side="left", padx=10)
        
        self.cancel_btn = ctk.CTkButton(self.action_frame, text="Cancel", command=self.cancel_download, state="disabled", fg_color="#d35b58", hover_color="#8b0000", width=100)
        self.cancel_btn.pack(side="left", padx=10)

        # Video List Header & Select All
        self.list_header_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        self.list_header_frame.grid(row=1, column=0, sticky="ew", pady=(10, 5))
        
        ctk.CTkLabel(self.list_header_frame, text="Playlist Videos", font=ctk.CTkFont(size=18, weight="bold")).pack(side="left")
        
        self.deselect_all_btn = ctk.CTkButton(self.list_header_frame, text="Deselect All", command=self.deselect_all, width=90, height=28, fg_color="#444", hover_color="#333")
        self.deselect_all_btn.pack(side="right", padx=(10, 0))
        self.select_all_btn = ctk.CTkButton(self.list_header_frame, text="Select All", command=self.select_all, width=90, height=28)
        self.select_all_btn.pack(side="right")

        # Scrollable Video List
        self.video_list_frame = ctk.CTkScrollableFrame(self.main_frame)
        self.video_list_frame.grid(row=2, column=0, sticky="nsew", pady=5)

        # Progress Area
        self.prog_area_frame = ctk.CTkFrame(self.main_frame)
        self.prog_area_frame.grid(row=3, column=0, sticky="ew", pady=(15, 0), ipady=10)
        self.prog_area_frame.grid_columnconfigure(1, weight=1)

        self.video_info_label = ctk.CTkLabel(self.prog_area_frame, text="Ready. Please Paste URL and Fetch Info.", font=ctk.CTkFont(weight="bold"))
        self.video_info_label.grid(row=0, column=0, columnspan=3, pady=(10, 10))

        ctk.CTkLabel(self.prog_area_frame, text="Active:").grid(row=1, column=0, sticky="w", padx=15)
        self.video_prog_bar = ctk.CTkProgressBar(self.prog_area_frame)
        self.video_prog_bar.grid(row=1, column=1, sticky="ew", padx=10)
        self.video_prog_bar.set(0)
        self.video_pct_label = ctk.CTkLabel(self.prog_area_frame, text="0%", width=40)
        self.video_pct_label.grid(row=1, column=2, padx=(0, 15))

        ctk.CTkLabel(self.prog_area_frame, text="Total:").grid(row=2, column=0, sticky="w", padx=15, pady=10)
        self.playlist_prog_bar = ctk.CTkProgressBar(self.prog_area_frame)
        self.playlist_prog_bar.grid(row=2, column=1, sticky="ew", padx=10, pady=10)
        self.playlist_prog_bar.set(0)
        self.playlist_pct_label = ctk.CTkLabel(self.prog_area_frame, text="0%", width=40)
        self.playlist_pct_label.grid(row=2, column=2, padx=(0, 15), pady=10)

        self.stats_label = ctk.CTkLabel(self.prog_area_frame, text="", text_color="#a0a6b0")
        self.stats_label.grid(row=3, column=1, pady=(0, 5))

    def _on_parallel_selected(self, value):
        self.parallel_var.set(normalize_parallel(value))
        self.save_settings()

    def open_settings(self):
        if self.settings_window is None or not self.settings_window.winfo_exists():
            win = ctk.CTkToplevel(self)
            win.title("Settings")
            win.geometry("500x520")
            win.minsize(440, 420)
            win.protocol("WM_DELETE_WINDOW", self.close_settings)
            win.grid_columnconfigure(0, weight=1)
            win.grid_rowconfigure(2, weight=1)

            options_card = ctk.CTkFrame(win, corner_radius=10)
            options_card.grid(row=0, column=0, sticky="ew", padx=20, pady=(18, 12))
            options_card.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                options_card, text="Download options", font=ctk.CTkFont(size=14, weight="bold"), anchor="w"
            ).grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 10))

            parallel_row = ctk.CTkFrame(options_card, fg_color="transparent")
            parallel_row.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 10))
            parallel_row.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(
                parallel_row, text="Download at the same time", anchor="w"
            ).grid(row=0, column=0, sticky="w")
            ctk.CTkLabel(
                parallel_row, text="Applies to the next download session", text_color="#a0a6b0",
                font=ctk.CTkFont(size=11), anchor="w"
            ).grid(row=1, column=0, sticky="w")
            self.parallel_display_var.set(normalize_parallel(self.parallel_var.get()))
            ctk.CTkOptionMenu(
                parallel_row,
                variable=self.parallel_display_var,
                values=list(VALID_PARALLEL_VALUES),
                width=72,
                command=self._on_parallel_selected,
            ).grid(row=0, column=1, rowspan=2, sticky="e", padx=(12, 0))

            ctk.CTkCheckBox(
                options_card,
                text="Use automatic captions when no others exist",
                variable=self.auto_subtitles_var,
                command=self.save_settings,
            ).grid(row=2, column=0, sticky="w", padx=16, pady=6)

            ctk.CTkCheckBox(
                options_card,
                text="Put subtitles inside the video file",
                variable=self.embed_subtitles_var,
                command=self.save_settings,
            ).grid(row=3, column=0, sticky="w", padx=16, pady=6)

            ctk.CTkCheckBox(
                options_card,
                text="Add the video's picture to the file",
                variable=self.thumbnail_var,
                command=self.save_settings,
            ).grid(row=4, column=0, sticky="w", padx=16, pady=(6, 14))

            ctk.CTkLabel(
                win, text="Activity log", font=ctk.CTkFont(size=13, weight="bold"), anchor="w"
            ).grid(row=1, column=0, sticky="ew", padx=20, pady=(4, 4))

            self.settings_log_box = ctk.CTkTextbox(win, state="disabled", wrap="word")
            self.settings_log_box.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 12))

            footer = ctk.CTkFrame(win, fg_color="transparent")
            footer.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 16))
            ctk.CTkButton(footer, text="Close", width=96, command=self.close_settings).pack(side="right")

            self.settings_window = win

        self.parallel_display_var.set(normalize_parallel(self.parallel_var.get()))
        self._render_log_buffer()
        self._settings_open = True
        self.settings_window.deiconify()
        self.settings_window.lift()
        self.settings_window.focus_force()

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
        self.url_entry.bind("<Button-3>", self.show_context_menu)

    def show_context_menu(self, event):
        self.context_menu.tk_popup(event.x_root, event.y_root)

    def on_subs_toggle(self):
        is_enabled = self.subtitles_var.get()
        state = "normal" if is_enabled else "disabled"
        self.sub_lang_menu.configure(state=state)
        self.save_settings()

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

        self.quality_var.set(normalize_quality(settings.get('quality', DEFAULT_QUALITY)))
        self.subtitles_var.set(_coerce_bool(settings.get('subtitles'), False))
        self.auto_subtitles_var.set(_coerce_bool(settings.get('auto_subtitles'), True))
        self.embed_subtitles_var.set(_coerce_bool(settings.get('embed_subtitles'), True))
        self.sub_lang_var.set(normalize_sub_lang(settings.get('sub_lang', DEFAULT_SUB_LANG)))
        self.thumbnail_var.set(_coerce_bool(settings.get('thumbnails'), False))
        parallel = normalize_parallel(settings.get('parallel_downloads', DEFAULT_PARALLEL))
        self.parallel_var.set(parallel)
        self.parallel_display_var.set(parallel)

        self.dir_entry.configure(state="normal")
        self.dir_entry.delete(0, tk.END)
        self.dir_entry.insert(0, self.save_dir)
        self.dir_entry.configure(state="readonly")
        self.sub_lang_menu.configure(state="normal" if self.subtitles_var.get() else "disabled")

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

    def select_all(self):
        finished = self.completed_keys | self.skipped_keys
        for key, var in self.video_list_vars.items():
            if key not in finished:
                var.set(True)

    def deselect_all(self):
        for var in self.video_list_vars.values():
            var.set(False)

    def browse_directory(self):
        dir_path = filedialog.askdirectory(initialdir=self.save_dir if os.path.isdir(self.save_dir) else None)
        if dir_path:
            self.save_dir = dir_path
            self._stored_save_dir = dir_path
            self.dir_entry.configure(state="normal")
            self.dir_entry.delete(0, tk.END)
            self.dir_entry.insert(0, dir_path)
            self.dir_entry.configure(state="readonly")
            self.save_settings()

    def paste_url(self):
        try:
            clipboard_content = self.clipboard_get().strip()
            if not clipboard_content:
                return
            # Append on a new line so several playlists can be queued
            existing = self.url_entry.get('1.0', 'end').strip()
            self.url_entry.delete('1.0', 'end')
            self.url_entry.insert('1.0', f"{existing}\n{clipboard_content}" if existing else clipboard_content)
        except tk.TclError:
            pass

    def get_urls(self):
        urls = []
        for line in self.url_entry.get('1.0', 'end').splitlines():
            line = line.strip()
            if line and line not in urls:
                urls.append(line)
        return urls

    def log_message(self, message):
        lines = str(message).splitlines() or [""]

        def _log():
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

    def populate_video_list(self, items, append=False):
        if not append:
            for widget in self.video_list_frame.winfo_children():
                widget.destroy()
            self.video_list_labels.clear()
            self.video_list_titles.clear()
            self.video_list_vars.clear()
            self.video_list_checks.clear()
            self.row_status.clear()
            self.completed_keys.clear()
            self.skipped_keys.clear()
            self._list_grid_row = 0
            self._list_last_playlist = None

        # Group videos under a header per playlist when several are listed
        show_headers = append or len({item['playlist'] for item in items}) > 1
        for item in items:
            key, index, entry = item['key'], item['index'], item['entry']

            if show_headers and item['playlist'] != self._list_last_playlist:
                self._list_last_playlist = item['playlist']
                ctk.CTkLabel(self.video_list_frame, text=item['playlist'], anchor="w",
                             font=ctk.CTkFont(weight="bold")).grid(row=self._list_grid_row, column=0, sticky="ew", pady=(8, 2), padx=5)
                self._list_grid_row += 1

            title = entry.get('title') or f'Video {index}'
            if len(title) > 75: title = title[:72] + "..."

            base_text = f"{index:02d} - {title}"

            row_frame = ctk.CTkFrame(self.video_list_frame, fg_color="transparent")
            row_frame.grid(row=self._list_grid_row, column=0, sticky="ew", pady=2, padx=5)
            self._list_grid_row += 1

            var = ctk.BooleanVar(value=True)
            self.video_list_vars[key] = var
            self.row_status[key] = 'waiting'

            chk = ctk.CTkCheckBox(row_frame, text="", variable=var, width=24)
            chk.pack(side="left")

            waiting_text, waiting_color = format_video_status('waiting')
            lbl = ctk.CTkLabel(row_frame, text=f"{base_text}   {waiting_text}", anchor="w", text_color=waiting_color)
            lbl.pack(side="left", fill="x", expand=True)

            self.video_list_checks[key] = chk
            self.video_list_labels[key] = lbl
            self.video_list_titles[key] = base_text

    def update_video_status(self, key, status, percent=None):
        status_text, color = format_video_status(status, percent)

        def _update():
            if key not in self.video_list_titles:
                return
            self.row_status[key] = status
            if status in ('done', 'skipped'):
                var = self.video_list_vars.get(key)
                if var is not None:
                    var.set(False)
                chk = self.video_list_checks.get(key)
                if chk is not None:
                    chk.configure(state="disabled")
            lbl = self.video_list_labels.get(key)
            if lbl is not None:
                base_text = self.video_list_titles.get(key, "")
                lbl.configure(text=f"{base_text}   {status_text}", text_color=color)
        self.after(0, _update)

    def update_ui_safe(self, widget, **kwargs):
        self.after(0, lambda: widget.configure(**kwargs))

    def start_fetch(self):
        urls = self.get_urls()
        if not urls:
            messagebox.showerror("Error", "Please enter a valid YouTube URL.")
            return

        with self.dl_cond:
            downloading = self.is_downloading
            if not downloading:
                self.cancel_event.clear()
                self.disk_full_aborted = False

        # While downloading, fetched videos are appended to the list so they can be added to the queue
        append = downloading and bool(self.fetched_entries)
        self.fetch_btn.configure(state="disabled")
        self.download_btn.configure(state="disabled")
        if not append:
            self.cancel_btn.configure(state="disabled")

        threading.Thread(target=self.fetch_process, args=(urls, append), daemon=True).start()

    def fetch_process(self, urls, append=False):
        if not append:
            self.update_ui_safe(self.video_info_label, text="Extracting Playlist Metadata...")

        ydl_opts_info = {
            'extract_flat': 'in_playlist',
            'quiet': True,
            'no_warnings': True,
            'socket_timeout': SOCKET_TIMEOUT,
        }
        existing = list(self.fetched_entries) if append else []
        # With several URLs (or when adding to an existing list) each playlist gets its own subfolder;
        # a single URL saves directly into the chosen folder
        use_subdirs = append or len(urls) > 1
        items = []
        used_subdirs = {it['subdir'].lower() for it in existing if it['subdir']}
        failed_urls = []
        try:
            for url_num, url in enumerate(urls, start=1):
                self.log_message(f"Extracting playlist info ({url_num}/{len(urls)}): {url}")
                if not append:
                    self.update_ui_safe(self.video_info_label, text=f"Extracting Playlist Metadata ({url_num}/{len(urls)})...")
                try:
                    with yt_dlp.YoutubeDL(dict(ydl_opts_info)) as ydl:
                        info = ydl.extract_info(url, download=False)
                except Exception as e:
                    self.log_message(f"Error fetching info for {url}: {str(e)}")
                    failed_urls.append(url)
                    continue

                if not info:
                    self.log_message(f"Could not extract info for {url}. Check the URL or if the playlist is private.")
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
                                  'playlist': playlist_title, 'subdir': subdir})
                self.log_message(f"Found {len(entries)} videos in: {playlist_title}")

            if not items:
                self.after(0, lambda: messagebox.showerror("Error", "Could not extract any videos. Check the URLs or if the playlists are private."))
                self.reset_ui()
                return

            self.fetched_entries = existing + items
            self.total_videos = len(self.fetched_entries)

            if failed_urls:
                msg = f"{len(failed_urls)} URL(s) could not be fetched and were skipped:\n\n" + "\n".join(failed_urls)
                self.after(0, lambda: messagebox.showwarning("Some URLs Failed", msg))

            playlist_count = len(urls) - len(failed_urls)
            if append:
                self.log_message(f"Added {len(items)} videos from {playlist_count} playlist(s). Click 'Add to Queue' to download them.")
            else:
                self.log_message(f"Found {len(items)} videos in {playlist_count} playlist(s).")
                self.update_ui_safe(self.video_info_label, text=f"Ready to download. {len(items)} videos found in {playlist_count} playlist(s). Please select videos and click Download.")

            self.after(0, lambda: self.populate_video_list(items, append=append))
            self.reset_ui()

        except Exception as e:
            self.log_message(f"Error fetching info: {str(e)}")
            self.after(0, lambda: messagebox.showerror("Error", f"Failed to fetch info:\n{str(e)}"))
            self.reset_ui()

    def start_download(self, specific_entries=None):
        save_dir = self.save_dir.strip() if isinstance(self.save_dir, str) else ""

        if not save_dir:
            messagebox.showerror("Error", "Please select a save directory.")
            return

        with self.dl_cond:
            finished_keys = self.completed_keys | self.skipped_keys
            downloading_now = self.is_downloading
            queued_now = set(self.queued_keys)

        entries_to_download = []
        if specific_entries is None:
            if not self.fetched_entries:
                messagebox.showerror("Error", "No metadata fetched. Please click 'Fetch Info' first.")
                return

            for item in self.fetched_entries:
                key = item['key']
                var = self.video_list_vars.get(key)
                if key in finished_keys:
                    continue
                # Videos already in the running queue are not added twice
                if var and var.get() and not (downloading_now and key in queued_now):
                    entries_to_download.append((key, item))

            if not entries_to_download:
                messagebox.showerror("Error", "No new videos selected for download.")
                return
        else:
            entries_to_download = [
                (key, item) for key, item in specific_entries if key not in finished_keys
            ]
            if not entries_to_download:
                return

        options = self.snapshot_download_options()

        # A download session is already running: just add to its queue
        with self.dl_cond:
            if self.is_downloading:
                if self.cancel_event.is_set():
                    return
                self.enqueue_jobs_locked(entries_to_download, save_dir, options)
                added = True
            else:
                self.cancel_event.clear()
                self.is_downloading = True
                self.workers_enabled = False
                self.job_queue.clear()
                self.queued_keys = set()
                self.active_progress = {}
                self.active_speed = {}
                self.failed_videos = []
                self.skipped_videos = []
                self.disk_full_aborted = False
                self.total_selected = 0
                self.done_count = 0
                self.worker_count = 0
                self.max_parallel = int(self.parallel_var.get())
                self.enqueue_jobs_locked(entries_to_download, save_dir, options)
                added = False

        for key, _ in entries_to_download:
            self.update_video_status(key, 'waiting')

        if added:
            self.log_message(f"Added {len(entries_to_download)} video(s) to the download queue.")
            self.refresh_progress()
            return

        # UI state updates
        self.reset_ui()

        self.video_prog_bar.set(0)
        self.playlist_prog_bar.set(0)
        self.video_pct_label.configure(text="0%")
        self.playlist_pct_label.configure(text="0%")
        self.stats_label.configure(text="Size: -- | Speed: -- | ETA: --")

        self.download_thread = threading.Thread(target=self.download_process, args=(options, entries_to_download), daemon=True)
        self.download_thread.start()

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
            self.job_queue.append((key, item, save_dir, options))
            self.queued_keys.add(key)
            self.total_selected += 1
        if self.workers_enabled:
            self.spawn_workers_locked()

    def spawn_workers_locked(self):
        """Start workers up to the parallel limit. Caller must hold self.dl_cond."""
        needed = min(self.max_parallel - self.worker_count, len(self.job_queue))
        for _ in range(max(0, needed)):
            self.worker_count += 1
            threading.Thread(target=self.download_worker, daemon=True).start()

    def cancel_download(self):
        with self.dl_cond:
            self.cancel_event.set()
            cancelled_keys = [key for key, *_ in self.job_queue]
            self.job_queue.clear()
            self.dl_cond.notify_all()
        for key in cancelled_keys:
            self.update_video_status(key, 'cancelled')
        self.cancel_btn.configure(state="disabled")
        self.download_btn.configure(state="disabled")
        self.log_message("Cancelling download... Please wait.")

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
            'nocheckcertificate': True,
            'ignoreerrors': True,
            'continuedl': True,
            'quiet': True,
            'no_warnings': True,
            'color': 'no_color',
            'retries': DOWNLOAD_RETRIES,
            'fragment_retries': FRAGMENT_RETRIES,
            'skip_unavailable_fragments': False,
            'socket_timeout': SOCKET_TIMEOUT,
            'retry_sleep_functions': {
                'http': self.wait_before_retry,
                'fragment': self.wait_before_retry,
                'extractor': self.wait_before_retry,
            },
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

        if options.subtitles:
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
        with self.dl_cond:
            active = dict(self.active_progress)
            speed = sum(self.active_speed.values())
            total = self.total_selected
            done = self.done_count
            failed = len(self.failed_videos)
            skipped = len(self.skipped_videos)
            downloading = self.is_downloading and not self.cancel_event.is_set()

        current = sum(active.values()) / len(active) if active else 0.0
        finished = done + failed + skipped
        overall = min(1.0, (finished + sum(active.values())) / total) if total else 0.0
        stats_text = format_footer_stats(
            done, total, failed=failed, skipped=skipped, speed=speed, downloading=downloading
        )

        def _update():
            self.video_prog_bar.set(current)
            self.video_pct_label.configure(text=f"{current*100:.0f}%")
            self.playlist_prog_bar.set(overall)
            self.playlist_pct_label.configure(text=f"{overall*100:.1f}%")
            self.stats_label.configure(text=stats_text)
            if downloading:
                self.video_info_label.configure(text=f"Downloading {len(active)} video(s) at once — {done} of {total} done")
        self.after(0, _update)

    def download_process(self, options, entries_to_dl):
        """Session controller: runs the pre-checks, then lets worker threads drain the queue."""
        session_closed = False
        try:
            if not ensure_ffmpeg_in_path():
                err = ("FFmpeg is not installed or not in PATH!\n\n"
                       "FFmpeg is required for downloading and merging video+audio streams.\n"
                       "Please install FFmpeg or place ffmpeg.exe next to the program.")
                self.after(0, lambda: messagebox.showerror("FFmpeg Missing", err))
                return

            if not self.check_quality_available(options, entries_to_dl):
                return

            with self.dl_cond:
                if self.cancel_event.is_set():
                    return
                self.workers_enabled = True
                self.spawn_workers_locked()
                # Wait until the queue is drained; jobs may keep being added while we wait
                while self.worker_count > 0 or (self.job_queue and not self.cancel_event.is_set()):
                    if self.job_queue and self.worker_count == 0:
                        self.spawn_workers_locked()
                    self.dl_cond.wait(timeout=0.5)
                # Ending the session under the lock means nothing can be queued into a finished session
                self.is_downloading = False
                self.workers_enabled = False
                session_closed = True
                failed_videos = list(self.failed_videos)
                skipped_videos = list(self.skipped_videos)
                total_selected = self.total_selected

            self.refresh_progress()

            if not self.cancel_event.is_set():
                self._report_session_completion(failed_videos, skipped_videos, total_selected)

        except Exception as e:
            self.log_message(f"A fatal error occurred: {str(e)}")
            self.after(0, lambda: messagebox.showerror("Error", f"A fatal error occurred:\n{str(e)}"))
        finally:
            if not session_closed:
                with self.dl_cond:
                    self.is_downloading = False
                    self.workers_enabled = False
                    self.job_queue.clear()
            self.reset_ui()

    def _report_session_completion(self, failed_videos, skipped_videos, total_selected):
        n_failed = len(failed_videos)
        n_skipped = len(skipped_videos)
        n_ok = max(0, total_selected - n_failed - n_skipped)

        if n_failed:
            if n_skipped:
                self.log_message(f"Completed with {n_failed} error(s) and {n_skipped} unavailable skipped.")
                self.update_ui_safe(self.video_info_label, text=f"Finished with {n_failed} error(s), {n_skipped} skipped.")
                prompt_msg = (
                    f"{n_failed} video(s) failed to download ({n_skipped} unavailable video(s) skipped).\n"
                    f"Do you want to retry downloading the failed video(s)?"
                )
            else:
                self.log_message(f"Completed with {n_failed} errors.")
                self.update_ui_safe(self.video_info_label, text="Finished with errors.")
                prompt_msg = f"{n_failed} video(s) failed to download.\nDo you want to retry downloading them?"

            def prompt_retry():
                if messagebox.askyesno("Retry Failed", prompt_msg):
                    self.total_videos = len(failed_videos)
                    self.start_download(specific_entries=failed_videos)
                else:
                    self.reset_ui()
            self.after(0, prompt_retry)
            return

        if n_skipped:
            if n_ok == 0:
                self.log_message(f"No videos downloaded; all {n_skipped} unavailable video(s) were skipped.")
                self.update_ui_safe(self.video_info_label, text=f"Finished ({n_skipped} skipped).")
                self.after(0, lambda: messagebox.showinfo(
                    "No Videos Downloaded",
                    f"All {n_skipped} selected video(s) were unavailable and skipped.",
                ))
            else:
                self.log_message(f"Completed: {n_ok} downloaded, {n_skipped} unavailable skipped.")
                self.update_ui_safe(self.video_info_label, text=f"Completed ({n_skipped} skipped).")
                self.after(0, lambda: messagebox.showinfo(
                    "Completed",
                    f"Download finished: {n_ok} downloaded, {n_skipped} unavailable video(s) skipped.",
                ))
            return

        self.log_message("All downloads completed successfully!")
        self.update_ui_safe(self.video_info_label, text="Completed!")
        self.after(0, lambda: messagebox.showinfo("Success", "Download process finished!"))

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

        self.update_ui_safe(self.video_info_label, text="Checking available quality...")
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
            'no_warnings': True,
            'socket_timeout': SOCKET_TIMEOUT,
            'retry_sleep_functions': {'extractor': self.wait_before_retry},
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
                    self.after(0, lambda msg=err_msg: messagebox.showwarning("Quality Not Available", msg))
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
                        self.cancel_btn.configure(state="disabled")
                        self.download_btn.configure(state="disabled")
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
            error_collector = YtdlpErrorCollector()
            output_paths = []
            ydl_opts = self.get_ydl_opts(options, video_dir, video_index)
            ydl_opts['progress_hooks'] = [self.make_progress_hook(key, '+' in ydl_opts.get('format', ''))]
            ydl_opts['post_hooks'] = [output_paths.append]
            ydl_opts['logger'] = error_collector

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

    def download_one(self, key, item, save_dir, options):
        """Download and post-process one video. Returns 'ok', 'failed', 'unavailable', 'cancelled' or 'disk_full'."""
        entry = item['entry']
        video_url = get_entry_url(entry)
        if not video_url:
            self.update_video_status(key, 'failed')
            return 'failed'

        video_index = item['index']
        title = entry.get('title') or f'Video {video_index}'
        self.log_message(f"Starting: {title}")
        self.update_video_status(key, 'downloading', percent=0.0)

        try:
            # Each queued playlist downloads into its own subfolder
            video_dir = os.path.join(save_dir, item['subdir']) if item['subdir'] else save_dir
            os.makedirs(video_dir, exist_ok=True)

            outcome, detail = self._download_media(key, item, video_dir, options)
            if outcome == 'unavailable':
                with self.dl_cond:
                    self.skipped_keys.add(key)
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

            # Process subtitles & auto-translate to Arabic if requested
            if options.subtitles and output_path.lower().endswith(('.mkv', '.mp4')):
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
                            self.log_message(f"⚠️ Failed to embed subtitles for {title}; keeping separate subtitle files.")

            with self.dl_cond:
                self.completed_keys.add(key)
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

    def reset_ui(self):
        def _reset():
            with self.dl_cond:
                downloading = self.is_downloading
                cancelling = downloading and self.cancel_event.is_set()
                disk_full_done = not downloading and self.disk_full_aborted
                cancelled_done = not downloading and self.cancel_event.is_set() and not self.disk_full_aborted
            self.fetch_btn.configure(state="normal")
            can_download = bool(self.fetched_entries) and not cancelling
            self.download_btn.configure(
                state="normal" if can_download else "disabled",
                text="2. Add to Queue" if downloading else "2. Download Selected",
            )
            self.cancel_btn.configure(state="normal" if downloading and not cancelling else "disabled")
            if disk_full_done:
                self.video_info_label.configure(text="Stopped: Disk is full")
            elif cancelled_done:
                self.video_info_label.configure(text="Cancelled")
        self.after(0, _reset)


if __name__ == "__main__":
    ctk.set_appearance_mode("Dark")
    ctk.set_default_color_theme("blue")
    app = YouTubeDownloaderApp()
    app.mainloop()
