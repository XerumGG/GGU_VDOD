"""Run GGU_VDOD with ``python -m ggu_vdod``."""

import sys

from .app import main


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
