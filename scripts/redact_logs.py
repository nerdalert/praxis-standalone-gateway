#!/usr/bin/env python3
"""Redact task-local credentials from container logs read on stdin."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def secrets() -> list[str]:
    values = [
        os.environ.get("OPENAI_UPSTREAM_KEY", ""),
        os.environ.get("ANTHROPIC_UPSTREAM_KEY", ""),
        os.environ.get("FIXTURE_CONTROL_TOKEN", ""),
    ]
    token_dir = Path(os.environ.get("TOKEN_DIR", "/nonexistent"))
    if token_dir.is_dir():
        for path in token_dir.glob("*.token"):
            try:
                values.append(path.read_text(encoding="ascii").strip())
            except (OSError, UnicodeError):
                continue
    return sorted((value for value in set(values) if len(value) >= 8), key=len, reverse=True)


def main() -> None:
    hidden = secrets()
    for line in sys.stdin:
        for secret in hidden:
            line = line.replace(secret, "[REDACTED]")
        sys.stdout.write(line)


if __name__ == "__main__":
    main()
