# Architecture

src-layout package `src/ggu_vdod`. Entry: root `app.py` -> `ui/qt/application.py` -> `QtMainWindow`.

| Package | Responsibility |
| --- | --- |
| core | constants, formatting, version (single source of truth) |
| config | paths, `RLock`-guarded atomic settings/history store, central SettingsManager |
| auth | DPAPI credential store, Windows Credential Manager, Mailpit HTTP/SMTP client & embedded server |
| download | Qt-free DownloadEngine + structured DownloadJob model (`JobStatus`, per-item callbacks) |
| conversion | FFmpeg argument builders, custom post-processors, passthrough & sidecar cleanup |
| preview | metadata/thumbnail retrieval with bot-check fallbacks and proxy forwarding |
| services | 21-category error classifier, FFprobe inspector, network helpers, i18n (lazy Qt signal bridge + RTL), audio, SHA-256/PE updater |
| ui | PySide6 window, dialogs, inline `UpdateBanner`, themes, smooth tooltips, widgets |

Dependencies point inward: UI -> services/engine; `core`, `config`, `download`, and `services` never import `PySide6` at module import time (`__init__.py` exposes `main` lazily and `i18n` bridges Qt signals lazily).

Versioning: `core/version.py` is the single source of truth. Every dev build bumps
PATCH and BUILD together (e.g. `v0.2.41 #097`). Keep `pyproject.toml` in sync (`0.2.41.dev97`).
