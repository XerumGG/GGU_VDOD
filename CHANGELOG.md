# Changelog

See [Releases](../../releases) for the full, per-version notes — every release is auto-generated from commits.

Highlights:

- **[v0.3.0 #102]** — Complete 34-icon vector pack, theme-aware visual system & Step 2 tray/sleep guard:
  - **Complete 34-Icon SVG Pack & Cached Theme Rendering (`ui/qt/icons.py`):** Expanded `assets/branding/svg/icons/` from 17 to 34 monochrome `currentColor` vectors (`copy`, `cut`, `exit`, `external_link`, `font`, `globe`, `help`, `image`, `keyboard`, `redo`, `restart`, `select_all`, `trash`, `undo`, `zoom_in`, `zoom_out`, `zoom_reset` added), paired with bounded `lru_cache` SVG template reading and high-DPI pixmap rendering for zero-stale-color theme switching.
  - **Theme-Aware Visual System & Window Integration:** Wired themed SVG icons, `app_logo`, `media_placeholder`, and Windows light/dark taskbar-aware `QSystemTrayIcon` states across `QtMainWindow` (menus, queue, logs, and icon+text `Help` button), dialogs, `UpdateBanner`, `AccountSessionWidget`, `MailpitTestInboxWidget`, and `QtApplication`.
  - **Step 2 Tray Mode, Sleep Guard & Packaging:** Included `--minimized` startup, close-to-tray interception, tray controls/notifications (`idle`/`downloading`/`error`), `SleepInhibitor` (`SetThreadExecutionState`) during active downloads, 11-locale parity (including clean `home.help_btn` labels), and PyInstaller/Inno Setup bundling of `assets/branding/`.

- **v0.2.45 #101** — Themed SVG visual asset pack, system tray mode & sleep guard:
  - **Visual Asset Pack & Theme-Aware Icons (`ui/qt/icons.py`):** Migrated the 36 branding assets (SVG app logo, media placeholder, tray status SVGs, 17 vector action/tab icons, raster/ICO/web icons) into `assets/branding/`, removed `GGU_VDOD_visual_asset_pack/`, and added `QSvgRenderer`-based dynamic token/color rendering with high-DPI pixmaps and Windows light/dark taskbar detection.
  - **Main Window, Dialogs, Panels & Packaging:** Integrated themed SVG icons, `app_logo`, `media_placeholder`, and `QSystemTrayIcon` across `QtMainWindow`, dialogs, `UpdateBanner`, `AccountSessionWidget`, `MailpitTestInboxWidget`, and `QtApplication`; updated `GGU_VDOD.spec` and `installer/GGU_VDOD.iss` to bundle `assets/branding` and `icon.ico`.
  - **System Tray Mode & Sleep Guard (`services/power.py`):** Added `--minimized` startup support, close-to-tray interception, tray context menu/notifications (`idle`/`downloading`/`error`), `SleepInhibitor` (`SetThreadExecutionState`) during active downloads, persisted tray/sleep preferences, and 11-locale translation parity.

- **v0.2.43 #099** — Step 1 multi-instance safety, profile isolation & teardown hardening:
  - **Profiles, Cross-Process Locks & Isolated Storage:** Added `--profile`, `--config-dir`, and `--multi-instance` CLI options with dynamic `config/paths.py` resolution, `CrossProcessFileLock` (`storage/filelock.py`) protecting `config.json`/`history.json`/`auth_sessions.json`, unique `NamedTemporaryFile` writes in `auth/store.py`, profile-scoped Credential Manager targets (`auth/credman.py`), and PID-scoped temporary cookie cleanup (`purge_process_temporary_cookie_files`).
  - **Single-Instance IPC & Window Forwarding:** Added `SingleInstanceGuard` (`ipc/single_instance.py`) backed by `QLocalServer`/`QLocalSocket` per active config directory to forward CLI URLs and focus requests to the active window, plus PID-scoped update installer filenames.
  - **Engine, FFmpeg & Mailpit Isolation:** Added process/job-unique conversion filenames (`.ggu-conv.`), per-job download staging directories (`.ggu_work_*`) with scoped sidecar cleanup, cross-platform FFmpeg/FFprobe PID tracking (`register_ffmpeg_pid`/`kill_own_ffmpeg_children`), and isolated ephemeral `EmbeddedMailpitServer` instances for non-default profiles.
  - **UI Signal & Thread Teardown:** Disconnected `i18n.language_changed` cleanly in `MailpitTestInboxWidget` and `AccountSessionWidget` `shutdown()`/`closeEvent()`, added `shiboken6.isValid` guards and child `QThread` detachment, and added `ggu_vdod.storage` and `ggu_vdod.ipc` modules to `GGU_VDOD.spec`.

- **v0.2.42 #098** — Phase E1 & E2 error handling mastery, UI polish & performance:
  - **Error Handling Mastery (E1):** Added structured error classification, `BatchRecoveryDialog` with grouped recovery/retry/export actions, worker error signals on `DownloadJob`, atomic persistence backups, audio alert preference toggle, installer SHA-256/PE verification details, DPAPI/Credential Manager rollback & logging, and two-label SLD auth domain guard (`_TWO_LABEL_SLDS`).
  - **UI Polish, Localization & Performance (E2):** Completed `_retranslate_ui()` coverage across main window, menus, queue, `MailpitInboxWidget`, and `AccountPanel`; updated `PopupWindowPolicy` for compact dialogs; polished `KeyBindingsDialog`, `LinkHistoryDialog`, `LibraryDialog`, and `DeepMediaInspectorDialog` with theme tokens; batched `history.json` writes and moved blocking update/restart/uninstall work off the UI thread.

- **v0.2.41 #097** — Milestone 1–4 stabilization & hardening:
  - **Architecture & Config (M1):** Decoupled headless imports (`ggu_vdod`, `download.engine`, `services.*`) from `PySide6`; preserved all settings across saves without baking auto-detected `ffmpeg_path` into `config.json`; added `RLock`-guarded atomic config/history writes; sanitized proxy/token crash logs; fixed Arabic (`ar`) RTL startup layout direction; isolated tests from live `%LOCALAPPDATA%\GGU_VDOD`.
  - **Engine, Conversion, Probe & Preview (M2):** Fixed audio passthrough (`_is_passthrough`) and bitrate extraction; scoped trim args per post-processor; cleaned replaced sources and sidecars safely; integrated `DownloadJob` per-item callbacks across `DownloadEngine` and `QtMainWindow`; wired custom `ffmpeg_path` into `ffprobe` and ignored attached-pic cover streams; added HTTP 429 retry matching and hardened preview URL/cookie/proxy handling.
  - **UI, Updater, Auth & Locales (M3):** Hardened `UpdateBanner` and `services/updates.py` with SHA-256 + PE verification and HTTPS redirect checks; wired `ErrorAlertDialog` recommendations, sanitized logs, Copy Details, and recovery actions; added HTTP (`POST /api/v1/send`) and local SMTP ingest to `EmbeddedMailpitServer`; fixed DPAPI/Credential Manager error logging and domain extraction; aligned all 10 light/dark themes and brought all 11 locales to 100% key/placeholder parity.
  - **Build, CI & Docs (M4):** Replaced hardcoded paths in `build_exe.ps1` with `$PSScriptRoot` and added `GGU_NO_PAUSE` support; updated `GGU_VDOD.spec`, `installer/GGU_VDOD.iss`, `pyproject.toml`, and `.github/workflows/release.yml` with branch CI pytest runs and tag-version checks; reconciled documentation and roadmap.

- **v0.2.40 #096** — Overhauled the in-app updater with an embedded inline `UpdateBanner` for update availability, download progress, speed, and install/dismiss controls.

- **v0.2.29 #085** — YouTube 403 auto-recovery via alternate player clients + dedicated blocked-download message

- **v0.2.27 #083** — correctly detect completed post-processed files and simplify failure alerts

- **v0.2.26 #082** — prevent unrelated Poppler ICU DLLs from contaminating the Qt package

- **v0.2.25 #081** — use the native Windows DLL loader for frozen Qt startup

- **v0.2.24 #080** — include the bundled root and Shiboken directory in frozen Qt DLL resolution

- **v0.2.23 #079** — add opt-in frozen Qt startup diagnostics for native DLL loading

- **v0.2.22 #078** — preload matching bundled Qt and Shiboken DLLs before PySide6 import

- **v0.2.21 #077** — deterministic bundled-Qt DLL loading for reliable EXE startup

- **v0.2.20 #076** — playlist-mode fix, safer playlist URL expansion, duplicate queue cleanup, and worker recovery

- **v0.2.12** — platform bot-check classification + automatic alternate-player retries; previews hardened
- **v0.2.11** — 18+ gate removed for unrestricted downloads
- **v0.2.10** — first installer release (Inno Setup), duplicate detection, engine/UI separation, central settings
