"""Dependency catalog loader with ETag caching and bundled offline fallback."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

import httpx

from ggu_vdod.core.deps.models import DepSpec

CATALOG_CACHE_FILENAME = "catalog_deps.json"
CATALOG_ETAG_FILENAME = "catalog_deps.etag"
SUPPORTED_SCHEMA_VERSION = 1


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _parse_catalog_payload(payload: Any) -> dict[str, DepSpec]:
    if not isinstance(payload, dict):
        raise ValueError(f"Catalog payload must be a JSON object, got {type(payload).__name__}")

    if "schema_version" in payload:
        schema_version = payload["schema_version"]
        if schema_version != SUPPORTED_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported catalog schema_version {schema_version!r}; "
                f"expected {SUPPORTED_SCHEMA_VERSION}"
            )

    raw_deps = payload.get("deps")
    if not isinstance(raw_deps, dict):
        raise ValueError("Catalog payload must contain a 'deps' object")

    specs: dict[str, DepSpec] = {}
    for dep_id, raw_spec in raw_deps.items():
        if not isinstance(raw_spec, dict):
            raise ValueError(f"Catalog entry for {dep_id!r} must be an object")
        entry = dict(raw_spec)
        if "id" in entry and entry["id"] != dep_id:
            raise ValueError(
                f"Catalog entry key {dep_id!r} does not match spec id {entry['id']!r}"
            )
        entry.setdefault("id", dep_id)
        specs[dep_id] = DepSpec.from_dict(entry)
    return specs


class DepCatalog:
    """Loads, caches, and queries Layer B dependency specifications."""

    def __init__(
        self,
        cache_dir: Path | str | None = None,
        catalog_url: str | None = None,
        bundled_path: Path | str | None = None,
        http_client: httpx.Client | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._catalog_url = catalog_url
        self._bundled_path = (
            Path(bundled_path)
            if bundled_path is not None
            else Path(__file__).with_name("bundled_deps_catalog.json")
        )
        self._http_client = http_client
        self._timeout = timeout
        self._specs: dict[str, DepSpec] | None = None

    @property
    def _cache_path(self) -> Path | None:
        if self._cache_dir is None:
            return None
        return self._cache_dir / CATALOG_CACHE_FILENAME

    @property
    def _etag_path(self) -> Path | None:
        if self._cache_dir is None:
            return None
        return self._cache_dir / CATALOG_ETAG_FILENAME

    @classmethod
    def from_specs(
        cls,
        specs: dict[str, DepSpec] | list[DepSpec],
        cache_dir: Path | str | None = None,
    ) -> DepCatalog:
        """Create a catalog pre-populated with specs without network or disk I/O."""
        instance = cls(cache_dir=cache_dir, catalog_url=None)
        if isinstance(specs, dict):
            instance._specs = dict(specs)
        else:
            instance._specs = {spec.id: spec for spec in specs}
        return instance

    def _read_specs_file(self, path: Path) -> dict[str, DepSpec]:
        raw_text = path.read_text(encoding="utf-8")
        return _parse_catalog_payload(json.loads(raw_text))

    def _read_etag(self) -> str | None:
        etag_path = self._etag_path
        if etag_path is None or not etag_path.exists():
            return None
        try:
            value = etag_path.read_text(encoding="utf-8").strip()
            return value or None
        except OSError:
            return None

    def _fetch_remote(self) -> dict[str, DepSpec] | None:
        assert self._catalog_url is not None
        headers: dict[str, str] = {}
        cache_path = self._cache_path
        if cache_path is not None and cache_path.exists():
            etag = self._read_etag()
            if etag:
                headers["If-None-Match"] = etag

        if self._http_client is not None:
            response = self._http_client.get(self._catalog_url, headers=headers)
        else:
            with httpx.Client(timeout=self._timeout) as client:
                response = client.get(self._catalog_url, headers=headers)

        if response.status_code == 304:
            if cache_path is not None and cache_path.exists():
                return self._read_specs_file(cache_path)
            return None

        if response.status_code != 200:
            return None

        payload = response.json()
        specs = _parse_catalog_payload(payload)

        if cache_path is not None:
            _atomic_write_text(
                cache_path,
                json.dumps(payload, indent=2, sort_keys=False),
            )
            etag_path = self._etag_path
            if etag_path is not None:
                etag_header = response.headers.get("ETag", "").strip()
                if etag_header:
                    _atomic_write_text(etag_path, etag_header)
                else:
                    try:
                        etag_path.unlink(missing_ok=True)
                    except OSError:
                        pass

        return specs

    def _load_cache_or_bundled(self) -> dict[str, DepSpec]:
        cache_path = self._cache_path
        if cache_path is not None and cache_path.exists():
            try:
                return self._read_specs_file(cache_path)
            except (OSError, ValueError):
                pass
        return self._read_specs_file(self._bundled_path)

    def load(self, force_refresh: bool = False) -> dict[str, DepSpec]:
        """Load dependency specs from remote (with ETag), local cache, or bundled JSON."""
        cache_path = self._cache_path
        has_cache = cache_path is not None and cache_path.exists()

        specs: dict[str, DepSpec] | None = None
        if self._catalog_url is not None and (force_refresh or not has_cache):
            try:
                specs = self._fetch_remote()
            except (httpx.HTTPError, OSError, ValueError):
                specs = None

        if specs is None:
            specs = self._load_cache_or_bundled()

        self._specs = specs
        return dict(self._specs)

    def refresh(self) -> dict[str, DepSpec]:
        """Force a refresh from the configured remote catalog URL."""
        return self.load(force_refresh=True)

    def get(self, dep_id: str) -> DepSpec | None:
        """Return the specification for ``dep_id``, loading lazily if needed."""
        if self._specs is None:
            self.load(force_refresh=False)
        assert self._specs is not None
        return self._specs.get(dep_id)

    def list_specs(self) -> list[DepSpec]:
        """Return all known dependency specifications, loading lazily if needed."""
        if self._specs is None:
            self.load(force_refresh=False)
        assert self._specs is not None
        return list(self._specs.values())
