#!/usr/bin/env python3
"""Deterministic, synthetic OpenAI Chat and Anthropic Messages provider.

The fixture never stores request bodies, prompts, or credential values. Its
control API is isolated under ``/__control`` and must be called with the
task-local ``X-Fixture-Control-Token``. Run this only on a private test network.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hmac
import json
import os
import ssl
import select
import socket
import threading
import time
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

MAX_BODY_BYTES = 1_048_576
MAX_CONTROL_BYTES = 4_096
MAX_DELAY_MS = 5_000
MAX_TOKEN_TOTAL = 100_000
MAX_TOKEN_OVERFLOW = 4_294_967_296
SCENARIOS = {
    "healthy",
    "delayed_sse",
    "hold_after_first_event",
    "tool",
    "http_429",
    "http_503",
    "accepted_close",
    "partial_sse",
    "transport_interrupt",
    "missing_usage",
    "zero_usage",
    "input_only_usage",
    "output_only_usage",
    "overflow_usage",
}


class FixtureState:
    """Thread-safe controls and counters for one fixture process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._scenario = "healthy"
        self._release = threading.Event()
        self._release.set()
        self._waiting = 0
        self._requests = 0
        self._first_delay_ms = 40
        self._chunk_delay_ms = 35
        self._input_tokens = 7
        self._output_tokens = 5
        self._receipt_sequence = 0
        self._recent_receipts: deque[dict[str, Any]] = deque(maxlen=512)

    def configure(self, value: dict[str, Any]) -> dict[str, Any]:
        scenario = value.get("scenario", "healthy")
        first_delay = value.get("first_delay_ms", 40)
        chunk_delay = value.get("chunk_delay_ms", 35)
        input_tokens = value.get("input_tokens", 7)
        output_tokens = value.get("output_tokens", 5)
        if scenario not in SCENARIOS:
            raise ValueError("unsupported fixture scenario")
        if not isinstance(first_delay, int) or not 0 <= first_delay <= MAX_DELAY_MS:
            raise ValueError("first_delay_ms is outside the allowed range")
        if not isinstance(chunk_delay, int) or not 0 <= chunk_delay <= MAX_DELAY_MS:
            raise ValueError("chunk_delay_ms is outside the allowed range")
        max_tokens = MAX_TOKEN_OVERFLOW if scenario == "overflow_usage" else MAX_TOKEN_TOTAL
        if not isinstance(input_tokens, int) or not 0 <= input_tokens <= max_tokens:
            raise ValueError("input_tokens is outside the allowed range")
        if not isinstance(output_tokens, int) or not 0 <= output_tokens <= max_tokens:
            raise ValueError("output_tokens is outside the allowed range")
        with self._lock:
            self._scenario = scenario
            self._first_delay_ms = first_delay
            self._chunk_delay_ms = chunk_delay
            self._input_tokens = input_tokens
            self._output_tokens = output_tokens
            if scenario == "hold_after_first_event":
                self._release.clear()
            else:
                self._release.set()
            return self._snapshot_locked()

    def release(self) -> dict[str, Any]:
        with self._lock:
            waiting = self._waiting
            self._release.set()
            return {"released": waiting}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def request_snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._requests += 1
            return {
                "scenario": self._scenario,
                "release": self._release,
                "first_delay_ms": self._first_delay_ms,
                "chunk_delay_ms": self._chunk_delay_ms,
                "input_tokens": self._input_tokens,
                "output_tokens": self._output_tokens,
                "sequence": self._requests,
            }

    def record_receipt(self, record: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._receipt_sequence += 1
            sequenced = {"sequence": self._receipt_sequence, **record}
            self._recent_receipts.append(sequenced)
            return sequenced

    def receipts_after(self, after: int, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            return [item for item in self._recent_receipts if item["sequence"] > after][:limit]

    def wait_for_release(self, release: threading.Event, connection: socket.socket) -> str:
        with self._lock:
            self._waiting += 1
        deadline = time.monotonic() + 30
        try:
            while time.monotonic() < deadline:
                if release.wait(timeout=0.05):
                    return "released"
                try:
                    readable, _, _ = select.select([connection], [], [], 0)
                    if not readable:
                        continue
                    if isinstance(connection, ssl.SSLSocket):
                        timeout = connection.gettimeout()
                        connection.setblocking(False)
                        try:
                            incoming = connection.recv(1)
                        finally:
                            connection.settimeout(timeout)
                    else:
                        incoming = connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
                    if not incoming:
                        return "disconnected"
                except (BlockingIOError, InterruptedError, ssl.SSLWantReadError):
                    continue
                except OSError:
                    return "disconnected"
            return "timeout"
        finally:
            with self._lock:
                self._waiting -= 1

    def _snapshot_locked(self) -> dict[str, Any]:
        return {
            "scenario": self._scenario,
            "waiting_streams": self._waiting,
            "requests": self._requests,
            "released": self._release.is_set(),
        }


STATE = FixtureState()


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def write_receipt(record: dict[str, Any]) -> None:
    """Append only safe fixture metadata; never write request or auth values."""
    record = STATE.record_receipt(record)
    receipt_path = os.environ.get("FIXTURE_RECEIPT_PATH")
    if not receipt_path:
        return
    line = json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n"
    with open(receipt_path, "a", encoding="utf-8") as receipt_file:
        receipt_file.write(line)
        receipt_file.flush()
        os.fsync(receipt_file.fileno())


class ProviderHandler(BaseHTTPRequestHandler):
    """Handle one supported native provider API and its private controls."""

    protocol_version = "HTTP/1.1"
    server_version = "PraxisFixture/1"
    sys_version = ""

    def log_message(self, _format: str, *_args: Any) -> None:
        """Suppress default logs, which can include attacker-controlled paths."""

    def do_GET(self) -> None:
        if self.path == "/__health":
            self._json_response(200, {"ready": True})
            return
        route = urlsplit(self.path)
        if route.path == "/__control/state":
            if not self._authorized_control():
                self._json_response(401, {"error": "control authentication required"})
                return
            self._json_response(200, STATE.snapshot())
            return
        if route.path == "/__control/pending":
            if not self._authorized_control():
                self._json_response(401, {"error": "control authentication required"})
                return
            self._json_response(200, {"waiting_streams": STATE.snapshot()["waiting_streams"]})
            return
        if route.path == "/__control/receipts":
            if not self._authorized_control():
                self._json_response(401, {"error": "control authentication required"})
                return
            try:
                values = parse_qs(route.query, strict_parsing=True)
                after = int(values.get("after", ["0"])[0])
                limit = int(values.get("limit", ["100"])[0])
                if after < 0 or not 1 <= limit <= 200:
                    raise ValueError("after must be non-negative and limit must be 1..200")
            except (ValueError, KeyError):
                self._json_response(400, {"error": "invalid receipt cursor"})
                return
            receipts = STATE.receipts_after(after, limit)
            next_cursor = receipts[-1]["sequence"] if receipts else after
            self._json_response(200, {
                "after": after,
                "next": next_cursor,
                "receipts": receipts,
            })
            return
        self._json_response(404, {"error": "fixture path not found"})

    def do_POST(self) -> None:
        if urlsplit(self.path).path.startswith("/__control/"):
            self._handle_control()
            return
        provider = os.environ.get("FIXTURE_PROVIDER", "openai")
        expected_path = "/v1/chat/completions" if provider == "openai" else "/v1/messages"
        if self.path.split("?", 1)[0] != expected_path:
            self._json_response(404, {"error": "fixture path not found"})
            return
        self._handle_provider_request(provider)

    def _handle_control(self) -> None:
        if not self._authorized_control():
            self._json_response(401, {"error": "control authentication required"})
            return
        route = urlsplit(self.path).path
        if route == "/__control/scenario":
            try:
                body = self._read_body(MAX_CONTROL_BYTES)
                value = json.loads(body)
                if not isinstance(value, dict):
                    raise ValueError("scenario must be a JSON object")
                result = STATE.configure(value)
            except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as error:
                self._json_response(400, {"error": str(error)})
                return
            self._json_response(200, result)
            return
        if route == "/__control/release":
            self._json_response(200, STATE.release())
            return
        if route == "/__control/reset":
            self._json_response(200, STATE.configure({"scenario": "healthy"}))
            return
        self._json_response(404, {"error": "fixture control path not found"})

    def _handle_provider_request(self, provider: str) -> None:
        started = time.monotonic_ns()
        try:
            raw_body = self._read_body(MAX_BODY_BYTES)
            request = json.loads(raw_body)
            if not isinstance(request, dict):
                raise ValueError("provider request must be a JSON object")
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as error:
            self._json_response(400, {"error": str(error)})
            return
        request_id = self._safe_request_id()
        model = request.get("model")
        model = model if isinstance(model, str) and len(model) <= 160 else None
        output_limit = request.get("max_completion_tokens", request.get("max_tokens"))
        if not isinstance(output_limit, int) or isinstance(output_limit, bool):
            output_limit = None
        stream = request.get("stream") is True
        snapshot = STATE.request_snapshot()
        provider_auth = self._provider_auth(provider)
        receipt = {
            "event": "receipt",
            "receipt_id": request_id,
            "provider": provider,
            "path": self.path.split("?", 1)[0],
            "model": model,
            "output_limit": output_limit,
            "stream": stream,
            "scenario": snapshot["scenario"],
            "body_bytes": len(raw_body),
            "transport": "https" if isinstance(self.connection, ssl.SSLSocket) else "http",
            "auth_scheme": provider_auth["scheme"],
            "authorization_bearer_present": provider_auth["authorization_bearer_present"],
            "provider_credential_match": provider_auth["matches"],
            "received_at": utc_now(),
        }
        write_receipt(receipt)
        if not provider_auth["accepted"]:
            self._json_response(401, self._error_body(provider, "invalid_fixture_credential"))
            write_receipt({
                "event": "completion",
                "receipt_id": request_id,
                "status": 401,
                "outcome": "fixture_credential_rejected",
                "duration_ms": self._elapsed_ms(started),
            })
            return
        scenario = snapshot["scenario"]
        if scenario == "accepted_close":
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            write_receipt({
                "event": "completion",
                "receipt_id": request_id,
                "status": None,
                "outcome": "accepted_then_closed",
                "duration_ms": self._elapsed_ms(started),
            })
            return
        if scenario in {"http_429", "http_503"}:
            status = 429 if scenario == "http_429" else 503
            self._json_response(status, self._error_body(provider, scenario))
            write_receipt({
                "event": "completion",
                "receipt_id": request_id,
                "status": status,
                "outcome": scenario,
                "duration_ms": self._elapsed_ms(started),
            })
            return
        try:
            if stream:
                first_ms, terminal_ms, usage = self._stream_response(
                    provider, request_id, model, snapshot
                )
            else:
                self._json_provider_response(provider, request_id, model, snapshot)
                first_ms = None
                terminal_ms = self._elapsed_ms(started)
                usage = self._usage(snapshot, scenario)
            if stream and scenario != "transport_interrupt":
                # A complete HTTP body has an explicit end, even if the synthetic
                # scenario intentionally left the provider's SSE protocol incomplete.
                self._write_http_chunk(b"")
            outcome = "complete"
            if stream and scenario == "partial_sse":
                outcome = "incomplete_sse"
            elif stream and scenario == "transport_interrupt":
                outcome = "transport_interrupted"
            write_receipt({
                "event": "completion",
                "receipt_id": request_id,
                "status": 200,
                "outcome": outcome,
                "http_message_complete": not (stream and scenario == "transport_interrupt"),
                "usage": usage,
                "first_content_ms": first_ms,
                "terminal_ms": terminal_ms,
                "duration_ms": self._elapsed_ms(started),
            })
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            self.close_connection = True
            write_receipt({
                "event": "completion",
                "receipt_id": request_id,
                "status": 200,
                "outcome": "client_disconnected_or_stream_failed",
                "duration_ms": self._elapsed_ms(started),
            })

    def _json_provider_response(
        self, provider: str, request_id: str, model: str | None, snapshot: dict[str, Any]
    ) -> None:
        scenario = snapshot["scenario"]
        if provider == "openai":
            if scenario == "tool":
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_fixture_1",
                        "type": "function",
                        "function": {
                            "name": "fixture_lookup",
                            "arguments": "{\"value\":\"synthetic\"}",
                        },
                    }],
                }
                finish_reason = "tool_calls"
            else:
                message = {"role": "assistant", "content": "synthetic fixture response"}
                finish_reason = "stop"
            body: dict[str, Any] = {
                "id": request_id,
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model or "fixture-model",
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            }
            usage = self._usage(snapshot, scenario)
            if usage is not None:
                body["usage"] = {
                    field: usage[source]
                    for field, source in (
                        ("prompt_tokens", "input_tokens"),
                        ("completion_tokens", "output_tokens"),
                        ("total_tokens", "total_tokens"),
                    )
                    if usage.get(source) is not None
                }
        else:
            if scenario == "tool":
                content = [{
                    "type": "tool_use",
                    "id": "toolu_fixture_1",
                    "name": "fixture_lookup",
                    "input": {"value": "synthetic"},
                }]
                stop_reason = "tool_use"
            else:
                content = [{"type": "text", "text": "synthetic fixture response"}]
                stop_reason = "end_turn"
            body = {
                "id": request_id,
                "type": "message",
                "role": "assistant",
                "model": model or "fixture-model",
                "content": content,
                "stop_reason": stop_reason,
                "stop_sequence": None,
            }
            usage = self._usage(snapshot, scenario)
            if usage is not None:
                body["usage"] = {
                    field: usage[source]
                    for field, source in (
                        ("input_tokens", "input_tokens"),
                        ("output_tokens", "output_tokens"),
                    )
                    if usage.get(source) is not None
                }
        self._json_response(200, body)

    def _stream_response(
        self, provider: str, request_id: str, model: str | None, snapshot: dict[str, Any]
    ) -> tuple[float | None, float | None, dict[str, int | None] | None]:
        started = time.monotonic_ns()
        scenario = snapshot["scenario"]
        delay = snapshot["first_delay_ms"] if scenario == "delayed_sse" else 0
        if delay:
            time.sleep(delay / 1000)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.send_header("X-Fixture-Receipt-ID", request_id)
        self.end_headers()
        if provider == "openai":
            first_event = self._openai_chunk(request_id, model, {"role": "assistant"})
            self._write_sse(first_event)
            content = self._openai_chunk(request_id, model, {"content": "synthetic "})
            self._write_sse(content)
            first_content = time.monotonic_ns()
            if scenario == "hold_after_first_event":
                self._wait_for_release(snapshot["release"], request_id)
            if scenario == "partial_sse":
                self.close_connection = True
                elapsed = self._since_ms(started, first_content)
                return elapsed, None, None
            time.sleep(snapshot["chunk_delay_ms"] / 1000)
            self._write_sse(self._openai_chunk(request_id, model, {"content": "fixture"}))
            self._write_sse(self._openai_chunk(
                request_id, model, {}, finish_reason="tool_calls" if scenario == "tool" else "stop"
            ))
            usage = self._usage(snapshot, scenario)
            if usage is not None:
                self._write_sse({
                    "id": request_id,
                    "object": "chat.completion.chunk",
                    "model": model or "fixture-model",
                    "choices": [],
                    "usage": {
                        field: usage[source]
                        for field, source in (
                            ("prompt_tokens", "input_tokens"),
                            ("completion_tokens", "output_tokens"),
                            ("total_tokens", "total_tokens"),
                        )
                        if usage.get(source) is not None
                    },
                })
            self._write_http_chunk(b"data: [DONE]\n\n")
        else:
            first_event = {
                "type": "message_start",
                "message": {
                    "id": request_id,
                    "type": "message",
                    "role": "assistant",
                    "model": model or "fixture-model",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": snapshot["input_tokens"], "output_tokens": 0},
                },
            }
            self._write_sse(first_event, event="message_start")
            block_type = "tool_use" if scenario == "tool" else "text"
            block: dict[str, Any] = {"type": block_type}
            if scenario == "tool":
                block.update({"id": "toolu_fixture_1", "name": "fixture_lookup", "input": {}})
            else:
                # The SDK initializes its text-block accumulator from this
                # field before applying the first text delta.
                block["text"] = ""
            self._write_sse({"type": "content_block_start", "index": 0, "content_block": block}, event="content_block_start")
            if scenario == "tool":
                delta = {"type": "input_json_delta", "partial_json": "{\"value\":\"synthetic\"}"}
            else:
                delta = {"type": "text_delta", "text": "synthetic fixture response"}
            self._write_sse({"type": "content_block_delta", "index": 0, "delta": delta}, event="content_block_delta")
            first_content = time.monotonic_ns()
            if scenario == "hold_after_first_event":
                self._wait_for_release(snapshot["release"], request_id)
            if scenario == "partial_sse":
                self.close_connection = True
                elapsed = self._since_ms(started, first_content)
                return elapsed, None, None
            time.sleep(snapshot["chunk_delay_ms"] / 1000)
            self._write_sse({"type": "content_block_stop", "index": 0}, event="content_block_stop")
            usage = self._usage(snapshot, scenario)
            delta_message: dict[str, Any] = {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use" if scenario == "tool" else "end_turn", "stop_sequence": None},
            }
            if usage is not None and usage.get("output_tokens") is not None:
                delta_message["usage"] = {"output_tokens": usage["output_tokens"]}
            self._write_sse(delta_message, event="message_delta")
            self._write_sse({"type": "message_stop"}, event="message_stop")
        self.wfile.flush()
        self.close_connection = True
        terminal = time.monotonic_ns()
        return self._since_ms(started, first_content), self._since_ms(started, terminal), self._usage(snapshot, scenario)

    def _openai_chunk(self, request_id: str, model: str | None, delta: dict[str, Any], **extra: Any) -> dict[str, Any]:
        choice: dict[str, Any] = {"index": 0, "delta": delta, "finish_reason": extra.get("finish_reason")}
        return {
            "id": request_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model or "fixture-model",
            "choices": [choice],
        }

    def _write_sse(self, payload: dict[str, Any], event: str | None = None) -> None:
        prefix = f"event: {event}\n".encode() if event else b""
        data = json.dumps(payload, separators=(",", ":")).encode()
        self._write_http_chunk(prefix + b"data: " + data + b"\n\n")

    def _write_http_chunk(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def _wait_for_release(self, release: threading.Event, request_id: str) -> None:
        outcome = STATE.wait_for_release(release, self.connection)
        if outcome == "released":
            return
        if outcome == "disconnected":
            write_receipt({
                "event": "disconnect",
                "receipt_id": request_id,
                "layer": "fixture_socket",
                "observed_at": utc_now(),
            })
            self.close_connection = True
            raise ConnectionResetError("fixture observed downstream disconnect")
        self.close_connection = True
        raise TimeoutError("fixture release deadline reached")

    def _usage(self, snapshot: dict[str, Any], scenario: str) -> dict[str, int | None] | None:
        if scenario == "missing_usage":
            return None
        if scenario == "zero_usage":
            input_tokens = 0
            output_tokens = 0
        elif scenario == "input_only_usage":
            input_tokens = snapshot["input_tokens"]
            output_tokens = None
        elif scenario == "output_only_usage":
            input_tokens = None
            output_tokens = snapshot["output_tokens"]
        else:
            input_tokens = snapshot["input_tokens"]
            output_tokens = snapshot["output_tokens"]
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": (
                input_tokens + output_tokens
                if input_tokens is not None and output_tokens is not None
                else None
            ),
        }

    def _provider_auth(self, provider: str) -> dict[str, Any]:
        expected = os.environ.get("FIXTURE_EXPECTED_PROVIDER_KEY", "")
        if provider == "openai":
            value = self.headers.get("Authorization", "")
            scheme = "bearer" if value.lower().startswith("bearer ") else ("other" if value else "none")
            matches = hmac.compare_digest(value, f"Bearer {expected}") if expected else None
        else:
            value = self.headers.get("x-api-key", "")
            scheme = "x-api-key" if value else "none"
            matches = hmac.compare_digest(value, expected) if expected else None
        return {
            "scheme": scheme,
            "matches": matches,
            "authorization_bearer_present": self.headers.get("Authorization", "").lower().startswith("bearer "),
            "accepted": not expected or matches is True,
        }

    def _safe_request_id(self) -> str:
        # Correlation IDs are evidence fields. Never persist a client-controlled
        # value here: callers can accidentally put credentials or prompt data in
        # X-Request-ID, and that header is not an authorization boundary.
        return f"fixture-{uuid.uuid4().hex}"

    def _authorized_control(self) -> bool:
        expected = os.environ.get("FIXTURE_CONTROL_TOKEN", "")
        received = self.headers.get("X-Fixture-Control-Token", "")
        return bool(expected) and hmac.compare_digest(received, expected)

    def _read_body(self, limit: int) -> bytes:
        transfer_encoding = self.headers.get("Transfer-Encoding", "").lower()
        if "chunked" in transfer_encoding:
            return self._read_chunked(limit)
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ValueError("Content-Length or chunked transfer encoding is required")
        try:
            length = int(raw_length)
        except ValueError as error:
            raise ValueError("invalid Content-Length") from error
        if length < 0 or length > limit:
            raise ValueError("request body exceeds the fixture limit")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("incomplete request body")
        return body

    def _read_chunked(self, limit: int) -> bytes:
        result = bytearray()
        while True:
            line = self.rfile.readline(128)
            if not line:
                raise ValueError("incomplete chunked request")
            try:
                size = int(line.split(b";", 1)[0].strip(), 16)
            except ValueError as error:
                raise ValueError("invalid chunk framing") from error
            if size < 0 or len(result) + size > limit:
                raise ValueError("request body exceeds the fixture limit")
            if size == 0:
                while self.rfile.readline(8) not in {b"\r\n", b"\n", b""}:
                    pass
                return bytes(result)
            chunk = self.rfile.read(size)
            if len(chunk) != size or self.rfile.read(2) != b"\r\n":
                raise ValueError("incomplete chunked request")
            result.extend(chunk)

    def _json_response(self, status: int, value: dict[str, Any]) -> None:
        body = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True

    def _error_body(self, provider: str, code: str) -> dict[str, Any]:
        if provider == "openai":
            return {"error": {"message": "synthetic fixture error", "type": "server_error", "code": code}}
        return {"type": "error", "error": {"type": "api_error", "message": "synthetic fixture error", "code": code}}

    @staticmethod
    def _elapsed_ms(started: int) -> float:
        return round((time.monotonic_ns() - started) / 1_000_000, 3)

    @staticmethod
    def _since_ms(started: int, ended: int) -> float:
        return round((ended - started) / 1_000_000, 3)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("openai", "anthropic"), required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    tls_port = os.environ.get("FIXTURE_TLS_PORT")
    tls_server = None
    tls_thread = None
    if tls_port:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain("/fixture-tls/server.pem", "/fixture-tls/server.key")
        tls_server = ThreadingHTTPServer(("0.0.0.0", int(tls_port)), ProviderHandler)
        tls_server.daemon_threads = True
        tls_server.socket = context.wrap_socket(tls_server.socket, server_side=True, do_handshake_on_connect=False)
        tls_thread = threading.Thread(target=tls_server.serve_forever, daemon=True)
        tls_thread.start()
    server = ThreadingHTTPServer(("0.0.0.0", args.port), ProviderHandler)
    server.daemon_threads = True
    print(f"synthetic {args.provider} fixture ready on private port {args.port}", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if tls_server is not None:
            tls_server.shutdown()
            tls_server.server_close()
            tls_thread.join()


if __name__ == "__main__":
    main()
