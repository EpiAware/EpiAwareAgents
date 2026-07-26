# `deploy/egress/` — per-job-kind proxy allowlists (v3)

Read by `containers/proxy-addon.py` inside the `containers/Dockerfile.proxy`
image (DESIGN §4.4, §9 v3). One file per job-kind that actually spawns a
container and is expected to need a *distinct* allowlist:
`triage design mentions unstick implement deps retro report`.

`bin/ea-spawn` also validates `--job-kind` for `escalate` and `sync`, which
have no dedicated file here: `sync` never spawns a container at all (DESIGN
§5.2, no LLM — `00-sync` runs entirely on the host), and `escalate`'s two
containers (diagnosis + re-dispatch, `jobs/60-escalate/run.sh`) need a mix of
`retro`-like reader access and `implement`-like actor/registry access that
the union already covers (see "known scoping limitation" below) — a
dedicated `escalate.txt` can be added later with no addon changes if per-kind
enforcement is ever wired through.

## Format

```
# comment
<host> <path-prefix>
```

- One rule per line; `<path-prefix>` of `/` allows every path on that host.
- Blank lines and `#`-prefixed lines are ignored.
- Only safe, public, well-known hostnames belong here — no host-specific
  values, no secrets (CLAUDE.md hard rule 6 / DESIGN §4.2).

## What is NOT configurable here

`containers/proxy-addon.py` hard-codes the forbidden user-content host list
(`*.github.io`, `raw.githubusercontent.com`, `gist.githubusercontent.com`,
`objects.githubusercontent.com`, DESIGN §4.4 / redteam M3) and refuses them
**unconditionally**, before consulting any file in this directory. Adding one
of those hosts to a file here has no effect — that is deliberate defence in
depth against a compromised or careless allowlist edit.

## Known scoping limitation (read before relying on per-kind isolation)

`ea-spawn` reads a single `EA_NETWORK` value from its caller's environment
(DESIGN container contract, §4.3) — every job-kind's containers share the
**same** `epiaware-egress` Docker network and therefore the same proxy
instance. The proxy currently has no tamper-proof way to learn which
job-kind issued a given connection without either (a) a per-job-kind
network/credential that `ea-spawn` or `harness/bin/run-job` would need to set
(both out of this builder's subtree — see the task that produced this
directory), or (b) trusting a self-reported header from inside the very
container the threat model assumes is compromised (DESIGN §4.1 — "assume
every injection succeeds"), which is not a control.

So today `containers/proxy-addon.py` enforces the **union** of every file in
this directory (plus the unconditional forbidden-host block) for all traffic,
regardless of which job-kind actually opened the connection. The per-kind
split still has real value: it is the source of truth for least-privilege
intent, it is what `doctor.sh`/reviewers audit, and the addon already reads
an optional `X-EA-Job-Kind` header to scope down to a single file's rules the
day a trusted, harness-set (not container-set) identifier is wired through —
without needing another edit to the addon. Until then, treat the per-kind
split as documentation-grade least-privilege, and the forbidden-host block
(not the per-kind split) as the load-bearing v3 control.
