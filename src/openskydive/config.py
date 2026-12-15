"""Zero-dependency `.env` loader and environment configuration helpers."""

from __future__ import annotations

import os
from pathlib import Path


def load_dotenv(paths: tuple[Path, ...] | None = None) -> list[Path]:
    """Load `KEY=VALUE` pairs from `.env` files without overriding existing env vars."""
    candidates = paths or (
        Path.cwd() / ".env",
        Path.home() / ".openskydive" / ".env",
    )
    loaded: list[Path] = []
    for path in candidates:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            if (len(val) >= 2) and (
                (val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")
            ):
                val = val[1:-1]
            if key not in os.environ:
                os.environ[key] = val
        loaded.append(path)
    return loaded
