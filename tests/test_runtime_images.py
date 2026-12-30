"""Tests for enforcing qualified image identity at runtime."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import runtime_images  # noqa: E402


RUN_ID = "run-1"
EXPECTED = {
    "gateway": {"reference": "gateway:test", "image_id": "sha256:gateway"},
    "provider-openai": {"reference": "fixture:test", "image_id": "sha256:fixture"},
    "provider-anthropic": {"reference": "fixture:test", "image_id": "sha256:fixture"},
}


def container(service: str, reference: str, image_id: str) -> dict[str, Any]:
    return {
        "Id": f"container-{service}",
        "Name": f"/poc-{service}",
        "Image": image_id,
        "State": {"Status": "running"},
        "Config": {
            "Image": reference,
            "Labels": {
                "com.docker.compose.service": service,
                "org.praxis.poc.owner": "standalone-gateway",
                "org.praxis.poc.run": RUN_ID,
            },
        },
    }


def complete_inventory() -> list[dict[str, Any]]:
    return [
        container("gateway", "gateway:test", "sha256:gateway"),
        container("provider-openai", "fixture:test", "sha256:fixture"),
        container("provider-anthropic", "fixture:test", "sha256:fixture"),
    ]


class RuntimeImageTests(unittest.TestCase):
    def test_exact_image_ids_and_run_ownership_pass(self) -> None:
        result = runtime_images.validate_inventory(complete_inventory(), EXPECTED, RUN_ID)
        self.assertTrue(result["verified"], result["failures"])
        self.assertEqual(len(result["containers"]), 3)

    def test_container_tag_cannot_hide_a_different_image_id(self) -> None:
        containers = complete_inventory()
        containers[0]["Image"] = "sha256:changed"
        result = runtime_images.validate_inventory(containers, EXPECTED, RUN_ID)
        self.assertFalse(result["verified"])
        self.assertIn("gateway image ID 'sha256:changed'", result["failures"][0])

    def test_missing_duplicate_or_unexpected_services_fail(self) -> None:
        missing = runtime_images.validate_inventory(complete_inventory()[:-1], EXPECTED, RUN_ID)
        self.assertFalse(missing["verified"])
        self.assertTrue(any("missing Compose service" in item for item in missing["failures"]))

        duplicate = complete_inventory() + [complete_inventory()[0]]
        duplicate_result = runtime_images.validate_inventory(duplicate, EXPECTED, RUN_ID)
        self.assertTrue(any("duplicate container" in item for item in duplicate_result["failures"]))

        unexpected = complete_inventory() + [container("database", "db:test", "sha256:db")]
        unexpected_result = runtime_images.validate_inventory(unexpected, EXPECTED, RUN_ID)
        self.assertTrue(any("unexpected Compose service" in item for item in unexpected_result["failures"]))

    def test_wrong_owner_run_tag_or_stopped_container_fails(self) -> None:
        cases = (
            ("owner", "other"),
            ("run_id", "other-run"),
            ("state", "exited"),
            ("image_ref", "gateway:other"),
        )
        for field, value in cases:
            with self.subTest(field=field):
                containers = complete_inventory()
                if field in {"owner", "run_id"}:
                    label = "org.praxis.poc.owner" if field == "owner" else "org.praxis.poc.run"
                    containers[0]["Config"]["Labels"][label] = value
                elif field == "image_ref":
                    containers[0]["Config"]["Image"] = value
                else:
                    containers[0]["State"]["Status"] = value
                result = runtime_images.validate_inventory(containers, EXPECTED, RUN_ID)
                self.assertFalse(result["verified"])


if __name__ == "__main__":
    unittest.main()
