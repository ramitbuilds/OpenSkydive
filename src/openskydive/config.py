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


def save_dotenv_values(updates: dict[str, str], path: Path | None = None) -> Path:
    """Update or append `KEY=VALUE` entries in `.env` and update `os.environ`."""
    target = path or (Path.cwd() / ".env")
    existing_lines: list[str] = []
    if target.is_file():
        existing_lines = target.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    new_lines: list[str] = []
    for raw in existing_lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in remaining:
                val = remaining.pop(k)
                new_lines.append(f"{k}={val}")
                os.environ[k] = val
                continue
        new_lines.append(raw)

    for k, val in remaining.items():
        new_lines.append(f"{k}={val}")
        os.environ[k] = val

    target.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return target
