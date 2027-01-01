"""Thread-safe atomic JSON state store for installed dependencies."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from ggu_vdod.core.deps.models import InstalledDepRecord

T = TypeVar("T")

SUPPORTED_SCHEMA_VERSION = 1


class DepStateStore:
    """Persists ``InstalledDepRecord`` entries atomically under an ``RLock``."""

    def __init__(self, state_path: Path | str) -> None:
        self.state_path = Path(state_path)
        self._lock = threading.RLock()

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

    def load(self) -> dict[str, InstalledDepRecord]:
        """Load installed dependency records from disk (empty dict if missing)."""
        with self._lock:
            if not self.state_path.exists():
                return {}
            raw_text = self.state_path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
            if not isinstance(payload, dict):
                raise ValueError(
                    f"State file must contain a JSON object, got {type(payload).__name__}"
                )
            if "schema_version" in payload and payload["schema_version"] != SUPPORTED_SCHEMA_VERSION:
                raise ValueError(
                    f"Unsupported state schema_version {payload['schema_version']!r}; "
                    f"expected {SUPPORTED_SCHEMA_VERSION}"
                )
            raw_deps = payload.get("deps", {})
            if not isinstance(raw_deps, dict):
                raise ValueError("State file 'deps' field must be a JSON object")

            records: dict[str, InstalledDepRecord] = {}
            for dep_id, raw_record in raw_deps.items():
                if not isinstance(raw_record, dict):
                    raise ValueError(f"State entry for {dep_id!r} must be an object")
                entry = dict(raw_record)
                entry.setdefault("id", dep_id)
                records[dep_id] = InstalledDepRecord.from_dict(entry)
            return records

    def save(self, records: dict[str, InstalledDepRecord]) -> None:
        """Atomically persist the full map of installed dependency records."""
        with self._lock:
            payload: dict[str, object] = {
                "schema_version": SUPPORTED_SCHEMA_VERSION,
                "deps": {dep_id: record.to_dict() for dep_id, record in records.items()},
            }
            self._atomic_write_json(payload)

    def get(self, dep_id: str) -> InstalledDepRecord | None:
        """Return the installed record for ``dep_id``, or ``None`` if absent."""
        with self._lock:
            return self.load().get(dep_id)

    def upsert(self, record: InstalledDepRecord) -> None:
        """Insert or replace a single dependency record atomically."""
        with self._lock:
            records = self.load()
            records[record.id] = record
            self.save(records)

    def delete(self, dep_id: str) -> bool:
        """Remove a dependency record if present; return True if deleted."""
        with self._lock:
            records = self.load()
            if dep_id not in records:
                return False
            del records[dep_id]
            self.save(records)
            return True

    def mutate(self, fn: Callable[[dict[str, InstalledDepRecord]], T]) -> T:
        """Run ``fn(records)`` under lock, atomically saving any mutations."""
        with self._lock:
            records = self.load()
            result = fn(records)
            self.save(records)
            return result
