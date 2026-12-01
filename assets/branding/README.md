# Branding Assets

Visual branding, vector icons, system tray states, and web icons for **GGU_VDOD**.

## Core Branding & Installer Files

| File | Used for | Specs |
|---|---|---|
| `icon.ico` | App exe + Inno Setup installer icon | 256/128/64/48/32/16 px multi-size ICO |
| `logo.png` | README header + About dialog fallback | 512x512 PNG, transparent |
| `app_icon_256.png` | Window / package icon fallback | 256x256 PNG, transparent |
| `app_icon_512.png` | High-DPI app icon | 512x512 PNG, transparent |
| `app_icon_1024.png` | Master app icon | 1024x1024 PNG, transparent |
| `banner.png` | GitHub social preview (Settings > Social preview) | 1280x640 PNG |

## System Tray Fallback PNGs

| File | Used for |
|---|---|
| `tray_idle_dark.png` | Idle tray fallback on dark taskbars |
| `tray_idle_light.png` | Idle tray fallback on light taskbars |
| `tray_downloading.png` | Active download queue tray fallback |
| `tray_error.png` | Error / attention needed tray fallback |

## Theme-Aware SVGs (`svg/` & `svg/icons/`)

Rendered dynamically at runtime via `ggu_vdod.ui.qt.icons` with palette tokens from `ggu_vdod.ui.qt.theme`:

- `svg/app_logo.svg` — Theme-aware window/logo vector (`{{PANEL_BG}}`, `{{ACCENT}}`, `{{TEXT}}`).
- `svg/media_placeholder.svg` — 16:9 preview card placeholder (`{{MEDIA_BG}}`, `{{BORDER}}`, `{{MUTED_TEXT}}`, `{{ACCENT}}`).
- `svg/tray_idle.svg`, `svg/tray_downloading.svg`, `svg/tray_error.svg` — High-contrast tray vectors (`{{FG}}`, `{{ACCENT}}`, `{{SUCCESS}}`, `{{WARNING}}`).
- `svg/icons/*.svg` — 34 UI action & navigation icons (`account`, `alert`, `audio`, `cancel`, `check`, `copy`, `cut`, `download`, `exit`, `external_link`, `folder`, `font`, `globe`, `help`, `history`, `image`, `keyboard`, `library`, `mail`, `paste`, `pause`, `preview`, `redo`, `restart`, `select_all`, `settings`, `theme`, `trash`, `undo`, `update`, `video`, `zoom_in`, `zoom_out`, `zoom_reset`) using `currentColor`.

## Web Icons (`web/`)

- `web/favicon.ico`, `web/apple-touch-icon.png`, `web/icon-192.png`, `web/icon-512.png`

## Packaging Integration

1. `GGU_VDOD.spec`: bundles `assets/branding` (including `svg/`, `svg/icons/`, `web/`) into `datas` and sets `icon=assets/branding/icon.ico` on the executable.
2. `installer/GGU_VDOD.iss`: sets `SetupIconFile=..\assets\branding\icon.ico` and `UninstallDisplayIcon={app}\GGU_VDOD.exe`.
