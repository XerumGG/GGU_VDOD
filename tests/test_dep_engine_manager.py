"""Offline unit tests for the managed Layer B dependency engine."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import stat
import sys
import tarfile
import threading
import time
import zipfile
from collections import Counter
from pathlib import Path
from typing import Callable

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.core.deps import (  # noqa: E402
    DepCancelledError,
    DepCatalog,
    DepChecksumError,
    DepConstraintError,
    DepExtractionError,
    DepNotFoundError,
    DepProgress,
    DepSpec,
    DepStateStore,
    DependencyManager,
    InstalledDepRecord,
    compare_versions,
    is_newer_version,
    parse_version,
    satisfies,
)
from ggu_vdod.core.deps.catalog import CATALOG_CACHE_FILENAME, CATALOG_ETAG_FILENAME  # noqa: E402

BASE_URL = "https://deps.invalid"
EXPECTED_BUNDLED_IDS = {
    "ffmpeg",
    "yt-dlp",
    "qjs",
    "gallery-dl",
    "pandoc",
    "typst",
    "wireguard",
    "wstunnel",
    "udpspeeder",
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_zip(entries: dict[str, bytes], symlinks: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
        if symlinks:
            for name, target in symlinks.items():
                info = zipfile.ZipInfo(name)
                info.create_system = 3  # Unix
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, target)
    return buf.getvalue()


def _make_tar_gz(
    entries: dict[str, bytes],
    symlinks: dict[str, str] | None = None,
    hardlinks: dict[str, str] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(content))
        if symlinks:
            for name, target in symlinks.items():
                info = tarfile.TarInfo(name=name)
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tf.addfile(info)
        if hardlinks:
            for name, target in hardlinks.items():
                info = tarfile.TarInfo(name=name)
                info.type = tarfile.LNKTYPE
                info.linkname = target
                tf.addfile(info)
    return buf.getvalue()


def _make_zip_spec(
    dep_id: str,
    version: str = "1.0.0",
    *,
    update_policy: str = "pinned",
    payload: bytes | None = None,
    sha256: str | None = None,
    binaries: dict[str, str] | None = None,
    url: str | None = None,
) -> tuple[DepSpec, bytes]:
    exe_rel = f"{dep_id}.exe"
    bins = binaries if binaries is not None else {dep_id: exe_rel}
    archive = (
        payload
        if payload is not None
        else _make_zip({rel: f"binary-{dep_id}-{version}".encode() for rel in bins.values()})
    )
    digest = sha256 if sha256 is not None else _sha256(archive)
    spec = DepSpec(
        id=dep_id,
        name=dep_id.upper(),
        version=version,
        update_policy=update_policy,  # type: ignore[arg-type]
        url=url or f"{BASE_URL}/{dep_id}/{version}.zip",
        sha256=digest,
        size_bytes=len(archive),
        extract="zip",
        binaries=bins,
    )
    return spec, archive


def _build_artifact_transport(
    artifacts: dict[str, bytes],
    hits: list[str] | None = None,
    lock: threading.Lock | None = None,
    on_request: Callable[[str], None] | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if hits is not None:
            if lock is not None:
                with lock:
                    hits.append(url)
            else:
                hits.append(url)
        if on_request is not None:
            on_request(url)
        data = artifacts.get(url)
        if data is None:
            return httpx.Response(404, text=f"Not found: {url}")
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(data))},
            content=data,
        )

    return httpx.MockTransport(handler)


class _ControlledByteStream(httpx.SyncByteStream):
    """Streaming body with hooks for overlap, barriers, and mid-stream cancellation."""

    def __init__(
        self,
        chunks: list[bytes],
        on_chunk: Callable[[int], None] | None = None,
    ) -> None:
        self._chunks = chunks
        self._on_chunk = on_chunk

    def __iter__(self):
        for idx, chunk in enumerate(self._chunks):
            if self._on_chunk is not None:
                self._on_chunk(idx)
            yield chunk

    def close(self) -> None:
        pass


def _read_state_json(base_dir: Path) -> dict:
    return json.loads((base_dir / "deps_state.json").read_text(encoding="utf-8"))


def _make_catalog_payload(specs: list[DepSpec]) -> dict:
    return {
        "schema_version": 1,
        "deps": {spec.id: spec.to_dict() for spec in specs},
    }


# ---------------------------------------------------------------------------
# 1. A1/A2/A4 Deduplication
# ---------------------------------------------------------------------------


def test_a1_a2_a4_deduplication_and_ref_counts(tmp_path: Path) -> None:
    dep_ids = ["B1", "B6", "B7", "B9", "B10", "B12"]
    specs: dict[str, DepSpec] = {}
    artifacts: dict[str, bytes] = {}
    for dep_id in dep_ids:
        spec, data = _make_zip_spec(dep_id, "1.0.0")
        specs[dep_id] = spec
        artifacts[spec.url] = data

    hits: list[str] = []
    catalog = DepCatalog.from_specs(specs)
    transport = _build_artifact_transport(artifacts, hits=hits)

    with DependencyManager(base_dir=tmp_path / "deps", catalog=catalog, transport=transport) as mgr:
        a1_paths = mgr.acquire("A1", {"B1": "*", "B7": "*", "B9": "*", "B12": "*"})
        assert set(a1_paths.keys()) == {"B1", "B7", "B9", "B12"}
        assert len(hits) == 4
        assert all(p.is_dir() for p in a1_paths.values())

        a2_paths = mgr.acquire("A2", {"B1": "*", "B6": "*", "B9": "*", "B10": "*"})
        assert set(a2_paths.keys()) == {"B1", "B6", "B9", "B10"}
        assert len(hits) == 6
        assert hits[4:] == [specs["B6"].url, specs["B10"].url]

        a4_paths = mgr.acquire("A4", {"B1": "*", "B10": "*"})
        assert set(a4_paths.keys()) == {"B1", "B10"}
        assert len(hits) == 6  # 0 additional HTTP hits

        records = {rec.id: rec for rec in mgr.list_installed()}
        assert set(records.keys()) == set(dep_ids)

        expected_deps = {
            "B1": ({"A1", "A2", "A4"}, 3),
            "B7": ({"A1"}, 1),
            "B12": ({"A1"}, 1),
            "B6": ({"A2"}, 1),
            "B9": ({"A1", "A2"}, 2),
            "B10": ({"A2", "A4"}, 2),
        }
        for dep_id, (dependents, count) in expected_deps.items():
            assert set(records[dep_id].dependents) == dependents
            assert records[dep_id].ref_count == count

        raw_state = _read_state_json(tmp_path / "deps")
        assert set(raw_state["deps"].keys()) == set(dep_ids)
        assert set(raw_state["deps"]["B1"]["dependents"]) == {"A1", "A2", "A4"}


# ---------------------------------------------------------------------------
# 2. Parallel Race Condition & Single-Waiter Cancellation
# ---------------------------------------------------------------------------


def test_parallel_acquire_overlapping_deps_single_http_hit_per_dep(tmp_path: Path) -> None:
    dep_ids = ["B1", "B6", "B7", "B9", "B10", "B12"]
    specs: dict[str, DepSpec] = {}
    artifacts: dict[str, bytes] = {}
    for dep_id in dep_ids:
        spec, data = _make_zip_spec(dep_id, "1.0.0")
        specs[dep_id] = spec
        artifacts[spec.url] = data

    url_to_id = {spec.url: dep_id for dep_id, spec in specs.items()}
    hit_counts: Counter[str] = Counter()
    hit_lock = threading.Lock()
    b1_entered = threading.Event()
    b1_release = threading.Event()
    b9_entered = threading.Event()
    b9_release = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        dep_id = url_to_id[str(request.url)]
        with hit_lock:
            hit_counts[dep_id] += 1
        data = artifacts[str(request.url)]
        mid = max(1, len(data) // 2)
        chunks = [data[:mid], data[mid:]]

        if dep_id == "B1":
            def on_chunk(idx: int) -> None:
                if idx == 0:
                    b1_entered.set()
                    b1_release.wait(timeout=5.0)
        elif dep_id == "B9":
            def on_chunk(idx: int) -> None:
                if idx == 0:
                    b9_entered.set()
                    b9_release.wait(timeout=5.0)
        else:
            def on_chunk(idx: int) -> None:
                time.sleep(0.01)

        return httpx.Response(
            200,
            headers={"Content-Length": str(len(data))},
            stream=_ControlledByteStream(chunks, on_chunk=on_chunk),
        )

    catalog = DepCatalog.from_specs(specs)
    transport = httpx.MockTransport(handler)
    results: dict[str, dict[str, Path]] = {}
    errors: list[BaseException] = []

    with DependencyManager(
        base_dir=tmp_path / "deps",
        catalog=catalog,
        transport=transport,
        chunk_size=64,
    ) as mgr:
        def run_a1() -> None:
            try:
                results["A1"] = mgr.acquire("A1", {"B1": "*", "B7": "*", "B9": "*", "B12": "*"})
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                errors.append(exc)

        def run_a2() -> None:
            try:
                results["A2"] = mgr.acquire("A2", {"B1": "*", "B6": "*", "B9": "*", "B10": "*"})
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                errors.append(exc)

        t1 = threading.Thread(target=run_a1)
        t2 = threading.Thread(target=run_a2)
        t1.start()
        assert b1_entered.wait(timeout=5.0), "A1 never started downloading B1"
        t2.start()

        # Wait until A2 has definitely joined the inflight B1 task.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with mgr._inflight_lock:
                task = mgr._inflight.get("B1")
                if task is not None and len(task.waiters) >= 2:
                    break
            time.sleep(0.01)
        else:
            b1_release.set()
            b9_release.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
            pytest.fail("Second thread did not join inflight B1 task")

        b1_release.set()
        assert b9_entered.wait(timeout=5.0), "Neither thread started downloading B9"
        # Give the other thread a moment to race onto B9 as well.
        time.sleep(0.05)
        b9_release.set()

        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        assert not errors, f"Concurrent acquire failed: {errors!r}"
        for dep_id in dep_ids:
            assert hit_counts[dep_id] == 1, f"Expected 1 hit for {dep_id}, got {hit_counts[dep_id]}"

        assert set(results["A1"].keys()) == {"B1", "B7", "B9", "B12"}
        assert set(results["A2"].keys()) == {"B1", "B6", "B9", "B10"}
        for mapping in results.values():
            for path in mapping.values():
                assert path.is_dir()

        records = {rec.id: rec for rec in mgr.list_installed()}
        assert set(records["B1"].dependents) == {"A1", "A2"}
        assert set(records["B9"].dependents) == {"A1", "A2"}
        assert set(records["B7"].dependents) == {"A1"}
        assert set(records["B12"].dependents) == {"A1"}
        assert set(records["B6"].dependents) == {"A2"}
        assert set(records["B10"].dependents) == {"A2"}


def test_cancel_one_waiter_leaves_other_inflight_caller_succeeding(tmp_path: Path) -> None:
    spec, data = _make_zip_spec("B1", "1.0.0")
    stream_started = threading.Event()
    stream_release = threading.Event()
    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        mid = max(1, len(data) // 2)

        def on_chunk(idx: int) -> None:
            if idx == 0:
                stream_started.set()
                stream_release.wait(timeout=5.0)

        return httpx.Response(
            200,
            headers={"Content-Length": str(len(data))},
            stream=_ControlledByteStream([data[:mid], data[mid:]], on_chunk=on_chunk),
        )

    catalog = DepCatalog.from_specs([spec])
    transport = httpx.MockTransport(handler)
    cancel_waiter = threading.Event()
    waiter_progress: list[DepProgress] = []
    owner_result: dict[str, Path] = {}
    owner_error: list[BaseException] = []
    waiter_error: list[BaseException] = []

    with DependencyManager(
        base_dir=tmp_path / "deps",
        catalog=catalog,
        transport=transport,
        chunk_size=32,
    ) as mgr:
        def run_owner() -> None:
            try:
                owner_result.update(mgr.acquire("A_OWNER", {"B1": "*"}))
            except BaseException as exc:  # pragma: no cover
                owner_error.append(exc)

        def run_waiter() -> None:
            try:
                mgr.acquire(
                    "A_CANCEL",
                    {"B1": "*"},
                    progress_cb=waiter_progress.append,
                    cancel_event=cancel_waiter,
                )
            except BaseException as exc:
                waiter_error.append(exc)

        owner_thread = threading.Thread(target=run_owner)
        waiter_thread = threading.Thread(target=run_waiter)
        owner_thread.start()
        assert stream_started.wait(timeout=5.0)

        waiter_thread.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with mgr._inflight_lock:
                task = mgr._inflight.get("B1")
                if task is not None and len(task.waiters) == 2:
                    break
            time.sleep(0.01)
        else:
            stream_release.set()
            owner_thread.join(timeout=5.0)
            waiter_thread.join(timeout=5.0)
            pytest.fail("Waiter thread did not attach to inflight task")

        cancel_waiter.set()
        waiter_thread.join(timeout=5.0)
        assert len(waiter_error) == 1
        assert isinstance(waiter_error[0], DepCancelledError)
        assert any(p.stage == "cancelled" for p in waiter_progress)

        stream_release.set()
        owner_thread.join(timeout=5.0)
        assert not owner_error
        assert owner_result["B1"].is_dir()
        assert hits == 1

        records = {rec.id: rec for rec in mgr.list_installed()}
        assert records["B1"].dependents == ["A_OWNER"]


# ---------------------------------------------------------------------------
# 3. SHA-256 Mismatch
# ---------------------------------------------------------------------------


def test_sha256_mismatch_cleans_part_and_preserves_state(tmp_path: Path) -> None:
    good_spec, good_data = _make_zip_spec("good", "1.0.0")
    bad_spec, bad_data = _make_zip_spec("bad", "1.0.0")
    corrupted = bad_data + b"CORRUPTED"
    expected_sha = bad_spec.sha256
    actual_sha = _sha256(corrupted)

    base_dir = tmp_path / "deps"
    catalog = DepCatalog.from_specs([good_spec, bad_spec])
    transport = _build_artifact_transport({good_spec.url: good_data, bad_spec.url: corrupted})

    with DependencyManager(base_dir=base_dir, catalog=catalog, transport=transport) as mgr:
        mgr.acquire("P1", {"good": "*"})
        state_before = (base_dir / "deps_state.json").read_text(encoding="utf-8")

        with pytest.raises(DepChecksumError) as exc_info:
            mgr.acquire("P2", {"bad": "*"})

        err = exc_info.value
        assert err.dep_id == "bad"
        assert err.expected == expected_sha
        assert err.actual == actual_sha
        assert not (base_dir / "bad" / "1.0.0").exists()
        assert not (base_dir / "bad").exists()

        staging = base_dir / ".staging"
        assert list(staging.glob("*.part")) == []
        assert (base_dir / "deps_state.json").read_text(encoding="utf-8") == state_before


def test_sha256_mismatch_with_no_prior_state_creates_no_state_file(tmp_path: Path) -> None:
    bad_spec, bad_data = _make_zip_spec("bad", "1.0.0")
    corrupted = b"not-the-right-bytes"
    base_dir = tmp_path / "deps"
    catalog = DepCatalog.from_specs([bad_spec])
    transport = _build_artifact_transport({bad_spec.url: corrupted})

    with DependencyManager(base_dir=base_dir, catalog=catalog, transport=transport) as mgr:
        with pytest.raises(DepChecksumError) as exc_info:
            mgr.acquire("P1", {"bad": "*"})
        assert exc_info.value.dep_id == "bad"
        assert exc_info.value.expected == bad_spec.sha256
        assert exc_info.value.actual == _sha256(corrupted)
        assert not (base_dir / "deps_state.json").exists()
        assert not (base_dir / "bad" / "1.0.0").exists()
        assert list((base_dir / ".staging").glob("*.part")) == []


# ---------------------------------------------------------------------------
# 4. Zip-Slip & Tar-Slip / Symlink Protection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "member_name",
    ["../../evil.exe", "..\\..\\evil.exe", "/abs/evil.exe"],
)
def test_zip_slip_rejected(tmp_path: Path, member_name: str) -> None:
    malicious_zip = _make_zip({member_name: b"pwned"})
    spec, _ = _make_zip_spec("evilzip", "1.0.0", payload=malicious_zip)
    base_dir = tmp_path / "deps"
    catalog = DepCatalog.from_specs([spec])
    transport = _build_artifact_transport({spec.url: malicious_zip})

    with DependencyManager(base_dir=base_dir, catalog=catalog, transport=transport) as mgr:
        with pytest.raises(DepExtractionError):
            mgr.acquire("P1", {"evilzip": "*"})

    assert not (tmp_path / "evil.exe").exists()
    assert not (base_dir / "evil.exe").exists()
    assert not (base_dir / "evilzip" / "1.0.0").exists()
    assert not (base_dir / "deps_state.json").exists()
    assert list((base_dir / ".staging").glob("*.part")) == []


def test_zip_symlink_rejected(tmp_path: Path) -> None:
    malicious_zip = _make_zip({"safe.exe": b"ok"}, symlinks={"link.exe": "../../outside.exe"})
    spec, _ = _make_zip_spec("symzip", "1.0.0", payload=malicious_zip)
    base_dir = tmp_path / "deps"
    catalog = DepCatalog.from_specs([spec])
    transport = _build_artifact_transport({spec.url: malicious_zip})

    with DependencyManager(base_dir=base_dir, catalog=catalog, transport=transport) as mgr:
        with pytest.raises(DepExtractionError):
            mgr.acquire("P1", {"symzip": "*"})

    assert not (base_dir / "symzip" / "1.0.0").exists()
    assert not (base_dir / "deps_state.json").exists()


def test_tar_gz_slip_and_symlink_and_hardlink_rejected(tmp_path: Path) -> None:
    cases = [
        ("slip", _make_tar_gz({"../../evil.exe": b"pwned"})),
        ("symlink", _make_tar_gz({"ok.exe": b"ok"}, symlinks={"link.exe": "../../evil.exe"})),
        ("hardlink", _make_tar_gz({"ok.exe": b"ok"}, hardlinks={"hl.exe": "ok.exe"})),
    ]
    for label, payload in cases:
        base_dir = tmp_path / f"deps_{label}"
        url = f"{BASE_URL}/{label}/1.0.0.tar.gz"
        spec = DepSpec(
            id=f"evil_{label}",
            name=label,
            version="1.0.0",
            update_policy="pinned",
            url=url,
            sha256=_sha256(payload),
            size_bytes=len(payload),
            extract="tar.gz",
            binaries={f"evil_{label}": "ok.exe"},
        )
        catalog = DepCatalog.from_specs([spec])
        transport = _build_artifact_transport({url: payload})

        with DependencyManager(base_dir=base_dir, catalog=catalog, transport=transport) as mgr:
            with pytest.raises(DepExtractionError):
                mgr.acquire("P1", {spec.id: "*"})

        assert not (tmp_path / "evil.exe").exists()
        assert not (base_dir / "evil.exe").exists()
        assert not (base_dir / spec.id / "1.0.0").exists()
        assert not (base_dir / "deps_state.json").exists()
        assert list((base_dir / ".staging").glob("*.part")) == []


# ---------------------------------------------------------------------------
# 5. Ref-Count & Orphan GC
# ---------------------------------------------------------------------------


def test_release_orphan_gc_removes_only_unreferenced(tmp_path: Path) -> None:
    dep_ids = ["B1", "B6", "B7", "B9", "B10", "B12"]
    specs: dict[str, DepSpec] = {}
    artifacts: dict[str, bytes] = {}
    for dep_id in dep_ids:
        spec, data = _make_zip_spec(dep_id, "1.0.0")
        specs[dep_id] = spec
        artifacts[spec.url] = data

    base_dir = tmp_path / "deps"
    catalog = DepCatalog.from_specs(specs)
    transport = _build_artifact_transport(artifacts)

    with DependencyManager(base_dir=base_dir, catalog=catalog, transport=transport) as mgr:
        mgr.acquire("A1", {"B1": "*", "B7": "*", "B9": "*", "B12": "*"})
        mgr.acquire("A2", {"B1": "*", "B6": "*", "B9": "*", "B10": "*"})
        mgr.acquire("A4", {"B1": "*", "B10": "*"})

        removed = mgr.release("A1")
        assert set(removed) == {"B7", "B12"}

        assert not (base_dir / "B7").exists()
        assert not (base_dir / "B12").exists()
        assert (base_dir / "B1" / "1.0.0").is_dir()
        assert (base_dir / "B9" / "1.0.0").is_dir()
        assert (base_dir / "B6" / "1.0.0").is_dir()
        assert (base_dir / "B10" / "1.0.0").is_dir()

        records = {rec.id: rec for rec in mgr.list_installed()}
        assert "B7" not in records
        assert "B12" not in records
        assert set(records["B1"].dependents) == {"A2", "A4"}
        assert set(records["B9"].dependents) == {"A2"}

        # Keep orphans when remove_orphans=False.
        assert mgr.release("A2", remove_orphans=False) == []
        assert (base_dir / "B6" / "1.0.0").is_dir()
        assert (base_dir / "B9" / "1.0.0").is_dir()
        records_after = {rec.id: rec for rec in mgr.list_installed()}
        assert records_after["B6"].ref_count == 0
        assert records_after["B9"].ref_count == 0

        # Final release cleans B1 and B10.
        assert set(mgr.release("A4")) == {"B1", "B10"}
        assert not (base_dir / "B1").exists()
        assert not (base_dir / "B10").exists()


# ---------------------------------------------------------------------------
# 6. Windows WinError 32 Locked-File Update
# ---------------------------------------------------------------------------


def test_locked_old_version_update_and_sweep_stale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec_v1, data_v1 = _make_zip_spec("ffmpeg", "1.0.0", update_policy="rolling")
    spec_v2, data_v2 = _make_zip_spec("ffmpeg", "2.0.0", update_policy="rolling")

    base_dir = tmp_path / "deps"
    old_dir = (base_dir / "ffmpeg" / "1.0.0").resolve()
    new_dir = (base_dir / "ffmpeg" / "2.0.0").resolve()

    catalog = DepCatalog.from_specs([spec_v1])
    transport = _build_artifact_transport({spec_v1.url: data_v1, spec_v2.url: data_v2})

    with DependencyManager(base_dir=base_dir, catalog=catalog, transport=transport) as mgr:
        installed_v1 = mgr.acquire("core", {"ffmpeg": "*"})["ffmpeg"]
        assert installed_v1.resolve() == old_dir

        # Swap catalog to v2.0.0.
        catalog._specs = {"ffmpeg": spec_v2}

        real_rmtree = shutil.rmtree

        def locked_rmtree(path, *args, **kwargs):
            if Path(path).resolve() == old_dir:
                raise PermissionError(13, "WinError 32 locked")
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(shutil, "rmtree", locked_rmtree)

        updated_path = mgr.update("ffmpeg")
        assert updated_path.resolve() == new_dir
        assert new_dir.is_dir()
        assert old_dir.is_dir()  # Still locked on disk

        rec = mgr.list_installed()[0]
        assert rec.active_version == "2.0.0"
        assert "1.0.0" in rec.pending_delete_versions
        assert "2.0.0" in rec.installed_versions
        assert "1.0.0" in rec.installed_versions

        # Release the simulated file lock and sweep stale versions.
        monkeypatch.setattr(shutil, "rmtree", real_rmtree)
        cleaned = mgr.sweep_stale()
        assert cleaned >= 1
        assert not old_dir.exists()
        assert new_dir.is_dir()

        rec_after = mgr.list_installed()[0]
        assert rec_after.active_version == "2.0.0"
        assert rec_after.pending_delete_versions == []
        assert rec_after.installed_versions == ["2.0.0"]


# ---------------------------------------------------------------------------
# 7. Cancellation
# ---------------------------------------------------------------------------


def test_cancel_mid_stream_removes_part_and_emits_cancelled(tmp_path: Path) -> None:
    spec, data = _make_zip_spec("yt-dlp", "2026.08.19", update_policy="rolling")
    cancel_event = threading.Event()
    progress_events: list[DepProgress] = []

    mid = max(1, len(data) // 2)
    chunks = [data[:mid], data[mid:]]

    def on_chunk(idx: int) -> None:
        if idx == 1:
            cancel_event.set()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(data))},
            stream=_ControlledByteStream(chunks, on_chunk=on_chunk),
        )

    base_dir = tmp_path / "deps"
    catalog = DepCatalog.from_specs([spec])
    transport = httpx.MockTransport(handler)

    with DependencyManager(
        base_dir=base_dir,
        catalog=catalog,
        transport=transport,
        chunk_size=16,
    ) as mgr:
        with pytest.raises(DepCancelledError):
            mgr.acquire(
                "plugin",
                {"yt-dlp": "*"},
                progress_cb=progress_events.append,
                cancel_event=cancel_event,
            )

    assert not (base_dir / "deps_state.json").exists()
    assert not (base_dir / "yt-dlp" / "2026.08.19").exists()
    assert list((base_dir / ".staging").glob("*.part")) == []
    assert any(evt.stage == "cancelled" for evt in progress_events)


def test_pre_cancelled_event_makes_zero_http_hits(tmp_path: Path) -> None:
    spec, data = _make_zip_spec("qjs", "2025.04.26")
    hits: list[str] = []
    catalog = DepCatalog.from_specs([spec])
    transport = _build_artifact_transport({spec.url: data}, hits=hits)
    cancel_event = threading.Event()
    cancel_event.set()

    with DependencyManager(base_dir=tmp_path / "deps", catalog=catalog, transport=transport) as mgr:
        with pytest.raises(DepCancelledError):
            mgr.acquire("plugin", {"qjs": "*"}, cancel_event=cancel_event)

    assert hits == []


# ---------------------------------------------------------------------------
# 8. Net Size Estimation, Constraint Matching, Update Policy
# ---------------------------------------------------------------------------


def test_estimate_download_size_excludes_installed_compatible(tmp_path: Path) -> None:
    b1_spec, b1_data = _make_zip_spec("B1", "7.1.1")
    b2_spec, b2_data = _make_zip_spec("B2", "2.0.0")
    b3_spec, b3_data = _make_zip_spec("B3", "3.0.0")

    catalog = DepCatalog.from_specs([b1_spec, b2_spec, b3_spec])
    transport = _build_artifact_transport(
        {b1_spec.url: b1_data, b2_spec.url: b2_data, b3_spec.url: b3_data}
    )

    with DependencyManager(base_dir=tmp_path / "deps", catalog=catalog, transport=transport) as mgr:
        assert mgr.estimate_download_size({"B1": ">=7.0,<8.0", "B2": "2.*"}) == (
            b1_spec.size_bytes + b2_spec.size_bytes
        )

        mgr.acquire("A1", {"B1": ">=7.0"})
        assert mgr.estimate_download_size({"B1": ">=7.0,<8.0", "B2": "2.*"}) == b2_spec.size_bytes
        assert mgr.estimate_download_size({"B1": "7.1.*"}) == 0

        # Incompatible installed constraint requires download if catalog satisfies it;
        # here catalog is also 7.1.1 so constraint error is raised.
        with pytest.raises(DepConstraintError):
            mgr.estimate_download_size({"B1": ">=8.0"})

        with pytest.raises(DepNotFoundError):
            mgr.estimate_download_size({"does-not-exist": "*"})

        # If catalog advances to 8.0.0, installed 7.1.1 no longer satisfies >=8.0.
        b1_v8, _ = _make_zip_spec("B1", "8.0.0")
        catalog._specs = {"B1": b1_v8, "B2": b2_spec, "B3": b3_spec}
        assert mgr.estimate_download_size({"B1": ">=8.0"}) == b1_v8.size_bytes


def test_versioning_semver_calver_prerelease_and_malformed() -> None:
    assert parse_version("7.1.1") == ((7, 1, 1), None)
    assert parse_version("v7.1.1+build.42") == ((7, 1, 1), None)
    assert parse_version("2026.12.28") == ((2026, 12, 28), None)
    assert parse_version("1.0.0-alpha.1") == ((1, 0, 0), ((1, "alpha"), (0, 1)))

    assert compare_versions("7.0", "7.0.0") == 0
    assert compare_versions("7.1.1", "7.1.0") == 1
    assert compare_versions("7.0.9", "7.1.0") == -1
    assert compare_versions("1.0.0-alpha.1", "1.0.0-alpha.2") == -1
    assert compare_versions("1.0.0-alpha.2", "1.0.0-beta") == -1
    assert compare_versions("1.0.0-beta", "1.0.0") == -1
    assert compare_versions("2026.12.28", "2026.08.19") == 1

    assert is_newer_version("2026.12.28", "2026.08.19") is True
    assert is_newer_version("7.0.0", "7.0") is False
    assert is_newer_version("7.0.0-rc.1", "7.0.0") is False

    assert satisfies("7.1.1", ">=7.0,<8.0") is True
    assert satisfies("8.0.0", ">=7.0,<8.0") is False
    assert satisfies("7.9.3", "7.*") is True
    assert satisfies("8.0.0", "7.*") is False
    assert satisfies("7.1.5", "7.1.*") is True
    assert satisfies("7.2.0", "7.1.*") is False
    assert satisfies("7.0.0", "7.0") is True
    assert satisfies("7.0.1", "!=7.0.0") is True
    assert satisfies("7.0.0", "!=7.0.0") is False
    assert satisfies("2026.12.28", ">=2026.08.19") is True
    assert satisfies("1.0.0", "*") is True
    assert satisfies("1.0.0", "   ") is True

    for bad in ("", "   ", "v", "abc", "1..2", "1.0.0-", "1.0.0-bad!"):
        with pytest.raises(ValueError):
            parse_version(bad)

    for bad_constraint in ("~=7.0", "=7.0", ">=7.*", ">= "):
        with pytest.raises(ValueError):
            satisfies("7.0.0", bad_constraint)

    with pytest.raises(ValueError):
        satisfies("not-a-version", "*")


def test_check_updates_respects_rolling_vs_pinned(tmp_path: Path) -> None:
    rolling_v1, rolling_data = _make_zip_spec("yt-dlp", "2026.08.19", update_policy="rolling")
    pinned_v1, pinned_data = _make_zip_spec("ffmpeg", "7.1.1", update_policy="pinned")
    rolling_v2, _ = _make_zip_spec("yt-dlp", "2026.12.28", update_policy="rolling")
    pinned_v2, _ = _make_zip_spec("ffmpeg", "7.2.0", update_policy="pinned")

    catalog = DepCatalog.from_specs([rolling_v1, pinned_v1])
    transport = _build_artifact_transport({rolling_v1.url: rolling_data, pinned_v1.url: pinned_data})

    with DependencyManager(base_dir=tmp_path / "deps", catalog=catalog, transport=transport) as mgr:
        mgr.acquire("core", {"yt-dlp": "*", "ffmpeg": "*"})

        catalog._specs = {"yt-dlp": rolling_v2, "ffmpeg": pinned_v2}

        rolling_only = mgr.check_updates(include_pinned=False)
        assert [u.dep_id for u in rolling_only] == ["yt-dlp"]
        assert rolling_only[0].current_version == "2026.08.19"
        assert rolling_only[0].available_version == "2026.12.28"
        assert rolling_only[0].update_policy == "rolling"

        all_updates = mgr.check_updates(include_pinned=True)
        assert {u.dep_id for u in all_updates} == {"yt-dlp", "ffmpeg"}


# ---------------------------------------------------------------------------
# 9. Offline Catalog Fallback & ETag Caching
# ---------------------------------------------------------------------------


def test_catalog_etag_caching_and_304_reuse(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    spec_v1, _ = _make_zip_spec("ffmpeg", "7.1.1")
    payload = _make_catalog_payload([spec_v1])
    seen_if_none_match: list[str | None] = []
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        seen_if_none_match.append(request.headers.get("If-None-Match"))
        if call_count == 1:
            return httpx.Response(
                200,
                headers={"ETag": '"etag-v1"'},
                json=payload,
            )
        return httpx.Response(304)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        catalog = DepCatalog(
            cache_dir=cache_dir,
            catalog_url=f"{BASE_URL}/catalog.json",
            http_client=client,
        )
        specs_first = catalog.load()
        assert specs_first["ffmpeg"].version == "7.1.1"
        assert (cache_dir / CATALOG_CACHE_FILENAME).is_file()
        assert (cache_dir / CATALOG_ETAG_FILENAME).read_text(encoding="utf-8") == '"etag-v1"'
        assert seen_if_none_match[0] is None

        specs_second = catalog.refresh()
        assert specs_second["ffmpeg"].version == "7.1.1"
        assert seen_if_none_match[1] == '"etag-v1"'
        assert call_count == 2


def test_catalog_connect_error_falls_back_to_cache_then_bundled(tmp_path: Path) -> None:
    cache_dir_with_cache = tmp_path / "with_cache"
    cached_spec, _ = _make_zip_spec("custom-engine", "9.9.9")
    (cache_dir_with_cache).mkdir(parents=True)
    (cache_dir_with_cache / CATALOG_CACHE_FILENAME).write_text(
        json.dumps(_make_catalog_payload([cached_spec])),
        encoding="utf-8",
    )

    def fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    with httpx.Client(transport=httpx.MockTransport(fail_handler)) as client:
        cat_cached = DepCatalog(
            cache_dir=cache_dir_with_cache,
            catalog_url=f"{BASE_URL}/catalog.json",
            http_client=client,
        )
        loaded_cached = cat_cached.refresh()
        assert "custom-engine" in loaded_cached
        assert loaded_cached["custom-engine"].version == "9.9.9"

        cache_dir_empty = tmp_path / "no_cache"
        cat_empty = DepCatalog(
            cache_dir=cache_dir_empty,
            catalog_url=f"{BASE_URL}/catalog.json",
            http_client=client,
        )
        loaded_bundled = cat_empty.load()
        assert EXPECTED_BUNDLED_IDS.issubset(set(loaded_bundled.keys()))


def test_bundled_catalog_contains_all_nine_layer_b_engines() -> None:
    catalog = DepCatalog(cache_dir=None, catalog_url=None)
    ids = {spec.id for spec in catalog.list_specs()}
    assert EXPECTED_BUNDLED_IDS.issubset(ids)
    assert len(EXPECTED_BUNDLED_IDS) == 9


# ---------------------------------------------------------------------------
# 10. Extras: single_exe, tar.gz, lookup helpers, staging sweep, DepStateStore
# ---------------------------------------------------------------------------


def test_single_exe_and_tar_gz_extraction_and_helpers(tmp_path: Path) -> None:
    exe_bytes = b"MZ-fake-yt-dlp-binary"
    exe_spec = DepSpec(
        id="yt-dlp",
        name="yt-dlp",
        version="2026.08.19",
        update_policy="rolling",
        url=f"{BASE_URL}/yt-dlp.exe",
        sha256=_sha256(exe_bytes),
        size_bytes=len(exe_bytes),
        extract="single_exe",
        binaries={"yt-dlp": "yt-dlp.exe"},
    )

    tar_payload = _make_tar_gz({"bin/tool.exe": b"tool-bin", "bin/helper.exe": b"helper-bin"})
    tar_spec = DepSpec(
        id="tar-tool",
        name="Tar Tool",
        version="1.2.3",
        update_policy="pinned",
        url=f"{BASE_URL}/tar-tool.tar.gz",
        sha256=_sha256(tar_payload),
        size_bytes=len(tar_payload),
        extract="tar.gz",
        binaries={"tool": "bin/tool.exe", "helper": "bin/helper.exe"},
    )

    base_dir = tmp_path / "deps"
    catalog = DepCatalog.from_specs([exe_spec, tar_spec])
    transport = _build_artifact_transport({exe_spec.url: exe_bytes, tar_spec.url: tar_payload})

    with DependencyManager(base_dir=base_dir, catalog=catalog, transport=transport) as mgr:
        assert mgr.is_installed("yt-dlp") is False
        assert mgr.get_dep_dir("yt-dlp") is None
        assert mgr.get_binary("yt-dlp") is None
        assert mgr.total_disk_usage() == 0

        mgr.acquire("media", {"yt-dlp": "*", "tar-tool": ">=1.0"})

        assert mgr.is_installed("yt-dlp") is True
        assert mgr.is_installed("yt-dlp", ">=2026.08.01") is True
        assert mgr.is_installed("yt-dlp", ">=2027.01.01") is False
        assert mgr.get_dep_dir("yt-dlp") == base_dir / "yt-dlp" / "2026.08.19"
        assert mgr.get_dep_dir("missing") is None

        yt_bin = mgr.get_binary("yt-dlp")
        assert yt_bin is not None and yt_bin.is_file()
        assert yt_bin.read_bytes() == exe_bytes

        tool_bin = mgr.get_binary("tar-tool", "tool")
        helper_bin = mgr.get_binary("tar-tool", "helper")
        assert tool_bin is not None and tool_bin.read_bytes() == b"tool-bin"
        assert helper_bin is not None and helper_bin.read_bytes() == b"helper-bin"
        assert mgr.get_binary("tar-tool", "nonexistent.exe") is None
        assert mgr.get_binary("tar-tool", "../../escape.exe") is None

        # Staging files must not count toward total_disk_usage().
        staging = base_dir / ".staging"
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "orphan.part").write_bytes(b"x" * 10000)

        expected_usage = len(exe_bytes) + len(b"tool-bin") + len(b"helper-bin")
        assert mgr.total_disk_usage() == expected_usage


def test_sweep_stale_cleans_staging_orphans(tmp_path: Path) -> None:
    base_dir = tmp_path / "deps"
    staging = base_dir / ".staging"
    staging.mkdir(parents=True, exist_ok=True)

    orphan_part = staging / "ffmpeg-7.1.1.part"
    orphan_part.write_bytes(b"partial")
    orphan_extract = staging / "ffmpeg-7.1.1.extract.deadbeef"
    orphan_extract.mkdir()
    (orphan_extract / "temp.bin").write_bytes(b"junk")

    with DependencyManager(base_dir=base_dir, catalog=DepCatalog.from_specs([])) as mgr:
        cleaned = mgr.sweep_stale()

    assert cleaned == 2
    assert not orphan_part.exists()
    assert not orphan_extract.exists()


def test_dep_state_store_atomic_round_trip(tmp_path: Path) -> None:
    state_path = tmp_path / "deps_state.json"
    store = DepStateStore(state_path)

    assert store.load() == {}
    assert store.get("ffmpeg") is None
    assert store.delete("ffmpeg") is False

    rec = InstalledDepRecord(
        id="ffmpeg",
        active_version="7.1.1",
        installed_versions=["7.1.1"],
        sha256="abc123",
        size_bytes=42,
        dependents=["A1"],
        pending_delete_versions=[],
        installed_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )
    store.upsert(rec)
    loaded = store.get("ffmpeg")
    assert loaded is not None
    assert loaded.active_version == "7.1.1"
    assert loaded.ref_count == 1
    assert loaded.dependents == ["A1"]

    def add_dep(records: dict[str, InstalledDepRecord]) -> int:
        records["ffmpeg"].dependents.append("A2")
        return records["ffmpeg"].ref_count

    assert store.mutate(add_dep) == 2
    assert store.get("ffmpeg").ref_count == 2  # type: ignore[union-attr]
    assert list(tmp_path.glob("*.tmp")) == []

    assert store.delete("ffmpeg") is True
    assert store.load() == {}

    # Reject unsupported schema versions.
    state_path.write_text(json.dumps({"schema_version": 99, "deps": {}}), encoding="utf-8")
    with pytest.raises(ValueError):
        store.load()


def test_imagemagick_bundled_spec_and_7z_extraction_security(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    catalog = DepCatalog(cache_dir=None, catalog_url=None)
    im = catalog.get("imagemagick")
    assert im is not None
    assert im.extract == "7z"
    assert satisfies(im.version, ">=7.0")
    assert len(im.sha256) == 64
    assert im.size_bytes > 0
    assert im.url.startswith("https://github.com/ImageMagick/ImageMagick/releases/download/")
    assert im.binaries["magick"] == "magick.exe"

    fake_7z = tmp_path / "sample.7z"
    fake_7z.write_bytes(b"7z-dummy")
    extract_dir = tmp_path / "extract"
    extract_dir.mkdir()

    def _run_stub(verbose_out: str, list_out: str, extract_calls: list[list[str]]):
        def _fake_run(cmd, **_kwargs):
            if "-tvf" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=verbose_out, stderr="")
            if "-tf" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=list_out, stderr="")
            extract_calls.append(list(cmd))
            (extract_dir / "magick.exe").write_bytes(b"MZ")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return _fake_run

    with DependencyManager(base_dir=tmp_path / "deps", catalog=DepCatalog.from_specs([])) as mgr:
        monkeypatch.setattr(mgr, "_find_bsdtar", lambda: "tar.exe")

        # Traversal rejected before extraction
        calls: list[list[str]] = []
        monkeypatch.setattr(
            subprocess,
            "run",
            _run_stub("-rw-r--r-- 0 0 0 10 Dec 26 02:00 ../../evil.exe\n", "../../evil.exe\n", calls),
        )
        with pytest.raises(DepExtractionError, match="Path traversal"):
            mgr._extract_7z(fake_7z, extract_dir)
        assert calls == []

        # Symlink rejected before extraction
        monkeypatch.setattr(
            subprocess,
            "run",
            _run_stub("lrwxrwxrwx 0 0 0 10 Dec 26 02:00 link.exe -> evil.exe\n", "link.exe\n", calls),
        )
        with pytest.raises(DepExtractionError, match="Symlink"):
            mgr._extract_7z(fake_7z, extract_dir)
        assert calls == []

        # Hardlink rejected before extraction
        monkeypatch.setattr(
            subprocess,
            "run",
            _run_stub("hrwxr-xr-x 0 0 0 0 Dec 26 02:00 hl.exe link to magick.exe\n", "hl.exe\n", calls),
        )
        with pytest.raises(DepExtractionError, match="Hardlink"):
            mgr._extract_7z(fake_7z, extract_dir)
        assert calls == []

        # Safe regular file extracts cleanly
        monkeypatch.setattr(
            subprocess,
            "run",
            _run_stub("-rw-r--r-- 0 0 0 10 Dec 26 02:00 magick.exe\n", "magick.exe\n", calls),
        )
        mgr._extract_7z(fake_7z, extract_dir)
        assert len(calls) == 1
        assert (extract_dir / "magick.exe").is_file()
