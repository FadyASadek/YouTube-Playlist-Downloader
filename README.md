# YouTube Playlist Downloader

A free Windows desktop app that downloads YouTube videos and playlists, with Arabic and English subtitles.

English | [العربية](README.ar.md)

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB) ![Windows](https://img.shields.io/badge/Platform-Windows-0078D6) [![License: MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

![Main window while downloading a playlist](docs/images/main-window.png)

## Features

- Load videos, playlists, or several links at once by pasting them.
- Choose which videos in a playlist to download, with each video's length shown in the list.
- Save video in 1080p, 720p, or 480p, or audio as MP3.
- Run up to five downloads at the same time, and add more while they run.
- Cancel and continue later from partly downloaded files.
- Restore unfinished videos and pending links after closing or restarting, and keep the activity log across restarts.
- Download finished videos again safely; the old file is replaced only after the new download completes.
- Download subtitles in Arabic, English, or all languages, and embed Arabic and English in the video.
- Translate English captions to Arabic when a video has no Arabic captions.
- Skip private and removed videos, and retry failed ones.

## Requirements

- **Windows.** Tested on Windows 11.
- **Python 3.11 or newer.**
- **FFmpeg.** Required for every quality, including MP3.
- **JavaScript runtime** (recommended): **Deno 2.3+**, **Node 22+**, or **Bun 1.2.11+** (along with `yt-dlp[default]`, which installs `yt-dlp-ejs`). The app uses Deno first, then Node, then Bun for full YouTube support; without one, some formats may be missing. See the [yt-dlp guide](https://github.com/yt-dlp/yt-dlp/wiki/EJS).

## Installation

1. Install Python, FFmpeg, and a JavaScript runtime (Deno is shown below; if you already have Node 22+ or Bun 1.2.11+, you can skip Deno):

   ```powershell
   winget install Python.Python.3.13
   winget install Gyan.FFmpeg
   winget install DenoLand.Deno
   ```

2. Open a new terminal so the installed programs are found.

3. Get the code. Without Git, choose **Code > Download ZIP** on GitHub, extract it, and open a terminal in that folder.

   ```powershell
   git clone https://github.com/FadyASadek/YouTube-Playlist-Downloader.git
   cd YouTube-Playlist-Downloader
   ```

4. Install the Python dependencies:

   ```powershell
   pip install -U "yt-dlp[default]" customtkinter
   ```

5. Start the app:

   ```powershell
   python youtube_downloader_gui.py
   ```

   Or double-click `run.bat`.

## Usage

1. Copy one or more YouTube links and click **Paste**. `Ctrl+V` in the link box also works. The videos load automatically.
2. Untick the videos you do not want.
3. Choose **Quality** and **Subtitles**. Click **Change** to pick another folder.
4. Click **Download**.

**While downloading.** Paste another link and click **Add N videos** to queue it. **Cancel** stops the session; **Download** continues it from the partly downloaded files.

**After a restart.** Unfinished videos and pending links are saved in `queue.json` next to `settings.json`. Videos you had already clicked **Download** for keep their folder, quality, and other download options; changing one of these while nothing is downloading updates the ticked ones. Other videos use the current settings. When you open the app again, the list is restored without starting automatically: click **Download** to continue, or press `Enter` to load pending links. Clicking **Clear** (or finishing every video) removes the saved list, including links in the link box. If you open a second window while one is already running, it works normally without restoring or saving the queue.

**Downloading again.** Finished rows stay unticked with an active checkbox. Tick one or more finished videos, click **Download again (N)** in the list header, and confirm. The app downloads into a temporary staging folder inside the target directory and replaces the old file only after the new copy is complete, including translating and embedding the subtitles, so a failed or cancelled run leaves the old file untouched.

**Quality.** The app checks the first selected video before it starts. If that video does not have the chosen quality, the app stops and lists the qualities it has.

**Files.** Videos are saved as `01 - Title.mkv`, numbered by playlist position, and audio as `.mp3`. A single link saves directly into the chosen folder. When you load several links, or add links to an existing list, each one gets its own subfolder.

## Settings

| Setting | Default | Effect |
| --- | --- | --- |
| **Download at the same time** | 3 | Number of parallel downloads, from 1 to 5. Applies to the next session. |
| **Use automatic captions when no others exist** | On | Uses YouTube's automatic captions when a video has no uploaded subtitles. |
| **Put subtitles inside the video file** | On | Adds Arabic and English as selectable tracks. |
| **Add the video's picture to the file** | Off | Embeds the thumbnail. |

The **Settings** window also shows a **Versions** card (the installed **yt-dlp**, **FFmpeg**, and **JavaScript** runtime versions, including why a runtime is not used if it is too old or `yt-dlp-ejs` is missing) and the **Activity log**, with errors and yt-dlp warnings. Preferences are stored in `settings.json` next to the script, and the activity log is saved in `logs/activity.log` (rotated to `logs/activity.log.1` at 2 MB), with the last 200 log lines loaded into **Settings** at startup.

## Subtitles

Subtitles are **Off** by default. With **Arabic** or **Arabic + English**, a video that has English captions but no Arabic ones is translated automatically.

> **Privacy:** translation sends the subtitle text to Google Translate. The app sends nothing else except its requests to YouTube.

With **All languages**, languages other than Arabic and English stay as `.srt` files next to the video.

With **Audio (MP3)**, subtitles are skipped while **Put subtitles inside the video file** is on; turn it off in **Settings** to save them as separate `.srt` files.

## Troubleshooting

| Message or symptom | What to do |
| --- | --- |
| `FFmpeg is not installed or not in PATH!` | Run `winget install Gyan.FFmpeg` and restart the app from a new terminal, or put `ffmpeg.exe` next to the script. |
| `Selected quality not available` | Choose one of the qualities listed in the message. |
| Downloads start failing, or HTTP 403 | YouTube changes often. Update yt-dlp: `pip install -U "yt-dlp[default]"`. |
| Some qualities are missing | Install Deno (`winget install DenoLand.Deno`), Node 22+, or Bun 1.2.11+, and install yt-dlp with `pip install -U "yt-dlp[default]"`. Check the **Versions** card and **Activity log** in **Settings** to see which runtime is active. |
| `Could not load that link.` | Check that the link is correct and that the video is not private or removed. |
| `Insufficient disk space to continue.` | Free some space or choose another folder, then click **Download** again. |
| Anything else | Copy the **Activity log** from **Settings** and [open an issue](https://github.com/FadyASadek/YouTube-Playlist-Downloader/issues). |

## Development

The app consists of `youtube_downloader_gui.py` and `app_storage.py`, built on [yt-dlp](https://github.com/yt-dlp/yt-dlp), [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter), and FFmpeg.

Ideas for Node/Bun detection, yt-dlp warning logs, video lengths, safe redownloads, and the Versions card came from Kareem Elawamy.

Run the tests:

```powershell
pip install pytest
python -m pytest tests -q
```

The tests use a local server, not YouTube. They need FFmpeg and a desktop session, and they use the clipboard and keyboard focus while running.

## Legal

This app is not affiliated with or endorsed by YouTube or Google. Download only content you own or have permission to download, and follow YouTube's Terms of Service and local copyright law.

## License

Released under the [MIT License](LICENSE).
