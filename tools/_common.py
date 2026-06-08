"""Shared helpers for tools. Keep deterministic, importable, and side-effect-free at import time."""
from __future__ import annotations

import json
import os
from pathlib import Path

from dotenv import load_dotenv

# Project root = parent of this tools/ directory.
ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".tmp"

# Load .env once on import so every tool gets credentials without boilerplate.
load_dotenv(ROOT / ".env")


def env(key: str, default: str | None = None) -> str | None:
    """Read an environment variable (from .env or the shell)."""
    return os.getenv(key, default)


def require_env(key: str) -> str:
    """Read a required env var, raising a clear error if missing."""
    val = os.getenv(key)
    if not val:
        raise RuntimeError(f"Missing required env var: {key}. Add it to .env (see .env.example).")
    return val


def read_json(path: str | Path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: str | Path, data, *, indent: int = 2) -> Path:
    """Write JSON, creating parent dirs as needed. Returns the path written."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=indent, ensure_ascii=False)
    return p
