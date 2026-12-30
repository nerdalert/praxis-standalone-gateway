#!/usr/bin/env python3
"""Black-box acceptance checks for the local Praxis gateway Compose run.

The script records only case names, status codes, timings, and synthetic
fixture receipt metadata. It never records request bodies or credential text.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import keys  # noqa: E402


def required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"required environment variable {name} is missing")
    return value


OPENAI_URL = required("OPENAI_URL")
ANTHROPIC_URL = required("ANTHROPIC_URL")
OPENAI_CONTROL = required("OPENAI_CONTROL_URL")
ANTHROPIC_CONTROL = required("ANTHROPIC_CONTROL_URL")
CONTROL_TOKEN = required("FIXTURE_CONTROL_TOKEN")
TOKEN_DIR = Path(required("TOKEN_DIR"))
AUTH_DIR = Path(required("AUTH_DIR"))
OPERATOR_CONFIG = Path(os.environ.get("OPERATOR_CONFIG", ROOT / "config" / "operator.yaml"))
EVIDENCE_DIR = Path(required("EVIDENCE_DIR"))

CASES: list[dict[str, Any]] = []


def api_request(
    provider: str,
    payload: dict[str, Any],
    token: str | None,
    *,
    extra_headers: dict[str, str] | None = None,
    path_override: str | None = None,
    timeout: float = 8,
) -> tuple[int, dict[str, str], bytes]:
    base_url = OPENAI_URL if provider == "openai" else ANTHROPIC_URL
    url = base_url if path_override is None else urllib.parse.urlunsplit((*urllib.parse.urlsplit(base_url)[:2], path_override, "", ""))
    headers = {"Content-Type": "application/json"}
    if provider == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as response:
        return response.code, dict(response.headers), response.read()


def token(subject: str, filename: str | None = None) -> str:
    path = TOKEN_DIR / (filename or f"{subject}.token")
    return path.read_text(encoding="ascii").strip()


def control(provider: str, path: str, value: dict[str, Any] | None = None) -> dict[str, Any]:
    base = OPENAI_CONTROL if provider == "openai" else ANTHROPIC_CONTROL
    headers = {"X-Fixture-Control-Token": CONTROL_TOKEN}
    data = None
    method = "GET"
    if value is not None:
        data = json.dumps(value).encode()
        headers["Content-Type"] = "application/json"
        method = "POST"
    request = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=3) as response:
        return json.loads(response.read())


def cursors() -> dict[str, int]:
    return {
        "openai": int(control("openai", "/__control/receipts?after=0&limit=200")["next"]),
        "anthropic": int(control("anthropic", "/__control/receipts?after=0&limit=200")["next"]),
    }


def receipts(provider: str, after: int) -> list[dict[str, Any]]:
    base = OPENAI_CONTROL if provider == "openai" else ANTHROPIC_CONTROL
    query = urllib.parse.urlencode({"after": after, "limit": 200})
    request = urllib.request.Request(
        f"{base}/__control/receipts?{query}",
        headers={"X-Fixture-Control-Token": CONTROL_TOKEN},
    )
    with urllib.request.urlopen(request, timeout=3) as response:
        return json.loads(response.read())["receipts"]


def receipt_delta(before: dict[str, int]) -> dict[str, list[dict[str, Any]]]:
    return {provider: receipts(provider, before[provider]) for provider in ("openai", "anthropic")}


def provider_receipts(delta: dict[str, list[dict[str, Any]]], provider: str) -> list[dict[str, Any]]:
    return [item for item in delta[provider] if item.get("event") == "receipt"]


def expect_one(
    delta: dict[str, list[dict[str, Any]]],
    provider: str,
    *,
    model: str,
    output_limit: int = 32,
    streaming: bool = False,
) -> dict[str, Any]:
    found = provider_receipts(delta, provider)
    assert len(found) == 1, f"expected one {provider} backend receipt, saw {len(found)}"
    item = found[0]
    if os.environ.get("FIXTURE_TLS_PORT"):
        assert item["transport"] == "https", "fixture received plaintext inference traffic"
    assert item["provider"] == provider, "receipt provider mismatch"
    assert item["model"] == model, f"wrong wire model: {item['model']!r}"
    assert item["output_limit"] == output_limit, f"wrong output limit: {item['output_limit']!r}"
    assert item["stream"] is streaming, "wrong stream framing"
    assert item["provider_credential_match"] is True, "fixture did not receive the configured provider credential"
    if provider == "anthropic":
        assert item["authorization_bearer_present"] is False, "client identity bearer leaked to Anthropic backend"
    return item


def expect_no_receipts(delta: dict[str, list[dict[str, Any]]]) -> None:
    count = sum(len(provider_receipts(delta, provider)) for provider in ("openai", "anthropic"))
    assert count == 0, f"expected zero provider receipts, saw {count}"


def case(name: str, function: Any) -> None:
    started = time.monotonic()
    row: dict[str, Any] = {"name": name, "status": "pass"}
    try:
        detail = function()
        if isinstance(detail, dict):
            row.update(detail)
    except Exception as error:  # continue collecting independent results
        row["status"] = "fail"
        row["error"] = f"{type(error).__name__}: {error}"
    row["duration_ms"] = round((time.monotonic() - started) * 1000, 2)
    CASES.append(row)
    print(json.dumps(row, sort_keys=True), flush=True)


def set_scenario(provider: str, scenario: str, **values: int) -> None:
    control(provider, "/__control/scenario", {"scenario": scenario, **values})


def reset_scenarios() -> None:
    for provider in ("openai", "anthropic"):
        control(provider, "/__control/reset", {})


def openai_body(model: str = "chat-small", *, stream: bool = False) -> dict[str, Any]:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "synthetic fixture request"}],
        "max_tokens": 32,
        "stream": stream,
    }
    if stream:
        body["stream_options"] = {"include_usage": True}
    return body


def anthropic_body(model: str = "messages-small", *, stream: bool = False) -> dict[str, Any]:
    return {
        "model": model,
        "messages": [{"role": "user", "content": "synthetic fixture request"}],
        "max_tokens": 32,
        "stream": stream,
    }


def json_route_case(provider: str, subject: str, alias: str, wire: str) -> dict[str, Any]:
    before = cursors()
    payload = openai_body(alias) if provider == "openai" else anthropic_body(alias)
    status, _headers, body = api_request(provider, payload, token(subject))
    assert status == 200, f"expected success, received HTTP {status}"
    item = expect_one(receipt_delta(before), provider, model=wire)
    response = json.loads(body)
    assert response.get("id") == item["receipt_id"], "response and backend receipt are not correlated"
    assert response.get("model") == wire, "client did not receive the backend wire model"
    return {"http_status": status, "receipt_id": item["receipt_id"], "wire_model": item["model"]}


def upstream_tls_rejection(alias: str) -> dict[str, Any]:
    before = cursors()
    status, _headers, _body = api_request("openai", openai_body(model=alias), token("tls_probe"))
    expect_no_receipts(receipt_delta(before))
    assert status in {502, 503}, f"expected an upstream connection failure, got HTTP {status}"
    return {"http_status": status, "backend_receipts": 0}


def basic_auth_and_routing(mode: str) -> None:
    if mode == "feature-off":
        def read_only_partial_usage_without_accounting() -> dict[str, Any]:
            observed: dict[str, Any] = {}
            try:
                for scenario in ("missing_usage", "input_only_usage", "output_only_usage"):
                    set_scenario("openai", scenario, input_tokens=7, output_tokens=5)
                    before = cursors()
                    status, _headers, body = api_request("openai", openai_body(), token("alice"))
                    assert status == 200, f"read-only {scenario} response returned HTTP {status}"
                    item = expect_one(receipt_delta(before), "openai", model="fixture-chat-small")
                    usage = json.loads(body).get("usage")
                    if scenario == "missing_usage":
                        assert usage is None, "missing usage unexpectedly appeared in the response"
                    elif scenario == "input_only_usage":
                        assert usage == {"prompt_tokens": 7}, f"input-only usage changed: {usage!r}"
                    else:
                        assert usage == {"completion_tokens": 5}, f"output-only usage changed: {usage!r}"
                    observed[scenario] = {
                        "http_status": status,
                        "backend_receipts": 1,
                        "receipt_id": item["receipt_id"],
                        "usage": usage,
                    }
            finally:
                reset_scenarios()
            return {
                "policy_body_access": "read_only default",
                "policy_result": "allow",
                "output_policy_hook": "not configured",
                "accounting": "off; no charge",
                "cases": observed,
            }

        case("R01-read-only-json-missing-and-partial-usage-accounting-off", read_only_partial_usage_without_accounting)

    case("G01-policy-api-key-openai-route", lambda: json_route_case("openai", "alice", "chat-small", "fixture-chat-small"))
    case(
        "G02-policy-api-key-anthropic-route",
        lambda: json_route_case("anthropic", "bob", "messages-small", "fixture-messages-small"),
    )

    def receipt_id_redaction() -> dict[str, Any]:
        marker = "pxg_fixture_receipt_canary_8d02"
        before = cursors()
        status, _headers, _body = api_request(
            "openai", openai_body(), token("alice"), extra_headers={"X-Request-ID": marker}
        )
        assert status == 200, f"request-id canary request returned HTTP {status}"
        delta = receipt_delta(before)
        item = expect_one(delta, "openai", model="fixture-chat-small")
        assert item["receipt_id"] != marker, "fixture persisted a client-controlled correlation value"
        assert marker not in json.dumps(delta), "client-controlled correlation value appeared in fixture evidence"
        return {"http_status": status, "receipt_id_is_server_generated": True}

    case("G03-client-request-id-not-persisted-in-receipts", receipt_id_redaction)

    def rejected_auth() -> dict[str, Any]:
        before = cursors()
        status, _headers, _body = api_request("openai", openai_body(), None)
        assert status in {401, 403}, f"missing identity returned HTTP {status}"
        expect_no_receipts(receipt_delta(before))
        invalid_before = cursors()
        invalid_status, _headers, _body = api_request("openai", openai_body(), "not-a-real-policy-key")
        assert invalid_status in {401, 403}, f"invalid identity returned HTTP {invalid_status}"
        expect_no_receipts(receipt_delta(invalid_before))
        x_api_before = cursors()
        x_api_status, _headers, _body = api_request(
            "anthropic",
            anthropic_body(),
            None,
            extra_headers={"x-api-key": token("bob")},
        )
        expect_no_receipts(receipt_delta(x_api_before))
        assert x_api_status in {401, 403}, f"x-api-key-only identity returned HTTP {x_api_status}"
        return {
            "missing_status": status,
            "invalid_status": invalid_status,
            "x_api_key_only_status": x_api_status,
            "backend_receipts": 0,
        }

    case("G04-missing-and-invalid-credential-zero-dispatch", rejected_auth)

    def grants() -> dict[str, Any]:
        before = cursors()
        status, _headers, _body = api_request("openai", openai_body("chat-premium"), token("alice"))
        assert status in {401, 403}, f"restricted model returned HTTP {status}"
        expect_no_receipts(receipt_delta(before))
        permitted_before = cursors()
        bob_status, _headers, _body = api_request("openai", openai_body("chat-premium"), token("bob"))
        assert bob_status == 200, f"premium grant returned HTTP {bob_status}"
        receipt = expect_one(receipt_delta(permitted_before), "openai", model="fixture-chat-premium")
        return {"alice_status": status, "bob_status": bob_status, "bob_receipt_id": receipt["receipt_id"]}

    case("G05-per-subject-model-grants", grants)

    def spoofed_identity() -> dict[str, Any]:
        before = cursors()
        status, _headers, _body = api_request(
            "openai",
            openai_body("chat-premium"),
            token("alice"),
            extra_headers={"X-User": "bob", "X-Organization": "admin", "X-Budget-Tier": "unlimited"},
        )
        assert status in {401, 403}, f"spoofed subject headers bypassed policy (HTTP {status})"
        expect_no_receipts(receipt_delta(before))
        return {"http_status": status, "backend_receipts": 0}

    case("G06-spoofed-identity-headers-denied", spoofed_identity)

    def unsupported_models_and_paths() -> dict[str, Any]:
        outcomes = []
        for provider, payload in (
            ("openai", openai_body("not-in-catalog")),
        ):
            before = cursors()
            status, _headers, _body = api_request(provider, payload, token("alice"))
            assert status in {400, 403, 404}, f"unsupported model/path returned HTTP {status}"
            expect_no_receipts(receipt_delta(before))
            outcomes.append(status)
        before = cursors()
        cross_path, _headers, _body = api_request(
            "openai", openai_body("chat-small"), token("alice"), path_override="/v1/messages"
        )
        assert cross_path in {400, 403, 404}, f"cross-API model path returned HTTP {cross_path}"
        expect_no_receipts(receipt_delta(before))
        outcomes.append(cross_path)
        return {"http_statuses": outcomes, "backend_receipts": 0}

    case("G08-unlisted-model-and-cross-api-route-denied", unsupported_models_and_paths)

    def disabled_identity() -> dict[str, Any]:
        before = cursors()
        status, _headers, _body = api_request("openai", openai_body(), token("disabled"))
        assert status in {401, 403}, f"disabled principal reached the provider (HTTP {status})"
        expect_no_receipts(receipt_delta(before))
        return {"http_status": status, "backend_receipts": 0}

    case("G07-disabled-principal-zero-dispatch", disabled_identity)

    if mode == "feature-off":
        return

    def fixture_error() -> dict[str, Any]:
        set_scenario("openai", "http_429")
        try:
            before = cursors()
            status, _headers, _body = api_request("openai", openai_body(), token("bob"))
            assert status == 429, f"provider 429 was mapped to HTTP {status}"
            item = expect_one(receipt_delta(before), "openai", model="fixture-chat-small")
            return {"http_status": status, "receipt_id": item["receipt_id"]}
        finally:
            reset_scenarios()

    case("G09-provider-error-propagation", fixture_error)

    def body_limit() -> dict[str, Any]:
        before = cursors()
        huge = {"model": "chat-small", "messages": [{"role": "user", "content": "x" * 1_048_700}], "max_tokens": 8}
        status, _headers, _body = api_request("openai", huge, token("alice"), timeout=10)
        assert status in {413, 400}, f"oversize request returned HTTP {status}"
        expect_no_receipts(receipt_delta(before))
        return {"http_status": status, "backend_receipts": 0}

    case("G10-request-body-limit-before-dispatch", body_limit)

    def tool_response() -> dict[str, Any]:
        set_scenario("openai", "tool")
        try:
            before = cursors()
            status, _headers, body = api_request(
                "openai",
                {**openai_body(), "tools": [{"type": "function", "function": {"name": "fixture_lookup"}}]},
                token("bob"),
            )
            assert status == 200 and b"tool_calls" in body, f"tool fixture returned HTTP {status} without tool_calls"
            receipt = expect_one(receipt_delta(before), "openai", model="fixture-chat-small")
            return {"http_status": status, "receipt_id": receipt["receipt_id"]}
        finally:
            reset_scenarios()

    case("G11-openai-tool-call-compatibility", tool_response)


def progressive_stream(provider: str, subject: str) -> dict[str, Any]:
    set_scenario(provider, "hold_after_first_event")
    try:
        url = OPENAI_URL if provider == "openai" else ANTHROPIC_URL
        payload = openai_body(stream=True) if provider == "openai" else anthropic_body(stream=True)
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token(subject)}"}
        if provider == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
        request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        before = cursors()
        started = time.monotonic()
        marker = b"synthetic " if provider == "openai" else b"synthetic fixture response"
        terminal = b"[DONE]" if provider == "openai" else b"message_stop"
        with urllib.request.urlopen(request, timeout=8) as response:
            assert response.status == 200, f"stream returned HTTP {response.status}"
            assert "text/event-stream" in response.headers.get("Content-Type", ""), "stream headers missing"
            body = bytearray()
            while marker not in body:
                line = response.readline()
                assert line, "stream closed before producing text"
                body.extend(line)
                assert terminal not in body, "stream ended before the release"
            first_text_ms = (time.monotonic() - started) * 1000
            deadline = time.monotonic() + 3
            while int(control(provider, "/__control/pending")["waiting_streams"]) != 1:
                assert time.monotonic() < deadline, "fixture was not holding the terminal event"
                time.sleep(0.025)
            assert control(provider, "/__control/release", {})["released"] == 1
            rest = response.read()
        assert terminal in rest, "terminal event was missing after release"
        expected_wire = "fixture-chat-small" if provider == "openai" else "fixture-messages-small"
        item = expect_one(receipt_delta(before), provider, model=expected_wire, streaming=True)
        return {
            "http_status": 200,
            "first_text_before_release": True,
            "first_text_ms": round(first_text_ms, 2),
            "completion_ms": round((time.monotonic() - started) * 1000, 2),
            "receipt_id": item["receipt_id"],
        }
    finally:
        reset_scenarios()


def streaming_cases() -> None:
    case("G12-openai-progressive-sse", lambda: progressive_stream("openai", "alice"))
    case("G13-anthropic-progressive-sse", lambda: progressive_stream("anthropic", "bob"))

    def chunked_request() -> dict[str, Any]:
        url = urllib.parse.urlsplit(OPENAI_URL)
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=8)
        body = json.dumps(openai_body()).encode()
        before = cursors()
        try:
            conn.putrequest("POST", url.path)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Authorization", f"Bearer {token('alice')}")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            split = max(1, len(body) // 2)
            for chunk in (body[:split], body[split:]):
                conn.send(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
            conn.send(b"0\r\n\r\n")
            response = conn.getresponse()
            status = response.status
            payload = response.read()
        finally:
            conn.close()
        assert status == 200, f"chunked request returned HTTP {status}"
        item = expect_one(receipt_delta(before), "openai", model="fixture-chat-small")
        assert json.loads(payload).get("id") == item["receipt_id"], "chunked response receipt correlation failed"
        return {"http_status": status, "receipt_id": item["receipt_id"], "request_transfer_encoding": "chunked"}

    case("G14-chunked-request-body", chunked_request)

    def downstream_disconnect() -> dict[str, Any]:
        set_scenario("openai", "hold_after_first_event")
        url = urllib.parse.urlsplit(OPENAI_URL)
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=8)
        before = cursors()
        try:
            conn.request(
                "POST",
                url.path,
                body=json.dumps(openai_body(stream=True)).encode(),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {token('alice')}"},
            )
            response = conn.getresponse()
            first = response.read(1)
            assert first, "no first response byte arrived before disconnect"
            conn.close()
            deadline = time.monotonic() + 6
            delta: dict[str, list[dict[str, Any]]] = {"openai": [], "anthropic": []}
            while time.monotonic() < deadline:
                delta = receipt_delta(before)
                if any(row.get("event") == "disconnect" for row in delta["openai"]):
                    break
                time.sleep(0.05)
        finally:
            conn.close()
            control("openai", "/__control/release", {})
            reset_scenarios()
        dispatches = provider_receipts(delta, "openai")
        disconnected = [row for row in delta["openai"] if row.get("event") == "disconnect"]
        assert len(dispatches) == 1 and len(disconnected) == 1, "provider did not observe one cancelled downstream stream"
        assert disconnected[0].get("receipt_id") == dispatches[0].get("receipt_id"), "disconnect receipt correlation failed"
        assert disconnected[0].get("layer") == "fixture_socket", "disconnect was not observed at the provider socket"
        return {"backend_receipts": 1, "disconnect_observed_at": "fixture_socket"}

    case("G15-http1-downstream-disconnect-observed-upstream", downstream_disconnect)

    def upstream_accepts_then_closes() -> dict[str, Any]:
        set_scenario("openai", "accepted_close")
        try:
            before = cursors()
            status, _headers, _body = api_request("openai", openai_body(), token("bob"))
            delta = receipt_delta(before)
            item = expect_one(delta, "openai", model="fixture-chat-small")
            completions = [
                row for row in delta["openai"]
                if row.get("event") == "completion" and row.get("receipt_id") == item["receipt_id"]
            ]
            assert len(completions) == 1 and completions[0].get("outcome") == "accepted_then_closed", (
                "provider close receipt did not match the accepted request"
            )
            assert 500 <= status < 600, f"accepted-then-closed upstream became HTTP {status}"
            return {"http_status": status, "receipt_id": item["receipt_id"], "provider_outcome": "accepted_then_closed"}
        finally:
            reset_scenarios()

    case("G16-upstream-accepted-then-closed", upstream_accepts_then_closes)


def metering_cases() -> None:
    def positive_json_usage() -> dict[str, Any]:
        set_scenario("openai", "healthy", input_tokens=7, output_tokens=5)
        statuses: list[int] = []
        try:
            for index in range(3):
                before = cursors()
                status, _headers, _body = api_request("openai", openai_body(), token("usage_json"))
                statuses.append(status)
                delta = receipt_delta(before)
                if index < 2:
                    item = expect_one(delta, "openai", model="fixture-chat-small")
                    completions = [
                        row for row in delta["openai"]
                        if row.get("event") == "completion" and row.get("receipt_id") == item["receipt_id"]
                    ]
                    assert len(completions) == 1, "JSON usage completion receipt is missing"
                    assert completions[0].get("usage") == {
                        "input_tokens": 7,
                        "output_tokens": 5,
                        "total_tokens": 12,
                    }, f"unexpected reported JSON usage: {completions[0].get('usage')!r}"
                    assert status == 200, f"reported-usage JSON request returned HTTP {status}"
                else:
                    assert status == 429, f"positive JSON usage did not exhaust the 24-token subject budget: HTTP {status}"
                    expect_no_receipts(delta)
            assert statuses == [200, 200, 429], f"unexpected positive JSON usage sequence: {statuses}"
            return {"statuses": statuses, "tokens_per_completion": 12, "backend_receipts": 2}
        finally:
            reset_scenarios()

    case("M00-reported-json-usage-is-charged", positive_json_usage)

    def missing_usage_fallback() -> dict[str, Any]:
        set_scenario("openai", "missing_usage")
        accepted = 0
        denied_status: int | None = None
        try:
            for _ in range(8):
                before = cursors()
                status, _headers, _body = api_request("openai", openai_body(), token("usage_missing"))
                if status == 200:
                    expect_one(receipt_delta(before), "openai", model="fixture-chat-small")
                    accepted += 1
                else:
                    denied_status = status
                    expect_no_receipts(receipt_delta(before))
                    break
            assert accepted == 4 and denied_status == 429, (
                f"missing-usage fallback did not apply the configured 10-token charge: "
                f"accepted={accepted} status={denied_status}"
            )
            return {"accepted_before_denial": accepted, "denial_status": denied_status, "effective_charge": 10}
        finally:
            reset_scenarios()

    case("M01-missing-usage-fallback-charge", missing_usage_fallback)

    def zero_usage() -> dict[str, Any]:
        set_scenario("openai", "zero_usage")
        try:
            accepted = 0
            denied_status: int | None = None
            for _ in range(8):
                before = cursors()
                status, _headers, _body = api_request("openai", openai_body(), token("usage_zero"))
                if status == 200:
                    expect_one(receipt_delta(before), "openai", model="fixture-chat-small")
                    accepted += 1
                else:
                    denied_status = status
                    expect_no_receipts(receipt_delta(before))
                    break
            assert accepted == 4 and denied_status == 429, (
                f"reported zero usage did not use Policy's 10-token missing-usage charge: "
                f"accepted={accepted} status={denied_status}"
            )
            return {"accepted_before_denial": accepted, "denial_status": denied_status, "effective_charge": 10}
        finally:
            reset_scenarios()

    case("M02-zero-json-usage-uses-policy-fallback", zero_usage)

    def cross_protocol_and_shared_key_quota() -> dict[str, Any]:
        second_key = TOKEN_DIR / "charlie-second.token"
        keys.issue_key(OPERATOR_CONFIG, AUTH_DIR / "keys.yaml", second_key, "charlie")
        time.sleep(2.5)
        first = token("charlie")
        second = second_key.read_text(encoding="ascii").strip()
        protocols = [("openai", first), ("anthropic", second), ("openai", first), ("anthropic", second)]
        statuses: list[int] = []
        for index, (provider, credential) in enumerate(protocols):
            before = cursors()
            payload = openai_body() if provider == "openai" else anthropic_body()
            status, _headers, _body = api_request(provider, payload, credential)
            statuses.append(status)
            delta = receipt_delta(before)
            if status == 200:
                assert index < 3, "fourth 12-token call passed the shared 40-token subject budget"
                model = "fixture-chat-small" if provider == "openai" else "fixture-messages-small"
                expect_one(delta, provider, model=model)
                continue
            assert index == 3 and status == 429, f"expected the fourth shared-budget call to get 429, got HTTP {status}"
            expect_no_receipts(delta)
            break
        assert statuses == [200, 200, 200, 429], f"wrong cross-key/API budget sequence: {statuses}"

        dana_statuses: list[int] = []
        for index in range(3):
            before = cursors()
            status, _headers, _body = api_request("openai", openai_body(), token("dana"))
            dana_statuses.append(status)
            delta = receipt_delta(before)
            if index < 2:
                assert status == 200, f"Charlie exhaustion leaked into Dana's independent budget: HTTP {status}"
                expect_one(delta, "openai", model="fixture-chat-small")
            else:
                assert status == 429, f"Dana's own 24-token budget was not enforced: HTTP {status}"
                expect_no_receipts(delta)
        assert dana_statuses == [200, 200, 429], f"wrong independent-subject sequence: {dana_statuses}"
        return {
            "charlie_statuses_across_two_keys_and_apis": statuses,
            "dana_independent_subject_statuses": dana_statuses,
            "shared_subject_denial": "HTTP 429 with zero backend receipt",
        }

    case("M03-subject-budget-shared-across-keys-and-protocols", cross_protocol_and_shared_key_quota)

    def concurrent_postpaid_overage() -> dict[str, Any]:
        set_scenario("openai", "hold_after_first_event")
        payload = openai_body(stream=True)
        before = cursors()
        outcomes: list[int] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(api_request, "openai", payload, token("quota_race"), timeout=10) for _ in range(2)]
            deadline = time.monotonic() + 6
            pending = 0
            while time.monotonic() < deadline:
                pending = int(control("openai", "/__control/pending")["waiting_streams"])
                if pending >= 2:
                    break
                time.sleep(0.05)
            assert pending >= 2, f"only {pending} concurrent requests reached the held provider stream"
            control("openai", "/__control/release", {})
            outcomes = [future.result()[0] for future in futures]
        delta = receipt_delta(before)
        found = provider_receipts(delta, "openai")
        assert len(found) == 2, f"expected two admitted dispatches, saw {len(found)}"
        assert outcomes == [200, 200], f"concurrent streams returned {outcomes}"
        after_status, _headers, _body = api_request("openai", openai_body(), token("quota_race"))
        assert after_status == 429, f"postpaid overage did not block a later request: HTTP {after_status}"
        return {"concurrent_statuses": outcomes, "receipts": len(found), "subsequent_status": after_status}

    try:
        case("M04-concurrent-postpaid-budget-overage", concurrent_postpaid_overage)
    finally:
        reset_scenarios()

    def partial_anthropic_stream_uses_missing_usage_charge() -> dict[str, Any]:
        set_scenario("anthropic", "partial_sse", input_tokens=7, output_tokens=5)
        url = urllib.parse.urlsplit(ANTHROPIC_URL)
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=8)
        before = cursors()
        try:
            conn.request(
                "POST",
                url.path,
                body=json.dumps(anthropic_body(stream=True)).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token('partial_stream')}",
                    "anthropic-version": "2023-06-01",
                },
            )
            response = conn.getresponse()
            status = response.status
            content_type = response.getheader("Content-Type", "")
            body = response.read()
        finally:
            conn.close()

        delta = receipt_delta(before)
        item = expect_one(delta, "anthropic", model="fixture-messages-small", streaming=True)
        completions = [
            row for row in delta["anthropic"]
            if row.get("event") == "completion" and row.get("receipt_id") == item["receipt_id"]
        ]
        assert len(completions) == 1 and completions[0].get("outcome") == "incomplete_sse", (
            "the provider fixture did not record its intentionally truncated stream"
        )
        assert status == 200 and "text/event-stream" in content_type, "partial stream did not start as SSE"
        assert b"message_start" in body and b"message_stop" not in body, "expected an incomplete Anthropic message"

        set_scenario("anthropic", "healthy")
        before_retry = cursors()
        retry_status, _headers, _body = api_request("anthropic", anthropic_body(), token("partial_stream"))
        assert retry_status == 429, (
            "partial input-only SSE usage was charged as exact input-only usage instead of the configured 10-token fallback; "
            f"next request returned HTTP {retry_status}"
        )
        expect_no_receipts(receipt_delta(before_retry))
        return {
            "initial_http_status": status,
            "partial_backend_receipts": 1,
            "retry_http_status": retry_status,
            "retry_backend_receipts": 0,
            "fallback_charge": 10,
        }

    try:
        case("M05-partial-anthropic-sse-uses-missing-usage-charge", partial_anthropic_stream_uses_missing_usage_charge)
    finally:
        reset_scenarios()

    def positive_sse_usage() -> dict[str, Any]:
        set_scenario("openai", "healthy", input_tokens=7, output_tokens=5)
        statuses: list[int] = []
        try:
            for index in range(3):
                before = cursors()
                status, headers, body = api_request(
                    "openai", openai_body(stream=True), token("usage_sse")
                )
                statuses.append(status)
                delta = receipt_delta(before)
                if index < 2:
                    item = expect_one(
                        delta,
                        "openai",
                        model="fixture-chat-small",
                        streaming=True,
                    )
                    completions = [
                        row for row in delta["openai"]
                        if row.get("event") == "completion"
                        and row.get("receipt_id") == item["receipt_id"]
                    ]
                    assert status == 200, f"complete SSE request returned HTTP {status}"
                    assert any(
                        key.lower() == "content-type" and "text/event-stream" in value.lower()
                        for key, value in headers.items()
                    ), "complete SSE response had the wrong content type"
                    assert b"[DONE]" in body, "complete SSE response omitted its terminal event"
                    assert len(completions) == 1 and completions[0].get("outcome") == "complete"
                    assert completions[0].get("usage") == {
                        "input_tokens": 7,
                        "output_tokens": 5,
                        "total_tokens": 12,
                    }, f"unexpected complete SSE usage: {completions[0].get('usage')!r}"
                else:
                    assert status == 429, (
                        "complete SSE usage did not exhaust the 24-token subject budget: "
                        f"HTTP {status}"
                    )
                    expect_no_receipts(delta)
            assert statuses == [200, 200, 429], f"unexpected complete SSE sequence: {statuses}"
            return {
                "statuses": statuses,
                "tokens_per_completion": 12,
                "successful_backend_receipts": 2,
                "denied_backend_receipts": 0,
            }
        finally:
            reset_scenarios()

    case("M06-complete-sse-usage-is-charged", positive_sse_usage)

    def sse_fallback_sequence(subject: str, scenario: str) -> dict[str, Any]:
        set_scenario("openai", scenario)
        statuses: list[int] = []
        successful_receipts = 0
        denied_status: int | None = None
        try:
            for _ in range(8):
                before = cursors()
                status, headers, body = api_request(
                    "openai", openai_body(stream=True), token(subject)
                )
                statuses.append(status)
                delta = receipt_delta(before)
                if status == 200:
                    item = expect_one(
                        delta, "openai", model="fixture-chat-small", streaming=True
                    )
                    assert b"[DONE]" in body, "SSE fallback case did not reach its terminal event"
                    assert any(
                        key.lower() == "content-type" and "text/event-stream" in value.lower()
                        for key, value in headers.items()
                    ), "SSE fallback case returned the wrong content type"
                    completion = next(
                        row for row in delta["openai"]
                        if row.get("event") == "completion" and row.get("receipt_id") == item["receipt_id"]
                    )
                    if scenario == "missing_usage":
                        assert completion.get("usage") is None
                    else:
                        assert completion.get("usage") == {
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "total_tokens": 0,
                        }
                    successful_receipts += 1
                else:
                    denied_status = status
                    assert status == 429, f"usage sequence failed with HTTP {status}, not quota denial"
                    expect_no_receipts(delta)
                    break
            assert successful_receipts == 4 and denied_status == 429, (
                f"{scenario} SSE usage should be charged at 10 tokens until the 40-token budget denies: {statuses}"
            )
            return {
                "scenario": scenario,
                "configured_budget": 40,
                "statuses": statuses,
                "successful_backend_receipts": successful_receipts,
                "denied_backend_receipts": 0,
                "admitted_requests_before_denial": successful_receipts,
                "accounting_note": "Policy charges both absent and zero usage at missing_usage_charge=10; four completions exhaust 40 tokens. This admission sequence is not an exact per-request debit ledger.",
            }
        finally:
            reset_scenarios()

    case(
        "M07-missing-sse-uses-policy-fallback",
        lambda: sse_fallback_sequence("usage_missing_sse", "missing_usage"),
    )
    case(
        "M08-zero-sse-uses-policy-fallback",
        lambda: sse_fallback_sequence("usage_zero_sse", "zero_usage"),
    )

    def partial_json_sequence(subject: str, scenario: str) -> dict[str, Any]:
        set_scenario("openai", scenario, input_tokens=7, output_tokens=5)
        statuses: list[int] = []
        successful_receipts = 0
        denied_status: int | None = None
        try:
            for _ in range(8):
                before = cursors()
                status, _headers, _body = api_request("openai", openai_body(), token(subject))
                statuses.append(status)
                delta = receipt_delta(before)
                if status == 200:
                    item = expect_one(delta, "openai", model="fixture-chat-small")
                    completion = next(
                        row for row in delta["openai"]
                        if row.get("event") == "completion" and row.get("receipt_id") == item["receipt_id"]
                    )
                    if scenario == "input_only_usage":
                        assert completion.get("usage") == {
                            "input_tokens": 7,
                            "output_tokens": None,
                            "total_tokens": None,
                        }
                    else:
                        assert completion.get("usage") == {
                            "input_tokens": None,
                            "output_tokens": 5,
                            "total_tokens": None,
                        }
                    successful_receipts += 1
                else:
                    denied_status = status
                    assert status == 429, f"partial JSON sequence failed with HTTP {status}"
                    expect_no_receipts(delta)
                    break
            assert denied_status == 429 and successful_receipts > 0, (
                f"{scenario} JSON sequence did not reach a receipt-free quota denial: {statuses}"
            )
            assert statuses == [200, 200, 200, 429], (
                f"{scenario} JSON must use the 10-token missing-usage fallback for each clean EOF: {statuses}"
            )
            return {
                "scenario": scenario,
                "configured_budget": 24,
                "statuses": statuses,
                "successful_backend_receipts": successful_receipts,
                "denied_backend_receipts": 0,
                "admitted_requests_before_denial": successful_receipts,
                "accounting_note": "complete usage is required; each partial JSON response uses missing_usage_charge=10",
                "fixture_reported_partial_shape": "input only" if scenario == "input_only_usage" else "output only",
            }
        finally:
            reset_scenarios()

    case(
        "M09-partial-json-input-only-accounting",
        lambda: partial_json_sequence("partial_json_input", "input_only_usage"),
    )
    case(
        "M10-partial-json-output-only-accounting",
        lambda: partial_json_sequence("partial_json_output", "output_only_usage"),
    )

    def sse_usage_sequence(
        subject: str,
        scenario: str,
        input_tokens: int,
        output_tokens: int,
    ) -> dict[str, Any]:
        set_scenario("openai", scenario, input_tokens=input_tokens, output_tokens=output_tokens)
        statuses: list[int] = []
        successful_receipts = 0
        expected_usage = {
            "input_tokens": input_tokens if scenario != "output_only_usage" else None,
            "output_tokens": output_tokens if scenario != "input_only_usage" else None,
            "total_tokens": input_tokens + output_tokens if scenario == "overflow_usage" else None,
        }
        try:
            for _ in range(8):
                before = cursors()
                status, _headers, body = api_request("openai", openai_body(stream=True), token(subject))
                statuses.append(status)
                delta = receipt_delta(before)
                if status == 200:
                    item = expect_one(delta, "openai", model="fixture-chat-small", streaming=True)
                    assert b"[DONE]" in body, f"{scenario} SSE response omitted its terminal event"
                    completion = next(
                        row for row in delta["openai"]
                        if row.get("event") == "completion" and row.get("receipt_id") == item["receipt_id"]
                    )
                    assert completion.get("usage") == expected_usage, (
                        f"{scenario} SSE fixture usage differed: {completion.get('usage')!r}"
                    )
                    successful_receipts += 1
                else:
                    assert status == 429, f"{scenario} SSE sequence failed with HTTP {status}"
                    expect_no_receipts(delta)
                    break
            assert statuses == [200, 200, 200, 429], (
                f"{scenario} SSE must use the 10-token missing-usage fallback for each clean EOF: {statuses}"
            )
            return {
                "scenario": scenario,
                "configured_budget": 24,
                "statuses": statuses,
                "successful_backend_receipts": successful_receipts,
                "denied_backend_receipts": 0,
                "fixture_reported_usage": expected_usage,
                "missing_usage_fallback": 10,
            }
        finally:
            reset_scenarios()

    case(
        "M12-input-only-sse-uses-missing-usage-charge",
        lambda: sse_usage_sequence("usage_input_only_sse", "input_only_usage", 7, 5),
    )
    case(
        "M13-output-only-sse-uses-missing-usage-charge",
        lambda: sse_usage_sequence("usage_output_only_sse", "output_only_usage", 7, 5),
    )

    def overflow_json_sequence() -> dict[str, Any]:
        input_tokens = 4_294_967_296
        output_tokens = 1
        set_scenario("openai", "overflow_usage", input_tokens=input_tokens, output_tokens=output_tokens)
        statuses: list[int] = []
        successful_receipts = 0
        try:
            for _ in range(8):
                before = cursors()
                status, _headers, _body = api_request("openai", openai_body(), token("usage_overflow_json"))
                statuses.append(status)
                delta = receipt_delta(before)
                if status == 200:
                    item = expect_one(delta, "openai", model="fixture-chat-small")
                    completion = next(
                        row for row in delta["openai"]
                        if row.get("event") == "completion" and row.get("receipt_id") == item["receipt_id"]
                    )
                    assert completion.get("usage") == {
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "total_tokens": input_tokens + output_tokens,
                    }, f"overflow JSON fixture usage differed: {completion.get('usage')!r}"
                    successful_receipts += 1
                else:
                    assert status == 429, f"overflow JSON sequence failed with HTTP {status}"
                    expect_no_receipts(delta)
                    break
            assert statuses == [200, 200, 200, 429], (
                f"unrepresentable JSON usage must use the 10-token fallback: {statuses}"
            )
            return {
                "scenario": "overflow_usage",
                "format": "json",
                "configured_budget": 24,
                "statuses": statuses,
                "successful_backend_receipts": successful_receipts,
                "denied_backend_receipts": 0,
                "fixture_reported_usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                },
                "missing_usage_fallback": 10,
            }
        finally:
            reset_scenarios()

    case("M14-unrepresentable-json-usage-uses-missing-charge", overflow_json_sequence)
    case(
        "M15-unrepresentable-sse-usage-uses-missing-charge",
        lambda: sse_usage_sequence("usage_overflow_sse", "overflow_usage", 4_294_967_296, 1),
    )

    def partial_sse_comparison() -> dict[str, Any]:
        set_scenario("anthropic", "partial_sse", input_tokens=7, output_tokens=5)
        parsed = urllib.parse.urlsplit(ANTHROPIC_URL)
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=8)
        before_partial = cursors()
        try:
            conn.request(
                "POST",
                parsed.path,
                body=json.dumps(anthropic_body(stream=True)).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token('partial_sse_compare')}",
                    "anthropic-version": "2023-06-01",
                },
            )
            response = conn.getresponse()
            status = response.status
            partial_body = response.read()
        finally:
            conn.close()
        partial_delta = receipt_delta(before_partial)
        item = expect_one(
            partial_delta, "anthropic", model="fixture-messages-small", streaming=True
        )
        assert status == 200 and b"message_start" in partial_body and b"message_stop" not in partial_body
        set_scenario("anthropic", "healthy")
        statuses: list[int] = []
        successful_receipts = 0
        denied_status: int | None = None
        for _ in range(8):
            before = cursors()
            next_status, _headers, _body = api_request(
                "anthropic", anthropic_body(), token("partial_sse_compare")
            )
            statuses.append(next_status)
            delta = receipt_delta(before)
            if next_status == 200:
                expect_one(delta, "anthropic", model="fixture-messages-small")
                successful_receipts += 1
            else:
                denied_status = next_status
                assert next_status == 429
                expect_no_receipts(delta)
                break
        assert denied_status == 429 and successful_receipts > 0, (
            f"partial SSE comparison did not reach a receipt-free denial: {statuses}"
        )
        assert statuses == [200, 200, 429], (
            f"a clean HTTP EOF with incomplete SSE must use the 10-token fallback before follow-up requests: {statuses}"
        )
        return {
            "scenario": "partial_sse",
            "configured_budget": 24,
            "partial_stream_status": status,
            "partial_stream_receipt_id": item["receipt_id"],
            "followup_statuses": statuses,
            "successful_followup_receipts": successful_receipts,
            "denied_backend_receipts": 0,
            "admitted_requests_including_partial_stream": 1 + successful_receipts,
            "accounting_note": "the incomplete SSE ended at clean HTTP EOF and used missing_usage_charge=10",
            "comparison_note": "same 24-token budget; the first HTTP body ended cleanly but omitted the SSE terminal event",
        }

    try:
        case("M11-partial-sse-accounting-comparison", partial_sse_comparison)
    finally:
        reset_scenarios()

    def interrupted_transport_does_not_apply_missing_usage_charge() -> dict[str, Any]:
        set_scenario("openai", "transport_interrupt", input_tokens=12, output_tokens=8)
        parsed = urllib.parse.urlsplit(OPENAI_URL)
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=8)
        before_interruption = cursors()
        status = 0
        body = b""
        client_error: str | None = None
        try:
            conn.request(
                "POST",
                parsed.path,
                body=json.dumps(openai_body(stream=True)).encode(),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {token('transport_unknown')}"},
            )
            response = conn.getresponse()
            status = response.status
            try:
                body = response.read()
            except http.client.IncompleteRead as error:
                body = error.partial
                client_error = type(error).__name__
            except (ConnectionResetError, OSError) as error:
                client_error = type(error).__name__
        finally:
            conn.close()
        interrupted_delta = receipt_delta(before_interruption)
        item = expect_one(
            interrupted_delta, "openai", model="fixture-chat-small", streaming=True
        )
        completion = next(
            row for row in interrupted_delta["openai"]
            if row.get("event") == "completion" and row.get("receipt_id") == item["receipt_id"]
        )
        assert completion.get("outcome") == "transport_interrupted"
        assert completion.get("http_message_complete") is False, (
            "the provider fixture must close without the final HTTP chunk"
        )
        assert status in {200, 502, 503}, f"unexpected client status after transport interruption: {status}"
        assert status in {502, 503} or client_error is not None, (
            "the client received a clean HTTP response despite the incomplete upstream transport"
        )

        set_scenario("openai", "healthy")
        before_recovery = cursors()
        recovery_status, _headers, _body = api_request(
            "openai", openai_body(), token("transport_unknown")
        )
        expect_one(receipt_delta(before_recovery), "openai", model="fixture-chat-small")
        before_denial = cursors()
        denied_status, _headers, _body = api_request(
            "openai", openai_body(), token("transport_unknown")
        )
        denied_delta = receipt_delta(before_denial)
        assert denied_status == 429, (
            f"the one complete 12-token response should exhaust the 10-token budget after the uncharged interruption; got {denied_status}"
        )
        expect_no_receipts(denied_delta)
        assert recovery_status == 200
        return {
            "interrupted_status": status,
            "interrupted_client_error": client_error,
            "interrupted_body_bytes": len(body),
            "provider_receipt_id": item["receipt_id"],
            "provider_http_message_complete": False,
            "followup_statuses": [recovery_status, denied_status],
            "recovery_receipts": 1,
            "denied_backend_receipts": 0,
            "accounting_result": "interrupted response charge unknown; no missing-usage fallback was applied",
        }

    try:
        case("M16-transport-interruption-leaves-charge-unknown", interrupted_transport_does_not_apply_missing_usage_charge)
    finally:
        reset_scenarios()


def rotation_and_revocation_case() -> dict[str, Any]:
    old_token = token("alice")
    before_stream = cursors()
    set_scenario("openai", "hold_after_first_event")
    started = threading.Event()
    result: dict[str, Any] = {}

    def held_stream() -> None:
        parsed = urllib.parse.urlsplit(OPENAI_URL)
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10)
        try:
            body = json.dumps(openai_body(stream=True)).encode()
            conn.request("POST", parsed.path, body=body, headers={"Content-Type": "application/json", "Authorization": f"Bearer {old_token}"})
            response = conn.getresponse()
            result["status"] = response.status
            result["first"] = response.read(1)
            started.set()
            result["tail"] = response.read()
        except Exception as error:
            result["error"] = type(error).__name__
            started.set()
        finally:
            conn.close()

    thread = threading.Thread(target=held_stream, daemon=True)
    try:
        thread.start()
        assert started.wait(6), "the in-flight stream did not receive its first byte"
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and int(control("openai", "/__control/pending")["waiting_streams"]) < 1:
            time.sleep(0.05)
        pending = int(control("openai", "/__control/pending")["waiting_streams"])
        assert pending >= 1, "provider did not hold the in-flight stream during key rotation"
        new_key_path = TOKEN_DIR / "alice-rotated.token"
        keys.issue_key(OPERATOR_CONFIG, AUTH_DIR / "keys.yaml", new_key_path, "alice", rotate=True)
        time.sleep(2.5)  # configured Policy file refresh interval is 2 seconds
        rotated = new_key_path.read_text(encoding="ascii").strip()
        before_old = cursors()
        old_status, _headers, _body = api_request("openai", openai_body(), old_token)
        expect_no_receipts(receipt_delta(before_old))
        before_new = cursors()
        new_status, _headers, _body = api_request("openai", openai_body(), rotated)
        new_receipt = expect_one(receipt_delta(before_new), "openai", model="fixture-chat-small")
        control("openai", "/__control/release", {})
        thread.join(timeout=8)
        assert not thread.is_alive(), "the existing stream failed to finish after release"
        assert old_status in {401, 403}, f"rotated key remained valid for new calls (HTTP {old_status})"
        assert new_status == 200, f"rotated key returned HTTP {new_status}"
        assert result.get("status") == 200 and result.get("first"), "the pre-rotation stream was disrupted"
        after_stream = receipt_delta(before_stream)
        openai_receipts = provider_receipts(after_stream, "openai")
        assert len(openai_receipts) == 2, f"expected one held stream and one rotated-key dispatch, saw {len(openai_receipts)}"
        assert sorted(item["stream"] for item in openai_receipts) == [False, True], "rotation did not preserve both request frames"
        assert all(item["model"] == "fixture-chat-small" and item["provider_credential_match"] is True for item in openai_receipts)
        held_receipt = next(item for item in openai_receipts if item["stream"])
        assert held_receipt["receipt_id"] != new_receipt["receipt_id"], "distinct calls unexpectedly share a receipt id"
        return {"old_key_status": old_status, "new_key_status": new_status, "live_stream_status": result["status"], "new_receipt_id": new_receipt["receipt_id"]}
    finally:
        control("openai", "/__control/release", {})
        reset_scenarios()


def revoke_rotated_key() -> dict[str, Any]:
    current = keys.read_records(AUTH_DIR / "keys.yaml")
    alice = [row for row in current if row["user"] == "alice"]
    assert len(alice) == 1, f"expected exactly one active Alice key after rotation, saw {len(alice)}"
    keys.revoke_key(AUTH_DIR / "keys.yaml", alice[0]["key_id"])
    time.sleep(2.5)
    before = cursors()
    status, _headers, _body = api_request("openai", openai_body(), token("alice", "alice-rotated.token"))
    expect_no_receipts(receipt_delta(before))
    assert status in {401, 403}, f"revoked key returned HTTP {status}"
    return {"http_status": status, "backend_receipts": 0}


def save_results(mode: str) -> None:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    path = EVIDENCE_DIR / f"acceptance-{mode}.json"
    path.write_text(json.dumps({"mode": mode, "cases": CASES}, indent=2) + "\n", encoding="utf-8")
    failures = sum(row["status"] != "pass" for row in CASES)
    print(f"acceptance mode={mode} cases={len(CASES)} failures={failures} evidence={path}", flush=True)
    if failures:
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode", choices=("feature-off", "feature-on", "before-restart", "after-restart"), required=True
    )
    args = parser.parse_args()
    if args.mode == "feature-off":
        basic_auth_and_routing(args.mode)
        streaming_cases()
    elif args.mode == "feature-on":
        basic_auth_and_routing(args.mode)
        streaming_cases()
        metering_cases()
        case("O01-atomic-key-rotation-during-live-stream", rotation_and_revocation_case)
        case("O02-individual-key-revocation-refresh", revoke_rotated_key)
    elif args.mode == "before-restart":
        before = cursors()

        def verifies_exhausted_before_restart() -> dict[str, Any]:
            status, _headers, _body = api_request("openai", openai_body(), token("charlie"))
            expect_no_receipts(receipt_delta(before))
            assert status == 429, f"Charlie was not exhausted before restart (HTTP {status})"
            return {"http_status": status, "backend_receipts": 0, "subject": "charlie"}

        case("O03a-same-subject-exhausted-before-process-restart", verifies_exhausted_before_restart)
    else:
        before = cursors()

        def verifies_reset() -> dict[str, Any]:
            status, _headers, _body = api_request("openai", openai_body(), token("charlie"))
            assert status == 200, f"volatile meter did not recover after gateway restart (HTTP {status})"
            item = expect_one(receipt_delta(before), "openai", model="fixture-chat-small")
            return {"http_status": status, "receipt_id": item["receipt_id"], "meter_reset": True}

        case("O03-in-memory-accounting-resets-on-process-restart", verifies_reset)
    if os.environ.get("FIXTURE_TLS_PORT") and args.mode in {"feature-off", "feature-on"}:
        case("T01-untrusted-upstream-ca-zero-dispatch", lambda: upstream_tls_rejection("tls-untrusted"))
        case("T02-upstream-hostname-mismatch-zero-dispatch", lambda: upstream_tls_rejection("tls-wrong-name"))
    save_results(args.mode)


if __name__ == "__main__":
    main()
