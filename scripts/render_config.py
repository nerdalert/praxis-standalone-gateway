#!/usr/bin/env python3
"""Render the operator config into Praxis gateway and Policy configs."""

from __future__ import annotations

import argparse
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OPERATOR_CONFIG = ROOT / "config" / "operator.yaml"
DEFAULT_OUTPUT_DIR = ROOT / "config" / "generated"
SUBJECT_RE = re.compile(r"^[A-Za-z0-9._@+-]+$")
MODEL_RE = SUBJECT_RE
PROVIDER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
PATH_RE = re.compile(r"^/(?:[A-Za-z0-9._~-]+/)*[A-Za-z0-9._~-]+$")
HEADER_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
NAMESPACE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def valid_address(value: str) -> bool:
    match = re.fullmatch(r"^([^:\s]+):([0-9]{1,5})$", value)
    return bool(match and 1 <= int(match[2]) <= 65_535)


def validate_provider_tls(name: str, provider: dict[str, Any], host: str) -> None:
    """Require verified TLS unless the operator explicitly trusts a plaintext fixture."""
    plaintext = provider.get("allow_plaintext", False)
    if not isinstance(plaintext, bool):
        raise ValueError(f"provider {name!r} allow_plaintext must be a boolean")
    if "tls" not in provider:
        if not plaintext or host.lower() not in {
            entry.lower() for entry in provider.get("trusted_private_endpoints", [])
        }:
            raise ValueError(f"provider {name!r} requires TLS; plaintext needs an explicitly trusted private endpoint")
        return
    tls = provider["tls"]
    if plaintext or not isinstance(tls, dict) or set(tls) - {"sni", "ca", "verify"}:
        raise ValueError(f"provider {name!r} has invalid or conflicting TLS settings")
    sni = tls.get("sni")
    if (
        not isinstance(sni, str)
        or len(sni) > 253
        or not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in sni.split("."))
        or re.fullmatch(r"[0-9.]+", sni)
        or tls.get("verify", True) is not True
    ):
        raise ValueError(f"provider {name!r} TLS requires a DNS SNI name and certificate verification")
    if "ca" in tls:
        ca = tls["ca"]
        path = ca.get("ca_path") if isinstance(ca, dict) else None
        if (
            not isinstance(ca, dict)
            or set(ca) != {"ca_path"}
            or not isinstance(path, str)
            or not Path(path).is_absolute()
            or ".." in Path(path).parts
        ):
            raise ValueError(f"provider {name!r} TLS CA requires an absolute ca_path without traversal")


def load_operator_config(path: Path = DEFAULT_OPERATOR_CONFIG) -> dict[str, Any]:
    with path.open(encoding="utf-8") as source:
        config = yaml.safe_load(source)
    if not isinstance(config, dict):
        raise ValueError("operator configuration must be a mapping")
    validate_config(config)
    return config


def validate_config(config: dict[str, Any]) -> None:
    required = {"gateway", "providers", "models", "users", "metering"}
    missing = sorted(required - config.keys())
    extra = sorted(config.keys() - required)
    if missing or extra:
        raise ValueError(f"operator config keys: missing={missing}, unsupported={extra}")

    gateway = config["gateway"]
    metering = config["metering"]
    if not isinstance(gateway, dict) or not isinstance(metering, dict):
        raise ValueError("gateway and metering must be mappings")
    for key in ("listen", "metrics"):
        if not isinstance(gateway.get(key), str) or not gateway[key]:
            raise ValueError(f"gateway.{key} must be a non-empty address")
    if not valid_address(gateway["listen"]):
        raise ValueError("gateway.listen must be host:port")
    if not valid_address(gateway["metrics"]):
        raise ValueError("gateway.metrics must be host:port")

    providers = config["providers"]
    models = config["models"]
    users = config["users"]
    if not all(isinstance(value, dict) for value in (providers, models, users)):
        raise ValueError("providers, models and users must be mappings")
    if not providers or not models or not users:
        raise ValueError("providers, models and users must not be empty")

    for name, provider in providers.items():
        if not isinstance(name, str) or not PROVIDER_RE.fullmatch(name) or not isinstance(provider, dict):
            raise ValueError(f"provider {name!r} must use a valid provider name and mapping")
        endpoint = provider.get("endpoint")
        if not isinstance(endpoint, str):
            raise ValueError(f"provider {name!r} needs a host:port endpoint")
        if not valid_address(endpoint):
            raise ValueError(f"provider {name!r} endpoint must be a host and valid port")
        parsed_endpoint = urlsplit(f"//{endpoint}")
        if (
            parsed_endpoint.hostname is None
            or parsed_endpoint.port is None
            or parsed_endpoint.path
            or parsed_endpoint.username
            or parsed_endpoint.password
            or parsed_endpoint.query
            or parsed_endpoint.fragment
        ):
            raise ValueError(f"provider {name!r} endpoint must be host:port without a URL path")
        for key in ("path", "credential_env", "credential_header", "credential_prefix"):
            if key not in provider or not isinstance(provider[key], str):
                raise ValueError(f"provider {name!r} is missing {key!r}")
        if not PATH_RE.fullmatch(provider["path"]) or any(
            segment in {".", ".."} for segment in provider["path"].split("/")
        ):
            raise ValueError(f"provider {name!r} path must be a simple absolute API path")
        if not ENV_RE.fullmatch(provider["credential_env"]):
            raise ValueError(f"provider {name!r} credential_env must be an environment variable name")
        if not HEADER_RE.fullmatch(provider["credential_header"]):
            raise ValueError(f"provider {name!r} credential_header must be an HTTP field name")
        prefix = provider["credential_prefix"]
        if len(prefix) > 32 or any(ord(char) < 0x20 or ord(char) > 0x7e for char in prefix):
            raise ValueError(f"provider {name!r} credential_prefix must be short printable ASCII")
        trusted_hosts = provider.get("trusted_private_endpoints", [])
        if not isinstance(trusted_hosts, list) or not all(isinstance(host, str) and host for host in trusted_hosts):
            raise ValueError(f"provider {name!r} trusted_private_endpoints must be a list of host names")
        if any(host.lower() != parsed_endpoint.hostname.lower() for host in trusted_hosts):
            raise ValueError(f"provider {name!r} may trust only its configured endpoint hostname")
        validate_provider_tls(name, provider, parsed_endpoint.hostname)

    for alias, model in models.items():
        if not isinstance(alias, str) or not MODEL_RE.fullmatch(alias):
            raise ValueError(f"model alias {alias!r} has unsupported characters")
        if not isinstance(model, dict) or model.get("provider") not in providers:
            raise ValueError(f"model {alias!r} names an unknown provider")
        if model.get("path") != providers[model["provider"]]["path"]:
            raise ValueError(f"model {alias!r} path must match its provider API path")
        if not isinstance(model.get("upstream_model"), str) or not model["upstream_model"]:
            raise ValueError(f"model {alias!r} needs upstream_model")

    for subject, user in users.items():
        if not isinstance(subject, str) or not SUBJECT_RE.fullmatch(subject):
            raise ValueError(f"subject {subject!r} has unsupported characters")
        if not isinstance(user, dict) or not isinstance(user.get("models"), list):
            raise ValueError(f"user {subject!r} must list permitted models")
        if any(not isinstance(alias, str) for alias in user["models"]):
            raise ValueError(f"subject {subject!r} model grants must contain only model aliases")
        if not set(user["models"]).issubset(models):
            raise ValueError(f"user {subject!r} grants an unknown model")
        if (
            not isinstance(user.get("token_budget"), int)
            or isinstance(user.get("token_budget"), bool)
            or user["token_budget"] < 1
        ):
            raise ValueError(f"user {subject!r} token_budget must be a positive integer")

    for key in ("namespace", "window_seconds", "missing_usage_charge"):
        if key not in metering:
            raise ValueError(f"metering is missing {key!r}")
    if not isinstance(metering["namespace"], str) or not NAMESPACE_RE.fullmatch(metering["namespace"]):
        raise ValueError("metering.namespace must contain only letters, digits, dot, underscore, colon or dash")
    if any(
        not isinstance(metering[key], int)
        or isinstance(metering[key], bool)
        or metering[key] < 1
        or metering[key] > 4_294_967_295
        for key in ("window_seconds", "missing_usage_charge")
    ):
        raise ValueError("metering window_seconds and missing_usage_charge must be positive")


def build_gateway_config(config: dict[str, Any], token_accounting: bool = True) -> dict[str, Any]:
    models = [
        {
            "model": alias,
            "upstream": model["provider"],
            "target_model": model["upstream_model"],
            "paths": [model["path"]],
        }
        for alias, model in config["models"].items()
    ]
    clusters = [
        {
            "name": name,
            "endpoints": [provider["endpoint"]],
            "trusted_private_endpoints": provider.get("trusted_private_endpoints", []),
            **({"tls": {**provider["tls"], "verify": True}} if "tls" in provider else {}),
        }
        for name, provider in config["providers"].items()
    ]
    credential_clusters = [
        {
            "name": name,
            "header": provider["credential_header"],
            "header_prefix": provider["credential_prefix"],
            "env_var": provider["credential_env"],
        }
        for name, provider in config["providers"].items()
    ]
    policy_filter: dict[str, Any] = {
        "filter": "policy",
        "config_path": "/etc/praxis/policy.yaml",
        "llm": {"require_model": True, "require_route": True},
    }
    if token_accounting:
        # These options belong to the Praxis Policy filter, not the policy
        # document loaded through config_path. Read-write access lets its
        # output hook settle token usage while the pinned Core keeps SSE
        # progressive.
        policy_filter["body_access"] = "read_write"
        policy_filter["max_buffer_bytes"] = 10_485_760

    return {
        "body_limits": {"max_request_bytes": 1_048_576, "max_response_bytes": 10_485_760},
        "admin": {"metrics_address": config["gateway"]["metrics"]},
        "listeners": [
            {
                "name": "native-ai",
                "address": config["gateway"]["listen"],
                "filter_chains": ["native-ai"],
            }
        ],
        "filter_chains": [
            {
                "name": "native-ai",
                "filters": [
                    {"filter": "request_id"},
                    {
                        "filter": "headers",
                        "request_remove": [
                            "X-Model",
                            "X-User",
                            "X-Tier",
                            "X-Organization",
                            "X-Budget-Tier",
                            "x-api-key",
                        ],
                    },
                    policy_filter,
                    {"filter": "model_to_provider", "models": models},
                    {
                        "filter": "token_count",
                        "provider": "openai",
                        "conditions": [{"when": {"methods": ["POST"], "path": "/v1/chat/completions"}}],
                    },
                    {
                        "filter": "token_count",
                        "provider": "anthropic",
                        "conditions": [{"when": {"methods": ["POST"], "path": "/v1/messages"}}],
                    },
                    {"filter": "headers", "request_remove": ["Authorization"]},
                    {"filter": "credential_injection", "clusters": credential_clusters},
                    {"filter": "load_balancer", "clusters": clusters},
                ],
            }
        ],
    }


def build_policy_config(config: dict[str, Any], token_accounting: bool = True) -> dict[str, Any]:
    users = config["users"]
    plugin_limits = [
        {
            "max": user["token_budget"],
            "seconds": config["metering"]["window_seconds"],
            "conditions": [f"subject_id == '{subject}'"],
            "variables": ["subject_id"],
        }
        for subject, user in users.items()
    ]
    denied_response = {
        "status": 403,
        "headers": {"Content-Type": "application/json"},
        "body": (
            '{"type":"error","error":{"type":"permission_error",'
            '"message":"The requested model is not available on this API. '
            'Choose a permitted model, or ask your administrator to grant access to it.",'
            '"param":"model","code":"model_not_allowed"}}'
        ),
    }
    routes: list[dict[str, Any]] = []
    for alias, model in config["models"].items():
        allowed = [subject for subject, user in users.items() if alias in user["models"]]
        rules = [
            f"http.path != '{model['path']}': deny('model is not permitted on this endpoint', 'model_not_allowed')"
        ]
        if allowed:
            predicate = " & ".join(f"subject.id != '{subject}'" for subject in allowed)
            rules.append(f"{predicate}: deny('model is not permitted', 'model_not_allowed')")
        else:
            rules.append("deny('model is not permitted', 'model_not_allowed')")
        routes.append(
            {
                "llm": alias,
                "authorization": {"pre_invocation": rules},
                "response": denied_response,
            }
        )
    routes.append(
        {
            "llm": "*",
            "authorization": {
                "pre_invocation": ["deny('model is not permitted', 'model_not_allowed')"]
            },
            "response": denied_response,
        }
    )
    plugins = [
        {
                "name": "user-keys",
                "kind": "identity/api-key",
                "hooks": ["identity.resolve"],
                "on_error": "fail",
                "config": {
                    "credential": {"kind": "header", "name": "Authorization"},
                    "prefix": "Bearer ",
                    "provider": {
                        "kind": "file",
                        "path": "/run/praxis-auth/keys.yaml",
                        "refresh_secs": 2,
                        "max_staleness_secs": 30,
                    },
                    "record_map": {"subject": {"id": "user"}},
                },
        }
    ]
    if token_accounting:
        plugins.append(
            {
                "name": "subject-token-budget",
                "kind": "ratelimit/limitador",
                "hooks": ["ratelimit.llm_input", "ratelimit.llm_output"],
                "capabilities": ["read_subject"],
                "on_error": "fail",
                "config": {
                    "namespace": config["metering"]["namespace"],
                    "unit": "tokens",
                    "missing_usage_charge": config["metering"]["missing_usage_charge"],
                    "bindings": {"subject_id": "subject.id"},
                    "limits": plugin_limits,
                },
            }
        )
    global_config: dict[str, Any] = {"authentication": ["user-keys"]}
    if token_accounting:
        global_config["rate_limits"] = ["subject-token-budget"]
    policy = {
        "plugins": plugins,
        "global": global_config,
        "routes": routes,
    }
    return policy


def atomic_yaml(path: Path, value: dict[str, Any], mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = yaml.safe_dump(value, sort_keys=False, allow_unicode=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def render(
    operator_path: Path, output_dir: Path, token_accounting: bool = True
) -> tuple[Path, Path]:
    config = load_operator_config(operator_path)
    gateway_path = output_dir / "gateway.yaml"
    policy_path = output_dir / "policy.yaml"
    atomic_yaml(gateway_path, build_gateway_config(config, token_accounting=token_accounting))
    atomic_yaml(policy_path, build_policy_config(config, token_accounting=token_accounting))
    return gateway_path, policy_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operator-config", type=Path, default=DEFAULT_OPERATOR_CONFIG)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument(
        "--without-token-accounting",
        action="store_true",
        help="render a feature-off Policy config with auth and model grants only",
    )
    args = parser.parse_args()
    try:
        config = load_operator_config(args.operator_config)
        gateway_path = args.output_dir / "gateway.yaml"
        policy_path = args.output_dir / "policy.yaml"
        atomic_yaml(gateway_path, build_gateway_config(config, token_accounting=not args.without_token_accounting))
        atomic_yaml(policy_path, build_policy_config(config, token_accounting=not args.without_token_accounting))
    except (OSError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))
    print(f"rendered {gateway_path}")
    print(f"rendered {policy_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
