# Handover & rotation — bringing a second maintainer online

DESIGN §12 (Q9) / PAIN-POINTS P20, P5, §3.3.7. The fleet is single-human by
construction today; this is the documented path off that. It also covers the
**monthly App-key rotation**, which follows the same issue-new / revoke-old
shape — a key is never *transferred*, only re-issued.

Guiding rule: **no long-lived secret ever leaves the machine that holds it.**
Handover works by giving the second maintainer their *own* credentials, not
copies of Sam's.

---

## What blocks a second maintainer (and the answer to each)

| Blocker | Why it blocks | Handover mechanism |
|---|---|---|
| Repo protection tied to a person | CODEOWNERS could name `@Seabbs` only | CODEOWNERS + `maintainers:` block: add a name in a **one-line PR** |
| State on a personal desktop | second maintainer can't reach `/srv` | host bootstrap is reproducible (`install.sh` + `deploy.sh`); state is EPHEMERAL and reconstructible |
| Personal Max subscription | cannot be shared | the **co-owned metered Console workspace** is the shareable auth (§7.4) |
| The App private key | must not be copied around | **issue a new key, revoke the old** (below) |
| Audit visibility | second maintainer needs the record | grant read on the private `agent-audit` tree (§4.9) |

---

## 1. Add the maintainer to governance (one PR)

1. Add their handle to `CODEOWNERS` (or a team) for `EpiAware/EpiAwareAgents`.
2. Add a `maintainers:` entry in `policy/repos.yaml` recording which elevated,
   human-only labels they may set (`ea:large-change-ok`, `ea:unstick`,
   `design:deep`).
3. Add their **numeric user id** to `policy/authorized-users.yaml`. Authorization
   keys off numeric IDs, never handles (DESIGN §5.4) — a handle in the
   maintainers block is documentation; the id in `authorized-users.yaml` is what
   grants command authority.

This is a normal human-reviewed PR. The App cannot merge it (§3.4).

## 2. Share the metered auth (the only shareable credential)

Co-own the dedicated Console workspace `epiaware-agents` (the £40/month metered
fallback, §7.4) from day one:

- In the Anthropic Console, add the second maintainer as an **owner** of the
  `epiaware-agents` workspace.
- The metered API key lives ONLY on a host, set as `EA_ANTHROPIC_API_KEY` in
  `/etc/epiaware-agent/host.env` (never committed, never on argv — §7.4). If the
  second maintainer runs their own host, they mint their own workspace key; they
  do not receive Sam's.

The subscription (Max) credential is **not** shareable and is not shared: each
host authenticates with its **own** dedicated `claude setup-token` OAuth
credential (DESIGN §3.3.9), never an interactive login's token.

## 3. Grant audit visibility

Grant the second maintainer read access to the private audit record (the
`audit/` tree in `EpiAware/EpiAwareAgentReports`, or the separate
`EpiAware/agent-audit` repo — §2.3/§12 Q6). This is the after-the-fact evidence
trail (token mints, mutations, guard/mediator refusals, §4.9).

## 4. Reproduce the host (if they run their own desktop)

Everything host-side is reproducible from this repo — nothing needs to be copied
from Sam's box:

```sh
sudo scripts/install.sh                 # epiagent user, /opt + /etc + /srv, sudoers
sudo git clone https://github.com/EpiAware/EpiAwareAgents \
     /opt/epiaware-agent/EpiAwareAgents
sudo scripts/deploy.sh <signed-tag>     # pin to a signed tag, root-owned
# then: scripts/setup-app.md (their own App install/key), edit host.env,
#       place their own Anthropic credential, build the pinned image,
#       deploy/README.md for units + jittered timers, scripts/doctor.sh --notify
```

State (`/srv/epiaware-agent`) is EPHEMERAL: mirrors re-clone, GitHub holds the
durable job state (labels, markers, branches, reports repo). A fresh host
rebuilds itself.

---

## Rotating the App private key (monthly, calendared — §3.3.7)

Auth/key expiry is the likeliest cause of a silent multi-day stall, so rotation
is calendared with a push reminder and uses **issue-new / revoke-old** so there
is never a moment with no working key and never a key in transit.

1. **Issue a new key.** GitHub App page → Private keys → **Generate a private
   key**. GitHub keeps *both* keys valid until you delete the old one — either
   signs a valid JWT, so there is zero downtime.
2. **Install the new key** on the host (same procedure as
   `scripts/setup-app.md` §7):

   ```sh
   sudo install -o root -g root -m 0400 ~/Downloads/epiaware-agent.*.private-key.pem \
        /etc/epiaware-agent/app-key.pem
   shred -u ~/Downloads/epiaware-agent.*.private-key.pem
   ```

3. **Verify** the new key mints before retiring the old one:

   ```sh
   scripts/doctor.sh --check token          # broker dry-run
   sudo /opt/epiaware-agent/EpiAwareAgents/bin-host/ea-token \
        --repo EpiAware/EpiAwareAgents --job-kind triage --job-id rotate-check | head -c 12
   ```

4. **Revoke the old key.** Only now, back on the App page → Private keys →
   **delete the previous key**. Old JWTs stop verifying immediately; the host is
   already on the new key.

Because keys are re-issued rather than transferred, the same procedure works for
handover: a second maintainer running their own host generates their **own** key
in step 1 and never receives Sam's.

### Related monthly auth touch (P5)

The subscription OAuth credential also needs periodic re-login (the refresh
token eventually requires an interactive `claude setup-token` refresh). This is
calendared alongside key rotation. A missed re-login stalls the fleet, but the
dead-man's-switch Action + daily email make it visible within a day (§6.4), and
"auth failed" is a top-severity out-of-band push (§3.3.7).

---

## Retirement of the old Seabbs-bot access (§3.4, Q10)

After 4 clean weeks of the App running the fleet, remove `Seabbs-bot`'s org
write access (it never had a code path in the fleet — §3.3.3). The audit
tripwire that alerts on any `Seabbs-bot`-authored activity during agent windows
(§3.3.8) stays on regardless.
