"""Fast local contract tests for generated configuration and credentials."""

from __future__ import annotations

import hashlib
import copy
import io
import json
import sys
import threading
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import keys  # noqa: E402
import render_config  # noqa: E402
sys.path.insert(0, str(ROOT / "fixtures"))
import provider  # noqa: E402


class RenderedConfigTests(unittest.TestCase):
    def test_gateway_has_one_policy_chain_for_both_native_apis(self) -> None:
        operator = render_config.load_operator_config(ROOT / "config" / "operator.yaml")
        gateway = render_config.build_gateway_config(operator)
        self.assertEqual([entry["name"] for entry in gateway["listeners"]], ["native-ai"])
        filters = gateway["filter_chains"][0]["filters"]
        self.assertEqual(sum(entry["filter"] == "policy" for entry in filters), 1)
        self.assertIn("policy", [entry["filter"] for entry in filters])
        token_filters = [entry for entry in filters if entry["filter"] == "token_count"]
        self.assertEqual(
            [(entry["provider"], entry["conditions"][0]["when"]["path"]) for entry in token_filters],
            [("openai", "/v1/chat/completions"), ("anthropic", "/v1/messages")],
            "provider-specific usage parsers must not both process every response",
        )
        self.assertEqual(
            {entry["name"] for entry in filters[-1]["clusters"]},
            {"chat", "messages"},
        )
        self.assertEqual(
            {entry["name"]: entry["trusted_private_endpoints"] for entry in filters[-1]["clusters"]},
            {"chat": ["provider-openai"], "messages": ["provider-anthropic"]},
        )
        policy_filter = next(entry for entry in filters if entry["filter"] == "policy")
        self.assertEqual(policy_filter["body_access"], "read_write")
        self.assertEqual(policy_filter["max_buffer_bytes"], 10_485_760)
        self.assertNotIn("insecure_options", gateway)
        self.assertEqual(gateway["body_limits"]["max_request_bytes"], 1_048_576)

    def test_renderer_requires_transport_and_preserves_verified_tls(self) -> None:
        operator = render_config.load_operator_config(ROOT / "config" / "operator.yaml")
        chat = operator["providers"]["chat"]
        chat.update(endpoint="api.openai.com:443", trusted_private_endpoints=[])
        chat.pop("allow_plaintext", None)
        with self.assertRaisesRegex(ValueError, "TLS"):
            render_config.validate_config(operator)
        root = "/etc/praxis/tls/provider-ca.pem"
        chat["tls"] = {"sni": "api.openai.com", "ca": {"ca_path": root}}
        render_config.validate_config(operator)
        cluster = render_config.build_gateway_config(operator)["filter_chains"][0]["filters"][-1]["clusters"][0]
        self.assertEqual(cluster["tls"], {"sni": "api.openai.com", "ca": {"ca_path": root}, "verify": True})
        for invalid in ({"verify": False}, {"typo": True}, {"ca": {"ca_path": "../ca.pem"}}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                chat["tls"] = {"sni": "api.openai.com", **invalid}
                render_config.validate_config(operator)

    def test_policy_config_denies_unmapped_models_and_uses_verified_subject(self) -> None:
        operator = render_config.load_operator_config(ROOT / "config" / "operator.yaml")
        policy = render_config.build_policy_config(operator)
        self.assertEqual(policy["global"]["authentication"], ["user-keys"])
        self.assertEqual(policy["global"]["rate_limits"], ["subject-token-budget"])
        self.assertEqual(policy["plugins"][0]["kind"], "identity/api-key")
        self.assertEqual(
            policy["plugins"][0]["config"]["provider"]["path"],
            "/run/praxis-auth/keys.yaml",
        )
        self.assertEqual(policy["plugins"][1]["kind"], "ratelimit/limitador")
        self.assertEqual(policy["plugins"][1]["config"]["bindings"], {"subject_id": "subject.id"})
        self.assertNotIn("body_access", policy)
        self.assertNotIn("max_buffer_bytes", policy)
        self.assertEqual(policy["routes"][-1]["llm"], "*")
        self.assertTrue(
            all("deny('model is not permitted'" in rule for rule in policy["routes"][-1]["authorization"]["pre_invocation"])
        )

    def test_feature_off_policy_keeps_identity_and_grants_without_limitador(self) -> None:
        operator = render_config.load_operator_config(ROOT / "config" / "operator.yaml")
        policy = render_config.build_policy_config(operator, token_accounting=False)
        gateway = render_config.build_gateway_config(operator, token_accounting=False)
        self.assertEqual([plugin["kind"] for plugin in policy["plugins"]], ["identity/api-key"])
        self.assertEqual(policy["global"], {"authentication": ["user-keys"]})
        self.assertNotIn("body_access", policy)
        self.assertNotIn("max_buffer_bytes", policy)
        policy_filter = next(
            entry for entry in gateway["filter_chains"][0]["filters"] if entry["filter"] == "policy"
        )
        self.assertNotIn("body_access", policy_filter)
        self.assertNotIn("max_buffer_bytes", policy_filter)
        self.assertEqual(len(policy["routes"]), len(operator["models"]) + 1)

    def test_renderer_rejects_apl_fragments_and_missing_budget_subjects(self) -> None:
        operator = render_config.load_operator_config(ROOT / "config" / "operator.yaml")
        injected = copy.deepcopy(operator)
        injected["providers"]["chat"]["path"] = "/v1/chat': allow() #"
        injected["models"]["chat-small"]["path"] = injected["providers"]["chat"]["path"]
        with self.assertRaisesRegex(ValueError, "simple absolute API path"):
            render_config.validate_config(injected)

        unknown = copy.deepcopy(operator)
        unknown["users"]["alice"]["models"].append("unconfigured-model")
        with self.assertRaisesRegex(ValueError, "unknown model"):
            render_config.validate_config(unknown)

        malformed_grant = copy.deepcopy(operator)
        malformed_grant["users"]["alice"]["models"].append(["not-a-string-alias"])
        with self.assertRaisesRegex(ValueError, "only model aliases"):
            render_config.validate_config(malformed_grant)

        malformed_endpoint = copy.deepcopy(operator)
        malformed_endpoint["providers"]["chat"]["endpoint"] = "provider-openai\n:18081"
        with self.assertRaisesRegex(ValueError, "valid port"):
            render_config.validate_config(malformed_endpoint)


class KeyLifecycleTests(unittest.TestCase):
    def test_issue_rotate_and_revoke_store_only_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = root / "auth" / "keys.yaml"
            key_file = root / "private" / "alice.token"
            first_id, _ = keys.issue_key(ROOT / "config" / "operator.yaml", store, key_file, "alice")
            first_secret = key_file.read_text(encoding="utf-8").strip()
            self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(store.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(first_secret, store.read_text(encoding="utf-8"))
            self.assertEqual(
                keys.read_records(store)[0]["hash"],
                "sha256:" + hashlib.sha256(first_secret.encode("ascii")).hexdigest(),
            )

            second_id, _ = keys.issue_key(
                ROOT / "config" / "operator.yaml", store, key_file, "alice", rotate=True
            )
            self.assertNotEqual(first_id, second_id)
            self.assertEqual([row["key_id"] for row in keys.read_records(store)], [second_id])
            self.assertEqual(keys.revoke_key(store, second_id), 0)
            self.assertEqual(keys.read_records(store), [])
            with self.assertRaisesRegex(ValueError, "at least 8"):
                keys.revoke_key(store, "")

    def test_concurrent_create_does_not_restore_a_revoked_record(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = root / "auth" / "keys.yaml"
            config = ROOT / "config" / "operator.yaml"
            old, _ = keys.issue_key(config, store, root / "tokens" / "alice", "alice")
            create_at_write = threading.Event()
            release_create = threading.Event()
            revoke_started = threading.Event()
            revoke_finished = threading.Event()
            original = keys.write_private_key

            def pause_create(path, key):
                create_at_write.set()
                if not release_create.wait(5):
                    raise TimeoutError("create was not released")
                original(path, key)

            def revoke():
                revoke_started.set()
                keys.revoke_key(store, old)
                revoke_finished.set()

            with patch.object(keys, "write_private_key", side_effect=pause_create):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    creator = pool.submit(keys.issue_key, config, store, root / "tokens" / "bob", "bob")
                    try:
                        self.assertTrue(create_at_write.wait(2))
                        revoker = pool.submit(revoke)
                        self.assertTrue(revoke_started.wait(2))
                        self.assertFalse(revoke_finished.wait(0.25), "revoke must wait for the writer")
                    finally:
                        release_create.set()
                    _, _ = creator.result(timeout=3)
                    revoker.result(timeout=3)
            self.assertEqual([record["user"] for record in keys.read_records(store)], ["bob"])


class FixtureReceiptTests(unittest.TestCase):
    def test_untrusted_request_id_never_becomes_receipt_id(self) -> None:
        marker = "pxg_fixture_receipt_canary_8d02"
        handler = provider.ProviderHandler.__new__(provider.ProviderHandler)
        handler.headers = {"X-Request-ID": marker}
        self.assertNotEqual(handler._safe_request_id(), marker)

    def test_partial_usage_fixtures_preserve_the_missing_side(self) -> None:
        handler = provider.ProviderHandler.__new__(provider.ProviderHandler)
        snapshot = {"input_tokens": 7, "output_tokens": 5}
        self.assertEqual(
            handler._usage(snapshot, "input_only_usage"),
            {"input_tokens": 7, "output_tokens": None, "total_tokens": None},
        )
        self.assertEqual(
            handler._usage(snapshot, "output_only_usage"),
            {"input_tokens": None, "output_tokens": 5, "total_tokens": None},
        )

    def test_anthropic_text_start_includes_empty_text_for_sdk_accumulator(self) -> None:
        handler = provider.ProviderHandler.__new__(provider.ProviderHandler)
        handler.wfile = io.BytesIO()
        handler.send_response = lambda *_args: None
        handler.send_header = lambda *_args: None
        handler.end_headers = lambda: None
        handler.close_connection = False
        release = threading.Event()
        snapshot = {
            "scenario": "healthy",
            "first_delay_ms": 0,
            "chunk_delay_ms": 0,
            "input_tokens": 7,
            "output_tokens": 5,
            "release": release,
        }
        handler._stream_response("anthropic", "fixture-id", "fixture-messages-small", snapshot)
        handler._write_http_chunk(b"")
        handler.wfile.seek(0)
        frames = []
        while length := int(handler.wfile.readline(), 16):
            frames.append(handler.wfile.read(length))
            self.assertEqual(handler.wfile.read(2), b"\r\n")
        self.assertEqual(handler.wfile.read(), b"\r\n")
        frame = next(frame for frame in frames if b"event: content_block_start" in frame)
        data = next(line.removeprefix(b"data: ") for line in frame.splitlines() if line.startswith(b"data: "))
        event = json.loads(data)
        self.assertEqual(event["content_block"]["type"], "text")
        self.assertEqual(event["content_block"]["text"], "")


if __name__ == "__main__":
    unittest.main()
