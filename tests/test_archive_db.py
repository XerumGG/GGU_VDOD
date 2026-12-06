"""Offline tests for ArchiveDB, duplicate policies, queue snapshots, and DownloadEngine integration."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.config import manager as config_manager  # noqa: E402
from ggu_vdod.config import paths as config_paths  # noqa: E402
from ggu_vdod.config import store as config_store  # noqa: E402
from ggu_vdod.core.archive_db import (  # noqa: E402
    ArchiveDB,
    ArchivedRecord,
    build_media_key,
    evaluate_duplicate_policy,
    unique_path,
)
import ggu_vdod.download.engine as engine_module  # noqa: E402
from ggu_vdod.download.engine import DownloadEngine  # noqa: E402
from ggu_vdod.download.model import DownloadJob, JobStatus  # noqa: E402


@pytest.fixture
def isolated_cfg(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_paths, "get_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(config_paths, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(config_paths, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(config_store, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(config_store, "HISTORY_FILE", str(hist_file))
    monkeypatch.setattr(config_manager, "load_config", config_store.load_config)
    monkeypatch.setattr(config_manager, "save_config", config_store.save_config)
    return cfg_dir


def test_archive_db_has_zero_pyside6_imports(tmp_path):
    script = (
        "import sys; "
        f"sys.path.insert(0, {str(SOURCE_ROOT)!r}); "
        "import ggu_vdod.core.archive_db; "
        "loaded = [m for m in sys.modules if m == 'PySide6' or m.startswith('PySide6.')]; "
        "assert not loaded, f'Unexpected PySide6 imports: {loaded}'"
    )
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(tmp_path)
    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"


def test_build_media_key_and_unique_path(tmp_path):
    assert build_media_key("YouTube", "dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ") == "youtube:dQw4w9WgXcQ"
    assert build_media_key("  Vimeo ", " 998877 ", "https://vimeo.com/998877") == "vimeo:998877"

    k1 = build_media_key(None, None, "https://m.youtube.com/watch?v=abc&si=tracker&utm_source=x")
    k2 = build_media_key("", "", "https://www.youtube.com/watch?v=abc")
    assert k1 == k2
    assert len(k1) == 64

    base = tmp_path / "Sample Video [1080p].mp4"
    assert unique_path(base) == base

    base.write_bytes(b"v1")
    p2 = unique_path(base)
    assert p2 == tmp_path / "Sample Video [1080p] (2).mp4"

    p2.write_bytes(b"v2")
    p3 = unique_path(base)
    assert p3 == tmp_path / "Sample Video [1080p] (3).mp4"


def test_archive_db_default_path_pragmas_and_upsert(isolated_cfg, tmp_path):
    with ArchiveDB() as db:
        assert db.db_path == isolated_cfg / "archive.db"
        conn = db._get_conn()
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000

        media_file = tmp_path / "clip.mp4"
        media_file.write_bytes(b"x" * 1024)
        rec = ArchivedRecord(
            media_key="youtube:vid1",
            extractor="youtube",
            video_id="vid1",
            url="https://www.youtube.com/watch?v=vid1",
            title="Clip 1",
            file_path=str(media_file),
            format_id="137+140",
            height=720,
            abr=128,
            ext="mp4",
            filesize_bytes=1024,
        )
        db.record_download(rec)
        found = db.lookup("youtube:vid1")
        assert found is not None
        assert found.height == 720
        assert found.downloaded_at != ""

        # Upsert updates metadata cleanly
        rec_up = ArchivedRecord(
            media_key="youtube:vid1",
            extractor="youtube",
            video_id="vid1",
            url="https://www.youtube.com/watch?v=vid1",
            title="Clip 1 HD",
            file_path=str(media_file),
            format_id="299+140",
            height=1080,
            abr=192,
            ext="mp4",
            filesize_bytes=2048,
        )
        db.record_download(rec_up)
        found_up = db.lookup("youtube:vid1")
        assert found_up is not None
        assert found_up.height == 1080
        assert found_up.abr == 192
        assert found_up.title == "Clip 1 HD"


def test_archive_db_wal_concurrent_threads(tmp_path):
    db_path = tmp_path / "wal_concurrent.db"
    with ArchiveDB(db_path) as db:
        # Seed initial records
        for idx in range(10):
            db.record_download(
                ArchivedRecord(
                    media_key=f"site:seed_{idx}",
                    extractor="site",
                    video_id=f"seed_{idx}",
                    url=f"https://example.invalid/{idx}",
                    title=f"Seed {idx}",
                    file_path=str(tmp_path / f"seed_{idx}.mp4"),
                    height=720,
                )
            )

        def writer(worker_id: int) -> None:
            for item in range(25):
                key = f"site:w{worker_id}_{item}"
                db.record_download(
                    ArchivedRecord(
                        media_key=key,
                        extractor="site",
                        video_id=f"w{worker_id}_{item}",
                        url=f"https://example.invalid/{worker_id}/{item}",
                        title=f"Item {worker_id}-{item}",
                        file_path=str(tmp_path / f"{worker_id}_{item}.mp4"),
                        height=1080,
                    )
                )

        def reader(reader_id: int) -> int:
            hits = 0
            for item in range(50):
                rec = db.lookup(f"site:seed_{item % 10}")
                if rec is not None:
                    hits += 1
                _ = db.lookup(f"site:w{reader_id % 4}_{item % 25}")
            return hits

        with ThreadPoolExecutor(max_workers=8) as pool:
            write_futures = [pool.submit(writer, i) for i in range(4)]
            read_futures = [pool.submit(reader, i) for i in range(4)]
            for fut in write_futures:
                fut.result()
            read_counts = [fut.result() for fut in read_futures]

        assert all(c == 50 for c in read_counts)
        for w in range(4):
            for item in range(25):
                rec = db.lookup(f"site:w{w}_{item}")
                assert rec is not None
                assert rec.height == 1080


def test_evaluate_duplicate_policy_all_modes(tmp_path):
    existing_file = tmp_path / "video.mp4"
    existing_file.write_bytes(b"existing-content")
    record = ArchivedRecord(
        media_key="youtube:abc",
        extractor="youtube",
        video_id="abc",
        url="https://www.youtube.com/watch?v=abc",
        title="Video",
        file_path=str(existing_file),
        height=720,
        abr=128,
        ext="mp4",
    )

    # skip when file exists -> skip
    d_skip = evaluate_duplicate_policy("skip", record, existing_file, new_height=1080)
    assert not d_skip.should_download
    assert d_skip.status_text == "Skipped (Duplicate)"

    # better_only 720p -> 1080p -> upgrade
    d_up = evaluate_duplicate_policy("better_only", record, existing_file, new_height=1080)
    assert d_up.should_download
    assert d_up.action == "upgrade"
    assert d_up.overwrites is True
    assert "Upgraded from 720p to 1080p" in d_up.log_message

    # better_only 720p -> 720p same abr -> skip
    d_same = evaluate_duplicate_policy("better_only", record, existing_file, new_height=720, new_abr=128)
    assert not d_same.should_download
    assert d_same.status_text == "Skipped (Already best quality)"

    # better_only same height, abr > old + 16 -> upgrade
    d_abr = evaluate_duplicate_policy("better_only", record, existing_file, new_height=720, new_abr=192)
    assert d_abr.should_download
    assert d_abr.action == "upgrade"

    # better_only 1080p -> 720p -> skip
    record_1080 = ArchivedRecord(**{**record.__dict__, "height": 1080})
    d_down = evaluate_duplicate_policy("better_only", record_1080, existing_file, new_height=720)
    assert not d_down.should_download
    assert d_down.status_text == "Skipped (Already best quality)"

    # rename collision
    d_ren = evaluate_duplicate_policy("rename", record, existing_file, new_height=720)
    assert d_ren.should_download
    assert d_ren.action == "rename"
    assert d_ren.resolved_path == tmp_path / "video (2).mp4"

    # overwrite
    d_ov = evaluate_duplicate_policy("overwrite", record, existing_file, new_height=720)
    assert d_ov.should_download
    assert d_ov.overwrites is True

    # deleted file on disk -> skip proceeds with download
    existing_file.unlink()
    d_deleted = evaluate_duplicate_policy("skip", record, existing_file, new_height=720)
    assert d_deleted.should_download
    assert d_deleted.action == "download"


def test_queue_snapshot_crash_recovery_and_job_roundtrip(tmp_path):
    db_path = tmp_path / "queue.db"
    jobs = [
        DownloadJob(url="https://ex.com/1", title="One", status=JobStatus.COMPLETED, progress=100.0),
        DownloadJob(url="https://ex.com/2", title="Two", status=JobStatus.DOWNLOADING, attempt=2, extra={"tag": "a"}),
        DownloadJob(url="https://ex.com/3", title="Three", status=JobStatus.PAUSED, quality="1080p"),
        DownloadJob(url="https://ex.com/4", title="Four", status=JobStatus.RETRYING, attempt=3),
        DownloadJob(url="https://ex.com/5", title="Five", status=JobStatus.FAILED, error="404"),
        DownloadJob(url="https://ex.com/6", title="Six", status=JobStatus.QUEUED),
    ]

    with ArchiveDB(db_path) as db:
        db.save_queue_snapshot(jobs)

    # Simulate restart by opening a fresh ArchiveDB instance
    with ArchiveDB(db_path) as db2:
        restored = db2.load_unfinished_queue()
        assert [j.url for j in restored] == [
            "https://ex.com/2",
            "https://ex.com/3",
            "https://ex.com/4",
            "https://ex.com/6",
        ]
        assert restored[0].status == JobStatus.QUEUED  # downloading reset to queued
        assert restored[0].extra == {"tag": "a"}
        assert restored[1].status == JobStatus.PAUSED
        assert restored[1].quality == "1080p"
        assert restored[2].status == JobStatus.RETRYING
        assert restored[3].status == JobStatus.QUEUED

        db2.clear_queue_snapshot()
        assert db2.load_unfinished_queue() == []


def test_settings_manager_duplicate_policy_validation(isolated_cfg):
    mgr = config_manager.SettingsManager()
    assert mgr.get("duplicate_policy") == "skip"

    for valid in ("skip", "overwrite", "rename", "better_only"):
        mgr.set("duplicate_policy", f" {valid.upper()} ")
        assert mgr.get("duplicate_policy") == valid

    mgr.set("duplicate_policy", "invalid_policy")
    assert mgr.get("duplicate_policy") == "skip"
    mgr.set("duplicate_policy", 42)
    assert mgr.get("duplicate_policy") == "skip"


def _make_fake_ytdlp(meta_by_url, download_calls, captured_opts):
    class FakeYDL:
        def __init__(self, options):
            self.options = dict(options)
            self.params = {
                **options,
                "outtmpl": {"default": options.get("outtmpl", "")},
            }
            self.postprocessors = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def add_post_processor(self, postprocessor):
            self.postprocessors.append(postprocessor)

        def _render_path(self, info: dict) -> str:
            tmpl = self.params["outtmpl"]
            if isinstance(tmpl, dict):
                tmpl = tmpl.get("default", "")
            ext = info.get("ext", "mp4")
            title = info.get("title", "video")
            height = info.get("height", 0)
            rendered = (
                str(tmpl)
                .replace("%(title)s", str(title))
                .replace("%(height)s", str(height))
                .replace("%(ext)s", str(ext))
            )
            return rendered

        def prepare_filename(self, info):
            return self._render_path(info)

        def extract_info(self, url, download=False):
            info = dict(meta_by_url[url])
            if not download:
                return info
            download_calls.append((url, dict(self.params)))
            captured_opts.append(dict(self.params))
            target = Path(self._render_path(info))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(os.urandom(40 * 1024))
            info["filepath"] = str(target)
            return info

    class FakeYTDLP:
        YoutubeDL = FakeYDL

    return FakeYTDLP


def test_download_engine_duplicate_policies_and_snapshots(isolated_cfg, tmp_path):
    output_dir = tmp_path / "downloads"
    output_dir.mkdir()
    db_path = tmp_path / "test_archive.db"

    url = "https://example.invalid/watch?v=vid42"
    meta_by_url = {
        url: {
            "extractor": "Example",
            "id": "vid42",
            "title": "Sample Clip",
            "height": 720,
            "abr": 128,
            "ext": "mp4",
            "format_id": "22",
        }
    }
    download_calls = []
    captured_opts = []
    fake_ytdlp = _make_fake_ytdlp(meta_by_url, download_calls, captured_opts)

    def _base_settings(policy: str) -> dict:
        return {
            "format": "video",
            "output_format": "MP4",
            "output_dir": str(output_dir),
            "filename_pattern": "%(title)s.%(ext)s",
            "clean_sidecars": False,
            "duplicate_policy": policy,
        }

    with ArchiveDB(db_path) as db, \
            mock.patch.object(engine_module, "yt_dlp", fake_ytdlp), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):

        # 1. Initial download populates archive
        logs: list[str] = []
        statuses: list[str] = []
        progresses: list[dict] = []
        finished_events: list[tuple] = []

        engine = DownloadEngine(
            _base_settings("skip"),
            log=logs.append,
            status=statuses.append,
            progress=progresses.append,
            on_item_finished=lambda u, ok, fmt, res: finished_events.append((u, ok, fmt, res)),
            archive_db=db,
        )
        ok, fail = engine.run_queue([url])
        assert (ok, fail) == (1, 0)
        assert len(download_calls) == 1
        expected_file = output_dir / "Sample Clip.mp4"
        assert expected_file.is_file()
        archived = db.lookup("example:vid42")
        assert archived is not None
        assert archived.height == 720
        assert archived.file_path == str(expected_file)
        assert db.load_unfinished_queue() == []  # cleared after clean run_queue

        # 2. "skip" when archived file exists on disk -> no download
        logs.clear()
        statuses.clear()
        progresses.clear()
        finished_events.clear()
        ok, fail = engine.run_queue([url])
        assert (ok, fail) == (1, 0)
        assert len(download_calls) == 1  # NOT incremented
        assert "Skipped (Duplicate)" in statuses
        assert progresses[-1]["progress"] == 100.0
        assert any("[INFO]" in line and "Skipped (Duplicate)" in line for line in logs)
        assert finished_events[0][3]["skipped"] is True
        assert finished_events[0][3]["status_label"] == "Skipped (Duplicate)"
        assert finished_events[0][3]["job"]["status"] == JobStatus.SKIPPED.value

        # 3. "better_only" 720p -> 720p (same) -> skip
        logs.clear()
        statuses.clear()
        progresses.clear()
        engine_better = DownloadEngine(
            _base_settings("better_only"),
            log=logs.append,
            status=statuses.append,
            progress=progresses.append,
            archive_db=db,
        )
        ok, fail = engine_better.run_queue([url])
        assert (ok, fail) == (1, 0)
        assert len(download_calls) == 1  # NOT incremented
        assert "Skipped (Already best quality)" in statuses
        assert progresses[-1]["progress"] == 100.0

        # 4. "better_only" 720p -> 1080p -> upgrade
        logs.clear()
        meta_by_url[url]["height"] = 1080
        ok, fail = engine_better.run_queue([url])
        assert (ok, fail) == (1, 0)
        assert len(download_calls) == 2
        assert captured_opts[-1].get("overwrites") is True
        assert any("[INFO]" in line and "Upgraded from 720p to 1080p" in line for line in logs)
        assert db.lookup("example:vid42").height == 1080

        # 5. "better_only" 1080p -> 720p -> skip
        logs.clear()
        statuses.clear()
        meta_by_url[url]["height"] = 720
        ok, fail = engine_better.run_queue([url])
        assert (ok, fail) == (1, 0)
        assert len(download_calls) == 2  # skipped!
        assert "Skipped (Already best quality)" in statuses
        assert any("[INFO]" in line and "Skipped (Already best quality)" in line for line in logs)

        # 6. "rename" saves (2) and (3) without touching original
        original_mtime = expected_file.stat().st_mtime_ns
        engine_rename = DownloadEngine(_base_settings("rename"), archive_db=db)
        assert engine_rename.run_queue([url]) == (1, 0)
        file_2 = output_dir / "Sample Clip (2).mp4"
        assert file_2.is_file()
        assert expected_file.stat().st_mtime_ns == original_mtime
        assert db.lookup("example:vid42").file_path == str(file_2)

        assert engine_rename.run_queue([url]) == (1, 0)
        file_3 = output_dir / "Sample Clip (3).mp4"
        assert file_3.is_file()
        assert db.lookup("example:vid42").file_path == str(file_3)

        # 7. "overwrite" sets overwrites=True and updates archive
        engine_overwrite = DownloadEngine(_base_settings("overwrite"), archive_db=db)
        assert engine_overwrite.run_queue([url]) == (1, 0)
        assert captured_opts[-1].get("overwrites") is True
        assert db.lookup("example:vid42").file_path == str(expected_file)

        # 8. "skip" when archived file was deleted on disk -> re-downloads
        expected_file.unlink()
        file_2.unlink()
        file_3.unlink()
        calls_before = len(download_calls)
        assert engine.run_queue([url]) == (1, 0)
        assert len(download_calls) == calls_before + 1
        assert expected_file.is_file()


def test_download_engine_run_queue_preserves_snapshot_on_crash(isolated_cfg, tmp_path):
    db_path = tmp_path / "crash_queue.db"
    urls = ["https://ex.com/a", "https://ex.com/b", "https://ex.com/c"]

    class CrashException(BaseException):
        pass

    with ArchiveDB(db_path) as db, \
            mock.patch.object(engine_module, "load_yt_dlp", return_value=object()):
        engine = DownloadEngine({"format": "video"}, archive_db=db)

        def fake_process(url, _settings):
            if url == "https://ex.com/b":
                raise CrashException("simulated process crash")

        with mock.patch.object(engine, "process_url", side_effect=fake_process):
            with pytest.raises(CrashException):
                engine.run_queue(urls)

        restored = db.load_unfinished_queue()
        assert [j.url for j in restored] == ["https://ex.com/b", "https://ex.com/c"]
        assert restored[0].status == JobStatus.QUEUED
        assert restored[1].status == JobStatus.QUEUED
