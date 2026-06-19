# Hermes Offloader + `/handoff` — Full Setup Guide

> **Who this is for:** This document is written to be read by **Claude Code** (or a
> capable engineer) and turned into a working deployment. It describes a two-part
> system: a Mac-side **`/handoff` skill** (the dispatcher) and a VPS-side **Hermes
> daemon** (the orchestrator that actually runs the work). Set up both and you can
> offload long/parallel coding jobs from your laptop to your own server.
>
> **You (the new operator) supply:** your own VPS, your own SSH keys, your own
> GitHub account, and your own DeepSeek API key. Nothing in here contains the
> original author's secrets, IPs, or hostnames — every such value is a placeholder
> you replace.

---

## 0. TL;DR for the agent setting this up

You are configuring a job-offload pipeline. Do it in this order:

1. **Provision a Linux VPS** (Ubuntu 24.04 LTS recommended) and get key-based SSH working.
2. **Build/obtain the Hermes server code** and install it to `/opt/hermes` (see §4 — if you don't have the source, §9 describes the contract precisely enough to reimplement it).
3. **Create the data root** `/srv/hermes/{staging,inbox,queue,work,outbox}` and a `.env` with the operator's `DEEPSEEK_API_KEY`.
4. **Install the systemd unit** `hermes.service` with the exact `ReadWritePaths` and worker config in §5/§6 — these encode hard-won fixes; getting them wrong causes silent failures.
5. **Install the `/handoff` skill** on the Mac and point its three env vars at the new server (§7).
6. **Verify** end-to-end with `ping` then a real (repo-backed) job (§8).

**Read §10 (Gotchas) before you finish — every item there cost the original author a failed job or a debugging session.** Several of them are silent (job exits `0` but did nothing).

---

## 1. What this system does (architecture)

```
┌─────────────────────────┐         scp + atomic mv          ┌──────────────────────────────────┐
│  Your Mac                │  ───────────────────────────▶   │  Your VPS ("the server")          │
│                          │      (ssh transport)             │                                   │
│  Claude Code             │                                  │  hermes.service (systemd daemon)  │
│   + /handoff skill       │  ◀───────────────────────────   │   ├─ watches /srv/hermes/inbox    │
│   (the DISPATCHER)       │      status / logs / patch       │   ├─ clones the target git repo   │
│                          │                                  │   ├─ runs a WORKER per task       │
│  - slices the chat into  │                                  │   │    (opencode → DeepSeek)      │
│    a task DAG            │                                  │   ├─ a "brain" routes tasks &     │
│  - writes BRIEF.md       │                                  │   │    writes REPORT.md           │
│  - ships a job bundle    │                                  │   └─ returns result as a git diff │
│  - DOES NOT do the work  │                                  │        in /srv/hermes/outbox      │
└─────────────────────────┘                                  └──────────────────────────────────┘
```

- The **dispatcher** runs on your Mac inside Claude Code. It distills the current
  conversation into a self-contained job (a task list + a context brief) and ships
  it over SSH. It never does the actual coding.
- The **Hermes daemon** on the VPS picks the job up, clones the repo, and runs a
  **worker** for each task. The worker is the `opencode` CLI driving **DeepSeek**
  models (see §3 for *why not Claude*). A lightweight **brain** (also DeepSeek)
  routes each task to a cheap/smart tier and writes a human-readable `REPORT.md`.
- Results come back as a **git diff** against the job's base branch. You pull it
  with `handoff patch <id>` and optionally apply it to your working tree.

### Job lifecycle (directory stages)

A job is a directory named `<job_id>` that moves through five stages by **atomic
rename** (`mv`), which is what makes the pipeline crash-safe:

```
staging/  →  inbox/  →  queue/  →  work/  →  outbox/
   ▲           ▲                     ▲          ▲
   │           │                     │          └─ done: status.json + changes.patch + REPORT.md
   │           │                     └─ running: logs/*.log, progress.json
   │           └─ daemon has accepted it
   └─ dispatcher scp's here first, then mv→inbox (so the daemon never sees a half-uploaded bundle)
```

---

## 2. Prerequisites

**On the VPS:**
- Ubuntu 24.04 LTS (the reference build; any modern systemd Linux works). Reference
  box was 4-core / 13 GiB RAM / ~96 GB disk — modest is fine.
- `python3` (3.11+), `git`, `gh` (GitHub CLI), and the `opencode` CLI.
- A non-root **service user** (the guide uses `hermes`; the original used a personal
  username — pick anything, just be consistent). It needs `sudo` only for setup.

**On the Mac:**
- Claude Code installed.
- `python3`, `git`, `ssh`/`scp`, and `gh` (for the auto-create-repo path).
- An SSH key whose public half is in the VPS user's `~/.ssh/authorized_keys`.

**Accounts/keys you must obtain:**
- A **DeepSeek API key** (`https://platform.deepseek.com`) — this is what the worker
  and brain consume. Cheap (~$0.44/$0.87 per M tokens for v4-pro), ~50× cheaper than
  the Claude API.
- A **GitHub account** logged in via `gh auth login` **on the VPS** (HTTPS, OAuth) so
  the worker can clone/create repos.

---

## 3. ⚠️ Critical design decision: the worker uses DeepSeek, NOT `claude -p`

The original system was first built to run `claude -p` (headless Claude Code) as the
worker, drawing on a Claude subscription. **This changed and you should not revive it.**

**Why:** As of **2026-06-15**, programmatic/headless Claude usage — `claude -p`, the
Claude Agent SDK, piped stdin, `--output-format`, GitHub Actions, any app
authenticating through a subscription — **stopped drawing from subscription limits**
and now bills at **standard API rates** from a small separate monthly credit (no
rollover). The split is keyed on *programmatic invocation as a category*, not the
`-p` flag specifically — you cannot escape it by switching to the SDK. Only genuine
interactive terminal/IDE use is unbilled. (A real-world report: a user incurred
$1,800+ in two days via `claude -p`.)

**Consequence for this build:** the worker runs **`opencode run <prompt>`** against
**`deepseek/deepseek-v4-pro`**, and the brain uses **`deepseek-v4-pro`** too. This is
the supported configuration. Do not set the worker `cli` back to `"claude"` unless
you have explicitly accepted API billing and wired in an Anthropic API key.

> Model note: the current DeepSeek models are `deepseek-v4-flash` (cheap/fast) and
> `deepseek-v4-pro` (stronger reasoning/code). Legacy names `deepseek-chat` /
> `deepseek-reasoner` retire 2026-07-24 — never use them. `flash` is the cheap tier,
> `pro` the smart tier; the brain picks per task (see §6).

---

## 4. Install the Hermes server code

The server is a Python package. **The original source of truth lives on the
author's Mac** (`~/Documents/Hermes_Offloader/hermes_build/` for the daemon and
`hermes_dash/` for the optional web dashboard). If the author shared that source
with you, install it; if not, §9 specifies the contract tightly enough for you (or
your agent) to reimplement the daemon.

### Layout on the VPS
```
/opt/hermes/                 # root-owned: the daemon code + config.toml
/opt/hermes/config.toml      # worker/brain configuration (see §6)
/srv/hermes/                 # service-user-owned: the data root (job dirs)
/srv/hermes/.env             # 0600 secrets file (DEEPSEEK_API_KEY, etc.)
/opt/hermes-dash/            # OPTIONAL: read-only web dashboard (see §11)
```

### Steps (run as a sudo-capable user)
```bash
# 1. service user (skip if you reuse an existing user; pick your own name)
sudo adduser --disabled-password --gecos "" hermes
sudo usermod -aG sudo hermes        # only needed during setup; can remove later

# 2. code dir
sudo mkdir -p /opt/hermes
# ... copy the hermes_build/ contents here, OR reimplement per §9 ...
sudo chown -R root:root /opt/hermes

# 3. data root, owned by the service user
sudo mkdir -p /srv/hermes/{staging,inbox,queue,work,outbox}
sudo chown -R hermes:hermes /srv/hermes

# 4. secrets file (service user, locked down)
sudo -u hermes tee /srv/hermes/.env >/dev/null <<'EOF'
DEEPSEEK_API_KEY=sk-your-deepseek-key-here
EOF
sudo chmod 600 /srv/hermes/.env
```

> **DO NOT** put `GITHUB_TOKEN` or `GH_TOKEN` in `/srv/hermes/.env`. See §10, gotcha
> #3 — an ambient GitHub token shadows the `gh` OAuth login and causes 403s on repos.
> The `.env` should hold **only** `DEEPSEEK_API_KEY` (and optionally a notification
> topic, §12).

---

## 5. The systemd unit (`hermes.service`)

Create `/etc/systemd/system/hermes.service`. **The `ReadWritePaths` list is not
boilerplate — every path is there because omitting it broke a real job.**

```ini
[Unit]
Description=Hermes Offloader daemon
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
User=hermes
WorkingDirectory=/opt/hermes
EnvironmentFile=-/srv/hermes/.env
ExecStart=/usr/bin/python3 -m hermes.daemon   # adjust to the real entrypoint
Restart=on-failure
RestartSec=3

# --- Hardening + the REQUIRED writable carve-outs ---
ProtectHome=read-only
# Without these four, things fail SILENTLY or after a delay:
#  ~/.claude   → Claude OAuth token refresh can't write → breaks mid-job IF you ever use claude
#  ~/.config   → gh / tool config writes
#  ~/.cache    → tool caches
#  ~/.local    → opencode writes ~/.local/share/opencode; missing = cheap tasks die in ~2s
#                with a FileSystem.open error
ReadWritePaths=/srv/hermes /home/hermes/.claude /home/hermes/.config /home/hermes/.cache /home/hermes/.local

[Install]
WantedBy=multi-user.target
```

Then:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now hermes
systemctl status hermes
```

> **Config is read once at daemon start.** Any change to `config.toml` (worker tier,
> models, brain on/off) is dormant until `sudo systemctl restart hermes`.

---

## 6. `config.toml` (worker + brain)

`/opt/hermes/config.toml` — the supported configuration:

```toml
[worker]
kind = "cli"          # "stub" = jobs complete instantly as no-ops (pipeline test only)
enabled = true        # false = stub behavior even if kind="cli"
cli = "opencode"      # "opencode" (DeepSeek) — NOT "claude" (see §3, billing)
opencode_model = "deepseek/deepseek-v4-pro"

[brain]
enabled = true
model = "deepseek-v4-pro"
```

- `worker.kind="stub"` / `enabled=false` makes every job a no-op that "succeeds"
  instantly — useful to test the transport/pipeline before real keys are in place,
  but **no actual work happens**. Flip to `kind="cli"`, `enabled=true` for real runs.
- The worker dispatches on `cli`: `opencode` → `opencode run <prompt>`. (The original
  also supported `claude` → `claude -p`, intentionally disabled per §3.)
- The **brain** does two things with DeepSeek: (a) writes `REPORT.md` into each
  finished bundle and enriches the completion notification with a summary; and
  (b) **routes** each task — an explicit `"tier": "cheap"|"smart"` in `tasks.json` is
  honored without an LLM call; otherwise the brain classifies; fail-safe is `smart`.
  Cheap tier = `opencode -m deepseek/deepseek-v4-flash`; smart tier = the configured
  `opencode_model` (v4-pro).

> **opencode caveat:** watch for opencode issue #24097 — v4-pro may not be recognized
> as a "thinking" model, throwing `reasoning_content` errors if interleaved reasoning
> is on. If hard tasks error out, that's the likely cause; disable interleaved
> reasoning for that model.

---

## 7. Install the `/handoff` skill on the Mac

The skill is two files. Copy them to `~/.claude/skills/handoff/`:

- **`SKILL.md`** — the *judgment* layer: how to slice a conversation into a task DAG
  and write a strong `BRIEF.md`. (Read by Claude when `/handoff` is invoked.)
- **`dispatch.py`** — the *mechanics* layer: job id, timestamps, writes `job.json`,
  validates the bundle locally, scp→staging→mv→inbox transport, and the
  `status`/`list`/`logs`/`patch`/`ping`/`wait` queries.

> If the author shared the skill folder, just drop it in. If not, §9 gives the bundle
> contract and §13 the CLI surface — enough to recreate `dispatch.py`. `SKILL.md` is
> prose guidance you can adapt freely.

### Point the skill at YOUR server (the only required customization)

`dispatch.py` has **no hardcoded hostnames** — it reads three env vars with defaults
that you must override. Put these in your shell profile (`~/.zshrc`) on the Mac:

```bash
export HERMES_SSH=your-vps-alias      # an entry in ~/.ssh/config, or user@ip
export HERMES_DATA=/srv/hermes        # match the data root you created (§4)
export HERMES_USER=hermes             # match the service user you created (§4)
```

And add the SSH alias to `~/.ssh/config` so `ssh your-vps-alias` just works:
```
Host your-vps-alias
    HostName <your.vps.ip>
    User root                 # transport scps then chowns to the service user
    IdentityFile ~/.ssh/id_ed25519
```

> The dispatcher scps the bundle in as `root` (into `staging/`), then `chown`s it to
> the service user and atomic-`mv`s it to `inbox/`. If you prefer not to SSH as root,
> the bundle's transport step can run as the service user directly — adjust
> `dispatch.py`'s `ssh`/`scp` host and drop the `chown`.

---

## 8. Verify the setup

```bash
# 1. Reachability + server state. Reports: SSH ok, hermes active, worker kind/enabled,
#    and which credential names exist in /srv/hermes/.env.
python3 ~/.claude/skills/handoff/dispatch.py ping

# Expect something like:
#   SSH_OK
#   active
#   kind = cli
#   enabled = true
#   DEEPSEEK_API_KEY

# 2. From inside Claude Code, run a small REAL job. In a chat, say:
#   /handoff create a Python function add(a,b) with a pytest, in a new repo
# Claude will: pick/auto-create a repo, write tasks.json + BRIEF.md, dispatch,
# and print JOB_ID=<id>.

# 3. Watch it (live tree + ETA while running; full result when done):
python3 ~/.claude/skills/handoff/dispatch.py status <id>

# 4. Pull the result diff and apply it locally:
python3 ~/.claude/skills/handoff/dispatch.py patch <id> --apply
```

If `ping` shows `kind = stub` or `enabled = false`, jobs will "succeed" instantly as
no-ops — flip the config (§6) and `sudo systemctl restart hermes`.

---

## 9. The Job Contract (v1) — implement against this

If you must reimplement the daemon or the dispatcher, this is the wire contract. Both
sides validate it; keep them in sync.

A **job bundle** is a directory `<job_id>/` containing:

- **`job.json`** — owned by `dispatch.py`, never hand-written. Shape:
  ```json
  { "id": "<job_id matches dir name>", "created_at": "<ISO8601>", "repo": { ... } }
  ```
- **`tasks.json`** — authored by the model. Shape:
  ```json
  { "tasks": [
    { "id": "setup", "title": "Add config module",
      "prompt": "Create config.py that ...", "depends_on": [] },
    { "id": "tests", "title": "Add tests",
      "prompt": "Write pytest cases covering ...", "depends_on": ["setup"],
      "tier": "cheap" }
  ] }
  ```
  Rules the validator enforces: top-level object with a non-empty `tasks` list; each
  task has a unique string `id`, a `title`, a `prompt`; `depends_on` is a list of
  existing task-id strings (used for ordering/parallelism). Optional `tier` ∈
  `cheap|smart`.
- **`BRIEF.md`** *(optional but strongly recommended)* — the shared context every
  worker reads. The worker sees **only the brief + its own task prompt**, never your
  chat. A good brief includes: **Goal** (success in 1–2 sentences), **Context**
  (decisions/constraints/file names distilled from the conversation), **Repo/branch**
  (where to put changes), **Definition of done** (concrete/checkable), and a
  **Cost note** telling workers to delegate mechanical subtasks to the cheap tier.

**Daemon outputs** (written into `outbox/<id>/`):
- **`status.json`** — lands only when the job finishes. Has `overall_status` ∈
  `succeeded|partial|failed`, a `repo` object (incl. `has_patch`), and per-task
  `duration_sec` (the dispatcher uses these for ETAs on future jobs).
- **`changes.patch`** — the git diff of the work (when a repo backed the job).
- **`REPORT.md`** — the brain's human-readable summary.
- **`logs/<task>.log`** and **`logs/job.log`** — per-task and overall logs.
- **`progress.json`** *(written into `work/<id>/` while running)* — atomic per-task
  status (`queued`/`running`/committed outcome) at each task boundary; best-effort,
  must never break a run. The dispatcher prefers this for live status and falls back
  to deriving progress from `logs/*.log` mtimes.

---

## 10. ⚠️ Gotchas — read every one (each cost a real failure)

1. **`--repo none` (scratch) jobs lose ALL output.** Results are returned only as a
   git diff against a base repo. A scratch job's worker commits into a `.git` *inside
   the ephemeral work dir*, which is reaped on completion — unrecoverable (no
   stash/reflog survives). The original author lost a fully-successful build (126
   tests passing) this way. **Always back a real job with a repo.** The dispatcher
   **auto-creates a seeded GitHub repo by default** when `--repo` is omitted — let
   it. Only use `--no-create`/`--repo none` for genuinely disposable test runs.

2. **The worker must skip permission prompts or it silently no-ops.** If you ever run
   the `claude` worker, headless `claude -p` **must** get `--dangerously-skip-permissions`
   — without it the worker can't write files **but still exits `0`** (false success).
   The opencode worker has the analogous requirement of running non-interactively.
   Treat "exited 0 but produced an empty diff" as this class of bug.

3. **Never let an ambient `GITHUB_TOKEN`/`GH_TOKEN` exist for the daemon.** `gh`'s git
   credential helper **honors an ambient token over its stored OAuth login**. The
   original daemon had a scope-limited PAT as `GITHUB_TOKEN` in `.env`; its clones
   used the PAT (403) while interactive shells used OAuth (worked) — a maddening
   split. **Fix:** keep `.env` to `DEEPSEEK_API_KEY` only, and authenticate GitHub via
   `gh auth login` (HTTPS, full `repo` scope) **as the service user** on the VPS.
   Hardening: have the worker strip `GH_TOKEN`/`GITHUB_TOKEN` from the git subprocess
   env so an ambient token can never shadow gh.

4. **`ReadWritePaths` must include `~/.local`** (opencode writes
   `~/.local/share/opencode`). Missing it = cheap/DeepSeek tasks die in ~2s with a
   `FileSystem.open` error. Also include `~/.claude ~/.config ~/.cache` (§5).

5. **Config is read once at startup.** Editing `config.toml` does nothing until
   `sudo systemctl restart hermes`. (Restart only between jobs — a restart kills an
   in-flight run.)

6. **Don't use legacy DeepSeek model names.** `deepseek-chat` / `deepseek-reasoner`
   retire 2026-07-24. Use `deepseek-v4-flash` / `deepseek-v4-pro`.

7. **Private-repo clones need the service user's `gh` login** (HTTPS OAuth). If a
   private clone fails, that wiring is the cause.

8. **opencode + v4-pro reasoning** (issue #24097): if hard tasks error with
   `reasoning_content` problems, v4-pro isn't being treated as a thinking model;
   disable interleaved reasoning for it.

---

## 11. (Optional) Read-only web dashboard

The original ships a tiny stdlib-only web dashboard for watching the queue from a
browser. It's optional — `handoff status`/`list` already cover monitoring.

- Code: `/opt/hermes-dash/server.py` (stdlib only, no deps), run under its own
  systemd unit `hermes-dash.service` as the service user, binding `0.0.0.0:<port>`.
- Reads `/srv/hermes/{inbox,queue,work,outbox}` read-only. Routes: `/` (auto-refresh
  HTML, jobs grouped Active vs Finished, click to expand tasks + BRIEF + log tails),
  `/api/jobs`, `/api/jobs/<id>`, `/healthz` (unauthenticated liveness).
- **Security:** it's a public port gated only by HTTP Basic Auth (credential injected
  via a systemd drop-in `auth.conf`, `DASH_AUTH=user:pass`, root-readable 0600). For a
  shared/hostile network, prefer a **localhost bind + SSH tunnel** or an IP allowlist
  instead of opening the port. If a port looks blocked, check the **cloud provider
  security group** first (the reference box ran `ufw` inactive).

---

## 12. (Optional) Completion notifications

The daemon can POST to a push service (the original used **ntfy.sh**) on every job
completion, with the brain's summary in the body — handy for a phone alert when a job
lands. Add a topic to `/srv/hermes/.env` (e.g. `HERMES_NTFY_TOPIC=<your-random-topic>`)
and install the matching ntfy app subscribed to that topic. In-session, the
dispatcher's `wait <id>` (run as a background task) re-invokes Claude when the job
finishes.

---

## 13. `dispatch.py` CLI surface (what the skill calls)

All invocations: `python3 ~/.claude/skills/handoff/dispatch.py <subcommand> ...`

| Subcommand | What it does |
|---|---|
| `dispatch --tasks <f> [--brief <f>] [--repo <url\|none>] [--branch-base <b>] [--repo-name <n>] [--private] [--no-create]` | Validate the bundle, ship it, print `JOB_ID=<id>`. Omitting `--repo` auto-creates a seeded GitHub repo (the safe default). |
| `status [<id>]` | Finished job → full result. Running job → live ✓/⟳/·/✗/– task tree + %-complete + ETA + running task's log tail. No id → newest finished job. |
| `list` | All jobs across every stage (inbox/queue/work/outbox). |
| `logs <id> [task]` | Print `logs/<task>.log` (or `logs/job.log`). |
| `patch <id> [--apply]` | scp `changes.patch` back; `--apply` does `git apply --3way` to the working tree. |
| `ping` | SSH reachability, `hermes` active state, worker `kind`/`enabled`, and which credential names exist in `.env`. |
| `wait <id> [--timeout N] [--interval N]` | Block until the job reaches `outbox`, then print status (exit 0 on success). Good as a background task. |

Env overrides (the only per-operator customization): `HERMES_SSH`, `HERMES_DATA`,
`HERMES_USER` (§7). Git author identity for the auto-create commit can be set via
`GIT_AUTHOR_NAME`/`GIT_AUTHOR_EMAIL` (defaults to `handoff`).

---

## 14. Security checklist (do not skip on a public VPS)

- [ ] Key-based SSH only: `PasswordAuthentication no`, `KbdInteractiveAuthentication no`,
      `PermitRootLogin prohibit-password` in `/etc/ssh/sshd_config.d/`.
- [ ] `/srv/hermes/.env` is `0600` and owned by the service user; contains **only**
      `DEEPSEEK_API_KEY` (+ optional notify topic). No GitHub token here (§10 #3).
- [ ] Service runs as a **non-root** user with `ProtectHome=read-only` and the minimal
      `ReadWritePaths` (§5).
- [ ] If you enable the dashboard, lock it down (SSH tunnel / IP allowlist), not just
      Basic Auth (§11).
- [ ] Rotate any root password and keep it offline for console recovery only.

---

### Appendix: how the original was deployed (for reference)

Reference deployment: Ubuntu 24.04 VPS; service user with sudo; daemon at `/opt/hermes`
(source-of-truth kept on the operator's Mac under `~/Documents/Hermes_Offloader/`);
data root `/srv/hermes`; `Type=notify` systemd unit loading `EnvironmentFile=-/srv/hermes/.env`;
GitHub via `gh auth login` (HTTPS OAuth) as the service user; worker `opencode` →
`deepseek/deepseek-v4-pro`; brain `deepseek-v4-pro`; optional ntfy notifications and a
stdlib dashboard on a dedicated port. Every value above that identifies a specific
host, user, key, IP, or topic has been replaced with a placeholder in this guide —
substitute your own.
