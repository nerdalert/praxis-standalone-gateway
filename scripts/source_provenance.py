#!/usr/bin/env python3
"""Resolve the Praxis Core source locked by the AI candidate."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

CORE_URLS = {
    "https://github.com/praxis-proxy/praxis",
    "https://github.com/praxis-proxy/praxis.git",
}
REVISION = re.compile(r"^[0-9a-f]{40}$")


def locked_core_revision(lockfile: Path) -> str:
    """Return the one exact Praxis Core commit referenced by Cargo.lock."""
    with lockfile.open("rb") as stream:
        document = tomllib.load(stream)

    revisions: set[str] = set()
    for package in document.get("package", []):
        source = package.get("source", "")
        if not source.startswith("git+"):
            continue
        source_url, separator, commit = source[4:].partition("#")
        parsed = urlsplit(source_url)
        canonical = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if canonical not in CORE_URLS:
            continue
        revision = parse_qs(parsed.query).get("rev", [])
        if not separator or not REVISION.fullmatch(commit) or revision != [commit]:
            raise ValueError(f"invalid locked Praxis Core source in Cargo.lock: {source}")
        revisions.add(commit)

    if len(revisions) != 1:
        raise ValueError(
            "Cargo.lock must pin one Praxis Core commit; "
            f"found {', '.join(sorted(revisions)) or 'none'}"
        )
    return next(iter(revisions))


def git_value(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def prepare_local_core_mirror(core_root: Path, revision: str, mirror: Path) -> int:
    """Copy the locked Core commit and its tree into a standalone shallow mirror."""
    mirror = mirror.resolve()
    if mirror.exists():
        raise ValueError(f"local Core mirror path already exists: {mirror}")
    mirror.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", str(mirror)], check=True, capture_output=True, text=True)
    subprocess.run(
        [
            "git",
            f"--git-dir={mirror}",
            "fetch",
            "--depth=1",
            "--no-tags",
            str(core_root),
            revision,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    fetched = git_value(mirror, "rev-parse", "FETCH_HEAD")
    if fetched != revision:
        raise ValueError(f"local Core mirror resolved {fetched}, expected {revision}")
    missing = subprocess.run(
        [
            "git",
            f"--git-dir={mirror}",
            "rev-list",
            "--objects",
            "--missing=print",
            revision,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    missing_objects = [line for line in missing.splitlines() if line.startswith("?")]
    if missing_objects:
        raise ValueError(
            "local Core mirror is missing objects required by the locked commit: "
            f"{len(missing_objects)} missing"
        )
    return sum(1 for line in missing.splitlines() if line)


def prepare_provenance(
    lockfile: Path,
    core_root: Path | None,
    git_config: Path | None,
    source_mirror: Path | None = None,
) -> dict[str, object]:
    revision = locked_core_revision(lockfile)
    result: dict[str, object] = {
        "locked_core_revision": revision,
        "core_root": None,
        "core_head": None,
        "core_diff_sha256": None,
        "core_status": "not-checked",
        "cargo_git_config": None,
        "cargo_git_source_mirror": None,
        "cargo_git_source_objects": None,
    }
    if core_root is None:
        if git_config is not None or source_mirror is not None:
            raise ValueError("--git-config and --source-mirror require --core-root")
        return result

    if (git_config is None) != (source_mirror is None):
        raise ValueError("--git-config and --source-mirror must be supplied together")

    root = core_root.resolve(strict=True)
    head = git_value(root, "rev-parse", "HEAD")
    if head != revision:
        raise ValueError(f"CORE_ROOT revision mismatch: Cargo.lock pins {revision}, checkout is {head}")
    status = git_value(root, "status", "--porcelain=v1", "--untracked-files=all")
    if status:
        raise ValueError(f"CORE_ROOT must be clean; found changes:\n{status}")

    diff = subprocess.run(
        ["git", "-C", str(root), "diff", "--binary", "HEAD"],
        check=True,
        capture_output=True,
    ).stdout
    result.update(
        {
            "core_root": str(root),
            "core_head": head,
            "core_diff_sha256": hashlib.sha256(diff).hexdigest(),
            "core_status": "clean",
        }
    )

    if git_config is not None and source_mirror is not None:
        config = git_config.resolve()
        config.parent.mkdir(parents=True, exist_ok=True)
        mirror = source_mirror.resolve()
        source_object_count = prepare_local_core_mirror(root, revision, mirror)
        # A partial worktree can have a promisor remote. Give Cargo a standalone
        # local mirror so fetching the locked commit cannot fall through to it.
        config.write_text(
            f'[url "{mirror.as_uri()}"]\n'
            "\tinsteadOf = https://github.com/praxis-proxy/praxis\n",
            encoding="utf-8",
        )
        config.chmod(0o600)
        result["cargo_git_config"] = str(config)
        result["cargo_git_source_mirror"] = str(mirror)
        result["cargo_git_source_objects"] = source_object_count
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lockfile", type=Path, required=True)
    parser.add_argument("--core-root", type=Path)
    parser.add_argument("--git-config", type=Path)
    parser.add_argument("--source-mirror", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = prepare_provenance(
            args.lockfile,
            args.core_root,
            args.git_config,
            args.source_mirror,
        )
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        print(f"source provenance error: {error}", file=sys.stderr)
        return 2

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
