"""Plugin catalog loader with ETag caching and bundled offline fallback."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

import httpx

from ggu_vdod.core.plugins.manifest import parse_manifest, validate_manifest
from ggu_vdod.core.plugins.models import PluginManifest, PluginManifestError

CATALOG_CACHE_FILENAME = "catalog_plugins.json"
CATALOG_ETAG_FILENAME = "catalog_plugins.etag"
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


def _parse_catalog_payload(payload: Any) -> dict[str, PluginManifest]:
    if not isinstance(payload, dict):
        raise ValueError(
            f"Plugin catalog payload must be a JSON object, got {type(payload).__name__}"
        )

    if "schema_version" in payload:
        schema_version = payload["schema_version"]
        if schema_version != SUPPORTED_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported plugin catalog schema_version {schema_version!r}; "
                f"expected {SUPPORTED_SCHEMA_VERSION}"
            )

    raw_plugins = payload.get("plugins")
    manifests: dict[str, PluginManifest] = {}

    if isinstance(raw_plugins, dict):
        for plugin_id, raw_manifest in raw_plugins.items():
            if not isinstance(raw_manifest, dict):
                raise ValueError(f"Plugin catalog entry for {plugin_id!r} must be an object")
            entry = dict(raw_manifest)
            if "id" in entry and entry["id"] != plugin_id:
                raise ValueError(
                    f"Plugin catalog key {plugin_id!r} does not match manifest id {entry['id']!r}"
                )
            entry.setdefault("id", plugin_id)
            manifest = parse_manifest(entry)
            manifests[manifest.id] = manifest
        return manifests

    if isinstance(raw_plugins, list):
        for raw_manifest in raw_plugins:
            manifest = parse_manifest(raw_manifest)
            manifests[manifest.id] = manifest
        return manifests

    raise ValueError("Plugin catalog payload must contain a 'plugins' object or list")


class PluginCatalog:
    """Loads, caches, and queries Layer A plugin manifests."""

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
            else Path(__file__).with_name("bundled_plugins_catalog.json")
        )
        self._http_client = http_client
        self._timeout = timeout
        self._manifests: dict[str, PluginManifest] | None = None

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
    def from_manifests(
        cls,
        manifests: dict[str, PluginManifest] | list[PluginManifest],
        cache_dir: Path | str | None = None,
    ) -> PluginCatalog:
        """Create an in-memory catalog pre-populated with validated manifests."""
        instance = cls(cache_dir=cache_dir, catalog_url=None)
        validated: dict[str, PluginManifest] = {}
        items = manifests.values() if isinstance(manifests, dict) else manifests
        for manifest in items:
            m = validate_manifest(manifest)
            validated[m.id] = m
        instance._manifests = validated
        return instance

    def _read_manifests_file(self, path: Path) -> dict[str, PluginManifest]:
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

    def _fetch_remote(self) -> dict[str, PluginManifest] | None:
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
                return self._read_manifests_file(cache_path)
            return None

        if response.status_code != 200:
            return None

        payload = response.json()
        manifests = _parse_catalog_payload(payload)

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

        return manifests

    def _load_cache_or_bundled(self) -> dict[str, PluginManifest]:
        cache_path = self._cache_path
        if cache_path is not None and cache_path.exists():
            try:
                return self._read_manifests_file(cache_path)
            except (OSError, ValueError, PluginManifestError):
                pass
        return self._read_manifests_file(self._bundled_path)

    def load(self, force_refresh: bool = False) -> dict[str, PluginManifest]:
        """Load plugin manifests from remote (with ETag), local cache, or bundled JSON."""
        cache_path = self._cache_path
        has_cache = cache_path is not None and cache_path.exists()

        manifests: dict[str, PluginManifest] | None = None
        if self._catalog_url is not None and (force_refresh or not has_cache):
            try:
                manifests = self._fetch_remote()
            except (httpx.HTTPError, OSError, ValueError, PluginManifestError):
                manifests = None

        if manifests is None:
            manifests = self._load_cache_or_bundled()

        self._manifests = manifests
        return dict(self._manifests)

    def refresh(self) -> dict[str, PluginManifest]:
        """Force a refresh from the configured remote catalog URL."""
        return self.load(force_refresh=True)

    def get(self, plugin_id: str) -> PluginManifest | None:
        """Return the manifest for *plugin_id*, loading lazily if needed."""
        if self._manifests is None:
            self.load(force_refresh=False)
        assert self._manifests is not None
        return self._manifests.get(plugin_id)

    def list_manifests(self) -> list[PluginManifest]:
        """Return all known plugin manifests, loading lazily if needed."""
        if self._manifests is None:
            self.load(force_refresh=False)
        assert self._manifests is not None
        return list(self._manifests.values())
