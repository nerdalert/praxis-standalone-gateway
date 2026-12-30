#!/usr/bin/env python3
"""Verify that task-owned Compose containers use the qualified local images."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any


EXPECTED_SERVICES = {"gateway", "provider-openai", "provider-anthropic"}


def validate_inventory(
    containers: list[dict[str, Any]],
    expected: dict[str, dict[str, str]],
    run_id: str,
) -> dict[str, Any]:
    """Compare running containers with image IDs and labels from this run."""
    failures: list[str] = []
    observed: dict[str, dict[str, Any]] = {}
    for container in containers:
        config = container.get("Config", {})
        labels = config.get("Labels") or {}
        service = labels.get("com.docker.compose.service", "")
        row = {
            "container_id": container.get("Id", ""),
            "name": container.get("Name", "").lstrip("/"),
            "image_ref": config.get("Image", ""),
            "image_id": container.get("Image", ""),
            "state": container.get("State", {}).get("Status", "unknown"),
            "owner": labels.get("org.praxis.poc.owner", ""),
            "run_id": labels.get("org.praxis.poc.run", ""),
        }
        if service not in EXPECTED_SERVICES:
            failures.append(f"unexpected Compose service {service!r}")
            continue
        if service in observed:
            failures.append(f"duplicate container for Compose service {service!r}")
        observed[service] = row
        if row["owner"] != "standalone-gateway":
            failures.append(f"{service} has an unexpected owner label")
        if row["run_id"] != run_id:
            failures.append(f"{service} belongs to run {row['run_id']!r}, expected {run_id!r}")
        if row["state"] != "running":
            failures.append(f"{service} is {row['state']!r}, not running")
        service_expected = expected.get(service)
        if service_expected is None:
            failures.append(f"no expected image is configured for {service!r}")
            continue
        if row["image_ref"] != service_expected["reference"]:
            failures.append(
                f"{service} image reference {row['image_ref']!r} does not match "
                f"{service_expected['reference']!r}"
            )
        if row["image_id"] != service_expected["image_id"]:
            failures.append(
                f"{service} image ID {row['image_id']!r} does not match "
                f"qualified ID {service_expected['image_id']!r}"
            )

    for service in sorted(EXPECTED_SERVICES - observed.keys()):
        failures.append(f"missing Compose service {service!r}")
    return {
        "run_id": run_id,
        "verified": not failures,
        "expected": expected,
        "containers": [observed[key] for key in sorted(observed)],
        "failures": failures,
    }


def docker_json(*args: str) -> Any:
    result = subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    )
    return json.loads(result.stdout)


def docker_text(*args: str) -> str:
    result = subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def collect_inventory(project: str, run_id: str, gateway_image: str, fixture_image: str) -> dict[str, Any]:
    identifiers = subprocess.run(
        [
            "docker",
            "ps",
            "-aq",
            "--filter",
            f"label=com.docker.compose.project={project}",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    containers = docker_json("inspect", "--type", "container", *identifiers) if identifiers else []
    gateway_id = docker_text("image", "inspect", gateway_image, "--format", "{{.Id}}")
    fixture_id = docker_text("image", "inspect", fixture_image, "--format", "{{.Id}}")
    return validate_inventory(
        containers,
        {
            "gateway": {"reference": gateway_image, "image_id": gateway_id},
            "provider-openai": {"reference": fixture_image, "image_id": fixture_id},
            "provider-anthropic": {"reference": fixture_image, "image_id": fixture_id},
        },
        run_id,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--gateway-image", required=True)
    parser.add_argument("--fixture-image", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    try:
        result = collect_inventory(
            args.project, args.run_id, args.gateway_image, args.fixture_image
        )
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as error:
        result = {
            "run_id": args.run_id,
            "verified": False,
            "failures": [f"could not collect Docker image inventory: {error}"],
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
