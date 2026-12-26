"""Focused regression tests for Video/Audio Downloader, Image Downloader, and Universal Converter fixes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import struct
import sys
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from PIL import Image
from yt_dlp.utils import PostProcessingError

from ggu_vdod.conversion.options import (
    CONTAINER_SUPPORTED_AUDIO_CODECS,
    CONTAINER_SUPPORTED_VIDEO_CODECS,
    FFmpegCustomReencodePP,
    _apply_container_encode_profile,
    _verify_encoded_output_streams,
)
from ggu_vdod.converter import ConversionError, get_universal_converter
from ggu_vdod.converter.handlers.ffmpeg_handler import (
    RAW_AUDIO_INPUT_ARGS,
    FFmpegHandler,
    _audio_encode_args,
    _build_base_cmd,
    _cpu_video_encode_args,
    _raw_audio_input_args,
)
from ggu_vdod.converter.handlers.font_handler import FontHandler, _sfnt_to_woff, _woff_to_sfnt
from ggu_vdod.converter.handlers.image_handler import _save_cur
from ggu_vdod.converter.handlers.model3d_handler import Model3DHandler, _write_stl_binary
from ggu_vdod.converter.models import ConversionContext
from ggu_vdod.converter.registry import get_default_registry
from ggu_vdod.download.engine import YTDLPEventLogger
from ggu_vdod.image_downloader.downloader import (
    ImageDownloader,
    detect_magic_image_ext,
    validate_downloaded_image_payload,
)
from ggu_vdod.image_downloader.extractors import (
    _extract_pixiv_artwork,
    _extract_wikimedia_file,
    _is_probable_webpage_url,
    parse_html_images,
)
from ggu_vdod.image_downloader.models import ImageAsset, ImageDownloadOptions


# ---------------------------------------------------------------------------
# Workstream 1 — Video & Audio Downloader
# ---------------------------------------------------------------------------


def test_container_codec_matrix_rejects_av1_in_mov_m4v_3gp_ts():
    assert "AV1" not in CONTAINER_SUPPORTED_VIDEO_CODECS["mov"]
    assert "AV1" not in CONTAINER_SUPPORTED_VIDEO_CODECS["m4v"]
    assert "AV1" not in CONTAINER_SUPPORTED_VIDEO_CODECS["ts"]
    assert CONTAINER_SUPPORTED_VIDEO_CODECS["3gp"] == set()
    assert "opus" in CONTAINER_SUPPORTED_AUDIO_CODECS["webm"]
    assert "aac" not in CONTAINER_SUPPORTED_AUDIO_CODECS["webm"]


def test_apply_container_encode_profile_enforces_muxer_and_mapping():
    ts_args = _apply_container_encode_profile(["-c:v", "libx264"], "ts", action="transcode")
    assert "-f" in ts_args and "mpegts" in ts_args
    assert "-map" in ts_args and "0:v:0" in ts_args

    gp_args = _apply_container_encode_profile(["-c:v", "libx264"], "3gp", action="transcode")
    assert "-f" in gp_args and "3gp" in gp_args
    assert "baseline" in gp_args
    assert "yuv420p" in gp_args
    assert "scale=trunc(iw/2)*2:trunc(ih/2)*2" in " ".join(gp_args)

    m4v_args = _apply_container_encode_profile(["-c:v", "libx264"], "m4v", action="transcode")
    assert "-f" in m4v_args and "ipod" in m4v_args
    assert "yuv420p" in m4v_args


def test_ffmpeg_custom_reencode_pp_av1_aac_to_webm_uses_video_copy_audio_transcode(
    tmp_path, caplog
):
    src = tmp_path / "clip.mkv"
    src.write_bytes(b"src-bytes")
    pp = FFmpegCustomReencodePP(
        downloader=None,
        target_ext="webm",
        ffmpeg_args=["-c:v", "libvpx-vp9", "-c:a", "libopus"],
        force_reencode=False,
        video_codec="auto",
    )
    pp.to_screen = MagicMock()
    pp.run_ffmpeg = MagicMock(
        side_effect=lambda inp, out, opts: Path(out).write_bytes(b"webm-bytes")
    )

    info = {
        "filepath": str(src),
        "ext": "mkv",
        "vcodec": "av01.0.08M.08",
        "acodec": "mp4a.40.2",
        "title": "clip",
    }
    with caplog.at_level(logging.INFO):
        _, out_info = pp.run(info)

    assert Path(out_info["filepath"]).suffix == ".webm"
    call_opts = pp.run_ffmpeg.call_args[0][2]
    assert "-c:v" in call_opts and call_opts[call_opts.index("-c:v") + 1] == "copy"
    assert "-c:a" in call_opts and call_opts[call_opts.index("-c:a") + 1] == "libopus"
    assert pp.last_mode == "video_copy_audio_encode"
    assert any("Copying video stream (-c:v copy)" in r.message for r in caplog.records)


def test_ffmpeg_custom_reencode_pp_emits_skip_telemetry_when_compatible(tmp_path, caplog):
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"src-bytes")
    pp = FFmpegCustomReencodePP(
        downloader=None,
        target_ext="mp4",
        ffmpeg_args=[],
        force_reencode=False,
        video_codec="h264",
    )
    pp.to_screen = MagicMock()
    pp.run_ffmpeg = MagicMock()

    info = {
        "filepath": str(src),
        "ext": "mp4",
        "vcodec": "avc1.640028",
        "acodec": "mp4a.40.2",
    }
    with caplog.at_level(logging.INFO):
        pp.run(info)

    pp.run_ffmpeg.assert_not_called()
    assert pp.last_mode == "skip"
    assert any("Smart passthrough:" in r.message and "skipping re-encode" in r.message for r in caplog.records)


def test_verify_encoded_output_streams_deletes_zero_video_output(tmp_path):
    bad_ts = tmp_path / "corrupt.ts"
    bad_ts.write_bytes(b"corrupt-ts")
    fake_ffprobe = tmp_path / "ffprobe.exe"
    fake_ffprobe.write_text("", encoding="utf-8")

    payload = json.dumps({"streams": [{"codec_type": "audio"}]}).encode("utf-8")
    proc_result = MagicMock(returncode=0, stdout=payload, stderr=b"")

    with (
        patch("ggu_vdod.services.probe.get_default_ffprobe_path", return_value=str(fake_ffprobe)),
        patch("ggu_vdod.conversion.options.subprocess.run", return_value=proc_result),
    ):
        with pytest.raises(PostProcessingError, match="video_streams=0"):
            _verify_encoded_output_streams(str(bad_ts), expect_audio=True)

    assert not bad_ts.exists()


def test_ytdlp_event_logger_forwards_customreencode_diagnostic_logs_without_throttle():
    import time

    emitted: list[str] = []
    logger_wrapper = YTDLPEventLogger(emitted.append)
    logger_wrapper._last_log_time = time.time() + 9999.0  # simulate active throttle window
    logger_wrapper.debug("[CustomReencode] Smart passthrough: skipping re-encode")
    logger_wrapper.debug("[CustomAudioConvert] Re-encoding audio to mp3")

    assert any("Smart passthrough: skipping re-encode" in m for m in emitted)
    assert any("Re-encoding audio to mp3" in m for m in emitted)


# ---------------------------------------------------------------------------
# Workstream 2 — Image Downloader
# ---------------------------------------------------------------------------


def test_is_probable_webpage_url_detects_wikimedia_file_and_gallery_pages():
    assert _is_probable_webpage_url(
        "https://commons.wikimedia.org/wiki/File:Apollo_11_bootprint.jpg"
    )
    assert _is_probable_webpage_url("https://www.flickr.com/photos/projectapolloarchive/12345")
    assert _is_probable_webpage_url("https://www.pixiv.net/en/artworks/98112426")
    assert not _is_probable_webpage_url("https://upload.wikimedia.org/wikipedia/commons/a/b/c.jpg")


def test_extract_wikimedia_file_resolves_mediawiki_imageinfo():
    api_payload = {
        "query": {
            "pages": {
                "123": {
                    "title": "File:Test.jpg",
                    "imageinfo": [
                        {
                            "url": "https://upload.wikimedia.org/wikipedia/commons/a/ab/Test.jpg",
                            "width": 2400,
                            "height": 1800,
                            "mime": "image/jpeg",
                        }
                    ],
                }
            }
        }
    }
    with patch(
        "ggu_vdod.image_downloader.extractors._fetch_json_sync",
        return_value=api_payload,
    ) as mock_get:
        assets = _extract_wikimedia_file(
            "https://commons.wikimedia.org/wiki/File:Test.jpg",
            ImageDownloadOptions(),
            None,
            None,
        )

    assert len(assets) == 1
    assert assets[0].url == "https://upload.wikimedia.org/wikipedia/commons/a/ab/Test.jpg"
    assert assets[0].width == 2400
    wiki_opts = mock_get.call_args[0][1]
    assert "GGU-VDOD" in wiki_opts.user_agent


def test_extract_pixiv_artwork_uses_referer_and_ignores_svg():
    pages_payload = {
        "error": False,
        "body": [
            {
                "urls": {"original": "https://i.pximg.net/img-original/img/1_p0.jpg"},
                "width": 1200,
                "height": 1600,
            }
        ],
    }
    with patch(
        "ggu_vdod.image_downloader.extractors._fetch_json_sync",
        return_value=pages_payload,
    ) as mock_get:
        assets = _extract_pixiv_artwork(
            "https://www.pixiv.net/en/artworks/98112426",
            ImageDownloadOptions(),
            None,
            None,
        )

    assert len(assets) == 1
    assert assets[0].url == "https://i.pximg.net/img-original/img/1_p0.jpg"
    assert assets[0].headers["Referer"] == "https://www.pixiv.net/"
    assert "pixiv.net" in mock_get.call_args[1]["referer"]


def test_parse_html_images_filters_svg_by_default():
    html = """
    <html><body>
      <img src="/assets/logo.svg" />
      <img src="/media/photo.jpg" width="800" height="600" />
    </body></html>
    """
    assets_default = parse_html_images(html, "https://example.com/")
    assert [a.url for a in assets_default] == ["https://example.com/media/photo.jpg"]

    assets_with_svg = parse_html_images(html, "https://example.com/", allow_svg=True)
    assert len(assets_with_svg) == 2


def test_validate_downloaded_image_payload_blocks_html_json_svg_and_accepts_magic(tmp_path):
    html_file = tmp_path / "bad.jpg"
    html_file.write_bytes(b"<!DOCTYPE html><html><body>Login</body></html>")
    ok, _, reason = validate_downloaded_image_payload(html_file, content_type="text/html")
    assert not ok
    assert "HTML" in reason or "content-type" in reason.lower()

    svg_file = tmp_path / "icon.svg"
    svg_file.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>')
    ok_svg_blocked, _, _ = validate_downloaded_image_payload(
        svg_file, content_type="image/svg+xml", allow_svg=False
    )
    assert not ok_svg_blocked

    ok_svg_allowed, ext_svg, _ = validate_downloaded_image_payload(
        svg_file, content_type="image/svg+xml", allow_svg=True
    )
    assert ok_svg_allowed and ext_svg == "svg"

    png_file = tmp_path / "good.png"
    Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(png_file, format="PNG")
    ok_png, ext_png, _ = validate_downloaded_image_payload(png_file, content_type="image/png")
    assert ok_png and ext_png == "png"
    assert detect_magic_image_ext(png_file.read_bytes()[:32]) == "png"


def test_image_downloader_rejects_html_payload_without_saving_file(tmp_path):
    downloader = ImageDownloader()
    opts = ImageDownloadOptions(output_dir=tmp_path, probe_head=False)
    asset = ImageAsset(url="https://example.com/fake.jpg", title="fake")

    def fake_stream(url, headers, part_path, a, timeout, verify_ssl):
        payload = b"<html><body>Patreon Locked</body></html>"
        Path(part_path).write_bytes(payload)
        return hashlib.sha256(payload).hexdigest(), "text/html", len(payload)

    async def _run():
        sem = asyncio.Semaphore(1)
        with patch.object(downloader, "_stream_to_part_urllib_sync", side_effect=fake_stream):
            return await downloader._download_single(asset, opts, sem)

    res = asyncio.run(_run())
    assert res.status != "downloaded"
    assert "html" in res.error.lower() or "non-image" in res.error.lower()
    assert [p for p in tmp_path.glob("*") if p.is_file()] == []


# ---------------------------------------------------------------------------
# Workstream 3 — Universal Converter
# ---------------------------------------------------------------------------


def test_cur_writer_produces_valid_pillow_verifiable_cursor(tmp_path):
    src = tmp_path / "icon.png"
    dst = tmp_path / "icon.cur"
    Image.new("RGBA", (128, 128), (255, 40, 20, 200)).save(src, format="PNG")

    with Image.open(src) as frame:
        _save_cur(frame, dst, hotspot_x=4, hotspot_y=8)

    data = dst.read_bytes()
    reserved, img_type, count = struct.unpack("<HHH", data[:6])
    assert (reserved, img_type, count) == (0, 2, 1)

    with Image.open(dst) as cur:
        cur.verify()
    with Image.open(dst) as cur2:
        cur2.load()
        assert cur2.size == (128, 128)


def test_ffmpeg_handler_video_audio_profiles_and_raw_input_args(tmp_path):
    encoders = frozenset(
        {
            "libx265",
            "libvpx-vp9",
            "roqvideo",
            "roq_dpcm",
            "flv1",
            "libmp3lame",
            "amv",
            "adpcm_ima_amv",
            "dnxhd",
            "dca",
            "tta",
            "libspeex",
            "libgsm",
        }
    )
    assert "-f" in _cpu_video_encode_args("hevc", available_encoders=encoders)
    assert "ivf" in _cpu_video_encode_args("ivf", available_encoders=encoders)
    roq = _cpu_video_encode_args("roq", available_encoders=encoders)
    assert "roqvideo" in roq and "256:256" in " ".join(roq)
    amv = _cpu_video_encode_args("amv", available_encoders=encoders)
    assert "amv" in amv and "160:128" in " ".join(amv) and "-block_size" in amv
    dnx = _cpu_video_encode_args("dnxhd", available_encoders=encoders)
    assert "dnxhr_sq" in dnx and "-an" in dnx

    for audio_ext in ("dts", "tta", "spx", "gsm", "voc", "alaw"):
        args = _audio_encode_args(audio_ext, available_encoders=encoders)
        assert "-crf" not in args
        assert "-f" in args

    with pytest.raises(RuntimeError, match="not compiled in"):
        _audio_encode_args("spx", available_encoders=frozenset({"aac"}))

    assert {"s16le", "f32le", "pcm", "alaw"}.issubset(RAW_AUDIO_INPUT_ARGS)
    src_raw = tmp_path / "sample.s16le"
    src_raw.write_bytes(b"\x00\x00" * 100)
    cmd = _build_base_cmd("ffmpeg", src_raw, input_args=_raw_audio_input_args("s16le"))
    assert cmd.index("-f") < cmd.index("-i")
    assert cmd.index("-ar") < cmd.index("-i")


def test_ffmpeg_handler_discovers_pass_b_asymmetric_edges():
    registry = get_default_registry()
    handler = FFmpegHandler()
    with (
        patch(
            "ggu_vdod.converter.handlers.ffmpeg_handler._resolve_ffmpeg_exe",
            return_value="ffmpeg",
        ),
        patch(
            "ggu_vdod.converter.handlers.ffmpeg_handler._probe_ffmpeg_formats_cached",
            return_value=(
                frozenset({"mp4", "mkv", "opus", "m4b", "mp2", "vob", "f4v", "s16le", "f32le", "pcm", "alaw", "wav"}),
                frozenset({"mp4", "mkv", "wav"}),
            ),
        ),
        patch(
            "ggu_vdod.converter.handlers.ffmpeg_handler._probe_ffmpeg_encoders_cached",
            return_value=frozenset({"libx264", "aac", "pcm_s16le", "libmp3lame", "libopus"}),
        ),
    ):
        edges = {(e.src, e.dst) for e in handler.discover_edges(registry)}

    for pair in (
        ("opus", "wav"),
        ("m4b", "wav"),
        ("mp2", "wav"),
        ("vob", "mp4"),
        ("f4v", "mp4"),
        ("s16le", "wav"),
        ("f32le", "wav"),
        ("pcm", "wav"),
        ("alaw", "wav"),
    ):
        assert pair in edges


def test_font_handler_woff_header_length_exact_and_no_fake_otf(tmp_path):
    raw_table = b"\x00\x01\x00\x00" + (b"\x11" * 50)
    checksum = 0x12345678
    num_tables = 1
    sfnt_header = struct.pack(">IHHHH", 0x00010000, num_tables, 16, 0, 0)
    table_offset = 12 + 16 * num_tables
    table_record = struct.pack(">4sIII", b"head", checksum, table_offset, len(raw_table))
    padded_table = raw_table + b"\x00" * ((4 - (len(raw_table) % 4)) % 4)
    sfnt = sfnt_header + table_record + padded_table

    woff = _sfnt_to_woff(sfnt)
    sig, flavor, declared_len, n_tables = struct.unpack(">4s4sIH", woff[:14])
    assert sig == b"wOFF"
    assert flavor == b"\x00\x01\x00\x00"
    assert n_tables == 1
    assert declared_len == len(woff)
    assert len(woff) % 4 == 0
    assert _woff_to_sfnt(woff)[:4] == b"\x00\x01\x00\x00"

    ttf_path = tmp_path / "sample.ttf"
    otf_path = tmp_path / "sample.otf"
    ttf_path.write_bytes(sfnt)
    handler = FontHandler()
    ctx = ConversionContext(
        src_path=ttf_path,
        dst_path=otf_path,
        src_ext="ttf",
        dst_ext="otf",
        sandbox_dir=tmp_path,
    )
    with patch("ggu_vdod.converter.handlers.font_handler._has_module", return_value=False):
        with pytest.raises(RuntimeError, match="fontTools"):
            handler.convert(ctx)
    assert not otf_path.exists()


def test_model3d_zero_triangle_stl_blocked_and_xyz_to_stl_has_no_route(tmp_path):
    bad_stl = tmp_path / "empty.stl"
    with pytest.raises(ConversionError, match="0 faces/triangles"):
        _write_stl_binary(bad_stl, [(0.0, 0.0, 0.0)], [])
    assert not bad_stl.exists()

    xyz_path = tmp_path / "cloud.xyz"
    xyz_path.write_text("0.0 0.0 0.0\n1.0 0.0 0.0\n0.0 1.0 0.0\n", encoding="utf-8")
    out_stl = tmp_path / "cloud.stl"
    handler = Model3DHandler()
    ctx = ConversionContext(
        src_path=xyz_path,
        dst_path=out_stl,
        src_ext="xyz",
        dst_ext="stl",
        sandbox_dir=tmp_path,
    )
    with pytest.raises(ConversionError, match="0 faces/triangles"):
        handler.convert(ctx)
    assert not out_stl.exists()

    converter = get_universal_converter(refresh=True)
    assert converter.find_route("xyz", "stl") is None
    assert converter.find_route("xyz", "ply") is not None


def test_build_gpu_reencode_args_strips_pix_fmt_for_qsv_mov_and_m4v():
    from ggu_vdod.conversion.options import build_gpu_reencode_args
    from ggu_vdod.converter.hardware import ComputeDevice

    qsv_dev = ComputeDevice(
        device_id="qsv:0",
        gpu_index=0,
        name="Intel UHD",
        vendor="intel",
        backend="qsv",
        encoders={"h264": "h264_qsv"},
        hwaccel_args=("-hwaccel", "qsv"),
        display_label="Intel UHD (QSV)",
        short_tag="QSV",
        encoder_args=(),
    )
    mov_cpu = _apply_container_encode_profile(["-c:v", "libx264", "-c:a", "aac"], "mov", action="transcode")
    assert "-pix_fmt" in mov_cpu
    hw_in, hw_out, hw_enc = build_gpu_reencode_args(mov_cpu, "mov", qsv_dev)
    assert hw_enc == "h264_qsv"
    assert hw_in == ["-hwaccel", "qsv"]
    assert "-pix_fmt" not in hw_out
    assert "-f" in hw_out and "mov" in hw_out


def test_fetch_html_sync_retries_curl_cffi_on_401_with_chrome131():
    import httpx
    from ggu_vdod.image_downloader.extractors import _fetch_html_sync

    req = httpx.Request("GET", "https://unsplash.com/photos/test")
    resp_401 = httpx.Response(401, request=req, text="Anubis challenge")
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.get.return_value = resp_401

    cf_resp = MagicMock()
    cf_resp.headers = {"content-type": "text/html"}
    cf_resp.text = "<html><img src='https://images.unsplash.com/photo-1'/></html>"
    cf_resp.url = "https://unsplash.com/photos/test"

    with (
        patch("httpx.Client", return_value=fake_client),
        patch("curl_cffi.requests.get", return_value=cf_resp) as mock_cf,
    ):
        final_url, ctype, text = _fetch_html_sync("https://unsplash.com/photos/test", ImageDownloadOptions())

    assert "images.unsplash.com" in text
    assert "text/html" in ctype
    assert mock_cf.call_args.kwargs["impersonate"] == "chrome131"


def test_extract_tier1_gallery_dl_passes_range_limit():
    from ggu_vdod.image_downloader.extractors import _extract_tier1_gallery_dl

    proc = MagicMock()
    proc.poll.return_value = 0
    proc.returncode = 0
    proc.communicate.return_value = ("[]", "")

    with (
        patch("ggu_vdod.image_downloader.extractors.shutil.which", return_value="gallery-dl"),
        patch("ggu_vdod.image_downloader.extractors.subprocess.Popen", return_value=proc) as mock_popen,
    ):
        _extract_tier1_gallery_dl(
            "https://www.flickr.com/photos/projectapolloarchive",
            ImageDownloadOptions(max_assets_per_url=5),
            None,
            None,
        )

    cmd = mock_popen.call_args[0][0]
    assert "--range" in cmd
    assert cmd[cmd.index("--range") + 1] == "1-10"


def test_image_downloader_rejects_svg_asset_from_gallery_page(tmp_path):
    downloader = ImageDownloader()
    opts = ImageDownloadOptions(output_dir=tmp_path, probe_head=False, save_as="original")
    asset = ImageAsset(
        url="https://www.pixiv.net/assets/logo.svg",
        source_url="https://www.pixiv.net/en/artworks/98112426",
        ext="svg",
        title="logo",
    )

    def fake_stream(url, headers, part_path, a, timeout, verify_ssl):
        payload = b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'
        Path(part_path).write_bytes(payload)
        return hashlib.sha256(payload).hexdigest(), "image/svg+xml", len(payload)

    async def _run():
        sem = asyncio.Semaphore(1)
        with patch.object(downloader, "_stream_to_part_urllib_sync", side_effect=fake_stream):
            return await downloader._download_single(asset, opts, sem)

    res = asyncio.run(_run())
    assert res.status != "downloaded"
    assert "svg" in res.error.lower()
    assert [p for p in tmp_path.glob("*") if p.is_file()] == []


def test_ffmpeg_handler_discovers_swf_when_encoder_is_named_flv():
    registry = get_default_registry()
    handler = FFmpegHandler()
    with (
        patch(
            "ggu_vdod.converter.handlers.ffmpeg_handler._resolve_ffmpeg_exe",
            return_value="ffmpeg",
        ),
        patch(
            "ggu_vdod.converter.handlers.ffmpeg_handler._probe_ffmpeg_formats_cached",
            return_value=(frozenset({"mp4"}), frozenset({"mp4", "swf"})),
        ),
        patch(
            "ggu_vdod.converter.handlers.ffmpeg_handler._probe_ffmpeg_encoders_cached",
            return_value=frozenset({"libx264", "aac", "flv", "libmp3lame"}),
        ),
    ):
        edges = {(e.src, e.dst) for e in handler.discover_edges(registry)}

    assert ("mp4", "swf") in edges


def test_extract_images_artstation_falls_back_to_gallery_dl_before_html_scrape():
    from ggu_vdod.image_downloader.extractors import extract_images

    gdl_assets = [
        ImageAsset(url="https://cdna.artstation.com/p/assets/1.jpg", engine="gallery-dl"),
        ImageAsset(url="https://cdna.artstation.com/p/assets/2.jpg", engine="gallery-dl"),
    ]
    with (
        patch("ggu_vdod.image_downloader.extractors._extract_artstation_artwork", return_value=[]),
        patch("ggu_vdod.image_downloader.extractors._extract_tier1_gallery_dl", return_value=gdl_assets) as mock_gdl,
        patch("ggu_vdod.image_downloader.extractors._extract_tier2_smart_scrape") as mock_scrape,
        patch(
            "ggu_vdod.image_downloader.extractors.detect_image_engines",
            return_value={"gallery_dl": True, "httpx": True, "curl_cffi": True, "yt_dlp": True, "pillow": True},
        ),
    ):
        found = extract_images(["https://www.artstation.com/artwork/WBd4dv"], ImageDownloadOptions(engine="auto"))

    assert len(found) == 2
    assert mock_gdl.called
    mock_scrape.assert_not_called()
