## Changes

- Bring the previously local native OpenSRE and HolmesGPT runner onto current `main`, including its scoped observation relays, native alert intake, lane Lease and candidate verification. Commit `22c6c244721dd74b05d6e1cfd9c3629c06173acb` contains the diagnostic change on top of that runner.
- On a failed native CLI launch, drain stderr in parallel, redact it before slicing the final 4 KiB and store it only in the owner-only run journal. An over-limit capture records a reason without retaining a partial stream. Keep stderr out of user-facing output and snapshots.
- Record a structured budget-denial reason in the private journal. The existing budget limits, client status and receipts are unchanged.

## Verification

- With the pinned HolmesGPT image, unchanged runtime settings and synthetic inputs and upstreams, reproduce exit status 1 after three generated responses by hitting the per-run token reservation limit on the fourth. With the fourth input count just below that threshold, the native tool flow completes an RCA. The original run lacks enough diagnostic evidence to assign that cause or grade the run as a product failure.
- Local regression tests cover stderr redaction, credential stripping, the UTF-8 byte limit, an oversized stderr stream and the private gateway rejection event. Docker tests exercise the pinned native images. No production lane or cloud model was used for this investigation.
