"""Allow running OpenSkydive via `python -m openskydive`."""

from openskydive.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
