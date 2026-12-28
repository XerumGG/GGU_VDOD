<p align="center">
  <img src="assets/branding/app_icon_256.png" alt="GGU_VDOD / AMEBA Studio App Icon" width="112" height="112" />
</p>

<h1 align="center">GGU_VDOD (AMEBA Studio Desktop)</h1>

<p align="center">
  <strong>Local-first Windows media downloader, high-res image grabber, and universal file converter.</strong><br/>
  Free &amp; open-source forever &bull; 1,700+ sites &bull; 583 conversion formats &bull; 11 themes &bull; 11 languages + RTL
</p>

<p align="center">
  <a href="https://amebastudio.com"><img src="https://img.shields.io/badge/Website-amebastudio.com-ff4d91?style=flat-square" alt="Marketing Website" /></a>
  <a href="https://ameba-studio-web.pages.dev"><img src="https://img.shields.io/badge/Cloud%20Studio-ameba--studio--web.pages.dev-3b82f6?style=flat-square" alt="AMEBA Cloud Studio" /></a>
  <a href="https://github.com/XerumGG/GGU_VDOD/releases/latest"><img src="https://img.shields.io/badge/Version-v0.5.0-success?style=flat-square" alt="Latest Release v0.5.0" /></a>
  <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11%20(x64)-0078D4?style=flat-square" alt="Windows 10/11 x64" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-lightgrey?style=flat-square" alt="MIT License" /></a>
</p>

<p align="center">
  <img src="assets/branding/banner.png" alt="GGU_VDOD Banner" width="760" />
</p>

---

## About

**GGU_VDOD** (branded in-app as **AMEBA Studio**) is a free, open-source Windows desktop application for downloading videos, audio, and high-resolution images from **1,700+ websites** — and converting local files across **583 formats in 14 categories**.

Built on [yt-dlp](https://github.com/yt-dlp/yt-dlp) and bundled with [FFmpeg](https://ffmpeg.org/), FFprobe, and QuickJS (`qjs.exe`), so there is nothing else to install. No ads, no mandatory accounts, and no telemetry.

- **Marketing Site:** [https://amebastudio.com](https://amebastudio.com)
- **Cloud Studio (Web App):** [https://ameba-studio-web.pages.dev](https://ameba-studio-web.pages.dev)
- **Latest Windows Release:** [GitHub Releases](https://github.com/XerumGG/GGU_VDOD/releases/latest)

---

## Screenshots

| Downloader (Grey Theme) | Downloader (Soft Rose Theme) |
|:---:|:---:|
| ![Downloader workspace in Grey theme](docs/screenshots/downloader.png) | ![Downloader workspace in Soft Rose theme](docs/screenshots/soft-rose.png) |

| Images &amp; Gallery Workspace | Universal File Converter |
|:---:|:---:|
| ![Images workspace](docs/screenshots/images.png) | ![Universal File Converter workspace](docs/screenshots/converter.png) |

| Domain Account Sessions |
|:---:|
| ![Sessions workspace](docs/screenshots/sessions.png) |

---

## Features

### Video &amp; Audio Downloader
- Downloads videos, audio, Shorts, playlists, channels, VODs, and live streams from **1,700+ websites** up to **4K+**
- Live batch queue with per-item progress, speed, ETA, **Pause**, **Cancel**, **Retry Failed**, and post-queue actions
- Built-in smart &amp; creator presets: **Best MP4**, **Small / Shareable**, **MP3 Audio**, **Archival MKV**, **Mobile Ready**, **Editing Universal**, **Premiere Pro**, **DaVinci Resolve**, **Unreal Engine**, **Blender VSE**, and **FL Studio Audio**
- Live media preview panel with metadata, platform info, item switcher, and one-click **Download thumbnail (HQ)**
- Playlist filter &amp; picker dialog alongside a **Single video only** toggle to ignore playlist parameters
- Timestamp-based clip trimming, subtitle downloading, thumbnail embedding, and smart audio passthrough when formats match
- Automatic **Clipboard Watcher**, bulk link import (`txt` / `csv` / `json` / clipboard), and failed-link export
- Automatic YouTube **403 / bot-check** recovery with alternate player clients
- Browser cookie import (Chrome, Firefox, Edge, Brave) for login-walled or age-gated content
- Pre-download disk-space guard and **single-pass FFprobe integrity verification** on final output files

### Raw &amp; High-Resolution Image Downloader
- Discovers image assets across direct links, galleries, and full webpages with selectable extraction engines (`Auto`, `gallery-dl`, HTML parser)
- **CDN unresizing** to resolve and fetch highest-available original image URLs
- Supports standard and **RAW** image formats with minimum resolution filtering and configurable folder structure
- Parallel download streams with per-item resolution, engine, status, and progress tracking
- **SHA-256 deduplication** to skip identical downloaded images
- **True lossless byte-level JPEG metadata stripping** (removes `APP1` EXIF/XMP &amp; `COM` without re-encoding DCT scan data, preserving JFIF `APP0` and ICC `APP2` profiles) plus SVG metadata stripping

### Universal Local File Converter
- Converts **583 formats across 14 categories**: Archive, Audio, Code, Data, Database, Document, Font, Image, 3D Model, Presentation, Spreadsheet, Text, Vector, and Video
- **Bidirectional Dijkstra** route solver over compact integer node IDs finds direct or multi-hop conversion routes instantly
- Lossless stream-copy passthrough (`-c copy`) when containers/codecs already match
- **Hardware-accelerated transcoding** with auto-detection for **NVENC** (NVIDIA), **QSV** (Intel), **AMF** (AMD), **VAAPI** (Linux), and **VideoToolbox** (macOS), plus CPU software fallback
- Drag-and-drop batch queue, live format search, route visualization, quick file preview, and custom output destination rules

### Privacy, Sessions &amp; Security
- **Private / Incognito Mode** with mode-based ephemeral caching — keeps session state in RAM and disables history, logs, and disk persistence
- Optional local **DPAPI-encrypted Domain Account Sessions** backed by Windows Credential Manager
- Embedded **Mailpit local test inbox** for staging domains (`localhost`, `127.0.0.1`, `*.local`, `*.test`)
- Optional AMEBA Studio sign-in (PKCE loopback / 6-digit email code) with 7-day offline grace
- Zero telemetry, zero ads, redacted logs, and sanitized crash diagnostics

### Desktop UX &amp; Customization
- Frameless modern Windows UI built with **PySide6** and **PySideSix-Frameless-Window**
- **10 built-in theme presets** (`Dark`, `White`, `Grey`, `Light Grey`, `Orange`, `Yellow`, `Midnight Blue`, `Soft Rose`, `Purple`, `Natural Green`) + **Stealth Incognito** theme + custom colors
- **11 complete languages** with **Auto-Detect** and full **Arabic RTL** layout: English, Español, Français, Deutsch, हिन्दी, বাংলা, 中文, 日本語, Русский, Português, and العربية
- **`Ctrl+K` Command Palette**, customizable keyboard shortcuts, UI zoom, and font controls
- **System tray mode** (`--minimized`, close-to-tray, live idle/downloading/error tray icons) and download **Sleep Inhibitor**
- Download history, duplicate detection, media library browser, and **Deep Media Inspector** (FFprobe)

### Reliability, Performance &amp; Updates
- **21-category plain-English error dialogs** (`ErrorAlertDialog`) with suggested fixes, one-click recovery actions, and Copy Details
- **Batch Recovery Report** (`BatchRecoveryDialog`) for summarizing and retrying failed batch items
- Single-instance IPC (`QLocalServer`) plus multi-profile CLI flags (`--profile`, `--config-dir`, `--multi-instance`)
- Cross-process file locks and atomic config/history/auth persistence
- Fast lazy-loading startup (deferred `yt_dlp`, converter registry, and non-active tabs) with cached SVG icon/QSS theme rendering
- Inline in-app self-updater (`UpdateBanner`) with **SHA-256 + PE executable verification** and GitHub Releases fallback

---

## Supported Sources

YouTube (videos, playlists, channels, Shorts), TikTok, Instagram, X / Twitter, Facebook, Reddit, Twitch (live and VODs), Kick, Vimeo, Dailymotion, Rumble, Bilibili, NicoNico, SoundCloud, Bandcamp, Mixcloud, BBC / CNN / ESPN / arte, direct MP4/HLS/DASH links, image galleries/CDNs — and local files on disk for conversion-only workflows.

> **Note:** DRM-protected content (Netflix, Spotify, etc.) is not supported. Use AMEBA Studio / GGU_VDOD for media you own, are licensed to download, or are permitted to archive.

---

## Installation

1. Download `GGU_VDOD-setup-vX.Y.Z.exe` from [GitHub Releases](https://github.com/XerumGG/GGU_VDOD/releases/latest) (no admin rights required). A portable ZIP is also available.
2. To update later, click **Check for Updates** in the top-right corner of the app.

## Building from Source

```powershell
pip install -r requirements.txt pyinstaller
.\build_exe.ps1
```

Output lands in `dist\GGU_VDOD\`. Building the installer requires [Inno Setup 6](https://jrsoftware.org/isdl.php).

---

## Documentation

- [Project Principles (USP)](docs/USP.md)
- [FAQ](docs/FAQ.md)
- [Installation Guide](docs/Installation.md)
- [Architecture](docs/Architecture.md)
- [Roadmap](docs/Roadmap.md)
- [Changelog](CHANGELOG.md)

## Tech Stack

| Component | Technology |
|---|---|
| Language | Python 3.10+ |
| UI Framework | PySide6 (Qt) &amp; PySideSix-Frameless-Window |
| Download Engine | yt-dlp, curl_cffi, httpx, gallery-dl, BeautifulSoup4 |
| Media &amp; Image Processing | FFmpeg / FFprobe (bundled), QuickJS (`qjs.exe`), Pillow |
| Packaging | PyInstaller &amp; Inno Setup 6 |
| Web / Cloud Companion | [amebastudio.com](https://amebastudio.com) &bull; [ameba-studio-web.pages.dev](https://ameba-studio-web.pages.dev) |

## License

[MIT](LICENSE)
