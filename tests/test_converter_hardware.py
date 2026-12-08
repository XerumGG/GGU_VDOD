"""Tests for cross-platform GPU/CPU compute device detection, FFmpeg HW accel, and CPU fallback."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import sys
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.converter.adapters.ffmpeg_adapter import (
    _ffmpeg_convert_handler,
    build_video_encode_args,
)
from ggu_vdod.converter.graph import ConversionCancelledError, ConversionError, shorten_middle
from ggu_vdod.converter.hardware import (
    ComputeDevice,
    clear_compute_device_cache,
    detect_compute_devices,
    get_cached_compute_devices,
    resolve_compute_device,
)


_ALL_FFMPEG_ENCODERS = """
Encoders:
 V....D libx264              libx264 H.264 / AVC
 V....D libx265              libx265 H.265 / HEVC
 V....D libsvtav1            SVT-AV1 encoder
 V....D libvpx-vp9           libvpx VP9
 V....D h264_nvenc           NVIDIA NVENC H.264 encoder
 V....D hevc_nvenc           NVIDIA NVENC hevc encoder
 V....D av1_nvenc            NVIDIA NVENC av1 encoder
 V..... h264_qsv             Intel QSV H.264
 V..... hevc_qsv             Intel QSV HEVC
 V..... av1_qsv              Intel QSV AV1
 V....D h264_amf             AMD AMF H.264
 V....D hevc_amf             AMD AMF HEVC
 V....D av1_amf              AMD AMF AV1
 V....D h264_vaapi           H.264/AVC (VAAPI)
 V....D hevc_vaapi           H.265/HEVC (VAAPI)
 V....D av1_vaapi            AV1 (VAAPI)
 V....D vp9_vaapi            VP9 (VAAPI)
 V....D h264_videotoolbox    VideoToolbox H.264
 V....D hevc_videotoolbox    VideoToolbox HEVC
"""

_ALL_FFMPEG_HWACCELS = """
Hardware acceleration methods:
cuda
vaapi
qsv
d3d11va
amf
videotoolbox
"""


def _make_mock_runner(
    *,
    encoders_out: str = _ALL_FFMPEG_ENCODERS,
    hwaccels_out: str = _ALL_FFMPEG_HWACCELS,
    nvidia_smi_out: str = "",
    nvidia_smi_rc: int = 0,
    wmi_out: str = "",
    wmi_rc: int = 0,
    sp_out: str = "",
    sp_rc: int = 0,
    lspci_out: str = "",
    lspci_rc: int = 0,
    vainfo_by_node: dict[str, tuple[int, str]] | None = None,
):
    def _run(cmd: list[str]) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        exe = Path(cmd[0]).name.lower()
        if "ffmpeg" in exe and "-encoders" in cmd:
            return 0, encoders_out, ""
        if "ffmpeg" in exe and "-hwaccels" in cmd:
            return 0, hwaccels_out, ""
        if "nvidia-smi" in exe:
            return nvidia_smi_rc, nvidia_smi_out, ""
        if "powershell" in exe and "Win32_VideoController" in joined:
            return wmi_rc, wmi_out, ""
        if "system_profiler" in exe:
            return sp_rc, sp_out, ""
        if "lspci" in exe:
            return lspci_rc, lspci_out, ""
        if "vainfo" in exe:
            if vainfo_by_node:
                for node, res in vainfo_by_node.items():
                    if node in cmd:
                        return res[0], res[1], ""
            return 1, "", "no vaapi"
        return 1, "", f"unexpected cmd: {cmd}"

    return _run


def test_hardware_module_has_zero_pyside6_imports():
    hw_path = SOURCE_ROOT / "ggu_vdod" / "converter" / "hardware.py"
    assert hw_path.is_file()
    tree = ast.parse(hw_path.read_text(encoding="utf-8"), filename=str(hw_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("PySide6")
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("PySide6")


def test_windows_multi_gpu_discovery_and_dedup():
    wmi_payload = json.dumps([
        {"Name": "Intel(R) UHD Graphics 770", "AdapterCompatibility": "Intel Corporation"},
        {"Name": "NVIDIA GeForce RTX 4060 Laptop GPU", "AdapterCompatibility": "NVIDIA"},
        {"Name": "Microsoft Basic Display Adapter", "AdapterCompatibility": "(Standard display types)"},
    ])
    runner = _make_mock_runner(
        nvidia_smi_out="0, NVIDIA GeForce RTX 4060 Laptop GPU\n",
        wmi_out=wmi_payload,
    )
    devices = detect_compute_devices(
        ffmpeg_path="ffmpeg",
        platform_system="Windows",
        run_fn=runner,
    )

    # NVIDIA (GPU 0), Intel (GPU 1), CPU · Software — virtual adapter excluded, NVIDIA not duplicated
    assert [d.backend for d in devices] == ["nvenc", "qsv", "cpu"]
    assert devices[0].gpu_index == 0
    assert devices[0].vendor == "nvidia"
    assert devices[0].short_tag == "NVENC"
    assert devices[0].hwaccel_args == ("-hwaccel", "cuda")
    assert devices[0].encoders == {
        "h264": "h264_nvenc",
        "hevc": "hevc_nvenc",
        "av1": "av1_nvenc",
    }

    assert devices[1].gpu_index == 1
    assert devices[1].vendor == "intel"
    assert devices[1].short_tag == "QSV"
    assert devices[1].hwaccel_args == ("-hwaccel", "qsv")
    assert devices[1].encoders["h264"] == "h264_qsv"

    assert devices[-1].device_id == "cpu"
    assert devices[-1].display_label == "CPU · Software"
    assert devices[-1].encoders["h264"] == "libx264"
    assert devices[-1].encoders["vp9"] == "libvpx-vp9"


def test_windows_multi_nvidia_gpu_index_flag():
    wmi_payload = json.dumps([
        {"Name": "NVIDIA GeForce RTX 4090", "AdapterCompatibility": "NVIDIA"},
        {"Name": "NVIDIA GeForce RTX 3060", "AdapterCompatibility": "NVIDIA"},
        {"Name": "AMD Radeon RX 7800 XT", "AdapterCompatibility": "Advanced Micro Devices, Inc."},
    ])
    runner = _make_mock_runner(
        nvidia_smi_out="0, NVIDIA GeForce RTX 4090\n1, NVIDIA GeForce RTX 3060\n",
        wmi_out=wmi_payload,
    )
    devices = detect_compute_devices(
        ffmpeg_path="ffmpeg",
        platform_system="Windows",
        run_fn=runner,
    )
    assert [d.backend for d in devices] == ["nvenc", "nvenc", "amf", "cpu"]
    assert devices[0].encoder_args == ("-gpu", "0")
    assert devices[1].encoder_args == ("-gpu", "1")
    assert "-hwaccel_device" in devices[1].hwaccel_args

    in_args, out_args, uses_hw = build_video_encode_args("MP4", device=devices[1])
    assert uses_hw is True
    assert "-hwaccel" in in_args and "cuda" in in_args
    idx = out_args.index("-gpu")
    assert out_args[idx + 1] == "1"


def test_macos_system_profiler_and_apple_silicon_videotoolbox():
    sp_text = """
Graphics/Displays:

    Apple M2 Pro:

      Chipset Model: Apple M2 Pro
      Type: GPU
      Bus: Built-In
      Total Number of Cores: 19
      Vendor: Apple (0x106b)
      Metal Support: Metal 3
"""
    runner = _make_mock_runner(sp_out=sp_text)
    devices = detect_compute_devices(
        ffmpeg_path="ffmpeg",
        platform_system="Darwin",
        machine_arch="arm64",
        run_fn=runner,
    )
    assert [d.backend for d in devices] == ["videotoolbox", "cpu"]
    assert devices[0].vendor == "apple"
    assert devices[0].short_tag == "VideoToolbox"
    assert devices[0].hwaccel_args == ("-hwaccel", "videotoolbox")
    assert devices[0].encoders == {
        "h264": "h264_videotoolbox",
        "hevc": "hevc_videotoolbox",
    }

    # Apple Silicon fallback even if system_profiler returns empty
    runner_empty = _make_mock_runner(sp_out="", sp_rc=1)
    devices_fallback = detect_compute_devices(
        ffmpeg_path="ffmpeg",
        platform_system="Darwin",
        machine_arch="arm64",
        run_fn=runner_empty,
    )
    assert [d.backend for d in devices_fallback] == ["videotoolbox", "cpu"]


def test_linux_nvidia_and_dri_render_nodes_vaapi_qsv():
    lspci_out = (
        "00:02.0 VGA compatible controller: Intel Corporation AlderLake-S GT1 (rev 0c)\n"
        "03:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Navi 31 (rev c8)\n"
    )
    # Suppose FFmpeg on this Linux build supports VAAPI + NVENC, NOT QSV
    linux_encoders = """
Encoders:
 V....D libx264              libx264
 V....D libvpx-vp9           libvpx VP9
 V....D h264_nvenc           NVENC H.264
 V....D h264_vaapi           VAAPI H.264
 V....D hevc_vaapi           VAAPI HEVC
"""
    linux_hwaccels = "Hardware acceleration methods:\ncuda\nvaapi\n"
    runner = _make_mock_runner(
        encoders_out=linux_encoders,
        hwaccels_out=linux_hwaccels,
        nvidia_smi_out="0, NVIDIA RTX A2000\n",
        lspci_out=lspci_out,
        vainfo_by_node={
            "/dev/dri/renderD128": (0, "vainfo: Driver version: Intel iHD driver\nVAEntrypointEncSlice\n"),
            "/dev/dri/renderD129": (0, "vainfo: Driver version: Mesa Gallium driver for AMD Radeon\nVAEntrypointEncSlice\n"),
        },
    )
    devices = detect_compute_devices(
        ffmpeg_path="ffmpeg",
        platform_system="Linux",
        render_nodes=("/dev/dri/renderD128", "/dev/dri/renderD129"),
        run_fn=runner,
    )
    assert [d.backend for d in devices] == ["nvenc", "vaapi", "vaapi", "cpu"]
    assert devices[1].vendor == "intel"
    assert devices[1].hwaccel_args == ("-hwaccel", "vaapi", "-vaapi_device", "/dev/dri/renderD128")
    assert devices[2].vendor == "amd"
    assert devices[2].hwaccel_args == ("-hwaccel", "vaapi", "-vaapi_device", "/dev/dri/renderD129")


def test_cross_check_filters_unavailable_encoders_and_hwaccels():
    # Only h264_amf is compiled into FFmpeg; no nvenc/qsv, and no av1_amf.
    minimal_encoders = """
Encoders:
 V....D libx264              libx264
 V....D libvpx-vp9           libvpx VP9
 V....D h264_amf             AMD AMF H.264
"""
    minimal_hwaccels = "Hardware acceleration methods:\nd3d11va\n"
    wmi_payload = json.dumps([
        {"Name": "Intel(R) UHD Graphics", "AdapterCompatibility": "Intel"},
        {"Name": "AMD Radeon RX 6700 XT", "AdapterCompatibility": "AMD"},
    ])
    runner = _make_mock_runner(
        encoders_out=minimal_encoders,
        hwaccels_out=minimal_hwaccels,
        nvidia_smi_out="0, NVIDIA GeForce RTX 4070\n",
        wmi_out=wmi_payload,
    )
    devices = detect_compute_devices(
        ffmpeg_path="ffmpeg",
        platform_system="Windows",
        run_fn=runner,
    )
    # NVIDIA & Intel have zero supported FFmpeg encoders -> NOT offered!
    assert [d.backend for d in devices] == ["amf", "cpu"]
    assert devices[0].encoders == {"h264": "h264_amf"}
    assert "hevc" not in devices[0].encoders
    assert "av1" not in devices[0].encoders
    assert devices[0].hwaccel_args == ("-hwaccel", "d3d11va")


def test_auto_ranking_priority_order():
    cpu = ComputeDevice("cpu", None, "CPU · Software", "cpu", "cpu", {"h264": "libx264"}, (), "CPU · Software", "CPU")
    vaapi = ComputeDevice("vaapi:0", 0, "AMD VAAPI", "amd", "vaapi", {"h264": "h264_vaapi"}, (), "VAAPI", "VAAPI")
    qsv = ComputeDevice("qsv:0", 0, "Intel QSV", "intel", "qsv", {"h264": "h264_qsv"}, (), "QSV", "QSV")
    amf = ComputeDevice("amf:0", 0, "AMD AMF", "amd", "amf", {"h264": "h264_amf"}, (), "AMF", "AMF")
    vt = ComputeDevice("videotoolbox:0", 0, "Apple VT", "apple", "videotoolbox", {"h264": "h264_videotoolbox"}, (), "VT", "VideoToolbox")
    nvenc = ComputeDevice("nvenc:0", 0, "RTX", "nvidia", "nvenc", {"h264": "h264_nvenc"}, (), "NVENC", "NVENC")

    # Priority: NVENC > VideoToolbox > AMF > QSV > VAAPI > CPU
    assert resolve_compute_device("auto", [cpu, vaapi, qsv, amf, vt, nvenc]) is nvenc
    assert resolve_compute_device("auto", [cpu, vaapi, qsv, amf, vt]) is vt
    assert resolve_compute_device("auto", [cpu, vaapi, qsv, amf]) is amf
    assert resolve_compute_device("auto", [cpu, vaapi, qsv]) is qsv
    assert resolve_compute_device("auto", [cpu, vaapi]) is vaapi
    assert resolve_compute_device("auto", [cpu]) is cpu
    assert resolve_compute_device("qsv:0", [cpu, nvenc, qsv]) is qsv
    assert resolve_compute_device("cpu", [nvenc, cpu]) is cpu


def test_startup_cache_population_and_refresh(monkeypatch):
    import ggu_vdod.converter.hardware as hw_mod

    clear_compute_device_cache()
    assert get_cached_compute_devices() == ()

    calls = {"count": 0}

    def _fake_default_run(cmd: list[str], *, timeout: int = 6):
        calls["count"] += 1
        exe = Path(cmd[0]).name.lower()
        if "-encoders" in cmd:
            return 0, _ALL_FFMPEG_ENCODERS, ""
        if "-hwaccels" in cmd:
            return 0, _ALL_FFMPEG_HWACCELS, ""
        if "nvidia-smi" in exe:
            return 1, "", "none"
        return 1, "", ""

    monkeypatch.setattr(hw_mod, "_default_run", _fake_default_run)
    monkeypatch.setattr(hw_mod, "_resolve_ffmpeg_binary", lambda path, **_: "ffmpeg")

    first = detect_compute_devices()
    assert len(first) >= 1 and first[-1].backend == "cpu"
    assert get_cached_compute_devices() == first
    first_calls = calls["count"]

    # Second call uses cache without re-probing subprocesses
    second = detect_compute_devices()
    assert second == first
    assert calls["count"] == first_calls

    # force_refresh=True re-runs discovery
    third = detect_compute_devices(force_refresh=True)
    assert third == first
    assert calls["count"] > first_calls
    clear_compute_device_cache()


def test_ffmpeg_adapter_hw_failure_auto_fallback_to_cpu_and_stream_copy_preserved(monkeypatch, tmp_path):
    import ggu_vdod.converter.adapters.ffmpeg_adapter as ff_mod

    src = tmp_path / "input.avi"
    src.write_bytes(b"RIFF....AVI ")
    dst = tmp_path / "output.mp4"

    nv_dev = ComputeDevice(
        device_id="nvenc:0",
        gpu_index=0,
        name="NVIDIA RTX 4060",
        vendor="nvidia",
        backend="nvenc",
        encoders={"h264": "h264_nvenc"},
        hwaccel_args=("-hwaccel", "cuda"),
        display_label="GPU 0 · NVIDIA RTX 4060 (NVENC)",
        short_tag="NVENC",
    )

    monkeypatch.setattr(ff_mod, "_resolve_ffmpeg_exe", lambda _p="": "ffmpeg")
    monkeypatch.setattr(ff_mod, "_probe_codecs_and_duration", lambda *a, **kw: (2.0, "MPEG4", "MP3"))

    recorded_cmds: list[list[str]] = []
    logs: list[str] = []

    def _fake_run(cmd: list[str], *, duration_sec, cancel_event=None, progress_cb=None, log_cb=None):
        recorded_cmds.append(list(cmd))
        if "h264_nvenc" in cmd:
            raise ConversionError("InitializeEncoder failed: invalid param")
        # CPU retry succeeds and creates output file
        Path(cmd[-1]).write_bytes(b"ftypmp42")

    monkeypatch.setattr(ff_mod, "_run_ffmpeg_command", _fake_run)

    out = _ffmpeg_convert_handler(
        src,
        dst,
        {"device": nv_dev, "force_reencode": True, "_log_cb": logs.append},
    )
    assert out == dst
    assert dst.is_file()
    assert len(recorded_cmds) == 2
    assert "-hwaccel" in recorded_cmds[0] and "h264_nvenc" in recorded_cmds[0]
    assert "libx264" in recorded_cmds[1] and "-hwaccel" not in recorded_cmds[1]
    assert any("[HW] Fallback to CPU" in msg for msg in logs)

    # Stream copy fast-path remux (e.g. MKV -> MP4 with compatible codecs) must NOT touch GPU transcode
    recorded_cmds.clear()
    logs.clear()
    src_mkv = tmp_path / "clip.mkv"
    src_mkv.write_bytes(b"\x1a\x45\xdf\xa3")
    dst_mp4 = tmp_path / "clip.mp4"
    monkeypatch.setattr(ff_mod, "_probe_codecs_and_duration", lambda *a, **kw: (2.0, "H264", "AAC"))

    def _fake_copy_run(cmd: list[str], *, duration_sec, cancel_event=None, progress_cb=None, log_cb=None):
        recorded_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"ftypmp42")

    monkeypatch.setattr(ff_mod, "_run_ffmpeg_command", _fake_copy_run)
    _ffmpeg_convert_handler(src_mkv, dst_mp4, {"device": nv_dev, "_log_cb": logs.append})
    assert len(recorded_cmds) == 1
    assert "-c" in recorded_cmds[0] and "copy" in recorded_cmds[0]
    assert "h264_nvenc" not in recorded_cmds[0]

    # Cancellation must NOT trigger CPU fallback retry
    recorded_cmds.clear()
    cancel_ev = threading.Event()
    cancel_ev.set()

    def _fake_cancel_run(cmd: list[str], **kw):
        recorded_cmds.append(list(cmd))
        raise ConversionCancelledError("FFmpeg conversion cancelled")

    monkeypatch.setattr(ff_mod, "_run_ffmpeg_command", _fake_cancel_run)
    with pytest.raises(ConversionCancelledError):
        _ffmpeg_convert_handler(
            src,
            tmp_path / "cancelled.mp4",
            {"device": nv_dev, "force_reencode": True, "_cancel_event": cancel_ev},
        )
    assert len(recorded_cmds) == 1


def test_worker_device_detect_runnable_and_job_device_id(monkeypatch, tmp_path):
    from PySide6.QtCore import QThreadPool

    from ggu_vdod.converter.graph import ConversionEdge, ConversionGraph
    from ggu_vdod.converter.worker import ConversionJob, ConversionQueueManager, DeviceDetectRunnable
    import ggu_vdod.converter.worker as worker_mod

    fake_devices = (
        ComputeDevice("nvenc:0", 0, "RTX", "nvidia", "nvenc", {"h264": "h264_nvenc"}, ("-hwaccel", "cuda"), "GPU 0", "NVENC"),
        ComputeDevice("cpu", None, "CPU · Software", "cpu", "cpu", {"h264": "libx264"}, (), "CPU · Software", "CPU"),
    )
    monkeypatch.setattr(worker_mod, "detect_compute_devices", lambda **kw: fake_devices)

    received: list[tuple[ComputeDevice, ...]] = []
    runnable = DeviceDetectRunnable()
    runnable.signals.ready.connect(received.append)
    pool = QThreadPool()
    pool.start(runnable)
    assert pool.waitForDone(5000)
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    app.processEvents()
    assert received == [fake_devices]

    seen_device_ids: list[str] = []

    def _fake_handler(src_p: Path, dst_p: Path, opts: dict) -> Path:
        seen_device_ids.append(str(opts.get("device_id")))
        dst_p.write_bytes(src_p.read_bytes())
        return dst_p

    g = ConversionGraph(catalog=())
    g.add_edge(ConversionEdge("MP4", "MKV", 1.0, "FFmpeg", _fake_handler))

    src = tmp_path / "a.mp4"
    src.write_bytes(b"data")
    dst = tmp_path / "a.mkv"

    mgr = ConversionQueueManager(graph=g)
    job = ConversionJob(src_path=src, dst_path=dst, src_ext="MP4", dst_ext="MKV")
    mgr.start_jobs([job], device_id="nvenc:0")
    assert mgr.wait_for_done(5000)
    assert job.status == "completed"
    assert job.device_id == "nvenc:0"
    assert seen_device_ids == ["nvenc:0"]


def test_settings_manager_converter_device_roundtrip_and_shorten_middle(monkeypatch, tmp_path):
    from ggu_vdod.config import manager, paths, store

    local_appdata = tmp_path / "localappdata"
    cfg_dir = local_appdata / "GGU_VDOD"
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(paths, "get_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(store, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "HISTORY_FILE", str(hist_file))
    monkeypatch.setattr(manager, "load_config", store.load_config)
    monkeypatch.setattr(manager, "save_config", store.save_config)

    mgr = manager.SettingsManager()
    assert mgr.get("converter_device") == "auto"

    mgr.set("converter_device", "  nvenc:0  ")
    assert mgr.get("converter_device") == "nvenc:0"
    mgr.save()

    reloaded = manager.SettingsManager()
    assert reloaded.get("converter_device") == "nvenc:0"

    reloaded.set("converter_device", "   ")
    assert reloaded.get("converter_device") == "auto"
    reloaded.set("converter_device", None)
    assert reloaded.get("converter_device") == "auto"

    # shorten_middle behavior
    assert shorten_middle("short.mp4", 28) == "short.mp4"
    long_name = "NVIDIA GeForce RTX 4060 Laptop GPU"
    shortened = shorten_middle(long_name, 20)
    assert len(shortened) == 20
    assert "…" in shortened
    assert shortened.startswith("NVIDIA")
    assert shortened.endswith("GPU")
