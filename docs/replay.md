# Replay the synthetic qualification

Use Linux on amd64 with Bash, Git, Python 3.12 and venv, OpenSSL, Rust 1.96 or newer, the Praxis AI and Core native build prerequisites, and Docker Engine with the Compose plugin. Allow disk and memory for Rust builds. This recipe starts Docker workloads and fetches public build dependencies. The only model endpoints it uses are the local fixtures.

## Restore the upstream sources

Run the restore helper from the repository root. It creates new †src/ai† and †src/core† checkouts from public upstream revisions, applies text patches, and restores the original pilot commit metadata. It verifies the file tree and resulting commits before applying the final AI worktree patch.

§§§bash
bash repro/restore-sources.sh
git -C src/ai diff --binary HEAD | sha256sum
§§§

The AI diff digest should be †ea09b2edf8edc9d42adcfbcbfacf0bc94904640594b826159d03cb962065415a†. Core should be clean. The build derives the Core revision from AI's lockfile and requires it to match the checkout. It creates a run-local mirror of the exact Core commit, which supplies the unpublished dependency to an empty Cargo cache. The replay builds new local images and records their actual IDs.

## Run both profiles over verified upstream HTTPS

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
make test render

docker pull --platform linux/amd64 \
  ubuntu@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
export AI_ROOT="$PWD/src/ai"
export CORE_ROOT="$PWD/src/core"
POC_VERIFY_UPSTREAM_TLS=1 bash scripts/run-qualification.sh
```

The harness generates fixture certificates and local credentials, runs both builds and the SDK cases, and removes its own Compose workload. It prints the results directory under `evidence/runs/`. For failures, start with `qualification-summary.json` when present, then `run.log`, the first failing case in the acceptance JSON, and redacted container logs. The build outputs and sanitized evidence remain available for a demo.

## Demo

After a successful qualification, the demo launcher selects the latest eligible local run by default. Pass the run ID to `scripts/demo.sh start` to choose a specific run. The launcher checks the running images against that run's recorded IDs.

```bash
bash scripts/demo.sh start
bash scripts/demo.sh status
bash scripts/demo.sh walkthrough
bash scripts/demo.sh stop
```

The walkthrough exercises both provider routes, denial before dispatch, progressive streaming, subject accounting, and key rotation. Keep generated credentials, provider secrets, and raw captures out of the repository. The demo stop command verifies ownership before deleting resources and writes a cleanup record.
