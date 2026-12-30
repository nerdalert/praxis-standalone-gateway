#!/usr/bin/env bash
# Generate disposable local test CAs and server certificates for qualification.
set -Eeuo pipefail
umask 077

private_dir=${1:?specify a private run directory}
operator_config=${2:-}
mkdir -p "$private_dir"/{gateway-ca,openai,anthropic}

for ca in trusted untrusted; do
  openssl req -x509 -nodes -newkey ec -pkeyopt ec_paramgen_curve:P-256 -days 2     -subj "/CN=Praxis fixture $ca CA" -addext "basicConstraints=critical,CA:TRUE"     -keyout "$private_dir/$ca.key" -out "$private_dir/gateway-ca/$ca.pem" 2>/dev/null
done
serial=0
for provider in openai anthropic; do
  serial=$((serial + 1))
  host="provider-$provider"
  dir="$private_dir/$provider"
  openssl req -new -nodes -newkey ec -pkeyopt ec_paramgen_curve:P-256     -subj "/CN=$host" -keyout "$dir/server.key" -out "$private_dir/$provider.csr" 2>/dev/null
  printf 'subjectAltName=DNS:%s\nextendedKeyUsage=serverAuth\n' "$host" > "$private_dir/$provider.ext"
  openssl x509 -req -days 2 -in "$private_dir/$provider.csr" -set_serial "$serial"     -CA "$private_dir/gateway-ca/trusted.pem" -CAkey "$private_dir/trusted.key"     -extfile "$private_dir/$provider.ext" -out "$dir/server.pem" 2>/dev/null
done

[[ -n "$operator_config" ]] || exit 0
python3 - "$operator_config" "$private_dir/operator.yaml" <<'PY'
import copy
import sys
from pathlib import Path

import yaml

config = yaml.safe_load(Path(sys.argv[1]).read_text())
for name, host in [("chat", "provider-openai"), ("messages", "provider-anthropic")]:
    provider = config["providers"][name]
    provider.pop("allow_plaintext", None)
    provider["endpoint"] = f"{host}:18443"
    provider["tls"] = {"sni": host, "ca": {"ca_path": "/etc/praxis/tls/trusted.pem"}}

for alias, tls_override in [
    ("tls-untrusted", {"ca": {"ca_path": "/etc/praxis/tls/untrusted.pem"}}),
    ("tls-wrong-name", {"sni": "wrong-provider.example"}),
]:
    provider = copy.deepcopy(config["providers"]["chat"])
    provider["tls"].update(tls_override)
    config["providers"][alias] = provider
    config["models"][alias] = {**config["models"]["chat-small"], "provider": alias}
config["users"]["tls_probe"] = {"models": ["tls-untrusted", "tls-wrong-name"], "token_budget": 100}
Path(sys.argv[2]).write_text(yaml.safe_dump(config, sort_keys=False))
PY
