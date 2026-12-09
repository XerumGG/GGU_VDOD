"""Cross-platform GPU/CPU compute device detection and FFmpeg capability matching.

Pure-Python module (zero PySide6 imports) supporting Windows, macOS, and Linux
with injectable runners for deterministic offline unit tests.
"""

from __future__ import annotations

from dataclasses import dataclass
import glob
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import threading
from typing import Any, Callable, Sequence

from ..config.paths import get_default_ffmpeg_path

_VENDOR_VALUES = ("auto", "nvidia", "intel", "amd", "apple", "cpu")
_BACKEND_VALUES = ("auto", "nvenc", "qsv", "amf", "vaapi", "videotoolbox", "cpu")

# Auto priority ranking: lower is better.
_BACKEND_PRIORITY: dict[str, int] = {
    "nvenc": 0,
    "videotoolbox": 1,
    "amf": 2,
    "qsv": 3,
    "vaapi": 4,
    "cpu": 5,
}

_BACKEND_SHORT_TAG: dict[str, str] = {
    "nvenc": "NVENC",
    "videotoolbox": "VideoToolbox",
    "amf": "AMF",
    "qsv": "QSV",
    "vaapi": "VAAPI",
    "cpu": "CPU",
}

_BACKEND_ENCODER_MAP: dict[str, dict[str, str]] = {
    "nvenc": {
        "h264": "h264_nvenc",
        "hevc": "hevc_nvenc",
        "av1": "av1_nvenc",
    },
    "qsv": {
        "h264": "h264_qsv",
        "hevc": "hevc_qsv",
        "av1": "av1_qsv",
    },
    "amf": {
        "h264": "h264_amf",
        "hevc": "hevc_amf",
        "av1": "av1_amf",
    },
    "vaapi": {
        "h264": "h264_vaapi",
        "hevc": "hevc_vaapi",
        "av1": "av1_vaapi",
        "vp9": "vp9_vaapi",
    },
    "videotoolbox": {
        "h264": "h264_videotoolbox",
        "hevc": "hevc_videotoolbox",
    },
}

_CPU_DEFAULT_ENCODERS: dict[str, str] = {
    "h264": "libx264",
    "hevc": "libx265",
    "av1": "libsvtav1",
    "vp9": "libvpx-vp9",
}

_VIRTUAL_GPU_KEYWORDS = (
    "microsoft basic display",
    "microsoft remote display",
    "citrix",
    "parsec",
    "vmware",
    "virtualbox",
    "vbox",
    "rdp",
    "luminon",
    "spacedesk",
)


@dataclass(frozen=True)
class ComputeDevice:
    """Normalized compute backend descriptor for FFmpeg video transcoding."""

    device_id: str
    gpu_index: int | None
    name: str
    vendor: str
    backend: str
    encoders: dict[str, str]
    hwaccel_args: tuple[str, ...]
    display_label: str
    short_tag: str
    encoder_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class _PhysicalGPU:
    name: str
    vendor: str
    nv_index: int | None = None
    render_node: str = ""
    preferred_backend: str = ""


CommandResult = tuple[int, str, str]
RunFn = Callable[[list[str]], CommandResult]
WhichFn = Callable[[str], str | None]

_CACHE_LOCK = threading.Lock()
_CACHED_DEVICES: tuple[ComputeDevice, ...] | None = None
_CACHED_FFMPEG_PATH: str = ""


def _default_run(cmd: list[str], *, timeout: int = 6) -> CommandResult:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
        )
        return int(res.returncode), res.stdout or "", res.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", str(exc)


def _exec_cmd(
    cmd: list[str],
    *,
    run_fn: RunFn | None,
    timeout: float = 6.0,
) -> CommandResult:
    if run_fn is not None:
        try:
            res = run_fn(cmd)
            if isinstance(res, tuple) and len(res) >= 3:
                return int(res[0]), str(res[1] or ""), str(res[2] or "")
            if isinstance(res, tuple) and len(res) == 2:
                return int(res[0]), str(res[1] or ""), ""
            return -1, "", "Invalid mock runner return value"
        except Exception as exc:
            return -1, "", str(exc)
    return _default_run(cmd, timeout=max(1, int(round(timeout))))


def verify_encoder_self_test(
    ffmpeg_exe: str,
    encoder: str,
    *,
    hwaccel_args: tuple[str, ...] = (),
    encoder_args: tuple[str, ...] = (),
    timeout: float = 3.0,
    run_fn: RunFn | None = None,
) -> bool:
    """Run a mandatory 1-frame null-sink FFmpeg self-test (3s timeout) for an encoder."""
    if not ffmpeg_exe or not encoder:
        return False
    cmd: list[str] = [
        ffmpeg_exe,
        "-hide_banner",
        "-loglevel",
        "error",
        *hwaccel_args,
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=64x64:d=0.04",
        "-frames:v",
        "1",
        "-c:v",
        encoder,
        *encoder_args,
        "-f",
        "null",
        "-",
    ]
    rc, _, _ = _exec_cmd(cmd, run_fn=run_fn, timeout=timeout)
    return rc == 0


def _resolve_ffmpeg_binary(ffmpeg_path: str, *, run_fn: RunFn | None) -> str:
    if ffmpeg_path:
        if run_fn is not None:
            return ffmpeg_path
        p = Path(ffmpeg_path)
        if p.is_file():
            return str(p)
        exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
        candidate = p / exe_name
        if candidate.is_file():
            return str(candidate)
    resolved = get_default_ffmpeg_path()
    if resolved and (run_fn is not None or Path(resolved).is_file()):
        return str(resolved)
    return "ffmpeg" if run_fn is not None else ""


def _parse_ffmpeg_encoders(stdout: str) -> set[str]:
    """Parse encoder names from `ffmpeg -hide_banner -encoders` output."""
    encoders: set[str] = set()
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("-") or stripped.startswith("Encoders:"):
            continue
        # Format: " V....D h264_nvenc           NVIDIA NVENC ..."
        match = re.match(r"^[VASFXBD\.]{6}\s+([^\s]+)\s+", stripped)
        if match:
            encoders.add(match.group(1).strip().lower())
    return encoders


def _parse_ffmpeg_hwaccels(stdout: str) -> set[str]:
    """Parse hwaccel method names from `ffmpeg -hide_banner -hwaccels` output."""
    hwaccels: set[str] = set()
    in_body = False
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith("hardware acceleration methods"):
            in_body = True
            continue
        if in_body or " " not in stripped:
            token = stripped.split()[0].lower()
            if token and not token.endswith(":"):
                hwaccels.add(token)
    return hwaccels


def _probe_ffmpeg_capabilities(
    ffmpeg_exe: str,
    *,
    run_fn: RunFn | None,
) -> tuple[set[str], set[str]]:
    if not ffmpeg_exe:
        return set(), set()
    rc_enc, out_enc, _ = _exec_cmd([ffmpeg_exe, "-hide_banner", "-encoders"], run_fn=run_fn)
    rc_hw, out_hw, _ = _exec_cmd([ffmpeg_exe, "-hide_banner", "-hwaccels"], run_fn=run_fn)
    encoders = _parse_ffmpeg_encoders(out_enc) if rc_enc == 0 else set()
    hwaccels = _parse_ffmpeg_hwaccels(out_hw) if rc_hw == 0 else set()
    return encoders, hwaccels


def _classify_vendor(name: str, compat: str = "") -> str:
    combined = f"{name} {compat}".lower()
    if any(tok in combined for tok in _VIRTUAL_GPU_KEYWORDS):
        return ""
    if "nvidia" in combined or "geforce" in combined or "quadro" in combined or "rtx" in combined or "tesla" in combined:
        return "nvidia"
    if "intel" in combined or "uhd graphics" in combined or "iris" in combined or "arc " in combined:
        return "intel"
    if "amd" in combined or "advanced micro devices" in combined or "radeon" in combined or "ati" in combined:
        return "amd"
    if "apple" in combined:
        return "apple"
    return ""


def _parse_nvidia_smi(stdout: str) -> list[_PhysicalGPU]:
    gpus: list[_PhysicalGPU] = []
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line or "," not in line:
            continue
        idx_part, name_part = line.split(",", 1)
        try:
            nv_idx = int(idx_part.strip())
        except ValueError:
            continue
        name = name_part.strip() or f"NVIDIA GPU {nv_idx}"
        gpus.append(_PhysicalGPU(name=name, vendor="nvidia", nv_index=nv_idx))
    return gpus


def _parse_win32_video_controllers(stdout: str) -> list[_PhysicalGPU]:
    text = (stdout or "").strip()
    if not text:
        return []
    items: list[dict[str, Any]] = []
    if text.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                items = [parsed]
            elif isinstance(parsed, list):
                items = [x for x in parsed if isinstance(x, dict)]
        except json.JSONDecodeError:
            items = []

    gpus: list[_PhysicalGPU] = []
    if items:
        for obj in items:
            name = str(obj.get("Name") or "").strip()
            compat = str(obj.get("AdapterCompatibility") or "").strip()
            vendor = _classify_vendor(name, compat)
            if vendor and name:
                gpus.append(_PhysicalGPU(name=name, vendor=vendor))
        return gpus

    # Fallback line parser (Key: Value or CSV)
    current: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            if current.get("Name"):
                vendor = _classify_vendor(current.get("Name", ""), current.get("AdapterCompatibility", ""))
                if vendor:
                    gpus.append(_PhysicalGPU(name=current["Name"], vendor=vendor))
            current = {}
            continue
        if ":" in stripped:
            k, v = stripped.split(":", 1)
            current[k.strip()] = v.strip()
    if current.get("Name"):
        vendor = _classify_vendor(current.get("Name", ""), current.get("AdapterCompatibility", ""))
        if vendor:
            gpus.append(_PhysicalGPU(name=current["Name"], vendor=vendor))
    return gpus


def _parse_macos_system_profiler(stdout: str, *, machine_arch: str = "") -> list[_PhysicalGPU]:
    text = (stdout or "").strip()
    gpus: list[_PhysicalGPU] = []
    if text.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
            entries = parsed.get("SPDisplaysDataType", []) if isinstance(parsed, dict) else []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("sppci_model") or entry.get("_name") or "").strip()
                vendor_raw = str(entry.get("spdisplays_vendor") or "").strip()
                vendor = _classify_vendor(name, vendor_raw)
                if not vendor and ("apple" in machine_arch.lower() or machine_arch.lower() == "arm64"):
                    vendor = "apple"
                if name and vendor:
                    gpus.append(_PhysicalGPU(name=name, vendor=vendor))
            if gpus:
                return gpus
        except json.JSONDecodeError:
            pass

    if text:
        blocks: list[dict[str, str]] = []
        cur: dict[str, str] = {}
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.lower().startswith("graphics/displays"):
                continue
            if ":" in line:
                k, v = line.split(":", 1)
                key_l = k.strip().lower()
                val = v.strip()
                if key_l in {"chipset model", "vendor", "type", "metal support", "metal family"}:
                    if key_l == "chipset model" and "chipset model" in cur:
                        blocks.append(cur)
                        cur = {}
                    cur[key_l] = val
        if cur:
            blocks.append(cur)

        for blk in blocks:
            name = blk.get("chipset model", "").strip()
            vendor_raw = blk.get("vendor", "").strip()
            vendor = _classify_vendor(name, vendor_raw)
            if not vendor and machine_arch.lower() == "arm64":
                vendor = "apple"
            if name and vendor:
                gpus.append(_PhysicalGPU(name=name, vendor=vendor))

    if not gpus and machine_arch.lower() in {"arm64", "aarch64"}:
        gpus.append(_PhysicalGPU(name="Apple Silicon GPU", vendor="apple"))
    return gpus


def _parse_linux_lspci(stdout: str) -> list[_PhysicalGPU]:
    gpus: list[_PhysicalGPU] = []
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if not any(tok in low for tok in ("vga compatible controller", "3d controller", "display controller")):
            continue
        # Example: "00:02.0 VGA compatible controller: Intel Corporation AlderLake-S GT1"
        desc = line.split(":", 2)[-1].strip() if line.count(":") >= 2 else line
        # Strip trailing "[AMD/ATI] ... (rev xx)" cleanly while preserving readable model.
        desc_clean = re.sub(r"\s*\(rev [^)]+\)\s*$", "", desc).strip()
        vendor = _classify_vendor(desc_clean)
        if vendor:
            gpus.append(_PhysicalGPU(name=desc_clean, vendor=vendor))
    return gpus


def _parse_linux_vainfo(stdout: str) -> tuple[str, str, bool]:
    """Return (vendor, driver_desc, has_encode_entrypoint) from vainfo output."""
    text = stdout or ""
    low = text.lower()
    vendor = ""
    driver = ""
    for line in text.splitlines():
        s = line.strip()
        if "driver version:" in s.lower():
            driver = s.split(":", 1)[-1].strip()
            vendor = _classify_vendor(driver)
            break
    if not vendor:
        if "intel" in low or "ihd" in low or "i965" in low:
            vendor = "intel"
        elif "radeon" in low or "amd" in low or "radeonsi" in low:
            vendor = "amd"
    has_enc = "vaentrypointencslice" in low or "vaentrypointencpicture" in low or not text.strip()
    return vendor, driver, has_enc


def _tool_available(name: str, *, run_fn: RunFn | None, which_fn: WhichFn | None) -> str:
    if which_fn is not None:
        return which_fn(name) or ""
    if run_fn is not None:
        return name
    return shutil.which(name) or ""


def _discover_nvidia_smi(*, run_fn: RunFn | None, which_fn: WhichFn | None) -> list[_PhysicalGPU]:
    exe = _tool_available("nvidia-smi", run_fn=run_fn, which_fn=which_fn)
    if not exe:
        return []
    rc, out, _ = _exec_cmd(
        [exe, "--query-gpu=index,name", "--format=csv,noheader"],
        run_fn=run_fn,
    )
    if rc != 0:
        return []
    return _parse_nvidia_smi(out)


def _discover_windows_gpus(*, run_fn: RunFn | None, which_fn: WhichFn | None) -> list[_PhysicalGPU]:
    nv_gpus = _discover_nvidia_smi(run_fn=run_fn, which_fn=which_fn)
    wmi_gpus: list[_PhysicalGPU] = []
    ps_exe = _tool_available("powershell", run_fn=run_fn, which_fn=which_fn)
    if ps_exe:
        rc, out, _ = _exec_cmd(
            [
                ps_exe,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Get-CimInstance Win32_VideoController | Select-Object Name,AdapterCompatibility | ConvertTo-Json",
            ],
            run_fn=run_fn,
        )
        if rc == 0:
            wmi_gpus = _parse_win32_video_controllers(out)

    combined: list[_PhysicalGPU] = list(nv_gpus)
    nv_seen = len(nv_gpus) > 0
    nv_ordinal = len(nv_gpus)
    for gpu in wmi_gpus:
        if gpu.vendor == "nvidia":
            if nv_seen:
                continue
            combined.append(_PhysicalGPU(name=gpu.name, vendor="nvidia", nv_index=nv_ordinal))
            nv_ordinal += 1
        else:
            combined.append(gpu)
    return combined


def _discover_macos_gpus(
    *,
    run_fn: RunFn | None,
    which_fn: WhichFn | None,
    machine_arch: str,
) -> list[_PhysicalGPU]:
    sp_exe = _tool_available("system_profiler", run_fn=run_fn, which_fn=which_fn)
    out = ""
    if sp_exe:
        rc, sp_out, _ = _exec_cmd([sp_exe, "SPDisplaysDataType"], run_fn=run_fn)
        if rc == 0:
            out = sp_out
    return _parse_macos_system_profiler(out, machine_arch=machine_arch)


def _discover_linux_gpus(
    *,
    run_fn: RunFn | None,
    which_fn: WhichFn | None,
    render_nodes: Sequence[str] | None,
) -> list[_PhysicalGPU]:
    nv_gpus = _discover_nvidia_smi(run_fn=run_fn, which_fn=which_fn)
    nodes = (
        sorted(str(n) for n in render_nodes if str(n).strip())
        if render_nodes is not None
        else sorted(glob.glob("/dev/dri/renderD*"))
    )

    lspci_gpus: list[_PhysicalGPU] = []
    lspci_exe = _tool_available("lspci", run_fn=run_fn, which_fn=which_fn)
    if lspci_exe:
        rc, out, _ = _exec_cmd([lspci_exe], run_fn=run_fn)
        if rc == 0:
            lspci_gpus = _parse_linux_lspci(out)

    non_nv_lspci = [g for g in lspci_gpus if g.vendor != "nvidia"]
    nv_from_lspci = [g for g in lspci_gpus if g.vendor == "nvidia"]

    combined: list[_PhysicalGPU] = list(nv_gpus)
    if not combined and nv_from_lspci:
        for idx, g in enumerate(nv_from_lspci):
            combined.append(_PhysicalGPU(name=g.name, vendor="nvidia", nv_index=idx))

    vainfo_exe = _tool_available("vainfo", run_fn=run_fn, which_fn=which_fn)
    for idx, node in enumerate(nodes):
        va_vendor = ""
        va_driver = ""
        if vainfo_exe:
            rc, out, err = _exec_cmd([vainfo_exe, "--display", "drm", "--device", node], run_fn=run_fn)
            if rc == 0 and (out or err):
                va_vendor, va_driver, _ = _parse_linux_vainfo(out or err)

        matched_lspci = non_nv_lspci[idx] if idx < len(non_nv_lspci) else None
        vendor = (matched_lspci.vendor if matched_lspci else "") or va_vendor
        name = (matched_lspci.name if matched_lspci else "") or va_driver
        if not vendor:
            continue
        if not name:
            name = f"{vendor.upper()} DRM ({Path(node).name})"
        combined.append(_PhysicalGPU(name=name, vendor=vendor, render_node=node))

    return combined


def _build_cpu_device(supported_encoders: set[str] | None = None) -> ComputeDevice:
    if supported_encoders:
        encoders = {
            codec: enc
            for codec, enc in _CPU_DEFAULT_ENCODERS.items()
            if enc in supported_encoders
        }
        if not encoders:
            encoders = dict(_CPU_DEFAULT_ENCODERS)
    else:
        encoders = dict(_CPU_DEFAULT_ENCODERS)
    return ComputeDevice(
        device_id="cpu",
        gpu_index=None,
        name="CPU · Software",
        vendor="cpu",
        backend="cpu",
        encoders=encoders,
        hwaccel_args=(),
        display_label="CPU · Software",
        short_tag="CPU",
        encoder_args=(),
    )


def _select_backend_for_gpu(
    gpu: _PhysicalGPU,
    *,
    system_name: str,
    supported_encoders: set[str],
    supported_hwaccels: set[str],
) -> tuple[str, dict[str, str], tuple[str, ...], tuple[str, ...]] | None:
    """Resolve (backend, encoders, hwaccel_args, encoder_args) or None if unsupported."""
    if system_name == "Darwin":
        candidates = ["videotoolbox"]
    elif gpu.vendor == "nvidia":
        candidates = ["nvenc"]
    elif gpu.vendor == "intel":
        if system_name == "Linux":
            candidates = ["qsv", "vaapi"] if gpu.render_node else ["qsv"]
        else:
            candidates = ["qsv"]
    elif gpu.vendor == "amd":
        if system_name == "Linux":
            candidates = ["vaapi"] if gpu.render_node else []
        else:
            candidates = ["amf"]
    else:
        candidates = []

    for backend in candidates:
        enc_map = _BACKEND_ENCODER_MAP.get(backend, {})
        matched_encoders = {
            codec: enc
            for codec, enc in enc_map.items()
            if enc in supported_encoders
        }
        if not matched_encoders:
            continue

        hwaccel_args: tuple[str, ...] = ()
        encoder_args: tuple[str, ...] = ()

        if backend == "nvenc":
            if supported_hwaccels and "cuda" not in supported_hwaccels:
                continue
            if "cuda" in supported_hwaccels or not supported_hwaccels:
                hwaccel_args = ("-hwaccel", "cuda")
        elif backend == "qsv":
            if supported_hwaccels and "qsv" not in supported_hwaccels:
                continue
            if gpu.render_node:
                hwaccel_args = ("-hwaccel", "qsv", "-qsv_device", gpu.render_node)
            else:
                hwaccel_args = ("-hwaccel", "qsv")
        elif backend == "amf":
            if "amf" in supported_hwaccels:
                hwaccel_args = ("-hwaccel", "amf")
            elif "d3d11va" in supported_hwaccels:
                hwaccel_args = ("-hwaccel", "d3d11va")
        elif backend == "vaapi":
            if "vaapi" not in supported_hwaccels:
                continue
            if gpu.render_node:
                hwaccel_args = ("-hwaccel", "vaapi", "-vaapi_device", gpu.render_node)
            else:
                hwaccel_args = ("-hwaccel", "vaapi")
        elif backend == "videotoolbox":
            if supported_hwaccels and "videotoolbox" not in supported_hwaccels:
                continue
            hwaccel_args = ("-hwaccel", "videotoolbox")

        return backend, matched_encoders, hwaccel_args, encoder_args
    return None


def detect_compute_devices(
    *,
    ffmpeg_path: str = "",
    force_refresh: bool = False,
    platform_system: str | None = None,
    machine_arch: str | None = None,
    run_fn: RunFn | None = None,
    which_fn: WhichFn | None = None,
    render_nodes: Sequence[str] | None = None,
    self_test: bool | None = None,
) -> tuple[ComputeDevice, ...]:
    """Detect available GPU/CPU compute devices cross-checked against FFmpeg encoders/hwaccels."""
    global _CACHED_DEVICES, _CACHED_FFMPEG_PATH
    is_custom_probe = (
        platform_system is not None
        or machine_arch is not None
        or run_fn is not None
        or which_fn is not None
        or render_nodes is not None
    )

    if not is_custom_probe and not force_refresh:
        with _CACHE_LOCK:
            if _CACHED_DEVICES is not None and _CACHED_FFMPEG_PATH == ffmpeg_path:
                return _CACHED_DEVICES

    system_name = (platform_system or platform.system() or "").strip()
    if system_name.lower() in {"win32", "windows"}:
        system_name = "Windows"
    elif system_name.lower() in {"darwin", "macos"}:
        system_name = "Darwin"
    elif system_name.lower() == "linux":
        system_name = "Linux"

    arch = (machine_arch or platform.machine() or "").strip()

    ffmpeg_exe = _resolve_ffmpeg_binary(ffmpeg_path, run_fn=run_fn)
    supported_encoders, supported_hwaccels = _probe_ffmpeg_capabilities(ffmpeg_exe, run_fn=run_fn)

    devices: list[ComputeDevice] = []
    if supported_encoders:
        if system_name == "Windows":
            physical_gpus = _discover_windows_gpus(run_fn=run_fn, which_fn=which_fn)
        elif system_name == "Darwin":
            physical_gpus = _discover_macos_gpus(run_fn=run_fn, which_fn=which_fn, machine_arch=arch)
        elif system_name == "Linux":
            physical_gpus = _discover_linux_gpus(run_fn=run_fn, which_fn=which_fn, render_nodes=render_nodes)
        else:
            physical_gpus = []

        nv_count = sum(1 for g in physical_gpus if g.vendor == "nvidia")
        for gpu_idx, gpu in enumerate(physical_gpus):
            selected = _select_backend_for_gpu(
                gpu,
                system_name=system_name,
                supported_encoders=supported_encoders,
                supported_hwaccels=supported_hwaccels,
            )
            if selected is None:
                continue
            backend, encoders, hwaccel_args, encoder_args = selected
            if backend == "nvenc" and nv_count > 1 and gpu.nv_index is not None:
                if "-hwaccel" in hwaccel_args and "-hwaccel_device" not in hwaccel_args:
                    hwaccel_args = hwaccel_args + ("-hwaccel_device", str(gpu.nv_index))
                encoder_args = ("-gpu", str(gpu.nv_index))

            run_self_test = (run_fn is None) if self_test is None else bool(self_test)
            if run_self_test and ffmpeg_exe:
                verified_encoders: dict[str, str] = {}
                for codec_key, enc_name in encoders.items():
                    if verify_encoder_self_test(
                        ffmpeg_exe,
                        enc_name,
                        hwaccel_args=hwaccel_args,
                        encoder_args=encoder_args,
                        timeout=3.0,
                        run_fn=run_fn,
                    ):
                        verified_encoders[codec_key] = enc_name
                if not verified_encoders:
                    continue
                encoders = verified_encoders

            short_tag = _BACKEND_SHORT_TAG.get(backend, backend.upper())
            display_label = f"GPU {gpu_idx} · {gpu.name} ({short_tag})"
            devices.append(
                ComputeDevice(
                    device_id=f"{backend}:{gpu_idx}",
                    gpu_index=gpu_idx,
                    name=gpu.name,
                    vendor=gpu.vendor,
                    backend=backend,
                    encoders=encoders,
                    hwaccel_args=hwaccel_args,
                    display_label=display_label,
                    short_tag=short_tag,
                    encoder_args=encoder_args,
                )
            )

    devices.append(_build_cpu_device(supported_encoders or None))
    result = tuple(devices)

    if not is_custom_probe:
        with _CACHE_LOCK:
            _CACHED_DEVICES = result
            _CACHED_FFMPEG_PATH = ffmpeg_path

    return result


def get_cached_compute_devices() -> tuple[ComputeDevice, ...]:
    """Return the thread-safe cached compute device list (empty tuple if not yet probed)."""
    with _CACHE_LOCK:
        return _CACHED_DEVICES if _CACHED_DEVICES is not None else ()


def clear_compute_device_cache() -> None:
    """Clear the cached compute device list (primarily for tests)."""
    with _CACHE_LOCK:
        global _CACHED_DEVICES, _CACHED_FFMPEG_PATH
        _CACHED_DEVICES = None
        _CACHED_FFMPEG_PATH = ""


def resolve_compute_device(
    device_id: str | None,
    devices: Sequence[ComputeDevice],
) -> ComputeDevice:
    """Resolve 'auto' or an explicit device_id against detected devices.

    Auto priority: NVENC > VideoToolbox > AMF > QSV > VAAPI > CPU.
    """
    concrete = [d for d in devices if d.backend != "auto" and d.device_id != "auto"]
    if not concrete:
        return _build_cpu_device()

    wanted = (device_id or "auto").strip()
    wanted_low = wanted.lower()
    if wanted_low and wanted_low != "auto":
        for dev in concrete:
            if dev.device_id.lower() == wanted_low:
                return dev
        if wanted_low in {"cpu", "software"}:
            for dev in concrete:
                if dev.backend == "cpu":
                    return dev
            return _build_cpu_device()

    return min(
        concrete,
        key=lambda d: (
            _BACKEND_PRIORITY.get(d.backend, 99),
            d.gpu_index if d.gpu_index is not None else 999,
        ),
    )


__all__ = [
    "ComputeDevice",
    "clear_compute_device_cache",
    "detect_compute_devices",
    "get_cached_compute_devices",
    "resolve_compute_device",
    "verify_encoder_self_test",
]
