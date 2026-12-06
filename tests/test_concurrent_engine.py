"""Offline unit tests for DownloadEngine concurrency, bandwidth limit, telemetry, and pause/resume."""

from __future__ import annotations

import os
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

from ggu_vdod.core.archive_db import ArchiveDB  # noqa: E402
import ggu_vdod.download.engine as engine_module  # noqa: E402
from ggu_vdod.download.engine import DownloadEngine, compute_worker_ratelimit  # noqa: E402
from ggu_vdod.download.model import DownloadJob, JobStatus  # noqa: E402


def test_download_job_has_stable_job_id_and_roundtrips():
    job = DownloadJob(url="https://example.invalid/v1", title="Video 1")
    assert isinstance(job.job_id, str) and len(job.job_id) > 0

    snap = job.snapshot()
    assert snap["job_id"] == job.job_id

    restored = DownloadJob.from_dict(job.to_dict())
    assert restored.job_id == job.job_id
    assert restored.url == job.url


def test_compute_worker_ratelimit_formula_and_floor():
    assert compute_worker_ratelimit(0, 3) is None
    assert compute_worker_ratelimit(-50, 2) is None
    assert compute_worker_ratelimit(True, 2) is None  # type: ignore[arg-type]
    assert compute_worker_ratelimit(1000, 2) == 512000
    assert compute_worker_ratelimit(600, 3) == (600 * 1024) // 3
    # Minimum 32 KB/s floor per worker
    assert compute_worker_ratelimit(50, 3) == 32 * 1024
    assert compute_worker_ratelimit(10, 0) == 32 * 1024


def test_parallel_worker_execution_with_max_concurrent_3():
    barrier = threading.Barrier(3, timeout=3.0)
    lock = threading.Lock()
    active = 0
    peak_active = 0
    started_urls: list[str] = []

    engine = DownloadEngine({"format": "video", "max_concurrent_downloads": 3})

    def fake_process(url, _settings):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            started_urls.append(url)
        try:
            # All 3 workers must reach the barrier concurrently; otherwise it times out.
            barrier.wait()
            time.sleep(0.02)
        finally:
            with lock:
                active -= 1

    urls = [
        "https://alpha.invalid/1",
        "https://beta.invalid/2",
        "https://gamma.invalid/3",
    ]
    with mock.patch.object(engine_module, "load_yt_dlp", return_value=object()), \
            mock.patch.object(engine, "process_url", side_effect=fake_process):
        ok, fail = engine.run_queue(urls)

    assert (ok, fail) == (3, 0)
    assert peak_active == 3
    assert set(started_urls) == set(urls)


def test_per_domain_semaphore_caps_concurrency_and_releases_on_error():
    lock = threading.Lock()
    active_same = 0
    peak_same = 0
    seen: list[str] = []

    engine = DownloadEngine({"format": "video", "max_concurrent_downloads": 4})

    def fake_process(url, _settings):
        nonlocal active_same, peak_same
        with lock:
            active_same += 1
            peak_same = max(peak_same, active_same)
            seen.append(url)
        try:
            time.sleep(0.06)
            if url.endswith("/fail"):
                raise RuntimeError("HTTP Error 404: Not Found")
        finally:
            with lock:
                active_same -= 1

    urls = [
        "https://samehost.invalid/1",
        "https://samehost.invalid/fail",
        "https://samehost.invalid/3",
        "https://samehost.invalid/4",
    ]
    with mock.patch.object(engine_module, "load_yt_dlp", return_value=object()), \
            mock.patch.object(engine, "process_url", side_effect=fake_process):
        ok, fail = engine.run_queue(urls)

    assert (ok, fail) == (3, 1)
    assert peak_same <= 2
    assert peak_same == 2
    assert set(seen) == set(urls)

    # Also verify semaphore releases cleanly in finally when worker threads contend directly
    sem = engine._get_domain_semaphore("https://samehost.invalid/direct")
    assert sem._value == 2


def test_parallel_wal_archive_db_writes_and_ratelimit_injection(tmp_path):
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    db_path = tmp_path / "archive.db"

    captured_opts: dict[str, dict] = {}
    opts_lock = threading.Lock()
    barrier = threading.Barrier(3, timeout=3.0)

    class FakeYDL:
        def __init__(self, options):
            self.options = dict(options)
            self.params = dict(options)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def add_post_processor(self, _pp):
            pass

        def prepare_filename(self, info):
            return str(output_dir / f"{info['title']}.mp4")

        def extract_info(self, url, download=False):
            vid = url.rsplit("/", 1)[-1]
            title = f"Clip_{vid}"
            if not download:
                return {"_type": "video", "extractor": "TestSite", "id": vid, "title": title, "height": 720, "ext": "mp4"}
            with opts_lock:
                captured_opts[vid] = dict(self.options)
            # Synchronize first 3 concurrent workers so all 3 write concurrently
            if vid in ("v1", "v2", "v3"):
                barrier.wait()
            target = output_dir / f"{title}.mp4"
            target.write_bytes(os.urandom(40 * 1024))
            return {
                "_type": "video",
                "extractor": "TestSite",
                "id": vid,
                "title": title,
                "height": 720,
                "ext": "mp4",
                "format_id": "22",
                "filepath": str(target),
            }

    class FakeYTDLP:
        YoutubeDL = FakeYDL

    urls = [
        "https://host1.invalid/v1",
        "https://host2.invalid/v2",
        "https://host3.invalid/v3",
        "https://host1.invalid/v4",
        "https://host2.invalid/v5",
        "https://host3.invalid/v6",
    ]
    settings = {
        "format": "video",
        "output_format": "MP4",
        "output_dir": str(output_dir),
        "clean_sidecars": False,
        "max_concurrent_downloads": 3,
        "speed_limit_kbps": 900,
    }

    with ArchiveDB(db_path) as db, \
            mock.patch.object(engine_module, "yt_dlp", FakeYTDLP), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
        engine = DownloadEngine(settings, archive_db=db)
        ok, fail = engine.run_queue(urls)

        assert (ok, fail) == (6, 0)
        assert db.load_unfinished_queue() == []
        for idx in range(1, 7):
            rec = db.lookup(f"testsite:v{idx}")
            assert rec is not None
            assert Path(rec.file_path).is_file()

    assert len(captured_opts) == 6
    for vid in ("v1", "v2", "v3"):
        assert captured_opts[vid].get("ratelimit") == (900 * 1024) // 3
    for opts in captured_opts.values():
        assert opts.get("ratelimit") in {(900 * 1024) // 3, (900 * 1024) // 2, 900 * 1024}


def test_aggregate_telemetry_weighted_pct_and_throttling():
    events: list[dict] = []
    statuses: list[str] = []
    engine = DownloadEngine(
        {"format": "video", "max_concurrent_downloads": 3},
        status=statuses.append,
        on_aggregate_progress=events.append,
    )
    j1 = DownloadJob(url="https://a.invalid/1")
    j2 = DownloadJob(url="https://b.invalid/2")
    j3 = DownloadJob(url="https://c.invalid/3")
    engine._queue_jobs = [j1, j2, j3]

    engine._update_active_stat(j1.job_id, speed_bps=1000.0, downloaded_bytes=500, total_bytes=1000, pct=50.0)
    engine._update_active_stat(j2.job_id, speed_bps=2000.0, downloaded_bytes=100, total_bytes=3000, pct=3.33)

    snap = engine.compute_aggregate_telemetry()
    assert snap["status"] == "Downloading 2 / 3"
    assert snap["active"] == 2
    assert snap["total"] == 3
    assert snap["speed_bps"] == 3000.0
    assert snap["downloaded_bytes"] == 600
    assert snap["total_bytes"] == 4000
    # Weighted % = (500 + 100) / (1000 + 3000) * 100 = 15.0%
    assert snap["pct"] == pytest.approx(15.0)

    # First throttled emit succeeds; immediate second call within <100ms is throttled
    first = engine._emit_aggregate_telemetry()
    second = engine._emit_aggregate_telemetry()
    assert first is not None
    assert second is None
    assert len(events) == 1
    assert statuses[-1] == "Downloading 2 / 3"

    # After >= 100ms, next emit goes through
    time.sleep(0.11)
    third = engine._emit_aggregate_telemetry()
    assert third is not None
    assert len(events) == 2


def test_pause_preserves_part_and_progress_and_resumes_mid_run_and_requeued(tmp_path):
    output_dir = tmp_path / "downloads"
    output_dir.mkdir()
    db_path = tmp_path / "pause_resume.db"

    url1 = "https://host1.invalid/slow"
    url2 = "https://host2.invalid/other"

    phase_first_chunk = threading.Event()
    allow_other_finish = threading.Event()
    seen_opts_by_url: dict[str, list[dict]] = {url1: [], url2: []}
    part_paths: list[Path] = []
    calls_for_url1 = 0

    class FakeYDL:
        def __init__(self, options):
            self.options = dict(options)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def add_post_processor(self, _pp):
            pass

        def prepare_filename(self, info):
            return str(output_dir / f"{info['title']}.mp4")

        def extract_info(self, url, download=False):
            nonlocal calls_for_url1
            title = "SlowClip" if url == url1 else "OtherClip"
            vid = "slow1" if url == url1 else "other2"
            if not download:
                return {"_type": "video", "extractor": "Test", "id": vid, "title": title, "height": 720, "ext": "mp4"}

            seen_opts_by_url[url].append(dict(self.options))
            hook = self.options["progress_hooks"][0]
            temp_dir = Path(self.options["paths"]["temp"])
            part_file = temp_dir / f"{title}.mp4.part"

            if url == url1:
                calls_for_url1 += 1
                if calls_for_url1 == 1:
                    part_file.write_bytes(b"partial-bytes-1")
                    part_paths.append(part_file)
                    hook({
                        "status": "downloading",
                        "downloaded_bytes": 400,
                        "total_bytes": 1000,
                        "speed": 1000.0,
                        "eta": 10,
                    })
                    phase_first_chunk.set()
                    # Wait briefly until pause_job sets pause_event, then fire hook again
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        time.sleep(0.02)
                        hook({
                            "status": "downloading",
                            "downloaded_bytes": 400,
                            "total_bytes": 1000,
                            "speed": 1000.0,
                            "eta": 10,
                        })
                    raise AssertionError("Expected _JobPaused to interrupt url1")
                else:
                    # Resumed run: .part file must still exist in the reused temp dir
                    assert part_file.is_file()
                    assert part_file.read_bytes() == b"partial-bytes-1"
                    hook({
                        "status": "downloading",
                        "downloaded_bytes": 1000,
                        "total_bytes": 1000,
                        "speed": 2000.0,
                        "eta": 0,
                    })
                    hook({"status": "finished"})
                    target = output_dir / f"{title}.mp4"
                    target.write_bytes(os.urandom(40 * 1024))
                    return {"_type": "video", "extractor": "Test", "id": vid, "title": title, "height": 720, "ext": "mp4", "filepath": str(target)}
            else:
                allow_other_finish.wait(timeout=3.0)
                target = output_dir / f"{title}.mp4"
                target.write_bytes(os.urandom(40 * 1024))
                return {"_type": "video", "extractor": "Test", "id": vid, "title": title, "height": 720, "ext": "mp4", "filepath": str(target)}

    class FakeYTDLP:
        YoutubeDL = FakeYDL

    settings = {
        "format": "video",
        "output_format": "MP4",
        "output_dir": str(output_dir),
        "clean_sidecars": False,
        "max_concurrent_downloads": 2,
    }

    with ArchiveDB(db_path) as db, \
            mock.patch.object(engine_module, "yt_dlp", FakeYTDLP), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
        engine = DownloadEngine(settings, archive_db=db)

        result_holder: list[tuple[int, int]] = []

        def runner():
            result_holder.append(engine.run_queue([url1, url2]))

        t = threading.Thread(target=runner)
        t.start()

        assert phase_first_chunk.wait(timeout=3.0)
        job1 = engine.jobs[url1]
        assert engine.pause_job(job1.job_id)

        # Wait until job1 transitions to PAUSED while url2 is still waiting
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and job1.status != JobStatus.PAUSED:
            time.sleep(0.02)
        assert job1.status == JobStatus.PAUSED
        assert job1.status_label == "Paused"
        assert job1.progress == pytest.approx(40.0)
        assert len(part_paths) == 1 and part_paths[0].is_file()

        unfinished = db.load_unfinished_queue()
        paused_restored = [j for j in unfinished if j.url == url1]
        assert len(paused_restored) == 1
        assert paused_restored[0].status == JobStatus.PAUSED
        assert paused_restored[0].progress == pytest.approx(40.0)

        # Resume mid-run while url2 is still active!
        assert engine.resume_job(job1.job_id)
        allow_other_finish.set()
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert result_holder == [(2, 0)]
    assert seen_opts_by_url[url1][-1].get("continuedl") is True
    assert not part_paths[0].exists()  # cleaned up after completion

    # Now verify re-queued resume after run_queue exits with a paused job
    calls_for_url1 = 0
    part_paths.clear()
    seen_opts_by_url[url1].clear()
    phase_first_chunk.clear()

    with ArchiveDB(tmp_path / "requeue.db") as db2, \
            mock.patch.object(engine_module, "yt_dlp", FakeYTDLP), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
        engine2 = DownloadEngine(settings, archive_db=db2)

        def runner2():
            return engine2.run_queue([url1])

        res2: list[tuple[int, int]] = []
        t2 = threading.Thread(target=lambda: res2.append(runner2()))
        t2.start()
        assert phase_first_chunk.wait(timeout=3.0)
        j1 = engine2.jobs[url1]
        assert engine2.pause_job(j1.job_id)
        t2.join(timeout=5.0)
        assert res2 == [(0, 0)]
        assert j1.status == JobStatus.PAUSED
        assert part_paths[0].is_file()
        assert len(db2.load_unfinished_queue()) == 1

        # Re-queue after run_queue returned
        assert engine2.resume_job(j1.job_id)
        ok_r, fail_r = engine2.run_queue([j1])
        assert (ok_r, fail_r) == (1, 0)
        assert seen_opts_by_url[url1][-1].get("continuedl") is True
        assert db2.load_unfinished_queue() == []


def test_pause_all_resume_all_and_move_job_to_top():
    engine = DownloadEngine({"format": "video", "max_concurrent_downloads": 1})
    first_started = threading.Event()
    release_first = threading.Event()
    execution_order: list[str] = []

    def fake_process(url, _settings):
        execution_order.append(url)
        if url.endswith("/1"):
            first_started.set()
            release_first.wait(timeout=3.0)

    urls = ["https://a.invalid/1", "https://b.invalid/2", "https://c.invalid/3"]
    res_holder: list[tuple[int, int]] = []

    with mock.patch.object(engine_module, "load_yt_dlp", return_value=object()), \
            mock.patch.object(engine, "process_url", side_effect=fake_process):
        t = threading.Thread(target=lambda: res_holder.append(engine.run_queue(urls)))
        t.start()
        assert first_started.wait(timeout=3.0)

        job1 = engine.jobs[urls[0]]
        job2 = engine.jobs[urls[1]]
        job3 = engine.jobs[urls[2]]

        # Active job cannot be moved; queued job3 moves ahead of queued job2
        assert not engine.move_job_to_top(job1.job_id)
        assert engine.move_job_to_top(job3.job_id)

        # pause_all pauses remaining queued jobs; resume_all re-queues them preserving order
        paused_count = engine.pause_all()
        assert paused_count >= 2
        assert job2.status == JobStatus.PAUSED
        assert job3.status == JobStatus.PAUSED
        assert engine.resume_all() >= 2
        assert job2.status == JobStatus.QUEUED
        assert job3.status == JobStatus.QUEUED

        release_first.set()
        t.join(timeout=5.0)

    assert res_holder == [(3, 0)]
    assert execution_order == [urls[0], urls[2], urls[1]]
