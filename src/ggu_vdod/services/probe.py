"""FFprobe multimedia stream analyzer service module."""

import json
import os
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional

from ..auth.sanitizer import sanitize_log_text
from ..config.paths import get_default_ffprobe_path

MediaProbeResult = Dict[str, Any]


def get_ffprobe_binary_path(custom_ffmpeg_path: str = "") -> Optional[str]:
    """Return verified ffprobe binary path, checking beside custom_ffmpeg_path first."""
    ffprobe_name = "ffprobe.exe" if sys.platform == "win32" else "ffprobe"
    if custom_ffmpeg_path:
        if os.path.isdir(custom_ffmpeg_path):
            candidate = os.path.join(custom_ffmpeg_path, ffprobe_name)
            if os.path.exists(candidate):
                return candidate
        else:
            if (
                os.path.basename(custom_ffmpeg_path).lower().startswith("ffprobe")
                and os.path.exists(custom_ffmpeg_path)
            ):
                return custom_ffmpeg_path
            candidate = os.path.join(os.path.dirname(custom_ffmpeg_path), ffprobe_name)
            if os.path.exists(candidate):
                return candidate

    exe = get_default_ffprobe_path()
    if exe and os.path.exists(exe):
        return exe
    return None


def parse_time_str_to_seconds(time_str: str) -> Optional[float]:
    """Parse time string like '10s', '180s', '90', '1:30', '01:30', '1m30s', or '00:01:30' into float seconds."""
    if not time_str or not isinstance(time_str, str):
        return None
    s = time_str.strip().lower()
    if not s or s.startswith("-") or "-" in s:
        return None

    try:
        # 1. Handle h/m/s pattern like '1h20m15s', '1m30s', '10s', '180s', '2.5m'
        if re.search(r"[hms]", s) and ":" not in s:
            h_match = re.search(r"(\d+(?:\.\d+)?)\s*h", s)
            m_match = re.search(r"(\d+(?:\.\d+)?)\s*m", s)
            s_match = re.search(r"(\d+(?:\.\d+)?)\s*s", s)
            if h_match or m_match or s_match:
                hrs = float(h_match.group(1)) if h_match else 0.0
                mins = float(m_match.group(1)) if m_match else 0.0
                secs = float(s_match.group(1)) if s_match else 0.0
                if hrs < 0 or mins < 0 or secs < 0:
                    return None
                return hrs * 3600.0 + mins * 60.0 + secs

        # 2. Clean off trailing 's', 'sec', 'secs', 'second', 'seconds'
        clean_s = re.sub(r"\s*(?:sec|secs|seconds|second|s)$", "", s).strip()

        # 3. Handle colon notation HH:MM:SS, MM:SS, or simple integer/float
        parts = clean_s.split(":")
        if len(parts) == 1:
            val = float(parts[0])
            return val if val >= 0 else None
        elif len(parts) == 2:
            mins, secs = float(parts[0]), float(parts[1])
            if mins < 0 or secs < 0:
                return None
            return mins * 60.0 + secs
        elif len(parts) == 3:
            hrs, mins, secs = float(parts[0]), float(parts[1]), float(parts[2])
            if hrs < 0 or mins < 0 or secs < 0:
                return None
            return hrs * 3600.0 + mins * 60.0 + secs
    except Exception:
        pass

    return None


def parse_fraction_fps(fps_str: str) -> str:
    """Convert fraction string like '60/1' or '30000/1001' into clean FPS display."""
    if not fps_str or fps_str == "0/0":
        return "—"
    try:
        if "/" in fps_str:
            num, den = fps_str.split("/")
            if float(den) > 0:
                val = float(num) / float(den)
                return f"{val:.2f}".rstrip("0").rstrip(".")
        val = float(fps_str)
        return f"{val:.2f}".rstrip("0").rstrip(".")
    except Exception:
        return str(fps_str)


def format_duration_seconds(sec_val: Any) -> str:
    """Format duration in seconds to HH:MM:SS or MM:SS."""
    if sec_val is None:
        return "—"
    try:
        secs = int(round(float(sec_val)))
        if secs <= 0:
            return "—"
        mins = secs // 60
        rem_secs = secs % 60
        if mins < 60:
            return f"{mins:02d}:{rem_secs:02d}"
        hours = mins // 60
        rem_mins = mins % 60
        return f"{hours:02d}:{rem_mins:02d}:{rem_secs:02d}"
    except Exception:
        return str(sec_val)


def probe_media_file(
    target: str,
    ffprobe_path: str = "",
    timeout: int = 10,
) -> MediaProbeResult:
    """Inspect media file or stream URL using ffprobe and return structured JSON dictionary."""
    if not target or not isinstance(target, str):
        return {"success": False, "error": "Invalid target path or URL"}

    if isinstance(ffprobe_path, int):
        timeout = ffprobe_path
        ffprobe_path = ""

    if ffprobe_path and os.path.isfile(ffprobe_path) and not os.path.basename(ffprobe_path).lower().startswith("ffmpeg"):
        ffprobe_exe = ffprobe_path
    else:
        ffprobe_exe = get_ffprobe_binary_path(ffprobe_path)
    if not ffprobe_exe:
        return {"success": False, "error": "ffprobe.exe binary not found"}

    cmd = [
        ffprobe_exe,
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        target,
    ]

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        if res.returncode != 0:
            err_msg = res.stderr.strip() or f"ffprobe exited with code {res.returncode}"
            return {"success": False, "error": sanitize_log_text(err_msg)}

        raw_data = json.loads(res.stdout)
        format_obj = raw_data.get("format", {})
        streams_list = raw_data.get("streams", [])
        chapters_list = raw_data.get("chapters", [])

        video_streams: List[Dict[str, Any]] = []
        audio_streams: List[Dict[str, Any]] = []
        subtitle_streams: List[Dict[str, Any]] = []

        for st in streams_list:
            codec_type = st.get("codec_type")
            if codec_type == "video":
                # Ignore embedded cover-art / thumbnail streams (attached_pic == 1)
                disposition = st.get("disposition") or {}
                is_attached_pic = isinstance(disposition, dict) and bool(disposition.get("attached_pic"))
                if is_attached_pic:
                    continue
                raw_fps = st.get("r_frame_rate")
                if not raw_fps or raw_fps == "0/0":
                    raw_fps = st.get("avg_frame_rate")
                video_streams.append({
                    "index": st.get("index"),
                    "codec_name": st.get("codec_name", "?").upper(),
                    "codec_long_name": st.get("codec_long_name", ""),
                    "profile": st.get("profile", "—"),
                    "width": st.get("width", 0),
                    "height": st.get("height", 0),
                    "resolution": f"{st.get('width', 0)}x{st.get('height', 0)}" if st.get("width") else "—",
                    "fps": parse_fraction_fps(raw_fps),
                    "pix_fmt": st.get("pix_fmt", "—"),
                    "bit_rate": st.get("bit_rate"),
                    "aspect_ratio": st.get("display_aspect_ratio") or st.get("sample_aspect_ratio") or "—",
                    "attached_pic": False,
                })
            elif codec_type == "audio":
                audio_streams.append({
                    "index": st.get("index"),
                    "codec_name": st.get("codec_name", "?").upper(),
                    "codec_long_name": st.get("codec_long_name", ""),
                    "sample_rate": f"{st.get('sample_rate', '—')} Hz" if st.get("sample_rate") else "—",
                    "channels": st.get("channels", 0),
                    "channel_layout": st.get("channel_layout") or (
                        "Stereo" if st.get("channels") == 2 else ("Mono" if st.get("channels") == 1 else f"{st.get('channels', 0)}ch")
                    ),
                    "bit_rate": st.get("bit_rate"),
                    "language": st.get("tags", {}).get("language", "—") if isinstance(st.get("tags"), dict) else "—",
                })
            elif codec_type == "subtitle":
                subtitle_streams.append({
                    "index": st.get("index"),
                    "codec_name": st.get("codec_name", "?").upper(),
                    "language": st.get("tags", {}).get("language", "—") if isinstance(st.get("tags"), dict) else "—",
                })

        duration = format_obj.get("duration")
        size = format_obj.get("size")
        format_name = format_obj.get("format_long_name") or format_obj.get("format_name") or "—"
        tags = format_obj.get("tags", {}) if isinstance(format_obj.get("tags"), dict) else {}

        # Stream Health Check
        try:
            duration_value = float(duration) if duration is not None else None
        except (TypeError, ValueError):
            duration_value = None
        is_healthy = bool(
            (video_streams or audio_streams)
            and (duration_value is None or duration_value > 0)
        )

        return {
            "success": True,
            "filename": os.path.basename(target),
            "filepath": target,
            "format_name": format_name,
            "duration": duration,
            "duration_formatted": format_duration_seconds(duration),
            "size": size,
            "overall_bitrate": format_obj.get("bit_rate"),
            "video_streams": video_streams,
            "audio_streams": audio_streams,
            "subtitle_streams": subtitle_streams,
            "chapters_count": len(chapters_list),
            "tags": tags,
            "is_healthy": is_healthy,
            "raw_json": raw_data,
        }
    except Exception as err:
        return {"success": False, "error": sanitize_log_text(str(err))}
