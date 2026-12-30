"""Thread-safe atomic JSON state store for installed plugins and sidebar tab order."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from ggu_vdod.core.plugins.models import InstalledPluginRecord

T = TypeVar("T")

STATE_FILENAME = "plugins_state.json"
SUPPORTED_SCHEMA_VERSION = 1


def _dedupe_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            result.append(s)
    return result


class PluginStateStore:
    """Persists ``InstalledPluginRecord`` entries and ``tab_order`` atomically under an ``RLock``."""

    def __init__(self, state_path: Path | str) -> None:
        path = Path(state_path)
        if path.exists() and path.is_dir():
            path = path / STATE_FILENAME
        self.state_path = path
        self._lock = threading.RLock()

    @classmethod
    def for_base_dir(cls, base_dir: Path | str) -> PluginStateStore:
        """Create a store at ``<base_dir>/plugins_state.json``."""
        return cls(Path(base_dir) / STATE_FILENAME)

    def _atomic_write_json(self, payload: dict[str, object]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.state_path.parent,
                prefix=f".{self.state_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                json.dump(payload, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.state_path)
        except Exception:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    def load_full(self) -> tuple[dict[str, InstalledPluginRecord], list[str]]:
        """Load installed plugin records and ``tab_order`` from disk."""
        with self._lock:
            if not self.state_path.exists():
                return {}, []
            raw_text = self.state_path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
            if not isinstance(payload, dict):
                raise ValueError(
                    f"Plugin state file must contain a JSON object, got {type(payload).__name__}"
                )
            if (
                "schema_version" in payload
                and payload["schema_version"] != SUPPORTED_SCHEMA_VERSION
            ):
                raise ValueError(
                    f"Unsupported plugin state schema_version {payload['schema_version']!r}; "
                    f"expected {SUPPORTED_SCHEMA_VERSION}"
                )

            raw_plugins = payload.get("plugins", {})
            if not isinstance(raw_plugins, dict):
                raise ValueError("Plugin state file 'plugins' field must be a JSON object")

            records: dict[str, InstalledPluginRecord] = {}
            for plugin_id, raw_record in raw_plugins.items():
                if not isinstance(raw_record, dict):
                    raise ValueError(f"Plugin state entry for {plugin_id!r} must be an object")
                entry = dict(raw_record)
                entry.setdefault("id", plugin_id)
                records[plugin_id] = InstalledPluginRecord.from_dict(entry)

            raw_order = payload.get("tab_order", [])
            if not isinstance(raw_order, list):
                raise ValueError("Plugin state file 'tab_order' field must be a list")
            tab_order = _dedupe_order([str(item) for item in raw_order])
            return records, tab_order

    def load(self) -> dict[str, InstalledPluginRecord]:
        """Load installed plugin records from disk (empty dict if missing)."""
        records, _ = self.load_full()
        return records

    def save(
        self,
        records: dict[str, InstalledPluginRecord],
        tab_order: list[str] | None = None,
    ) -> None:
        """Atomically persist installed plugin records and ``tab_order``."""
        with self._lock:
            if tab_order is None:
                _, current_order = self.load_full()
            else:
                current_order = _dedupe_order(tab_order)
            payload: dict[str, object] = {
                "schema_version": SUPPORTED_SCHEMA_VERSION,
                "plugins": {pid: rec.to_dict() for pid, rec in records.items()},
                "tab_order": current_order,
            }
            self._atomic_write_json(payload)

    def get(self, plugin_id: str) -> InstalledPluginRecord | None:
        """Return the installed record for *plugin_id*, or ``None`` if absent."""
        with self._lock:
            return self.load().get(plugin_id)

    def upsert(self, record: InstalledPluginRecord) -> None:
        """Insert or replace a single plugin record atomically."""
        with self._lock:
            records, tab_order = self.load_full()
            records[record.id] = record
            self.save(records, tab_order=tab_order)

    def delete(self, plugin_id: str) -> bool:
        """Remove a plugin record (and prune it from ``tab_order``) if present."""
        with self._lock:
            records, tab_order = self.load_full()
            if plugin_id not in records:
                return False
            del records[plugin_id]
            new_order = [pid for pid in tab_order if pid != plugin_id]
            self.save(records, tab_order=new_order)
            return True

    def mutate(self, fn: Callable[[dict[str, InstalledPluginRecord]], T]) -> T:
        """Run ``fn(records)`` under lock, atomically saving any mutations."""
        with self._lock:
            records, tab_order = self.load_full()
            result = fn(records)
            self.save(records, tab_order=tab_order)
            return result

    def get_tab_order(self) -> list[str]:
        """Return the persisted sidebar ``tab_order``."""
        with self._lock:
            _, tab_order = self.load_full()
            return list(tab_order)

    def set_tab_order(self, order: list[str]) -> list[str]:
        """Persist a new deduplicated sidebar ``tab_order``."""
        with self._lock:
            records, _ = self.load_full()
            cleaned = _dedupe_order(order)
            self.save(records, tab_order=cleaned)
            return cleaned
