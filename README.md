# Clipwright

Download YouTube videos in any quality up to 4K, or just the audio, on your own computer.
Then, if you want, cut them into vertical shorts with word-by-word captions.

Paste a link, pick a quality, and the video saves to your folder. Or choose how many shorts
you want, and Clipwright cuts them out in 1080 × 1920 with captions burned in, named
"Title - Part 1, 2, 3…", ready to post to YouTube Shorts, TikTok or Reels. It runs locally: nothing is uploaded, and there's no account, watermark or limit.

**Website:** https://clipwright-ten.vercel.app

## Install

**macOS / Linux.** Paste into Terminal:

```bash
curl -fsSL https://clipwright-ten.vercel.app/install.sh | bash
```

**Windows 10/11.** Paste into PowerShell:

```powershell
irm https://clipwright-ten.vercel.app/install.ps1 | iex
```

The installer sets up Python, ffmpeg (with subtitle support), Deno, yt-dlp and Whisper.
It installs Clipwright into `~/Clipwright` (Windows: `%LOCALAPPDATA%\Clipwright`), adds an app
shortcut and opens it in your browser at http://127.0.0.1:8765. Run it again to update.

On a Mac the installer needs [Homebrew](https://brew.sh).

### Manual install

1. Install **ffmpeg** with libass (macOS: `brew install ffmpeg-full`; Windows: `winget install Gyan.FFmpeg`;
   Debian/Ubuntu: `sudo apt install ffmpeg`) and **Deno** (`brew install deno`, `winget install DenoLand.Deno`,
   or https://deno.land).
2. Get the code: `git clone https://github.com/ahomsi0/clipwright` (or download the zip).
3. In that folder:

   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt        # Windows: .venv\Scripts\pip install -r requirements.txt
   .venv/bin/python server.py                       # Windows: .venv\Scripts\python server.py
   ```

## Features

- **Make shorts automatically:** pick a count and a length; shorts are spread over the video or placed
  back to back, and can snap to sentence boundaries.
- **Captions:** bold word-by-word or classic style, from the video's own captions or transcribed with
  Whisper on your computer. Or save a separate `.srt` file.
- **Crop:** 9:16, 1:1, 4:5 or 16:9, with a live preview. 9:16 exports in Full HD 1080 × 1920.
- **Clip-only downloads:** fetch just the parts you cut instead of the whole video.
- **Resume:** stopped or interrupted jobs keep finished clips and pick up where they left off.
- **Library:** play, save, bulk-save as .zip, choose your save folder.

## Settings

| Environment variable | What it does |
|---|---|
| `PORT` | Port to run on (default 8765) |
| `CLIPWRIGHT_OUT` | Default save folder |
| `WHISPER_MODEL` | Whisper model size: `tiny`, `base`, `small` (default), `medium` |
| `CLIPWRIGHT_FFMPEG`, `CLIPWRIGHT_DENO` | Use a specific ffmpeg / deno binary |

Start with `--no-browser` to skip opening the browser.

## Privacy and security

Clipwright only listens on `127.0.0.1`, so other devices can't reach it, and it refuses requests
from other websites. Videos are downloaded and processed on your computer, and nothing is sent anywhere else.

## Use responsibly

Only download and repost videos you own or have permission to use. Respect the terms of the sites
you use and copyright law where you live.

## License

MIT. See [LICENSE](LICENSE).
