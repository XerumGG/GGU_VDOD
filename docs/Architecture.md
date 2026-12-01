# Architecture

src-layout package `src/ggu_vdod` (v0.3.0). Entry: root `app.py` -> `ui/qt/application.py` -> `QtMainWindow`.

| Package / Module | Responsibility |
| --- | --- |
| core | constants, formatting, version (single source of truth) |
| config | paths (`--profile`/`--config-dir`), `RLock`-guarded atomic settings/history store, central SettingsManager |
| storage | `CrossProcessFileLock` (`storage/filelock.py`) coordinating advisory OS locks across processes |
| ipc | `SingleInstanceGuard` (`ipc/single_instance.py`) backed by `QLocalServer`/`QLocalSocket` for CLI URL/focus forwarding |
| auth | DPAPI credential store, Windows Credential Manager, Mailpit HTTP/SMTP client & embedded server |
| download | Qt-free DownloadEngine + structured DownloadJob model (`JobStatus`, per-item callbacks, tracked FFmpeg PIDs) |
| conversion | FFmpeg argument builders, custom post-processors, passthrough & sidecar cleanup |
| preview | metadata/thumbnail retrieval with bot-check fallbacks and proxy forwarding |
| services | 21-category error classifier, FFprobe inspector, network helpers, i18n (lazy Qt signal bridge + RTL), audio, `SleepInhibitor` (`services/power.py`), SHA-256/PE updater |
| ui | PySide6 window, tray mode, dialogs, inline `UpdateBanner`, themes, smooth tooltips, widgets, themed SVG renderer & 34-icon pack (`ui/qt/icons.py`) |

Dependencies point inward: UI -> services/engine; `core`, `config`, `storage`, `download`, and `services` never import `PySide6` at module import time (`__init__.py` exposes `main` lazily and `i18n` bridges Qt signals lazily; `ipc` falls back gracefully when `PySide6` is absent).

Versioning: `core/version.py` is the single source of truth. Every dev build bumps
PATCH and BUILD together (e.g. `v0.2.41 #097`); feature milestones reset PATCH/BUILD (e.g. `v0.3.0 #000`). Keep `pyproject.toml` in sync (`0.3.0.dev0`).
