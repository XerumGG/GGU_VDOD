"""Step 1B isolation tests: unique conversion staging, per-job temp dirs, FFmpeg PID tracking, and isolated Mailpit."""

from email.message import EmailMessage
import os
from pathlib import Path
import re
import signal
import smtplib
import sys
import threading
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.auth.mailpit import EmbeddedMailpitServer, MailpitClient, _EmbeddedMailpitHandler  # noqa: E402
from ggu_vdod.config import paths as config_paths  # noqa: E402
from ggu_vdod.conversion.options import (  # noqa: E402
    FFmpegCustomAudioConvertPP,
    FFmpegCustomReencodePP,
    clean_video_sidecars,
    output_template,
)
import ggu_vdod.download.engine as engine_module  # noqa: E402
from ggu_vdod.download.engine import (  # noqa: E402
    DownloadCancelled,
    DownloadEngine,
    kill_own_ffmpeg_children,
    register_ffmpeg_pid,
    unregister_ffmpeg_pid,
)


class _FakeYDLBase:
    def __init__(self, options):
        self.options = options
        self.params = options
        self.postprocessors = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def add_post_processor(self, postprocessor):
        self.postprocessors.append(postprocessor)


@pytest.fixture(autouse=True)
def _clean_global_tracking():
    with engine_module._TRACKED_PIDS_LOCK:
        engine_module._TRACKED_FFMPEG_PIDS.clear()
        engine_module._TRACKED_FFMPEG_JOBS.clear()
    EmbeddedMailpitServer.stop()
    with _EmbeddedMailpitHandler._messages_lock:
        _EmbeddedMailpitHandler.captured_messages.clear()
    yield
    with engine_module._TRACKED_PIDS_LOCK:
        engine_module._TRACKED_FFMPEG_PIDS.clear()
        engine_module._TRACKED_FFMPEG_JOBS.clear()
    EmbeddedMailpitServer.stop()
    with _EmbeddedMailpitHandler._messages_lock:
        _EmbeddedMailpitHandler.captured_messages.clear()


# ---------------------------------------------------------------------------
# 1. Process+Job Unique .ggu-conv. Naming & Scoped Sidecar Cleanup
# ---------------------------------------------------------------------------


def test_custom_pps_generate_unique_pid_job_temp_conv_names(tmp_path):
    vid_src = tmp_path / "clip.webm"
    vid_src.write_bytes(b"video-src")
    vid_outs: list[str] = []

    pp_vid = FFmpegCustomReencodePP(None, "mp4", ["-c:v", "libx264", "-c:a", "aac"])
    pp_vid.to_screen = lambda *_a, **_kw: None

    def fake_vid_ffmpeg(_in, out, _args):
        vid_outs.append(out)
        Path(out).write_bytes(b"encoded-mp4")

    pp_vid.run_ffmpeg = fake_vid_ffmpeg
    pp_vid.run({"filepath": str(vid_src), "ext": "webm"})

    # Run a second conversion with the same stem in the same folder
    vid_src2 = tmp_path / "clip.mkv"
    vid_src2.write_bytes(b"video-src-2")
    pp_vid.run({"filepath": str(vid_src2), "ext": "mkv"})

    assert len(vid_outs) == 2
    assert vid_outs[0] != vid_outs[1]
    pid = os.getpid()
    pattern = re.compile(rf"^clip\.{pid}\.[0-9a-f]{{6}}\.ggu-conv\.mp4$")
    for out_path in vid_outs:
        assert pattern.match(os.path.basename(out_path))
    assert (tmp_path / "clip.mp4").is_file()
    assert (tmp_path / "clip (1).mp4").is_file()

    aud_src = tmp_path / "song.webm"
    aud_src.write_bytes(b"audio-src")
    aud_outs: list[str] = []
    pp_aud = FFmpegCustomAudioConvertPP(None, "mp3", ["-vn", "-c:a", "libmp3lame"])
    pp_aud.to_screen = lambda *_a, **_kw: None
    pp_aud.run_ffmpeg = lambda _in, out, _args: (aud_outs.append(out), Path(out).write_bytes(b"encoded-mp3"))
    pp_aud.run({"filepath": str(aud_src), "ext": "webm"})

    assert len(aud_outs) == 1
    assert re.match(rf"^song\.{pid}\.[0-9a-f]{{6}}\.ggu-conv\.mp3$", os.path.basename(aud_outs[0]))
    assert (tmp_path / "song.mp3").is_file()


def test_concurrent_same_stem_conversions_never_collide(tmp_path):
    dir_a = tmp_path / "job_a"
    dir_b = tmp_path / "job_b"
    dir_a.mkdir()
    dir_b.mkdir()
    # Both use a shared output directory with identically named input stems copied per worker
    src1 = tmp_path / "shared.webm"
    src2 = tmp_path / "shared.mkv"
    src1.write_bytes(b"src1")
    src2.write_bytes(b"src2")

    barrier = threading.Barrier(2)
    observed_temp_paths: list[str] = []
    lock = threading.Lock()

    def run_worker(src_path: Path):
        pp = FFmpegCustomReencodePP(None, "mp4", ["-c:v", "libx264"])
        pp.to_screen = lambda *_a, **_kw: None

        def fake_ffmpeg(_in, out, _args):
            with lock:
                observed_temp_paths.append(out)
            Path(out).write_bytes(b"payload")
            barrier.wait(timeout=3.0)
            assert Path(out).is_file()

        pp.run_ffmpeg = fake_ffmpeg
        pp.run({"filepath": str(src_path), "ext": src_path.suffix.lstrip(".")})

    t1 = threading.Thread(target=run_worker, args=(src1,))
    t2 = threading.Thread(target=run_worker, args=(src2,))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert len(observed_temp_paths) == 2
    assert observed_temp_paths[0] != observed_temp_paths[1]


def test_clean_video_sidecars_preserves_work_dirs_foreign_pid_and_sibling_parts(tmp_path):
    done_file = tmp_path / "done.mp4"
    done_frag = tmp_path / "done.f251.webm"
    own_conv = tmp_path / f"done.{os.getpid()}.112233.ggu-conv.mp4"
    foreign_conv = tmp_path / "done.999999.aabbcc.ggu-conv.mp4"
    sibling_part = tmp_path / "other_job.mp4.part"
    sibling_ytdl = tmp_path / "other_job.mp4.ytdl"
    sibling_work = tmp_path / ".ggu_work_999999_deadbeef"
    sibling_work.mkdir()
    sibling_work_part = sibling_work / "done.mp4.part"
    sibling_work_conv = sibling_work / "done.999999.ddeeff.ggu-conv.mp4"

    for p in (
        done_file,
        done_frag,
        own_conv,
        foreign_conv,
        sibling_part,
        sibling_ytdl,
        sibling_work_part,
        sibling_work_conv,
    ):
        p.write_bytes(b"data")

    removed = clean_video_sidecars(
        str(tmp_path),
        started_at=0,
        target_ext="mp4",
        protected_paths=[str(done_file)],
        allowed_stems={"done"},
        owner_pid=os.getpid(),
    )

    assert removed == 2
    assert done_file.is_file()
    assert not done_frag.exists()
    assert not own_conv.exists()
    assert foreign_conv.is_file()
    assert sibling_part.is_file()
    assert sibling_ytdl.is_file()
    assert sibling_work_part.is_file()
    assert sibling_work_conv.is_file()


# ---------------------------------------------------------------------------
# 2. Per-Job Temp Staging Directory & Sibling .part Preservation
# ---------------------------------------------------------------------------


def test_process_url_uses_isolated_temp_dir_and_keeps_sibling_parts(tmp_path):
    sibling_part = tmp_path / "other_active.mp4.part"
    sibling_ytdl = tmp_path / "other_active.mp4.ytdl"
    sibling_part.write_bytes(b"in-progress-part")
    sibling_ytdl.write_bytes(b"in-progress-ytdl")

    sibling_staging = tmp_path / ".ggu_work_999999_1234abcd"
    sibling_staging.mkdir()
    sibling_staging_part = sibling_staging / "other.mp4.part"
    sibling_staging_part.write_bytes(b"staging-part")

    observed = {}

    class FakeYDL(_FakeYDLBase):
        def extract_info(self, _url, download=False):
            observed["options"] = dict(self.options)
            temp_dir = self.options["paths"]["temp"]
            observed["temp_existed_during_run"] = os.path.isdir(temp_dir)
            (Path(temp_dir) / "fragment.part").write_bytes(b"tmp")
            (tmp_path / "my_clip.f251.webm").write_bytes(b"frag")
            target = tmp_path / "my_clip.mp4"
            target.write_bytes(os.urandom(40 * 1024))
            return {"title": "My Clip", "filepath": str(target)}

    class FakeYTDLP:
        YoutubeDL = FakeYDL

    orig = engine_module.yt_dlp
    engine_module.yt_dlp = FakeYTDLP
    try:
        with mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
            settings = {
                "format": "video",
                "output_format": "MP4",
                "output_dir": str(tmp_path),
                "clean_sidecars": True,
            }
            engine = DownloadEngine(settings)
            engine.process_url("https://example.invalid/v", settings)
    finally:
        engine_module.yt_dlp = orig

    opts = observed["options"]
    assert observed["temp_existed_during_run"] is True
    assert opts["outtmpl"] == output_template(settings, str(tmp_path), "mp4")
    assert opts["paths"]["home"] == str(tmp_path)
    assert os.path.basename(opts["paths"]["temp"]).startswith(f".ggu_work_{os.getpid()}_")
    assert not os.path.exists(opts["paths"]["temp"])
    assert not (tmp_path / "my_clip.f251.webm").exists()
    assert sibling_part.is_file()
    assert sibling_ytdl.is_file()
    assert sibling_staging_part.is_file()


def test_process_url_cleans_job_temp_dir_on_failure_and_cancel(tmp_path):
    sibling_part = tmp_path / "other.mp4.part"
    sibling_part.write_bytes(b"keep")
    captured_temps: list[str] = []

    class FailYDL(_FakeYDLBase):
        def extract_info(self, _url, download=False):
            temp_dir = self.options["paths"]["temp"]
            captured_temps.append(temp_dir)
            (Path(temp_dir) / "partial.part").write_bytes(b"x")
            raise RuntimeError("boom")

    class FailYTDLP:
        YoutubeDL = FailYDL

    orig = engine_module.yt_dlp
    engine_module.yt_dlp = FailYTDLP
    try:
        engine = DownloadEngine({})
        with pytest.raises(RuntimeError, match="boom"):
            engine.process_url(
                "https://example.invalid/fail",
                {"format": "video", "output_format": "MP4", "output_dir": str(tmp_path)},
            )
    finally:
        engine_module.yt_dlp = orig

    assert len(captured_temps) == 1
    assert not os.path.exists(captured_temps[0])
    assert sibling_part.is_file()


def test_resolve_final_file_ignores_ggu_work_staging_dirs(tmp_path):
    staging = tmp_path / ".ggu_work_999999_abcdef01"
    staging.mkdir()
    staged_file = staging / "newer.mp4"
    staged_file.write_bytes(os.urandom(40 * 1024))
    real_file = tmp_path / "actual.mp4"
    real_file.write_bytes(os.urandom(40 * 1024))

    resolved = DownloadEngine._resolve_final_file({}, str(tmp_path), 0, "mp4")
    assert resolved == str(real_file)


# ---------------------------------------------------------------------------
# 3. FFmpeg PID Tracking & Cross-Platform / Job-Scoped Cleanup
# ---------------------------------------------------------------------------


def test_register_and_unregister_ffmpeg_pid():
    for bad in (0, -1, True, False, None, "123"):
        register_ffmpeg_pid(bad)  # type: ignore[arg-type]
    assert engine_module._TRACKED_FFMPEG_PIDS == set()

    register_ffmpeg_pid(51234, job_id="job-a")
    assert 51234 in engine_module._TRACKED_FFMPEG_PIDS
    assert engine_module._TRACKED_FFMPEG_JOBS[51234] == "job-a"
    unregister_ffmpeg_pid(51234)
    assert 51234 not in engine_module._TRACKED_FFMPEG_PIDS
    assert 51234 not in engine_module._TRACKED_FFMPEG_JOBS


def test_kill_own_ffmpeg_children_cross_platform_and_only_tracked(monkeypatch):
    # POSIX path: SIGTERM sent only to scoped/tracked PIDs
    posix_killed: list[tuple[int, int]] = []
    monkeypatch.setattr(engine_module.sys, "platform", "linux")
    monkeypatch.setattr(engine_module.os, "kill", lambda pid, sig: posix_killed.append((pid, sig)))

    register_ffmpeg_pid(41001, job_id="job-1")
    register_ffmpeg_pid(41002, job_id="job-2")
    killed_j1 = kill_own_ffmpeg_children(job_id="job-1", only_tracked=True)
    assert killed_j1 == 1
    assert posix_killed == [(41001, signal.SIGTERM)]
    assert 41002 in engine_module._TRACKED_FFMPEG_PIDS

    killed_rest = kill_own_ffmpeg_children(only_tracked=True)
    assert killed_rest == 1
    assert posix_killed == [(41001, signal.SIGTERM), (41002, signal.SIGTERM)]
    assert engine_module._TRACKED_FFMPEG_PIDS == set()

    # Windows path: only_tracked=True & job_pid=X must NOT kill unrelated DeepMediaInspectorDialog probe (55555)
    win_killed: list[int] = []
    monkeypatch.setattr(engine_module.sys, "platform", "win32")
    monkeypatch.setattr(engine_module, "_terminate_win32_pid", lambda pid: win_killed.append(pid) or True)
    monkeypatch.setattr(
        engine_module,
        "_win32_child_ffmpeg_pids",
        lambda root: [55555] if root == os.getpid() else [],
    )

    register_ffmpeg_pid(42001)
    register_ffmpeg_pid(42002)
    killed_job = kill_own_ffmpeg_children(job_pid=42001)
    assert killed_job == 1
    assert win_killed == [42001]
    assert 42002 in engine_module._TRACKED_FFMPEG_PIDS

    killed_tracked = kill_own_ffmpeg_children(only_tracked=True)
    assert killed_tracked == 1
    assert win_killed == [42001, 42002]
    assert 55555 not in win_killed

    # Default only_tracked=False still sweeps direct win32 child ffmpeg/ffprobe processes
    killed_all = kill_own_ffmpeg_children()
    assert killed_all == 1
    assert win_killed == [42001, 42002, 55555]


def test_process_url_wires_ytdlp_popen_pid_tracking_and_cancels_only_job_ffmpeg(tmp_path, monkeypatch):
    killed_pids: list[int] = []
    monkeypatch.setattr(engine_module, "_terminate_pid", lambda pid: killed_pids.append(pid) or True)
    monkeypatch.setattr(engine_module, "_win32_child_ffmpeg_pids", lambda _root: [88001])

    tracked_snapshots: list[set[int]] = []

    class FakeYTPopen:
        def __init__(self, args, **_kwargs):
            self.args = args
            self.pid = 77001 if "finished.mp4" in str(args) else 77002
            self.returncode = None

        def wait(self, *_args, **_kwargs):
            tracked_snapshots.append(set(engine_module._TRACKED_FFMPEG_PIDS))
            self.returncode = 0
            return 0

        def communicate(self, *_args, **_kwargs):
            self.returncode = 0
            return b"", b""

        def poll(self):
            return self.returncode

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeUtils:
        Popen = FakeYTPopen

    cancelled_flag = [False]

    class FakeYDL(_FakeYDLBase):
        def extract_info(self, _url, download=False):
            # 1. Completed ffmpeg process registers during run and unregisters on wait()
            proc_done = FakeUtils.Popen(["ffmpeg", "-y", "finished.mp4"])
            proc_done.wait()
            assert 77001 not in engine_module._TRACKED_FFMPEG_PIDS

            # 2. Active ffmpeg process when cancellation triggers
            FakeUtils.Popen(["C:/tools/ffmpeg.exe", "-y", "active.mp4"])
            assert 77002 in engine_module._TRACKED_FFMPEG_PIDS
            cancelled_flag[0] = True
            raise DownloadCancelled("User cancelled")

    class FakeYTDLP:
        YoutubeDL = FakeYDL
        utils = FakeUtils

    orig = engine_module.yt_dlp
    engine_module.yt_dlp = FakeYTDLP
    try:
        engine = DownloadEngine({}, cancel=lambda: cancelled_flag[0])
        with pytest.raises(DownloadCancelled):
            engine.process_url(
                "https://example.invalid/cancel",
                {"format": "video", "output_format": "MP4", "output_dir": str(tmp_path)},
            )
    finally:
        engine_module.yt_dlp = orig

    assert 77001 in tracked_snapshots[0]
    assert killed_pids == [77002]
    assert 88001 not in killed_pids
    assert engine_module._TRACKED_FFMPEG_PIDS == set()


# ---------------------------------------------------------------------------
# 4. Ephemeral EmbeddedMailpitServer & Isolated Multi-Instance MailpitClient
# ---------------------------------------------------------------------------


def test_embedded_mailpit_ephemeral_fallback_and_isolated_ram_inboxes():
    default_srv = EmbeddedMailpitServer()
    assert default_srv._default_port == 8025
    assert default_srv.server_url is None

    srv1 = EmbeddedMailpitServer(port=0, smtp_port=0)
    assert srv1.start_if_needed() is True
    assert srv1.http_port and srv1.http_port > 0
    assert srv1.smtp_port and srv1.smtp_port > 0
    assert srv1.server_url == f"http://127.0.0.1:{srv1.http_port}"

    # Strict bind against srv1's occupied HTTP port must fail instead of hijacking
    srv_strict = EmbeddedMailpitServer(port=srv1.http_port, smtp_port=0, allow_ephemeral=False)
    assert srv_strict.start_if_needed() is False

    # Ephemeral fallback succeeds on fresh HTTP+SMTP ports
    srv2 = EmbeddedMailpitServer(port=srv1.http_port, smtp_port=srv1.smtp_port, allow_ephemeral=True)
    try:
        assert srv2.start_if_needed() is True
        assert srv2.http_port != srv1.http_port
        assert srv2.smtp_port != srv1.smtp_port
        assert srv2.server_url != srv1.server_url

        c1 = MailpitClient(srv1.server_url)
        c2 = MailpitClient(srv2.server_url)
        assert c1.is_server_running() is True
        assert c2.is_server_running() is True
        assert c1.smtp_port == srv1.smtp_port
        assert c2.smtp_port == srv2.smtp_port

        c1.send_message("a@staging.local", "u1@local", "Only In Server 1", text="https://staging.local/verify?t=1")
        c2.send_message("b@staging.local", "u2@local", "Only In Server 2", text="https://staging.local/verify?t=2")

        smtp_msg = EmailMessage()
        smtp_msg["From"] = "smtp2@staging.local"
        smtp_msg["To"] = "u2@local"
        smtp_msg["Subject"] = "SMTP Server 2"
        smtp_msg.set_content("Token: https://app.test/activate?t=smtp2")
        with smtplib.SMTP("127.0.0.1", srv2.smtp_port, timeout=3) as smtp:
            smtp.send_message(smtp_msg)

        msgs1 = [m["Subject"] for m in c1.list_messages()]
        msgs2 = [m["Subject"] for m in c2.list_messages()]
        assert msgs1 == ["Only In Server 1"]
        assert set(msgs2) == {"Only In Server 2", "SMTP Server 2"}

        # Clearing srv2's inbox leaves srv1's inbox untouched
        assert c2.delete_all_messages() is True
        assert c2.list_messages() == []
        assert [m["Subject"] for m in c1.list_messages()] == ["Only In Server 1"]
    finally:
        srv2.stop()
        srv1.stop()

    assert srv1.server_url is None
    assert srv1.http_port is None
    assert srv1.smtp_port is None


def test_mailpit_client_isolated_mode_does_not_probe_or_hijack_8025():
    probed_urls: list[str] = []
    orig_probe = MailpitClient._probe_url

    def spy_probe(url: str):
        probed_urls.append(url)
        return orig_probe(url)

    client = MailpitClient(isolated=True)
    try:
        with mock.patch.object(MailpitClient, "_probe_url", side_effect=spy_probe):
            assert client.is_server_running() is True
        assert all(":8025" not in u for u in probed_urls)
        assert client.base_url.startswith("http://127.0.0.1:")
        assert not client.base_url.endswith(":8025")
        assert client.smtp_port and client.smtp_port > 0
        assert client.send_message("x@staging.local", "y@local", "Isolated Profile Mail", text="hi") is not None
        assert len(client.list_messages()) == 1
        assert _EmbeddedMailpitHandler.captured_messages == []
    finally:
        client.close()


def test_mailpit_client_auto_isolates_when_profile_is_active():
    prev_profile = config_paths.get_active_profile() if hasattr(config_paths, "get_active_profile") else ""
    set_profile = getattr(config_paths, "set_active_profile", None)
    if not callable(set_profile):
        pytest.skip("config.paths.set_active_profile not present")

    client = None
    probed_urls: list[str] = []
    orig_probe = MailpitClient._probe_url

    def spy_probe(url: str):
        probed_urls.append(url)
        return orig_probe(url)

    try:
        set_profile("isolated_qa")
        client = MailpitClient()
        with mock.patch.object(MailpitClient, "_probe_url", side_effect=spy_probe):
            assert client.is_server_running() is True
        assert all(":8025" not in u for u in probed_urls)
        assert not client.base_url.endswith(":8025")
    finally:
        if client is not None:
            client.close()
        set_profile(prev_profile or None)
