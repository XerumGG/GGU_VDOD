"""Unit tests for Upgrade 2 (GPU-accelerated downloader re-encoding) and Upgrade 3 (smart passthrough)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.conversion import options as conv_options
from ggu_vdod.conversion.options import (
    FFmpegCustomReencodePP,
    build_codec_format_sort,
    build_gpu_reencode_args,
    normalize_audio_codec,
    normalize_video_codec,
    video_conversion_args,
)
from ggu_vdod.converter.hardware import ComputeDevice
from ggu_vdod.core import plan_preview
from ggu_vdod.core.plan_preview import build_download_plan


def _make_device(
    backend: str,
    *,
    encoders: dict[str, str],
    hwaccel_args: tuple[str, ...] = (),
    encoder_args: tuple[str, ...] = (),
    name: str | None = None,
    vendor: str | None = None,
    gpu_index: int | None = 0,
) -> ComputeDevice:
    short_map = {
        "nvenc": "NVENC",
        "qsv": "QSV",
        "amf": "AMF",
        "vaapi": "VAAPI",
        "videotoolbox": "VideoToolbox",
        "cpu": "CPU",
    }
    vendor_map = {
        "nvenc": "nvidia",
        "qsv": "intel",
        "amf": "amd",
        "vaapi": "amd",
        "videotoolbox": "apple",
        "cpu": "cpu",
    }
    short = short_map[backend]
    dev_name = name or f"Test {short} GPU"
    return ComputeDevice(
        device_id="cpu" if backend == "cpu" else f"{backend}:{gpu_index or 0}",
        gpu_index=None if backend == "cpu" else gpu_index,
        name=dev_name,
        vendor=vendor or vendor_map[backend],
        backend=backend,
        encoders=encoders,
        hwaccel_args=hwaccel_args,
        display_label=dev_name if backend == "cpu" else f"GPU {gpu_index} · {dev_name} ({short})",
        short_tag=short,
        encoder_args=encoder_args,
    )


class _FakeYDLWithFFmpeg:
    def __init__(self, ffmpeg_location: str = ""):
        self.params = {"ffmpeg_location": ffmpeg_location} if ffmpeg_location else {}

    def evaluate_outtmpl(self, *_args, **_kwargs):
        return ""

    def to_console_title(self, *_args, **_kwargs):
        return None


# ---------------------------------------------------------------------------
# Codec Normalization & Stream-Select First (Upgrade 3)
# ---------------------------------------------------------------------------


def test_codec_normalization_handles_ytdlp_and_ffprobe_variants():
    assert normalize_video_codec("avc1.640028") == "H.264"
    assert normalize_video_codec("h264") == "H.264"
    assert normalize_video_codec("libx264") == "H.264"
    assert normalize_video_codec("hev1.1.6.L120.90") == "H.265"
    assert normalize_video_codec("hvc1.1.6.L93.B0") == "H.265"
    assert normalize_video_codec("hevc") == "H.265"
    assert normalize_video_codec("vp09.00.41.08") == "VP9"
    assert normalize_video_codec("av01.0.08M.08") == "AV1"
    assert normalize_video_codec("none") == ""
    assert normalize_video_codec("unknown") == ""
    assert normalize_video_codec("Auto") == ""

    assert normalize_audio_codec("mp4a.40.2") == "aac"
    assert normalize_audio_codec("mp4a.69") == "mp3"
    assert normalize_audio_codec("opus") == "opus"
    assert normalize_audio_codec("libvorbis") == "vorbis"
    assert normalize_audio_codec("ac-3") == "ac3"
    assert normalize_audio_codec("ec-3") == "eac3"
    assert normalize_audio_codec("none") == ""


def test_build_codec_format_sort_prepends_codec_when_eligible():
    base = ["res:1080", "fps", "codec:av01:vp9:h264", "proto:https:m3u8"]

    assert build_codec_format_sort("H.264", base_sort=base) == [
        "codec:h264:vp9:av01",
        "res:1080",
        "fps",
        "proto:https:m3u8",
    ]
    assert build_codec_format_sort("H.265", base_sort=base) == [
        "codec:h265:h264:vp9:av01",
        "res:1080",
        "fps",
        "proto:https:m3u8",
    ]
    assert build_codec_format_sort("VP9", base_sort=base) == [
        "codec:vp9:av01:h264",
        "res:1080",
        "fps",
        "proto:https:m3u8",
    ]
    assert build_codec_format_sort("AV1", base_sort=base) == [
        "codec:av01:vp9:h264",
        "res:1080",
        "fps",
        "proto:https:m3u8",
    ]

    # Auto or active overrides / force_reencode must leave base_sort unchanged
    assert build_codec_format_sort("Auto", base_sort=base) == base
    assert build_codec_format_sort("H.264", force_reencode=True, base_sort=base) == base
    assert build_codec_format_sort("H.264", conversion_resolution="1280x720", base_sort=base) == base
    assert build_codec_format_sort("H.264", frame_rate="60", base_sort=base) == base
    assert build_codec_format_sort("H.264", video_bitrate="4M", base_sort=base) == base

    # Container incompatibility disables codec stream-select
    assert build_codec_format_sort("VP9", target_ext="mp4", base_sort=base) == base
    assert build_codec_format_sort("H.264", target_ext="avi", base_sort=base) == base
    assert build_codec_format_sort("VP9", target_ext="webm", base_sort=base)[0] == "codec:vp9:av01:h264"


# ---------------------------------------------------------------------------
# Upgrade 2 — GPU Encoder Selection (NVENC / QSV / AMF / VAAPI / VideoToolbox)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "backend,encoders,hwaccel,enc_args,sw_args,expected_enc,expected_tokens",
    [
        (
            "nvenc",
            {"h264": "h264_nvenc", "hevc": "hevc_nvenc", "av1": "av1_nvenc"},
            ("-hwaccel", "cuda"),
            ("-gpu", "1"),
            ["-c:v", "libx264", "-c:a", "aac"],
            "h264_nvenc",
            ["-c:v", "h264_nvenc", "-gpu", "1", "-preset", "p4", "-rc", "vbr", "-cq", "23", "-pix_fmt", "yuv420p"],
        ),
        (
            "nvenc",
            {"h264": "h264_nvenc", "hevc": "hevc_nvenc", "av1": "av1_nvenc"},
            ("-hwaccel", "cuda"),
            (),
            ["-c:v", "libx265", "-crf", "20", "-c:a", "aac"],
            "hevc_nvenc",
            ["-c:v", "hevc_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "20", "-pix_fmt", "yuv420p"],
        ),
        (
            "nvenc",
            {"h264": "h264_nvenc", "hevc": "hevc_nvenc", "av1": "av1_nvenc"},
            ("-hwaccel", "cuda"),
            (),
            ["-c:v", "libaom-av1", "-c:a", "aac"],
            "av1_nvenc",
            ["-c:v", "av1_nvenc", "-rc", "vbr", "-cq", "23"],
        ),
        (
            "qsv",
            {"h264": "h264_qsv", "hevc": "hevc_qsv", "av1": "av1_qsv"},
            ("-hwaccel", "qsv"),
            (),
            ["-c:v", "libx264", "-c:a", "aac"],
            "h264_qsv",
            ["-c:v", "h264_qsv", "-preset", "medium", "-global_quality", "23"],
        ),
        (
            "amf",
            {"h264": "h264_amf", "hevc": "hevc_amf", "av1": "av1_amf"},
            ("-hwaccel", "d3d11va"),
            (),
            ["-c:v", "libx265", "-c:a", "aac"],
            "hevc_amf",
            ["-c:v", "hevc_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", "22", "-qp_p", "22"],
        ),
        (
            "vaapi",
            {"h264": "h264_vaapi", "hevc": "hevc_vaapi", "vp9": "vp9_vaapi"},
            ("-hwaccel", "vaapi", "-vaapi_device", "/dev/dri/renderD128"),
            (),
            ["-c:v", "libx264", "-c:a", "aac", "-vf", "scale=-2:720"],
            "h264_vaapi",
            ["-c:v", "h264_vaapi", "-qp", "23", "-vf", "scale=-2:720,format=nv12,hwupload"],
        ),
        (
            "videotoolbox",
            {"h264": "h264_videotoolbox", "hevc": "hevc_videotoolbox"},
            ("-hwaccel", "videotoolbox"),
            (),
            ["-c:v", "libx264", "-c:a", "aac"],
            "h264_videotoolbox",
            ["-c:v", "h264_videotoolbox", "-b:v", "5M", "-pix_fmt", "yuv420p"],
        ),
    ],
)
def test_reencode_pp_selects_gpu_encoder_across_all_backends(
    tmp_path,
    monkeypatch,
    backend,
    encoders,
    hwaccel,
    enc_args,
    sw_args,
    expected_enc,
    expected_tokens,
):
    dev = _make_device(backend, encoders=encoders, hwaccel_args=hwaccel, encoder_args=enc_args)
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"stub")

    self_test_calls = []

    def fake_self_test(ffmpeg_exe, encoder, *, hwaccel_args=(), encoder_args=(), **_kw):
        self_test_calls.append((ffmpeg_exe, encoder, hwaccel_args, encoder_args))
        return True

    monkeypatch.setattr(conv_options, "get_cached_compute_devices", lambda: (dev,))
    monkeypatch.setattr(conv_options, "resolve_compute_device", lambda _id, _devs: dev)
    monkeypatch.setattr(conv_options, "verify_encoder_self_test", fake_self_test)

    src = tmp_path / "clip.webm"
    src.write_bytes(b"source-vp9")

    pp = FFmpegCustomReencodePP(
        _FakeYDLWithFFmpeg(str(fake_ffmpeg)),
        "mp4",
        sw_args,
        force_reencode=True,
    )
    pp.to_screen = lambda *_a, **_kw: None

    captured_real = []

    def fake_real_run_ffmpeg(input_path_opts, output_path_opts, **_kw):
        captured_real.append((input_path_opts, output_path_opts))
        Path(output_path_opts[0][0]).write_bytes(b"encoded-gpu")

    pp.real_run_ffmpeg = fake_real_run_ffmpeg
    _, info = pp.run({"filepath": str(src), "ext": "webm", "vcodec": "vp09.00.41.08", "acodec": "opus"})

    assert len(self_test_calls) == 1
    assert self_test_calls[0][1] == expected_enc
    assert self_test_calls[0][2] == hwaccel
    assert pp.last_used_gpu is True
    assert pp.last_encoder == expected_enc
    assert pp.last_hwaccel_args == list(hwaccel)

    assert len(captured_real) == 1
    in_opts = captured_real[0][0][0][1]
    out_opts = captured_real[0][1][0][1]
    assert in_opts == list(hwaccel)
    for tok in expected_tokens:
        assert tok in out_opts
    assert "-crf" not in out_opts
    assert Path(info["filepath"]).is_file()


def test_gpu_args_respect_explicit_user_bitrate():
    nvenc = _make_device("nvenc", encoders={"h264": "h264_nvenc"}, hwaccel_args=("-hwaccel", "cuda"))
    vt = _make_device("videotoolbox", encoders={"h264": "h264_videotoolbox"}, hwaccel_args=("-hwaccel", "videotoolbox"))

    _, nv_out, nv_enc = build_gpu_reencode_args(["-c:v", "libx264", "-c:a", "aac", "-b:v", "8M"], "mp4", nvenc)
    assert nv_enc == "h264_nvenc"
    assert "-b:v" in nv_out and nv_out[nv_out.index("-b:v") + 1] == "8M"
    assert "-cq" not in nv_out

    _, vt_out, vt_enc = build_gpu_reencode_args(["-c:v", "libx264", "-c:a", "aac", "-b:v", "8M"], "mp4", vt)
    assert vt_enc == "h264_videotoolbox"
    assert vt_out.count("-b:v") == 1
    assert vt_out[vt_out.index("-b:v") + 1] == "8M"


def test_gpu_self_test_failure_or_cpu_device_falls_back_to_cpu(tmp_path, monkeypatch):
    nvenc = _make_device("nvenc", encoders={"h264": "h264_nvenc"}, hwaccel_args=("-hwaccel", "cuda"))
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"stub")

    monkeypatch.setattr(conv_options, "get_cached_compute_devices", lambda: (nvenc,))
    monkeypatch.setattr(conv_options, "resolve_compute_device", lambda _id, _devs: nvenc)
    monkeypatch.setattr(conv_options, "verify_encoder_self_test", lambda *_a, **_kw: False)

    src = tmp_path / "clip.webm"
    src.write_bytes(b"src")
    captured = []

    pp = FFmpegCustomReencodePP(_FakeYDLWithFFmpeg(str(fake_ffmpeg)), "mp4", ["-c:v", "libx264", "-c:a", "aac"], force_reencode=True)
    pp.to_screen = lambda *_a, **_kw: None
    pp.run_ffmpeg = lambda _i, out, args: (captured.append(list(args)), Path(out).write_bytes(b"cpu"))

    pp.run({"filepath": str(src), "ext": "webm"})
    assert pp.last_used_gpu is False
    assert captured[0] == ["-c:v", "libx264", "-c:a", "aac"]

    # Explicit device_id="cpu" skips GPU even when self-test would pass
    monkeypatch.setattr(conv_options, "verify_encoder_self_test", lambda *_a, **_kw: True)
    src2 = tmp_path / "clip2.webm"
    src2.write_bytes(b"src2")
    captured2 = []
    pp_cpu = FFmpegCustomReencodePP(
        _FakeYDLWithFFmpeg(str(fake_ffmpeg)),
        "mp4",
        ["-c:v", "libx264", "-c:a", "aac"],
        force_reencode=True,
        device_id="cpu",
    )
    pp_cpu.to_screen = lambda *_a, **_kw: None
    pp_cpu.run_ffmpeg = lambda _i, out, args: (captured2.append(list(args)), Path(out).write_bytes(b"cpu2"))
    pp_cpu.run({"filepath": str(src2), "ext": "webm"})
    assert pp_cpu.last_used_gpu is False
    assert captured2[0] == ["-c:v", "libx264", "-c:a", "aac"]


def test_reencode_pp_resolves_default_and_path_ffmpeg_when_ffmpeg_path_empty(tmp_path, monkeypatch):
    nvenc = _make_device("nvenc", encoders={"h264": "h264_nvenc"}, hwaccel_args=("-hwaccel", "cuda"))
    bundled_ffmpeg = tmp_path / "bundled" / "ffmpeg.exe"
    bundled_ffmpeg.parent.mkdir()
    bundled_ffmpeg.write_bytes(b"stub")

    detect_calls = []
    self_test_calls = []

    monkeypatch.setattr(conv_options, "get_default_ffmpeg_path", lambda: str(bundled_ffmpeg))
    monkeypatch.setattr(conv_options.shutil, "which", lambda _name: None)
    monkeypatch.setattr(conv_options, "get_cached_compute_devices", lambda: ())
    monkeypatch.setattr(
        conv_options,
        "detect_compute_devices",
        lambda *, ffmpeg_path="": (detect_calls.append(ffmpeg_path), (nvenc,))[1],
    )
    monkeypatch.setattr(conv_options, "resolve_compute_device", lambda _id, _devs: nvenc)
    monkeypatch.setattr(
        conv_options,
        "verify_encoder_self_test",
        lambda exe, enc, **_kw: (self_test_calls.append((exe, enc)), True)[1],
    )

    src = tmp_path / "clip.webm"
    src.write_bytes(b"webm")
    pp = FFmpegCustomReencodePP(None, "mp4", ["-c:v", "libx264", "-c:a", "aac"], force_reencode=True)
    pp.to_screen = lambda *_a, **_kw: None
    pp.run_ffmpeg = lambda _i, out, _args: Path(out).write_bytes(b"gpu-ok")

    pp.run({"filepath": str(src), "ext": "webm"})
    assert detect_calls == [str(bundled_ffmpeg)]
    assert self_test_calls == [(str(bundled_ffmpeg), "h264_nvenc")]
    assert pp.last_used_gpu is True
    assert pp.last_encoder == "h264_nvenc"

    # Also verify shutil.which("ffmpeg") fallback when get_default_ffmpeg_path() returns ""
    path_ffmpeg = tmp_path / "sysbin" / "ffmpeg.exe"
    path_ffmpeg.parent.mkdir()
    path_ffmpeg.write_bytes(b"stub")
    monkeypatch.setattr(conv_options, "get_default_ffmpeg_path", lambda: "")
    monkeypatch.setattr(conv_options.shutil, "which", lambda _name: str(path_ffmpeg))
    pp_path = FFmpegCustomReencodePP(None, "mp4", ["-c:v", "libx264", "-c:a", "aac"])
    assert pp_path._resolve_ffmpeg_exe() == str(path_ffmpeg)


# ---------------------------------------------------------------------------
# Upgrade 2 — Concurrency Semaphore (Max 2 Simultaneous GPU Encodes)
# ---------------------------------------------------------------------------


def test_gpu_encode_semaphore_limits_concurrency_to_max_two(tmp_path, monkeypatch):
    nvenc = _make_device("nvenc", encoders={"h264": "h264_nvenc"}, hwaccel_args=("-hwaccel", "cuda"))
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"stub")

    monkeypatch.setattr(conv_options, "get_cached_compute_devices", lambda: (nvenc,))
    monkeypatch.setattr(conv_options, "resolve_compute_device", lambda _id, _devs: nvenc)
    monkeypatch.setattr(conv_options, "verify_encoder_self_test", lambda *_a, **_kw: True)
    monkeypatch.setattr(conv_options, "_GPU_ENCODE_SEMAPHORE", threading.BoundedSemaphore(2))

    lock = threading.Lock()
    active = 0
    max_active = 0
    errors: list[Exception] = []

    def worker(idx: int):
        nonlocal active, max_active
        try:
            src = tmp_path / f"vid_{idx}.webm"
            src.write_bytes(b"webm-data")
            pp = FFmpegCustomReencodePP(
                _FakeYDLWithFFmpeg(str(fake_ffmpeg)),
                "mp4",
                ["-c:v", "libx264", "-c:a", "aac"],
                force_reencode=True,
            )
            pp.to_screen = lambda *_a, **_kw: None

            def slow_gpu_encode(_in, out, args):
                nonlocal active, max_active
                assert "h264_nvenc" in args
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                try:
                    time.sleep(0.08)
                    Path(out).write_bytes(b"gpu-out")
                finally:
                    with lock:
                        active -= 1

            pp.run_ffmpeg = slow_gpu_encode
            pp.run({"filepath": str(src), "ext": "webm"})
            assert pp.last_used_gpu is True
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    assert active == 0
    assert max_active == 2


# ---------------------------------------------------------------------------
# Upgrade 2 — Graceful CPU Fallback (Legacy Codecs & Non-Zero GPU Exit)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target_ext,sw_args,expected_sw_enc",
    [
        ("avi", ["-c:v", "libxvid", "-c:a", "libmp3lame"], "libxvid"),
        ("mpeg", ["-c:v", "mpeg2video", "-c:a", "mp2"], "mpeg2video"),
        ("ogv", ["-c:v", "libtheora", "-c:a", "libvorbis"], "libtheora"),
    ],
)
def test_legacy_containers_always_fall_back_to_cpu_encoder(
    tmp_path, monkeypatch, target_ext, sw_args, expected_sw_enc
):
    nvenc = _make_device(
        "nvenc",
        encoders={"h264": "h264_nvenc", "hevc": "hevc_nvenc", "av1": "av1_nvenc"},
        hwaccel_args=("-hwaccel", "cuda"),
    )
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"stub")

    self_test_called = []
    monkeypatch.setattr(conv_options, "get_cached_compute_devices", lambda: (nvenc,))
    monkeypatch.setattr(conv_options, "resolve_compute_device", lambda _id, _devs: nvenc)
    monkeypatch.setattr(conv_options, "verify_encoder_self_test", lambda *a, **kw: (self_test_called.append(a), True)[1])

    src = tmp_path / "legacy.mp4"
    src.write_bytes(b"src")
    captured = []

    pp = FFmpegCustomReencodePP(_FakeYDLWithFFmpeg(str(fake_ffmpeg)), target_ext, sw_args)
    pp.to_screen = lambda *_a, **_kw: None
    pp.run_ffmpeg = lambda _i, out, args: (captured.append(list(args)), Path(out).write_bytes(b"legacy-ok"))

    _, info = pp.run({"filepath": str(src), "ext": "mp4", "vcodec": "avc1.640028", "acodec": "mp4a.40.2"})
    assert self_test_called == []
    assert pp.last_used_gpu is False
    assert pp.last_encoder == expected_sw_enc
    assert captured[0] == sw_args
    assert Path(info["filepath"]).suffix == f".{target_ext}"


def test_hardware_encoder_runtime_failure_retries_automatically_with_cpu(tmp_path, monkeypatch, caplog):
    nvenc = _make_device("nvenc", encoders={"h264": "h264_nvenc"}, hwaccel_args=("-hwaccel", "cuda"))
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"stub")

    monkeypatch.setattr(conv_options, "get_cached_compute_devices", lambda: (nvenc,))
    monkeypatch.setattr(conv_options, "resolve_compute_device", lambda _id, _devs: nvenc)
    monkeypatch.setattr(conv_options, "verify_encoder_self_test", lambda *_a, **_kw: True)
    monkeypatch.setattr(conv_options, "_GPU_ENCODE_SEMAPHORE", threading.BoundedSemaphore(2))

    src = tmp_path / "retry.webm"
    src.write_bytes(b"vp9-data")
    calls = []
    screen_msgs = []

    pp = FFmpegCustomReencodePP(
        _FakeYDLWithFFmpeg(str(fake_ffmpeg)),
        "mp4",
        ["-c:v", "libx264", "-c:a", "aac"],
        force_reencode=True,
    )
    pp.to_screen = lambda msg: screen_msgs.append(msg)

    def flaky_ffmpeg(_in, out, args):
        calls.append(list(args))
        if "h264_nvenc" in args:
            # Leave a partial file to verify cleanup before CPU retry
            Path(out).write_bytes(b"partial-bad")
            raise RuntimeError("h264_nvenc exited with code 1: out of NVENC sessions")
        assert not Path(out).exists()
        Path(out).write_bytes(b"cpu-recovered-mp4")

    pp.run_ffmpeg = flaky_ffmpeg

    with caplog.at_level("WARNING"):
        _, info = pp.run({"filepath": str(src), "ext": "webm", "vcodec": "vp09.00.41.08", "acodec": "opus"})

    assert len(calls) == 2
    assert "h264_nvenc" in calls[0]
    assert calls[1] == ["-c:v", "libx264", "-c:a", "aac"]
    assert pp.last_used_gpu is False
    assert pp.last_encoder == "libx264"
    assert Path(info["filepath"]).read_bytes() == b"cpu-recovered-mp4"
    assert any("falling back to CPU" in rec.message for rec in caplog.records)
    assert any("retrying with CPU" in msg for msg in screen_msgs)

    # Semaphore must have been released on GPU failure (2 permits still available)
    assert conv_options._GPU_ENCODE_SEMAPHORE.acquire(blocking=False)
    assert conv_options._GPU_ENCODE_SEMAPHORE.acquire(blocking=False)
    conv_options._GPU_ENCODE_SEMAPHORE.release()
    conv_options._GPU_ENCODE_SEMAPHORE.release()


# ---------------------------------------------------------------------------
# Upgrade 3 — Smart Passthrough (-c copy) & Audio-Only Override (-c:v copy)
# ---------------------------------------------------------------------------


def test_passthrough_remux_copy_from_info_dict_and_skip_same_container(tmp_path):
    # 1. MKV (H.264 + AAC) -> MP4 (H.264) => instant `-c copy` remux
    src_mkv = tmp_path / "native_h264.mkv"
    src_mkv.write_bytes(b"mkv-h264-aac")
    captured = []

    pp = FFmpegCustomReencodePP(
        None,
        "mp4",
        ["-c:v", "libx264", "-c:a", "aac"],
        force_reencode=False,
        video_codec="H.264",
    )
    pp.to_screen = lambda *_a, **_kw: None
    pp.run_ffmpeg = lambda _i, out, args: (captured.append(list(args)), Path(out).write_bytes(b"remuxed"))

    _, info = pp.run({
        "filepath": str(src_mkv),
        "ext": "mkv",
        "vcodec": "avc1.640028",
        "acodec": "mp4a.40.2",
    })
    assert captured == [["-c", "copy"]]
    assert pp.last_mode == "remux_copy"
    assert Path(info["filepath"]) == tmp_path / "native_h264.mp4"

    # 2. Already MP4 (H.264 + AAC) -> MP4 (H.264) => skip FFmpeg completely (0% re-encode)
    src_mp4 = tmp_path / "already_mp4.mp4"
    src_mp4.write_bytes(b"already-perfect")
    captured_skip = []

    pp_skip = FFmpegCustomReencodePP(
        None,
        "mp4",
        ["-c:v", "libx264", "-c:a", "aac"],
        force_reencode=False,
        video_codec="H.264",
    )
    pp_skip.to_screen = lambda *_a, **_kw: None
    pp_skip.run_ffmpeg = lambda _i, out, args: captured_skip.append(list(args))

    _, info_skip = pp_skip.run({
        "filepath": str(src_mp4),
        "ext": "mp4",
        "requested_formats": [
            {"vcodec": "avc1.640028", "acodec": "none"},
            {"vcodec": "none", "acodec": "mp4a.40.2"},
        ],
    })
    assert captured_skip == []
    assert pp_skip.last_mode == "skip"
    assert info_skip["filepath"] == str(src_mp4)
    assert src_mp4.read_bytes() == b"already-perfect"


def test_passthrough_falls_back_to_ffprobe_when_info_codecs_missing_or_ambiguous(tmp_path, monkeypatch):
    src_mkv = tmp_path / "probed.mkv"
    src_mkv.write_bytes(b"fake-mkv-payload")

    ffprobe_json = json.dumps({
        "streams": [
            {"codec_type": "video", "codec_name": "hevc", "disposition": {"attached_pic": 0}},
            {"codec_type": "audio", "codec_name": "aac"},
        ]
    })
    probe_calls = []

    def fake_run(cmd, **_kw):
        probe_calls.append(cmd)
        return mock.Mock(returncode=0, stdout=ffprobe_json, stderr="")

    monkeypatch.setattr(conv_options, "get_ffprobe_binary_path", lambda _p="": "ffprobe")
    monkeypatch.setattr(conv_options.subprocess, "run", fake_run)

    captured = []
    pp = FFmpegCustomReencodePP(
        None,
        "mp4",
        ["-c:v", "libx265", "-c:a", "aac"],
        force_reencode=False,
        video_codec="H.265",
    )
    pp.to_screen = lambda *_a, **_kw: None
    pp.run_ffmpeg = lambda _i, out, args: (captured.append(list(args)), Path(out).write_bytes(b"hevc-remux"))

    _, info = pp.run({
        "filepath": str(src_mkv),
        "ext": "mkv",
        "vcodec": "unknown",
        "acodec": "none",
    })
    assert len(probe_calls) == 1
    assert captured == [["-c", "copy"]]
    assert pp.last_mode == "remux_copy"
    assert Path(info["filepath"]) == tmp_path / "probed.mp4"


def test_passthrough_copies_video_when_only_audio_container_incompatible(tmp_path):
    # MKV with H.264 + Opus -> MP4 (H.264): video copied, only audio transcoded to AAC
    src_mkv = tmp_path / "h264_opus.mkv"
    src_mkv.write_bytes(b"mkv")
    captured = []

    pp = FFmpegCustomReencodePP(
        None,
        "mp4",
        ["-c:v", "libx264", "-c:a", "aac"],
        force_reencode=False,
        video_codec="H.264",
    )
    pp.to_screen = lambda *_a, **_kw: None
    pp.run_ffmpeg = lambda _i, out, args: (captured.append(list(args)), Path(out).write_bytes(b"out"))

    pp.run({"filepath": str(src_mkv), "ext": "mkv", "vcodec": "avc1.640028", "acodec": "opus"})
    assert captured == [["-c:v", "copy", "-c:a", "aac"]]
    assert pp.last_mode == "video_copy_audio_encode"


def test_audio_only_overrides_in_video_mode_pass_cv_copy(tmp_path):
    # 1. video_conversion_args emits `-c:v copy` for audio-only overrides (-ar / -ac)
    args = video_conversion_args(
        {
            "video_codec": "Auto",
            "conversion_resolution": "Source",
            "frame_rate": "Source",
            "video_bitrate": "",
            "sample_rate": "48000",
            "channels": "Stereo",
            "force_reencode": False,
        },
        "mp4",
    )
    assert args == ["-c:v", "copy", "-c:a", "aac", "-ar", "48000", "-ac", "2"]

    # force_reencode=True still forces video re-encode
    args_forced = video_conversion_args(
        {"sample_rate": "48000", "channels": "Mono", "force_reencode": True},
        "mp4",
    )
    assert args_forced == ["-c:v", "libx264", "-c:a", "aac", "-ar", "48000", "-ac", "1"]

    # 2. FFmpegCustomReencodePP keeps -c:v copy when source video is compatible (even if raw libx264 passed with Auto)
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"mp4-av1")
    captured = []
    pp = FFmpegCustomReencodePP(
        None,
        "mp4",
        ["-c:v", "libx264", "-c:a", "aac", "-ar", "48000", "-ac", "1"],
        force_reencode=False,
        video_codec="Auto",
    )
    pp.to_screen = lambda *_a, **_kw: None
    pp.run_ffmpeg = lambda _i, out, a: (captured.append(list(a)), Path(out).write_bytes(b"audio-fixed"))

    pp.run({"filepath": str(src), "ext": "mp4", "vcodec": "av01.0.08M.08", "acodec": "mp4a.40.2"})
    assert captured == [["-c:v", "copy", "-c:a", "aac", "-ar", "48000", "-ac", "1"]]
    assert pp.last_mode == "video_copy_audio_encode"

    # 3. If -c:v copy was passed but source video is incompatible with MP4 (VP9), upgrade to video transcode
    src_vp9 = tmp_path / "vp9.webm"
    src_vp9.write_bytes(b"vp9")
    captured_vp9 = []
    pp_vp9 = FFmpegCustomReencodePP(
        None,
        "mp4",
        ["-c:v", "copy", "-c:a", "aac", "-ar", "48000"],
        force_reencode=False,
        video_codec="Auto",
        device_id="cpu",
    )
    pp_vp9.to_screen = lambda *_a, **_kw: None
    pp_vp9.run_ffmpeg = lambda _i, out, a: (captured_vp9.append(list(a)), Path(out).write_bytes(b"mp4-enc"))

    pp_vp9.run({"filepath": str(src_vp9), "ext": "webm", "vcodec": "vp09.00.41.08", "acodec": "opus"})
    assert captured_vp9 == [["-c:v", "libx264", "-c:a", "aac", "-ar", "48000"]]
    assert pp_vp9.last_mode == "transcode"


def test_video_filters_or_force_reencode_disable_passthrough(tmp_path):
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"mp4")

    # Active -vf scale disables passthrough
    captured_vf = []
    pp_vf = FFmpegCustomReencodePP(
        None,
        "mp4",
        ["-c:v", "libx264", "-c:a", "aac", "-vf", "scale=-2:720"],
        force_reencode=False,
        video_codec="H.264",
        device_id="cpu",
    )
    pp_vf.to_screen = lambda *_a, **_kw: None
    pp_vf.run_ffmpeg = lambda _i, out, a: (captured_vf.append(list(a)), Path(out).write_bytes(b"scaled"))
    pp_vf.run({"filepath": str(src), "ext": "mp4", "vcodec": "avc1.640028", "acodec": "mp4a.40.2"})
    assert captured_vf == [["-c:v", "libx264", "-c:a", "aac", "-vf", "scale=-2:720"]]

    # force_reencode=True disables passthrough
    captured_force = []
    pp_force = FFmpegCustomReencodePP(
        None,
        "mp4",
        ["-c:v", "libx264", "-c:a", "aac"],
        force_reencode=True,
        video_codec="H.264",
        device_id="cpu",
    )
    pp_force.to_screen = lambda *_a, **_kw: None
    pp_force.run_ffmpeg = lambda _i, out, a: (captured_force.append(list(a)), Path(out).write_bytes(b"forced"))
    pp_force.run({"filepath": str(src), "ext": "mp4", "vcodec": "avc1.640028", "acodec": "mp4a.40.2"})
    assert captured_force == [["-c:v", "libx264", "-c:a", "aac"]]


# ---------------------------------------------------------------------------
# Upgrade 2 & 3 — Download Plan Preview Updates
# ---------------------------------------------------------------------------


def test_plan_preview_stream_select_passthrough_audio_only_copy_and_gpu(tmp_path, monkeypatch):
    out_dir = str(tmp_path / "downloads")
    nvenc = _make_device(
        "nvenc",
        encoders={"h264": "h264_nvenc", "hevc": "hevc_nvenc", "av1": "av1_nvenc"},
        hwaccel_args=("-hwaccel", "cuda"),
        name="NVIDIA RTX 4070",
    )
    monkeypatch.setattr(plan_preview, "get_cached_compute_devices", lambda: (nvenc,))

    # 1. Stream-select first + GPU fallback hint when preview_meta has no source vcodec
    plan_ss = build_download_plan({
        "format": "video",
        "quality": "1080p",
        "output_format": "MP4",
        "video_codec": "H.264",
        "force_reencode": False,
        "output_dir": out_dir,
    })
    assert plan_ss.execution_mode == "transcode"
    assert "-S codec:h264:vp9:av01,res:1080,fps,proto:https:m3u8" in plan_ss.cli_command
    assert "stream-select first" in plan_ss.reason.lower()
    assert plan_ss.gpu_encoder == "h264_nvenc"
    assert "NVENC" in plan_ss.reason

    # 2. Smart `-c copy` passthrough when preview_meta confirms native matching codec
    plan_pass = build_download_plan(
        {
            "format": "video",
            "quality": "1080p",
            "output_format": "MP4",
            "video_codec": "H.264",
            "force_reencode": False,
            "output_dir": out_dir,
        },
        preview_meta={"ext": "mkv", "vcodec": "avc1.640028", "acodec": "mp4a.40.2"},
    )
    assert plan_pass.execution_mode == "instant_remux"
    assert "-c copy" in plan_pass.reason
    assert "-S codec:h264:vp9:av01" in plan_pass.cli_command
    assert "--remux-video mp4" in plan_pass.cli_command
    assert plan_pass.gpu_encoder == ""

    # 3. Audio-only override in video mode uses `-c:v copy` (no GPU video encode)
    plan_audio_only = build_download_plan({
        "format": "video",
        "output_format": "MP4",
        "video_codec": "Auto",
        "sample_rate": "48000",
        "channels": "Stereo",
        "force_reencode": False,
        "output_dir": out_dir,
    })
    assert plan_audio_only.execution_mode == "transcode"
    assert "-c:v copy" in plan_audio_only.cli_command
    assert "-c:v copy" in plan_audio_only.reason
    assert plan_audio_only.gpu_encoder == ""

    # 4. Legacy container (AVI) shows CPU transcode without GPU tag
    plan_avi = build_download_plan({
        "format": "video",
        "output_format": "AVI",
        "video_codec": "H.264",
        "output_dir": out_dir,
    })
    assert plan_avi.execution_mode == "transcode"
    assert plan_avi.gpu_encoder == ""
    assert "NVENC" not in plan_avi.reason

    # 5. force_reencode=True disables stream-select codec sort and uses GPU
    plan_forced = build_download_plan({
        "format": "video",
        "output_format": "MP4",
        "video_codec": "H.265",
        "force_reencode": True,
        "output_dir": out_dir,
    })
    assert plan_forced.execution_mode == "transcode"
    assert "-S codec:h265:" not in plan_forced.cli_command
    assert plan_forced.gpu_encoder == "hevc_nvenc"
