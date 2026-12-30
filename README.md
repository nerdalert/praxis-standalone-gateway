# Praxis Standalone Gateway

Run an authenticated AI gateway on one Linux host. Applications use the OpenAI Chat Completions or Anthropic Messages SDK with a gateway-issued key and a configured model alias. The operator controls which aliases each caller can use, where requests go, and which provider credentials are attached. Praxis handles requests and streams native responses back to the application. The host runs the gateway on CPU. Inference runs at the configured provider.

This pilot distribution uses [Praxis AI](https://github.com/praxis-proxy/ai), [Praxis Core](https://github.com/praxis-proxy/praxis), and [Praxis Policy](https://github.com/praxis-proxy/policy). The repository includes a configuration renderer, a Compose lab, deterministic providers, and a qualification harness. A follow-up operator bundle passed same-host install and rollback with synthetic providers. Clean-VM recovery is still open. See the [replay guide](docs/replay.md) and [qualification and release gates](docs/qualification.md).

## What you deploy

| Environment | Deployment |
| --- | --- |
| Single-host pilot | One Praxis AI OCI container on Linux. Mount rendered configuration and the Policy key directory, supply provider credentials at runtime, and connect to configured endpoints over HTTPS. |
| Synthetic lab in this repo | Docker Compose runs the gateway plus two local provider fixtures. It builds the images from source and binds the lab ports to loopback. |
| Externally reachable install | The same gateway topology with a client-facing TLS ingress and an operator-managed secret source. The ingress and production operating procedures still need qualification. |

This repository distributes source, configuration, and replay tools. The Compose lab builds local images. A hosted image can be distributed separately through a container registry.

## Deployment architecture

```mermaid
flowchart LR
    App["Application<br/>OpenAI or Anthropic SDK"]
    Edge["TLS ingress<br/>For an externally reachable install"]
    Operator["Operator<br/>Endpoints, aliases, and grants"]
    Keys["Local key tool<br/>Create, revoke, rotate"]
    Prom["Local metrics consumer"]

    subgraph Host["One Linux host"]
        Render["Configuration renderer"]
        Config["Rendered gateway and Policy YAML"]
        KeyFile["Read-only auth directory<br/>Key verifiers and subject mapping"]
        Secrets["Operator-supplied provider credentials"]
        GW["One Praxis AI gateway process<br/>Core transport, built-in Policy, AI filters"]
        Metrics["Private metrics listener"]
        Render --> Config --> GW
        KeyFile --> GW
        Secrets --> GW
        GW --> Metrics
    end

    OpenAI["OpenAI-compatible endpoint"]
    Anthropic["Anthropic-compatible endpoint"]
    Operator --> Render
    Keys --> KeyFile
    App -->|Inference over HTTPS| Edge
    Edge -->|Trusted connection| GW
    App -.->|Loopback HTTP in the lab| GW
    GW -->|Verified HTTPS, native Chat| OpenAI
    GW -->|Verified HTTPS, native Messages| Anthropic
    Prom -->|Scrape| Metrics
```

The solid client arrows show the intended exposed deployment. The lab binds its client listener and metrics to loopback and uses HTTP on the client hop. Its HTTPS qualification covers the separate gateway-to-provider hop. In the lab, both providers are deterministic test services. An exposed install still needs a qualified client-facing TLS boundary, listener access controls, and a production credential delivery procedure.

| Component | Responsibility |
| --- | --- |
| This repository | Operator schema, validation and rendering, pilot packaging, local key management, and repeatable qualification. |
| Praxis AI | Alias mapping, upstream model rewrite, selected-provider credential injection, and provider-specific usage extraction. |
| Praxis Core | HTTP listener, shared filter lifecycle, upstream transport and TLS, and integration with the built-in Policy filter. |
| Praxis Policy | Client identity resolution, subject and model grants, and optional token admission and reporting through the local Limitador plugin. |
| Providers | Model execution, native protocol responses, and provider usage fields. |

The renderer runs ahead of the gateway. Each request stays inside one gateway process until provider dispatch. The single-host profile runs without a database, Kubernetes API, or separate policy service. Grid remains a separate option for a future multi-site deployment with a demonstrated need for discovery or placement.

## Client request flow

```mermaid
flowchart TD
    In["POST native request<br/>Gateway bearer key and public model alias"]
    Boundary["Apply request limits<br/>Strip caller identity and routing headers"]
    Auth["Policy resolves key to trusted subject"]
    Grant["Policy checks subject, alias, and API path"]
    Budget{"Local accounting enabled?"}
    Admit["Check subject's remaining token allowance"]
    Route["Resolve configured provider<br/>Rewrite alias to provider model"]
    Secret["Remove gateway authorization<br/>Inject selected provider credential"]
    Up["Dispatch to configured upstream"]
    Out["Return native JSON or progressive SSE"]
    Unauth["401<br/>Zero provider attempts"]
    Deny["403<br/>Zero provider attempts"]
    Exhausted["429<br/>Zero provider attempts"]

    In --> Boundary --> Auth
    Auth -->|Missing or invalid key| Unauth
    Auth -->|Authenticated| Grant
    Grant -->|Denied| Deny
    Grant -->|Allowed| Budget
    Budget -->|No| Route
    Budget -->|Yes| Admit
    Admit -->|Exhausted| Exhausted
    Admit -->|Available| Route
    Route --> Secret --> Up --> Out
```

The SDK sends a gateway-issued bearer credential in `Authorization`. For Anthropic, the tested bearer option is `auth_token`. A raw `x-api-key` alone does not authenticate to the lab gateway. The Anthropic upstream uses its own `x-api-key`, injected after route selection. The OpenAI upstream receives its own bearer credential. The caller's Policy key is removed before either dispatch.

| Client API | Example public alias | Example provider model | Upstream path |
| --- | --- | --- | --- |
| OpenAI Chat Completions | `chat-small` | `fixture-chat-small` | `POST /v1/chat/completions` |
| Anthropic Messages | `messages-small` | `fixture-messages-small` | `POST /v1/messages` |

Policy authorizes the public alias and native API path before the rewrite. A model name in the client JSON cannot select an arbitrary host. The lab checks oversized requests and chunked input against the request-body limit. It uses explicit client-supplied output limits and checks what reaches the fixture. Gateway-enforced per-model output ceilings are a separate qualification item.

The current client contract covers these two native APIs. OpenAI Responses, cross-provider translation, tool execution, and agent or multimodal workflows each require their own qualification. The pilot uses one configured destination per alias and exercises single dispatch. Retry and failover need an explicit contract for partial or ambiguous provider work, especially once bytes have reached the client.

## Streaming and token accounting

```mermaid
flowchart LR
    Provider["Provider returns JSON or native SSE"]
    Observe["AI observes protocol-specific usage"]
    Client["SDK receives native response"]
    EOF{"Clean HTTP completion?"}
    Usage{"Complete representable usage?"}
    Report["Report provider token counts"]
    Fallback["Report configured missing-usage charge"]
    Unknown["Charge remains unknown<br/>No completed usage report"]
    Limit["Policy Limitador<br/>Debit process-local subject counter"]
    Next["Later admission reads the counter"]

    Provider --> Observe
    Observe -->|SSE content flows as it arrives| Client
    Observe -->|Accounting enabled| EOF
    EOF -->|Transport interrupted| Unknown
    EOF -->|Clean EOF| Usage
    Usage -->|Yes| Report
    Usage -->|Missing, zero, partial, or overflow| Fallback
    Report --> Limit
    Fallback --> Limit
    Limit --> Next
```

The accounting diagram covers admitted, successful responses. SSE content can reach the client before the provider emits its terminal usage event. The configured lab charge is 10 tokens when a response reaches clean HTTP EOF with missing, zero, partial, or unrepresentable usage. The provider's terminal event and clean HTTP EOF are separate observations. An interrupted response has no completed report and remains an unknown charge.

The gateway checks the current allowance before dispatch and charges after completion. It does not reserve future output. Two concurrent calls can both pass the check while in flight, and a process restart resets the counter. Multiple keys for one subject share its allowance within the gateway. Strict reservations, a durable ledger, and financial limits each require a separate design and acceptance decision.

The optional upstream `ai/token-quota` plugin explicitly opts into metadata-only response policy and returns weighted units to consumers. Its native JSON, SSE, and limiter reconciliation were verified in a separate feature-enabled integration build. The standalone accounting image uses raw-token Policy accounting and omits that plugin.

## Configuration and key lifecycle

```mermaid
flowchart LR
    Yaml["Operator YAML<br/>Endpoints, aliases, subjects, grants"]
    Render["Validate and render"]
    Files["Gateway and Policy configuration"]
    Gateway["Active gateway process"]
    KeyCLI["Key tool<br/>Serialize mutations"]
    Dir["Host auth directory<br/>Atomically replace key store"]
    Refresh["Policy refreshes key snapshot"]
    Check["Probe both APIs<br/>Check receipts and metrics"]
    Previous["Known-good image and configuration"]

    Yaml --> Render --> Files --> Gateway
    KeyCLI --> Dir --> Refresh --> Gateway
    Gateway --> Check
    Previous -->|Rollback with current keys| Gateway
```

- Keep gateway configuration, client key verifiers, and provider credentials separate. The renderer takes provider credential references. The Compose lab supplies fixture keys at runtime. An exposed install needs a secret source, access permissions, and a provider-key rotation procedure.
- Mount the auth directory read-only in the runtime. The key tool serializes changes and atomically replaces the store on the host. A directory mount lets the reader see the replacement. The lab Policy polls every two seconds and permits the last-good value for up to 30 seconds of staleness.
- Verify new admissions after a key change. In the lab, an already-admitted stream completed through key rotation. Subsequent requests with the revoked key were denied, and the replacement key worked.
- Keep image and configuration paired for rollback. Use the current auth directory and provider credentials with the restored pair. The earlier system-container rehearsal exercised this pattern on a shared host kernel. Separate-kernel startup, service management, and rollback still need qualification.
- Keep metrics private. Synthetic receipts record request correlation, path, model, output cap, transport, usage, and whether the provider credential matched. They omit prompt bodies and credential values. Production deployment still needs a review of log fields, retention, and telemetry access.

## Deployment profiles

| Profile | What runs | Status |
| --- | --- | --- |
| Single-host routing | One gateway, file-backed Policy API keys, alias grants, native protocols, and configured providers | Synthetic HTTPS and SDK paths qualified. This is the first install profile. |
| Single-host accounting | Same gateway with opt-in Policy Limitador and the AI usage handoff | Synthetic JSON and SSE qualified. Process-local, postpaid state. |
| Shared team tokens | Candidate shared storage and verified organization, team, and subject identities | RFC option. Requires cross-replica identity isolation, last-unit contention, store outage, and state migration tests. |
| Financial controls | Candidate external authority for reservation, settlement, and outstanding exposure | Separate RFC decision. Requires durable state and explicit rules for ambiguous work and provider cost. |

The planning RFC proposed JWTs. The implemented pilot uses built-in Policy with file-backed opaque bearer keys and retains the RFC's requirements for verified identity, model grants, and individual revocation. Linux with Docker Compose is the qualified lab environment. Podman Quadlet, native systemd packaging, other platform builds, and production resource sizing remain release work.

## Repository guide

Follow the [replay guide](docs/replay.md) to restore the pinned upstream inputs, build both profiles, and run the SDK qualification and demo using local fixtures. The [qualification notes](docs/qualification.md) record results and what each run establishes.

| Path | Contents |
| --- | --- |
| [`config/`](config/) | Operator configuration for the synthetic providers. |
| [`scripts/`](scripts/) | Renderer, key tool, build provenance check, qualification, and demo. |
| [`fixtures/`](fixtures/) | Deterministic provider and receipt recorder. |
| [`tests/`](tests/) | Configuration, key lifecycle, runtime image identity, and provenance checks. |
| [`repro/`](repro/) | Text patches and commit metadata for the pinned AI and Core source replay. |
| [`docs/`](docs/) | Replay instructions and qualification scope. |
