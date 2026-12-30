#!/usr/bin/env python3
"""Exercise the pinned official OpenAI and Anthropic Python clients."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

from anthropic import Anthropic
from openai import OpenAI

ROOT = Path(__file__).resolve().parents[1]


def get_json(url: str, control_token: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"X-Fixture-Control-Token": control_token})
    with urllib.request.urlopen(request, timeout=3) as response:
        return json.loads(response.read())


def post_json(url: str, control_token: str, value: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(value).encode(),
        headers={"Content-Type": "application/json", "X-Fixture-Control-Token": control_token},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=3) as response:
        return json.loads(response.read())


def receipt_checkpoint(url: str, control_token: str) -> int:
    value = get_json(f"{url}/__control/receipts?after=0&limit=200", control_token)
    return int(value["next"])


def new_receipts(url: str, control_token: str, after: int) -> list[dict[str, Any]]:
    return get_json(f"{url}/__control/receipts?after={after}&limit=200", control_token)["receipts"]


def verify_one(
    rows: list[dict[str, Any]],
    provider: str,
    model: str,
    path: str,
    control_token: str,
    *,
    streaming: bool = False,
) -> dict[str, Any]:
    del control_token  # The token is not part of the receipt assertion or output.
    dispatches = [row for row in rows if row.get("event") == "receipt"]
    assert len(dispatches) == 1, f"expected one {provider} SDK receipt, saw {len(dispatches)}"
    row = dispatches[0]
    if os.environ.get("FIXTURE_TLS_PORT"):
        assert row["transport"] == "https", "fixture received plaintext SDK traffic"
    assert row["provider"] == provider and row["path"] == path
    assert row["model"] == model and row["output_limit"] == 32
    assert row["stream"] is streaming and row["provider_credential_match"] is True
    if provider == "anthropic":
        assert row["authorization_bearer_present"] is False, "caller credential reached the Anthropic provider"
    return row


def release_after_first_text(
    control_url: str, control_token: str, started: float
) -> dict[str, Any]:
    deadline = time.monotonic() + 3
    waiting = 0
    while time.monotonic() < deadline:
        state = get_json(f"{control_url}/__control/pending", control_token)
        waiting = int(state["waiting_streams"])
        if waiting:
            break
        time.sleep(0.025)
    assert waiting == 1, f"fixture was not holding the stream after text (waiting={waiting})"
    released = post_json(f"{control_url}/__control/release", control_token, {})
    assert released["released"] == 1, "fixture did not release the held SDK stream"
    return {
        "first_text_before_release": True,
        "fixture_waiting_before_release": waiting,
        "release_at_ms": round((time.monotonic() - started) * 1000, 2),
    }


def qualify_openai_stream(
    origin: str,
    control_url: str,
    control_token: str,
    token_dir: Path,
    auth_dir: Path,
    mode: str,
) -> dict[str, Any]:
    subject = "sdk_stream"
    old_token = (token_dir / f"{subject}.token").read_text(encoding="ascii").strip()
    checkpoint = receipt_checkpoint(control_url, control_token)
    post_json(
        f"{control_url}/__control/scenario",
        control_token,
        {"scenario": "hold_after_first_event"},
    )
    started = time.monotonic()
    release_evidence: dict[str, Any] | None = None
    first_text = ""
    terminal = False
    wire_model: str | None = None
    replacement_token = ""
    try:
        client = OpenAI(api_key=old_token, base_url=f"{origin}/v1")
        stream = client.chat.completions.create(
            model="chat-small",
            messages=[{"role": "user", "content": "synthetic held SDK stream"}],
            max_tokens=32,
            stream=True,
            stream_options={"include_usage": True},
        )
        for chunk in stream:
            if chunk.model:
                wire_model = chunk.model
            for choice in chunk.choices:
                text = choice.delta.content
                if text:
                    first_text += text
                    if release_evidence is None:
                        if mode == "feature-on":
                            replacement_path = token_dir / "sdk_stream-replacement.token"
                            subprocess.run(
                                [
                                    "python3",
                                    str(ROOT / "scripts" / "keys.py"),
                                    "--operator-config",
                                    str(ROOT / "config" / "operator.yaml"),
                                    "--store",
                                    str(auth_dir / "keys.yaml"),
                                    "rotate",
                                    subject,
                                    "--out",
                                    str(replacement_path),
                                ],
                                check=True,
                                capture_output=True,
                                text=True,
                            )
                            time.sleep(2.5)  # Policy refresh_secs is two seconds.
                            replacement_token = replacement_path.read_text(encoding="ascii").strip()
                            release_evidence = release_after_first_text(control_url, control_token, started)
                            release_evidence["key_rotated_during_stream"] = True
                        else:
                            release_evidence = release_after_first_text(control_url, control_token, started)
                if choice.finish_reason:
                    terminal = True
                    assert release_evidence is not None, "terminal event arrived before the held stream was released"
        assert first_text, "OpenAI SDK did not yield text before release"
        assert terminal, "OpenAI SDK stream ended without a terminal finish reason"
        assert wire_model == "fixture-chat-small", f"SDK stream saw model {wire_model!r}"
        held_receipt = verify_one(
            new_receipts(control_url, control_token, checkpoint),
            "openai",
            "fixture-chat-small",
            "/v1/chat/completions",
            control_token,
            streaming=True,
        )
        records: list[dict[str, Any]] = [
            {
                "name": "SDK-OPENAI-streaming-chat",
                "api": "OpenAI Chat Completions",
                "status": "pass",
                "http_status": 200,
                "backend_receipts": 1,
                "receipt_id": held_receipt["receipt_id"],
                "stream_verdict": "first text observed while fixture held terminal; terminal received after release",
                "accounting_outcome": "feature-off" if mode == "feature-off" else "subject budget charged",
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
                **(release_evidence or {}),
            }
        ]
        if mode == "feature-on":
            assert release_evidence is not None and release_evidence["key_rotated_during_stream"]
            assert replacement_token
            time.sleep(2.5)
            old_checkpoint = receipt_checkpoint(control_url, control_token)
            old_status = 200
            try:
                OpenAI(api_key=old_token, base_url=f"{origin}/v1").chat.completions.create(
                    model="chat-small",
                    messages=[{"role": "user", "content": "synthetic revoked-key check"}],
                    max_tokens=32,
                )
            except Exception as error:
                old_status = int(getattr(error, "status_code", 0))
            old_rows = new_receipts(control_url, control_token, old_checkpoint)
            old_receipts = [row for row in old_rows if row.get("event") == "receipt"]
            assert old_status in {401, 403}, f"old SDK key returned HTTP {old_status}"
            assert not old_receipts, f"old SDK key dispatched after rotation: {len(old_receipts)} receipt(s)"
            records.append(
                {
                    "name": "SDK-OPENAI-rotated-key-rejected",
                    "api": "OpenAI Chat Completions",
                    "status": "pass",
                    "http_status": old_status,
                    "backend_receipts": 0,
                    "stream_verdict": "not applicable",
                    "accounting_outcome": "denied before dispatch",
                }
            )
            new_checkpoint = receipt_checkpoint(control_url, control_token)
            response = OpenAI(api_key=replacement_token, base_url=f"{origin}/v1").chat.completions.create(
                model="chat-small",
                messages=[{"role": "user", "content": "synthetic replacement-key check"}],
                max_tokens=32,
            )
            new_receipt = verify_one(
                new_receipts(control_url, control_token, new_checkpoint),
                "openai",
                "fixture-chat-small",
                "/v1/chat/completions",
                control_token,
            )
            assert response.model == "fixture-chat-small"
            records.append(
                {
                    "name": "SDK-OPENAI-replacement-key-accepted",
                    "api": "OpenAI Chat Completions",
                    "status": "pass",
                    "http_status": 200,
                    "backend_receipts": 1,
                    "receipt_id": new_receipt["receipt_id"],
                    "stream_verdict": "not applicable",
                    "accounting_outcome": "subject budget charged",
                }
            )
        return {"cases": records}
    finally:
        post_json(f"{control_url}/__control/release", control_token, {})
        post_json(f"{control_url}/__control/reset", control_token, {})


def qualify_anthropic_stream(
    origin: str,
    control_url: str,
    control_token: str,
    token_dir: Path,
    mode: str,
) -> dict[str, Any]:
    checkpoint = receipt_checkpoint(control_url, control_token)
    post_json(
        f"{control_url}/__control/scenario",
        control_token,
        {"scenario": "hold_after_first_event"},
    )
    started = time.monotonic()
    first_text = ""
    released = False
    try:
        client = Anthropic(
            api_key=(token_dir / "bob.token").read_text(encoding="ascii").strip(),
            base_url=origin,
        )
        with client.messages.stream(
            model="messages-small",
            max_tokens=32,
            messages=[{"role": "user", "content": "synthetic held Anthropic SDK stream"}],
        ) as stream:
            for text in stream.text_stream:
                first_text += text
                if not released:
                    release_after_first_text(control_url, control_token, started)
                    released = True
            final = stream.get_final_message()
        terminal = final.stop_reason == "end_turn"
        assert first_text, "Anthropic SDK did not yield text before release"
        assert released and terminal, "Anthropic SDK stream did not complete after fixture release"
        assert final.model == "fixture-messages-small", f"SDK stream saw model {final.model!r}"
        item = verify_one(
            new_receipts(control_url, control_token, checkpoint),
            "anthropic",
            "fixture-messages-small",
            "/v1/messages",
            control_token,
            streaming=True,
        )
        return {
            "cases": [
                {
                    "name": "SDK-ANTHROPIC-streaming-messages",
                    "api": "Anthropic Messages",
                    "status": "pass",
                    "http_status": 200,
                    "backend_receipts": 1,
                    "receipt_id": item["receipt_id"],
                    "stream_verdict": "first text observed while fixture held terminal; message_stop received after release",
                    "accounting_outcome": "feature-off" if mode == "feature-off" else "subject budget charged",
                    "duration_ms": round((time.monotonic() - started) * 1000, 2),
                }
            ]
        }
    finally:
        post_json(f"{control_url}/__control/release", control_token, {})
        post_json(f"{control_url}/__control/reset", control_token, {})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("feature-off", "feature-on"), required=True)
    args = parser.parse_args()
    gateway = os.environ["OPENAI_URL"]
    openai_control = os.environ["OPENAI_CONTROL_URL"]
    anthropic_control = os.environ["ANTHROPIC_CONTROL_URL"]
    control_token = os.environ["FIXTURE_CONTROL_TOKEN"]
    tokens = Path(os.environ["TOKEN_DIR"])
    auth_dir = Path(os.environ["AUTH_DIR"])
    evidence = Path(os.environ["EVIDENCE_DIR"])
    origin = gateway.split("/v1/", 1)[0]

    openai_before = receipt_checkpoint(openai_control, control_token)
    started = time.monotonic()
    result = OpenAI(api_key=(tokens / "alice.token").read_text(encoding="ascii").strip(), base_url=f"{origin}/v1")
    response = result.chat.completions.create(
        model="chat-small",
        messages=[{"role": "user", "content": "synthetic SDK smoke"}],
        max_tokens=32,
    )
    openai_ms = round((time.monotonic() - started) * 1000, 2)
    assert response.model == "fixture-chat-small", f"OpenAI SDK received model {response.model!r}"
    openai_receipt = verify_one(
        new_receipts(openai_control, control_token, openai_before),
        "openai",
        "fixture-chat-small",
        "/v1/chat/completions",
        control_token,
    )

    anthropic_before = receipt_checkpoint(anthropic_control, control_token)
    started = time.monotonic()
    api_key_client = Anthropic(
        api_key=(tokens / "bob.token").read_text(encoding="ascii").strip(),
        base_url=origin,
    )
    api_key_message = api_key_client.messages.create(
        model="messages-small",
        max_tokens=32,
        messages=[{"role": "user", "content": "synthetic SDK api_key smoke"}],
    )
    api_key_ms = round((time.monotonic() - started) * 1000, 2)
    assert api_key_message.model == "fixture-messages-small"
    api_key_receipt = verify_one(
        new_receipts(anthropic_control, control_token, anthropic_before),
        "anthropic",
        "fixture-messages-small",
        "/v1/messages",
        control_token,
    )

    anthropic_before = receipt_checkpoint(anthropic_control, control_token)
    started = time.monotonic()
    client = Anthropic(
        auth_token=(tokens / "bob.token").read_text(encoding="ascii").strip(),
        base_url=origin,
    )
    message = client.messages.create(
        model="messages-small",
        max_tokens=32,
        messages=[{"role": "user", "content": "synthetic SDK smoke"}],
    )
    auth_token_ms = round((time.monotonic() - started) * 1000, 2)
    assert message.model == "fixture-messages-small", f"Anthropic SDK received model {message.model!r}"
    auth_token_receipt = verify_one(
        new_receipts(anthropic_control, control_token, anthropic_before),
        "anthropic",
        "fixture-messages-small",
        "/v1/messages",
        control_token,
    )

    openai_stream = qualify_openai_stream(
        origin, openai_control, control_token, tokens, auth_dir, args.mode
    )
    anthropic_stream = qualify_anthropic_stream(
        origin, anthropic_control, control_token, tokens, args.mode
    )

    record = {
        "mode": args.mode,
        "cases": [
            {"name": "SDK-OPENAI-native-chat", "api": "OpenAI Chat Completions", "status": "pass", "http_status": 200, "backend_receipts": 1, "duration_ms": openai_ms, "receipt_id": openai_receipt["receipt_id"], "stream_verdict": "buffered response completed", "accounting_outcome": "feature-off" if args.mode == "feature-off" else "subject budget charged"},
            {"name": "SDK-ANTHROPIC-api-key-bearer-native-messages", "api": "Anthropic Messages", "status": "pass", "http_status": 200, "backend_receipts": 1, "duration_ms": api_key_ms, "receipt_id": api_key_receipt["receipt_id"], "stream_verdict": "buffered response completed", "accounting_outcome": "feature-off" if args.mode == "feature-off" else "subject budget charged"},
            {"name": "SDK-ANTHROPIC-auth-token-bearer-native-messages", "api": "Anthropic Messages", "status": "pass", "http_status": 200, "backend_receipts": 1, "duration_ms": auth_token_ms, "receipt_id": auth_token_receipt["receipt_id"], "stream_verdict": "buffered response completed", "accounting_outcome": "feature-off" if args.mode == "feature-off" else "subject budget charged"},
            *openai_stream["cases"],
            *anthropic_stream["cases"],
        ],
    }
    output = evidence / f"acceptance-sdk-{args.mode}.json"
    output.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(record, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
