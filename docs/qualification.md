# Qualification and release gates

The December 29, 2026 synthetic run `20261229T052741Z-2141615-004d44` qualified the runtime inputs reproduced in this repository. It used Linux amd64 and Docker Compose. The gateway, fixture, and build files were carried forward from that run. The repository layout and source restoration instructions were assembled afterward.

| Area | Observed result |
| --- | --- |
| Feature-off gateway and SDKs | 16/16 gateway and 5/5 SDK cases. Built-in Policy identity and grants remained active. |
| Feature-on gateway and SDKs | 37/37 gateway and 7/7 SDK cases. Policy accounting exercised reported usage, clean-EOF fallback, and interrupted transport. |
| Provider TLS | 88 HTTPS receipt events, 73 OpenAI and 15 Anthropic. An untrusted CA and a wrong hostname each returned 502 with zero receipts in both profiles. |
| Streaming and key lifecycle | SDKs received content before the fixture released its terminal event. A live stream completed during key rotation. A revoked key was denied on the next probe and the replacement succeeded. |
| Restart and demo | Both restart checks passed. Eight demo cases passed with the qualified feature-on gateway and fixture images. |
| Weighted-quota compatibility | Four existing integration cases failed before the AI publisher opted into metadata response policy and passed afterward. Coverage includes native JSON, weighted JSON, SSE, and limiter reconciliation. This feature was built and tested separately from the standalone images. |

## Operator bundle follow-up

The v7 operator bundle reused the exact gateway and fixture image IDs listed below. It exercised updated packaging and additional qualification scripts. This repository currently reproduces the original lab and its runtime sources. The v7 installer, archive, and HTTP/2 harness live in the separate pilot artifact.

| Area | Observed result |
| --- | --- |
| Relocated install | The archive was extracted to a different directory on the same Linux host. Docker installed it using the bundled images and configuration. An isolated Podman store imported the images and matched their manifest config IDs. |
| Install and rollback | Both the current and prior image/config pairs passed all eight synthetic demo cases. |
| HTTP/2 cancellation | The client negotiated HTTP/2 over verified TLS and opened two streams on one connection. The OpenAI fixture observed its upstream socket close for the canceled stream, which produced no completed fixture usage and no gateway token metric increase. The sibling finished and added 7 input and 5 output tokens once. A follow-up request succeeded on the same client connection. The upstream hop used HTTPS. |
| Workspace checks | AI's documented test target and the four weighted-quota integration cases passed. Core compilation was interrupted when disk space ran low, before the Core suite reached its test assertions. |

A later rehearsal on a Docker store without the pinned Ubuntu base already present loaded the gateway and fixture images, then failed when the bundle verifier looked up the base by its registry digest. The bundle import still needs a clean-store replay with that lookup fixed.

The cancellation case establishes the transport behavior and token metrics for the tested path. A metric delta alone cannot establish a Policy budget debit or provider billing outcome. The full HTTPS matrix above remains tied to the original harness and those image IDs.

## Source and image identity

- AI source is `fd84164acebf01a133d11a42e1e69cfecbd5747b` plus tracked diff SHA-256 `ea09b2edf8edc9d42adcfbcbfacf0bc94904640594b826159d03cb962065415a`.
- AI's lockfile pins Core `344eef55c7f9b236d2fb003ad3c4cbf9f1436194`. The Core checkout used for qualification was clean.

| Local image | ID | Features |
| --- | --- | --- |
| Feature off | `sha256:545dfcab37f506fefa3bb0163b95955e5b928eeebd3e551cecf26f31eff8463f` | `standard` |
| Feature on | `sha256:fcad8f486ec627c9784c300f8d9be729a631692682c5f0e385ddc8e7c092034c` | `standard,policy-token-accounting` |
| Synthetic provider | `sha256:f547676f64feee333067958c43856856929a4cceea338cf305c4488d838878ff` | Native OpenAI and Anthropic fixture modes |

## Remaining gates

1. **Clean-VM install and rollback.** Take the bundle to an Ubuntu VM with a separate kernel. Run startup with missing keys, key recovery, stale-key expiry and recovery, service restart, host reboot, and rollback. Exercise both native SDKs after reboot and rollback. Same-host relocation and an earlier LXD system-container rehearsal provide narrower evidence.
2. **Production connectivity.** Qualify the client-facing TLS configuration, credential source and redaction, provider trust configuration, and native behavior with approved real provider accounts. The existing run uses synthetic credentials, payloads, and usage.
3. **Build and harness compatibility.** Complete Core's test target, rerun the full HTTPS matrix with the final v7 harness, and exercise the archive's optional source-rebuild path. Qualify additional platforms and packaging formats individually.
4. **Usage semantics.** Decide whether the pilot accepts postpaid, process-local accounting and unknown charges on interruption. Shared team allowances and financial controls each have their own acceptance decisions.
