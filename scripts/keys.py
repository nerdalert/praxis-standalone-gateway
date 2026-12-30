#!/usr/bin/env python3
"""Create, rotate, list, or revoke gateway credentials in the local Policy directory."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import re
import secrets
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import yaml

from render_config import load_operator_config


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STORE = ROOT / "config" / "runtime" / "keys.yaml"
DEFAULT_PRIVATE = ROOT / "private" / "tokens"
HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
KEY_ID_RE = re.compile(r"^[0-9a-f]{16}$")
USER_RE = re.compile(r"^[A-Za-z0-9._@+-]+$")


@contextmanager
def lock_store(store: Path) -> Iterator[tuple[Path, Path]]:
    """Serialize mutations on a stable inode across atomic store replacements."""
    store = store.resolve()
    store.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(store.parent, 0o700)
    lock = store.with_name(f".{store.name}.lock")
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield store, lock
    finally:
        os.close(descriptor)


def read_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as source:
        document = yaml.safe_load(source)
    if not isinstance(document, dict) or set(document) != {"keys"} or not isinstance(document["keys"], list):
        raise ValueError("key store must contain only a 'keys' list")
    records = document["keys"]
    identifiers: set[str] = set()
    for record in records:
        if (
            not isinstance(record, dict)
            or set(record) != {"hash", "user", "key_id"}
            or not isinstance(record.get("hash"), str)
            or HASH_RE.fullmatch(record["hash"]) is None
            or not isinstance(record.get("user"), str)
            or USER_RE.fullmatch(record["user"]) is None
            or not isinstance(record.get("key_id"), str)
            or KEY_ID_RE.fullmatch(record["key_id"]) is None
            or record["key_id"] != record["hash"][7:23]
        ):
            raise ValueError("key store contains an invalid key record")
        if record["key_id"] in identifiers:
            raise ValueError("key store contains a duplicate key identifier")
        identifiers.add(record["key_id"])
    return records


def write_records(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            yaml.safe_dump({"keys": records}, output, sort_keys=False)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def write_private_key(path: Path, key: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(key)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def issue_key(
    operator_config: Path,
    store: Path,
    private_key: Path | None,
    subject: str,
    rotate: bool = False,
) -> tuple[str, Path]:
    users = load_operator_config(operator_config)["users"]
    if subject not in users:
        raise ValueError(f"unknown configured subject {subject!r}")
    with lock_store(store) as (store, lock):
        records = read_records(store)
        if rotate:
            records = [record for record in records if record["user"] != subject]
        key = f"pxg_{secrets.token_urlsafe(32)}"
        digest = hashlib.sha256(key.encode("ascii")).hexdigest()
        key_id = digest[:16]
        if any(record["key_id"] == key_id for record in records):
            raise ValueError("generated key identifier collision; retry the operation")
        records.append({"hash": f"sha256:{digest}", "user": subject, "key_id": key_id})
        key_file = private_key or DEFAULT_PRIVATE / f"{subject}-{key_id}.token"
        if key_file.resolve() in {store, lock}:
            raise ValueError("key output must be separate from the key store and its lock")
        previous_key = key_file.read_text(encoding="utf-8") if key_file.exists() else None
        write_private_key(key_file, key)
        try:
            write_records(store, records)
        except BaseException:
            if previous_key is None:
                key_file.unlink(missing_ok=True)
            else:
                write_private_key(key_file, previous_key.rstrip("\n"))
            raise
        return key_id, key_file


def revoke_key(store: Path, selector: str) -> int:
    if len(selector) < 8 or re.fullmatch(r"[0-9a-f]+", selector) is None:
        raise ValueError("key selector must be at least 8 lowercase hexadecimal characters")
    with lock_store(store) as (store, _):
        records = read_records(store)
        matched = [record for record in records if record["key_id"] == selector]
        if not matched:
            matched = [record for record in records if record["key_id"].startswith(selector)]
        if len(matched) != 1:
            raise ValueError("key selector must identify exactly one active key ID")
        key_id = matched[0]["key_id"]
        write_records(store, [record for record in records if record["key_id"] != key_id])
        return len(records) - 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operator-config", type=Path, default=ROOT / "config" / "operator.yaml")
    parser.add_argument("--store", type=Path, default=DEFAULT_STORE)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("create", "rotate"):
        command_parser = subparsers.add_parser(command)
        command_parser.add_argument("subject")
        command_parser.add_argument("--out", type=Path)
    revoke_parser = subparsers.add_parser("revoke")
    revoke_parser.add_argument("key_id")
    subparsers.add_parser("list")
    args = parser.parse_args()
    try:
        if args.command in {"create", "rotate"}:
            key_id, private_key = issue_key(
                args.operator_config,
                args.store,
                args.out,
                args.subject,
                rotate=args.command == "rotate",
            )
            print(f"created key {key_id} for {args.subject}; credential saved with mode 0600")
            print(f"credential file: {private_key}")
        elif args.command == "revoke":
            remaining = revoke_key(args.store, args.key_id)
            print(f"revoked key {args.key_id}; {remaining} active key(s) remain")
        else:
            for record in read_records(args.store):
                print(f"{record['key_id']}\t{record['user']}")
    except (OSError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
