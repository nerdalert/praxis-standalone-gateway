#!/usr/bin/env python3
"""Run a safe, synthetic gateway walkthrough and save sanitized evidence."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import qualify_gateway as gateway  # noqa: E402

RESULTS: list[dict[str, Any]] = []


def record(name: str, detail: dict[str, Any]) -> None:
    RESULTS.append({"name": name, "status": "pass", **detail})
    print(json.dumps(RESULTS[-1], sort_keys=True), flush=True)


def fixture_usage(delta: dict[str, list[dict[str, Any]]], provider: str, receipt: dict[str, Any]) -> dict[str, int]:
    completions = [
        row
        for row in delta[provider]
        if row.get("event") == "completion" and row.get("receipt_id") == receipt["receipt_id"]
    ]
    assert len(completions) == 1, "fixture completion usage is missing or duplicated"
    completion = completions[0]
    usage = completion.get("usage")
    assert completion.get("outcome") == "complete" and isinstance(usage, dict), (
        "fixture did not report a complete usage record"
    )
    normalized = {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "total_tokens": usage.get("total_tokens"),
    }
    assert normalized == {"input_tokens": 7, "output_tokens": 5, "total_tokens": 12}, (
        f"unexpected fixture usage: {normalized!r}"
    )
    return normalized


def successful_route(provider: str, subject: str, alias: str, wire_model: str) -> None:
    before = gateway.cursors()
    payload = gateway.openai_body(alias) if provider == "openai" else gateway.anthropic_body(alias)
    status, _headers, body = gateway.api_request(provider, payload, gateway.token(subject))
    assert status == 200, f"{subject} {provider} request returned HTTP {status}"
    delta = gateway.receipt_delta(before)
    item = gateway.expect_one(delta, provider, model=wire_model)
    usage = fixture_usage(delta, provider, item)
    response = json.loads(body)
    assert response.get("id") == item["receipt_id"], "response and fixture receipt were not correlated"
    assert response.get("model") == wire_model, "client-visible model did not match backend model"
    record(
        f"{subject}-{provider}-{alias}",
        {
            "http_status": status,
            "authenticated_subject": subject,
            "requested_alias": alias,
            "provider": provider,
            "backend_model": item["model"],
            "output_limit": item["output_limit"],
            **usage,
            "receipt_id": item["receipt_id"],
            "synthetic_provider": True,
        },
    )


def alice_model_denial() -> None:
    before = gateway.cursors()
    status, _headers, _body = gateway.api_request(
        "openai", gateway.openai_body("chat-premium"), gateway.token("alice")
    )
    gateway.expect_no_receipts(gateway.receipt_delta(before))
    assert status in {401, 403}, f"Alice's ungranted model returned HTTP {status}"
    record("alice-premium-model-denial", {"http_status": status, "backend_receipts": 0})


def progressive_stream() -> None:
    gateway.set_scenario("openai", "delayed_sse", first_delay_ms=250, chunk_delay_ms=120)
    before = gateway.cursors()
    request = urllib.request.Request(
        gateway.OPENAI_URL,
        data=json.dumps({**gateway.openai_body(stream=True), "max_tokens": 8}).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {gateway.token('bob')}",
        },
        method="POST",
    )
    try:
        started = time.monotonic()
        with urllib.request.urlopen(request, timeout=8) as response:
            assert response.status == 200
            first = response.read(1)
            first_ms = (time.monotonic() - started) * 1000
            tail = response.read()
            content_type = response.headers.get("Content-Type", "")
        elapsed_ms = (time.monotonic() - started) * 1000
        body = first + tail
        assert first and "text/event-stream" in content_type
        assert b"[DONE]" in body and elapsed_ms - first_ms >= 80, "SSE was not progressive or terminal event missing"
        delta = gateway.receipt_delta(before)
        item = gateway.expect_one(
            delta,
            "openai",
            model="fixture-chat-small",
            output_limit=8,
            streaming=True,
        )
        usage = fixture_usage(delta, "openai", item)
        record(
            "bob-openai-progressive-sse",
            {
                "first_byte_ms": round(first_ms, 2),
                "completion_ms": round(elapsed_ms, 2),
                "backend_model": item["model"],
                "output_limit": item["output_limit"],
                "authenticated_subject": "bob",
                "provider": "openai",
                **usage,
                "receipt_id": item["receipt_id"],
            },
        )
    finally:
        gateway.reset_scenarios()


def charlie_budget() -> None:
    statuses: list[int] = []
    accepted_usage: list[dict[str, int]] = []
    for index in range(4):
        before = gateway.cursors()
        status, _headers, _body = gateway.api_request(
            "openai", gateway.openai_body(), gateway.token("charlie")
        )
        statuses.append(status)
        delta = gateway.receipt_delta(before)
        if index < 3:
            assert status == 200, f"Charlie's permitted request {index + 1} returned HTTP {status}"
            item = gateway.expect_one(delta, "openai", model="fixture-chat-small")
            accepted_usage.append(fixture_usage(delta, "openai", item))
        else:
            assert status == 429, f"Charlie's exhausted subject budget returned HTTP {status}"
            gateway.expect_no_receipts(delta)
    assert statuses == [200, 200, 200, 429]
    record(
        "charlie-subject-token-budget",
        {
            "http_statuses": statuses,
            "authenticated_subject": "charlie",
            "provider": "openai",
            "fixture_usage_per_success": accepted_usage[0],
            "observed_charged_tokens": sum(item["total_tokens"] for item in accepted_usage),
            "configured_subject_budget": 36,
            "denied_request_backend_receipts": 0,
        },
    )


def dana_independent_budget() -> None:
    before = gateway.cursors()
    status, _headers, _body = gateway.api_request(
        "openai", gateway.openai_body(), gateway.token("dana")
    )
    assert status == 200, f"Dana was affected by Charlie's exhaustion (HTTP {status})"
    delta = gateway.receipt_delta(before)
    item = gateway.expect_one(delta, "openai", model="fixture-chat-small")
    usage = fixture_usage(delta, "openai", item)
    record(
        "dana-independent-subject-budget",
        {
            "http_status": status,
            "authenticated_subject": "dana",
            "provider": "openai",
            "receipt_id": item["receipt_id"],
            **usage,
        },
    )


def alice_key_rotation() -> None:
    old = gateway.token("alice")
    new_path = gateway.TOKEN_DIR / "alice.token"
    gateway.keys.issue_key(
        gateway.OPERATOR_CONFIG,
        gateway.AUTH_DIR / "keys.yaml",
        new_path,
        "alice",
        rotate=True,
    )
    time.sleep(2.5)
    before_old = gateway.cursors()
    old_status, _headers, _body = gateway.api_request("openai", gateway.openai_body(), old)
    gateway.expect_no_receipts(gateway.receipt_delta(before_old))
    new = new_path.read_text(encoding="ascii").strip()
    before_new = gateway.cursors()
    new_status, _headers, _body = gateway.api_request("openai", gateway.openai_body(), new)
    delta = gateway.receipt_delta(before_new)
    item = gateway.expect_one(delta, "openai", model="fixture-chat-small")
    usage = fixture_usage(delta, "openai", item)
    assert old_status in {401, 403} and new_status == 200
    record(
        "alice-atomic-key-rotation",
        {
            "old_key_http_status": old_status,
            "new_key_http_status": new_status,
            "old_key_backend_receipts": 0,
            "new_key_receipt_id": item["receipt_id"],
            "authenticated_subject": "alice",
            "provider": "openai",
            **usage,
        },
    )


def metrics_probe() -> None:
    request = urllib.request.Request(os.environ["METRICS_URL"])
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            status = response.status
            body = response.read(1_000_000).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        status, body = error.code, error.read(1_000_000).decode("utf-8", errors="replace")
    assert status == 200, f"gateway metrics endpoint returned HTTP {status}"
    metric_names = sorted(
        {
            line.split("{", 1)[0].split(" ", 1)[0]
            for line in body.splitlines()
            if line and not line.startswith("#") and re.search(r"policy|limit|token|http", line, re.I)
        }
    )
    record("gateway-metrics-endpoint", {"http_status": status, "matching_metric_names": metric_names[:20]})


def main() -> int:
    evidence = Path(os.environ["EVIDENCE_DIR"])
    evidence.mkdir(parents=True, exist_ok=True)
    try:
        successful_route("openai", "alice", "chat-small", "fixture-chat-small")
        alice_model_denial()
        successful_route("anthropic", "bob", "messages-premium", "fixture-messages-premium")
        progressive_stream()
        charlie_budget()
        dana_independent_budget()
        alice_key_rotation()
        metrics_probe()
        result = {
            "result": "pass",
            "synthetic_providers": True,
            "local_policy_keys": True,
            "cases": RESULTS,
        }
    except Exception as error:
        result = {
            "result": "fail",
            "error_type": type(error).__name__,
            "cases": RESULTS,
        }
        (evidence / "demo-results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        raise
    (evidence / "demo-results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"demo passed; sanitized results: {evidence / 'demo-results.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
