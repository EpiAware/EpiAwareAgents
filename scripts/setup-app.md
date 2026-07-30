# Creating the `epiaware-agent` GitHub App

DESIGN §3.1, §3.2, §3.3. This is a one-time, by-hand setup done in the GitHub
web UI by an EpiAware org owner. The App is the fleet's **only** identity — no
PAT, no bot account runs anything (a dormant `epiaware-agent` *user* account
exists solely to stop handle-squatting; it is never used to act, §3.1).

> **No secret ever enters this repo.** You generate the App private key at the
> end and place it at `/etc/epiaware-agent/app-key.pem` (`root:root 0400`) on the
> desktop. The repo's `.gitignore` blocks `*.pem` / `app-key*` as belt-and-braces.

---

## 1. Register the App (org-owned)

GitHub → the **EpiAware org** → Settings → Developer settings → **GitHub Apps** →
**New GitHub App**.

- **Name:** `epiaware-agent` (this is the `[bot]` mention/attribution name).
- **Homepage URL:** `https://github.com/EpiAware/EpiAwareAgents`.
- **Webhook:** **DISABLE IT.** Uncheck "Active". The desktop *polls* (REST
  `since` + ETags, §5.4); there is no inbound network surface, by design (§3.1).
  Leave the webhook URL and secret blank.
- **Where can this App be installed?** "Only on this account" (the org).

## 2. Permissions (least privilege — DESIGN §3.1)

Set exactly these. The broker downscopes *further* per job/repo at mint time
(§3.2); this is the ceiling.

**Repository permissions**

| Permission | Access |
|---|---|
| Contents | Read and write |
| Pull requests | Read and write |
| Issues | Read and write |
| Checks | Read-only |
| Actions | Read-only |
| Metadata | Read-only (mandatory) |

**Organization permissions**

| Permission | Access |
|---|---|
| Members | Read-only |

**Leave everything else "No access".** In particular, DO NOT grant:

- **Workflows** (write) — with it absent, GitHub blocks at the API level any
  commit touching `.github/workflows/**`, a free hard guarantee (§3.1).
- Administration, Secrets, Environments, Pages — none are needed and each widens
  blast radius.

No "User permissions" are needed.

## 3. Subscribe to events / scopes

- **Subscribe to events:** none (webhook is disabled).
- Do not request any OAuth user-to-server scopes.

Create the App.

## 4. Note the App id; do NOT create the key yet

On the App's page, record the numeric **App ID**. Put it in
`/etc/epiaware-agent/host.env` as `EA_APP_ID=<id>` (the App id is not a secret;
it only identifies the App — the private key authenticates it).

## 5. Install the App on the fleet repos (select repositories)

App page → **Install App** → the EpiAware org → **Only select repositories**.
Select exactly the repos in `policy/repos.yaml` (the two lists must match — a
repo not in both is not touched):

- `EpiAware/CensoredDistributions.jl`
- `EpiAware/CensoredDistributions.jl`
- `EpiAware/ScoringRules.jl`
- `EpiAware/ComposedDistributions.jl`
- `EpiAware/EpiAwareAgents`
- `EpiAware/EpiAwareAgentReports` (the **private** reports repo — report-publish
  token only, §3.2)

Do **not** choose "All repositories." Adding a repo later is a deliberate
two-step change: install the App on it **and** add it to `policy/repos.yaml`.

## 6. Server-side branch protection (DESIGN §3.4)

Independently of the App, set an **org ruleset** on every fleet repo's default
branch (this is what makes "the agent never merges" true even if a prompt
injection succeeds):

- Require a pull request before merging; **1 approval**; **require code-owner
  review**.
- Block force-pushes and branch deletion **for everyone, including Apps**.
- **Bypass list empty.**
- Restrict the App's pushes to the `epiaware-agent/**` branch namespace.

The App cannot approve its own PR, so it structurally cannot merge (§3.4).

## 7. Generate and place the private key (last step)

App page → **Private keys** → **Generate a private key**. GitHub downloads a
`.pem` **once**. On the desktop:

```sh
# Move (do not copy) the downloaded key into the root-owned key dir.
sudo install -o root -g root -m 0400 ~/Downloads/epiaware-agent.*.private-key.pem \
     /etc/epiaware-agent/app-key.pem
# Verify, then shred the download.
sudo ls -l /etc/epiaware-agent/app-key.pem        # -r-------- root root
shred -u ~/Downloads/epiaware-agent.*.private-key.pem
```

Only the broker (`bin-host/ea-token`), running as root under the single sudo
grant, ever reads this file (§3.3.2). The agent user cannot.

## 8. Anti-squat dormant account (§3.1)

Register a `epiaware-agent` **user** account with a strong password + 2FA stored
in Sam's personal password manager — **never on the desktop, no PATs issued**.
It only reserves the handle; authorization keys off comment-author numeric IDs
(§5.4), so a squatter could never trigger a job anyway.

## 9. Smoke test

```sh
# On the desktop, as the epiagent user, after scripts/install.sh + deploy.sh:
scripts/doctor.sh --check token       # broker dry-run mint (no network)
# A real single-repo mint (consumes nothing, 1-hour token to stdout):
sudo /opt/epiaware-agent/EpiAwareAgents/bin-host/ea-token \
     --repo EpiAware/EpiAwareAgents --job-kind triage --job-id setup-smoke | head -c 12
echo   # you should see the first chars of a 'ghs_...' token
```

Rotation of this key is monthly and calendared — see `scripts/handover.md`
(§ "Rotating the App key").
