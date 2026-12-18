"""Thin CLI entrypoint for the GGU_VDOD live QA matrix harness."""

from __future__ import annotations

import sys
from pathlib import Path


def _bootstrap_paths() -> None:
    scripts_dir = Path(__file__).resolve().parent
    repo_root = scripts_dir.parent
    src_dir = repo_root / "src"
    for entry in (str(scripts_dir), str(src_dir)):
        if entry not in sys.path:
            sys.path.insert(0, entry)


def main() -> int:
    _bootstrap_paths()
    from qa_harness.runner import main as runner_main

    return runner_main()


if __name__ == "__main__":
    raise SystemExit(main())
