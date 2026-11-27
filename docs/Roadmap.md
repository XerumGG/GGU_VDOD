# Roadmap

The living backlog is [upcomingFeatures.txt](../upcomingFeatures.txt) — sorted top-to-bottom in implementation order.

## Shipped (`#Done`)
- **Architecture & Config:** Engine/UI separation with headless non-Qt imports, integrated `DownloadJob` model, `SettingsManager` with `RLock`-guarded atomic config/history persistence, and sanitized crash reports.
- **Downloads & Conversion:** Exact quality/format selection with 403/429 auto-retries, disk-space pre-flight & custom-path-aware FFprobe integrity checks, 11 video + 10 audio formats, scoped trim args, and working audio passthrough (`_is_passthrough`).
- **UI, Errors & Updates:** `ErrorAlertDialog` with 21 error categories, recovery action buttons, and Copy Details; 10 light/dark themes + custom colors; 11 complete locales with Arabic RTL support; inline `UpdateBanner` with SHA-256 + PE verification; link history, media library browser, and FFprobe inspector.
- **Optional Local Auth & Testing:** Optional DPAPI / Windows Credential Manager domain sessions, built-in Mailpit local test inbox (HTTP `POST /api/v1/send` + local SMTP listener), and an isolated offline test suite.

## In Progress (`#WIP`)
- **Live Integration Matrix:** Live YouTube integration cases, cookie content validation, and network failure scenarios.

## Planned (`PLANNED`)
- **Queue & Reliability:** Pause/resume partials, duplicate upgrade policy (`skip`/`overwrite`/`rename`/`better-only`), broken-link pre-check, speed limit, and post-queue actions (`sleep`/`shutdown`/`open folder`).
- **Formats & Processing:** Smart & creator presets, live quality/download-plan previews, filename organizer, loudness normalization, chapter splitting, and sponsor skipping.
- **Extras & Privacy:** Log filters, clipboard watcher, per-site rules, portable mode, and a privacy cleanup center.
