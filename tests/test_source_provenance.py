"""Tests for Cargo.lock-to-image Core provenance checks."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from source_provenance import locked_core_revision, prepare_provenance  # noqa: E402


class SourceProvenanceTests(unittest.TestCase):
    def make_git_checkout(self, root: Path) -> str:
        root.mkdir()
        subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True)
        (root / "core.txt").write_text("locked core\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "core.txt"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "test core"], check=True)
        return subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    @staticmethod
    def write_lock(path: Path, revision: str) -> None:
        path.write_text(
            """version = 4

[[package]]
name = "praxis-filter"
version = "0.1.0"
source = "git+https://github.com/praxis-proxy/praxis?rev={revision}#{revision}"
""".format(revision=revision),
            encoding="utf-8",
        )

    def test_locked_core_is_derived_and_local_source_is_configured(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            core = root / "core"
            revision = self.make_git_checkout(core)
            lockfile = root / "Cargo.lock"
            self.write_lock(lockfile, revision)
            git_config = root / "cargo-git-config"
            mirror = root / "core-cargo-source.git"

            provenance = prepare_provenance(lockfile, core, git_config, mirror)

            self.assertEqual(provenance["locked_core_revision"], revision)
            self.assertEqual(provenance["core_head"], revision)
            self.assertEqual(provenance["core_status"], "clean")
            self.assertEqual(provenance["cargo_git_source_mirror"], str(mirror.resolve()))
            self.assertGreater(provenance["cargo_git_source_objects"], 0)
            self.assertIn(mirror.resolve().as_uri(), git_config.read_text(encoding="utf-8"))
            self.assertEqual(git_config.stat().st_mode & 0o777, 0o600)
            fetched = subprocess.run(
                ["git", f"--git-dir={mirror}", "rev-parse", "FETCH_HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(fetched, revision)

    def test_core_mismatch_is_rejected_before_build(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            core = root / "core"
            actual = self.make_git_checkout(core)
            self.write_lock(root / "Cargo.lock", "0" * 40)

            with self.assertRaisesRegex(ValueError, f"pins 0{{40}}, checkout is {actual}"):
                prepare_provenance(
                    root / "Cargo.lock",
                    core,
                    root / "cargo-git-config",
                    root / "core-cargo-source.git",
                )

    def test_dirty_core_checkout_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            core = root / "core"
            revision = self.make_git_checkout(core)
            self.write_lock(root / "Cargo.lock", revision)
            (core / "untracked.txt").write_text("dirty\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "CORE_ROOT must be clean"):
                prepare_provenance(
                    root / "Cargo.lock",
                    core,
                    root / "cargo-git-config",
                    root / "core-cargo-source.git",
                )

    def test_core_revision_must_be_unique(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            lockfile = Path(temporary) / "Cargo.lock"
            self.write_lock(lockfile, "1" * 40)
            lockfile.write_text(
                lockfile.read_text(encoding="utf-8")
                + '\n[[package]]\nname = "praxis-core"\nversion = "0.1.0"\n'
                + 'source = "git+https://github.com/praxis-proxy/praxis?rev='
                + "2" * 40
                + "#"
                + "2" * 40
                + '"\n',
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "must pin one Praxis Core commit"):
                locked_core_revision(lockfile)

    def test_core_checkout_is_optional_without_local_cache_seed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lockfile = root / "Cargo.lock"
            self.write_lock(lockfile, "a" * 40)

            provenance = prepare_provenance(lockfile, None, None)

            self.assertEqual(provenance["locked_core_revision"], "a" * 40)
            self.assertIsNone(provenance["core_root"])
            self.assertEqual(provenance["core_status"], "not-checked")


if __name__ == "__main__":
    unittest.main()
