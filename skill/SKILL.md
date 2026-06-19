---
name: handoff
description: Offload the current work to the Hermes orchestrator on the talos server. Slices the conversation into a task list, writes a context brief, and ships a job bundle that Hermes executes by running Claude Code workers (which delegate cheap subtasks to opencode/DeepSeek). Use when the user says "/handoff", "hand this off", "offload this", "send this to the server", "run this on talos", or wants long/parallel work done off their machine. Subcommands: status, list, logs, patch, ping.
---

# /handoff — dispatch work to the Hermes server

> Note: "talos" throughout this file is just the original author's server
> hostname / ssh-alias — it is not special. Point the skill at your own server
> with the HERMES_SSH / HERMES_DATA / HERMES_USER env vars (see the setup
> README). Also: the sections below still describe the original `claude -p`
> worker; the **supported** worker is now opencode/DeepSeek — see §3 of the
> README for why (June 15 2026 billing change).

You are the **dispatcher**. You run on the user's Mac, distill the current
conversation into a clean job, and hand it to the Hermes daemon on the server,
which runs worker instances to execute it. You do NOT do the work here.

All mechanics (job id, timestamps, `job.json`, transport, polling) live in
`dispatch.py` next to this file. You author the *content* (the task list and the
brief) and call the script. Always invoke it by absolute path:

```
python3 ~/.claude/skills/handoff/dispatch.py <subcommand> ...
```

## Routing

Look at the argument the user passed to `/handoff`:

- `status [<id>]`, `list`, `logs <id> [task]`, `patch <id> [--apply]`, `ping`
  → just run that subcommand and show the output. No thinking required.
  - `status` is **progress-aware**: for a finished job it prints the full result;
    for a job still in `work/` it renders a live task-by-task tree (✓ done /
    ⟳ running / · queued / ✗ failed / – skipped), a derived %-complete and ETA
    (from prior jobs' per-task durations), and the running task's log tail. It
    prefers the daemon's authoritative `progress.json` when present and falls
    back to deriving progress from the per-task log files otherwise. The footer
    tag `[live(progress.json)]` vs `[live(logs)]` shows which source was used.
- Anything else (or no argument) → this is a **dispatch** request. The work to
  offload is the user's argument *plus the relevant context of this conversation*.
  Follow the dispatch steps below.

If unsure whether the server is ready, run `ping` first — it reports ssh
reachability, daemon status, the worker mode (`kind`/`enabled`), and which
credential names are present on the server.

## Dispatch steps

### 1. Determine the repo
Decide what the workers operate on:
- If the user named a GitHub repo, or one is clearly the subject of the chat,
  use its **HTTPS** clone URL (`https://github.com/<owner>/<repo>.git`) and pass
  `--repo <url>`. Use `--branch-base` for the branch to start from (default `main`).
- If the current directory is a git repo and that's the target, use its `origin`
  HTTPS URL and current branch.
- If there is no repo (pure generation, new project from scratch, etc.), **omit
  `--repo` (or pass `--repo none`) and the dispatcher will AUTO-CREATE a fresh
  GitHub repo** (via `gh`, seeded with one commit on the base branch) so the
  job's output is always retrievable as a patch. Pass `--repo-name <name>` to
  control the name and `--private` for a private repo. This is the default and
  the right choice for almost all no-repo work.
  - **Why this matters:** a job's result is returned as a git diff against its
    base branch. A truly repo-less ("scratch") job has nowhere to diff against,
    so the worker's commits live only in Hermes's ephemeral work dir and are
    **permanently lost** when that dir is reaped. Auto-creating a repo is what
    prevents this. Only pass `--no-create` for genuinely disposable runs where
    you do not care about recovering any output.

Note: private-repo cloning needs the server's GitHub PAT wired into git
(`GITHUB_TOKEN`). If a private clone fails, that wiring is the cause — tell the user.

### 2. Break the work into tasks
Produce a **minimal, ordered** task list. Each task is a self-contained unit a
worker Claude Code instance can complete given the brief. Guidelines:
- Prefer few, meaningful tasks over many tiny ones. Split only when parts are
  genuinely independent (parallelizable) or must be staged.
- Use `depends_on` (list of task ids) for ordering; independent tasks share no deps.
- Each task needs: `id` (short slug, unique), `title` (one line), and `prompt`
  (the actual instruction — be specific and complete; the worker only sees the
  brief + this prompt, not our chat).

### 3. Write the bundle files
Write two files to a temp location (e.g. `/tmp/handoff-<something>/`):

`tasks.json`:
```json
{ "tasks": [
  { "id": "setup", "title": "Add config module", "prompt": "Create config.py that ...", "depends_on": [] },
  { "id": "tests", "title": "Add tests", "prompt": "Write pytest cases covering ...", "depends_on": ["setup"] }
] }
```

`BRIEF.md` — the shared context every worker reads. Make it strong; good
instructions are what let cheap models handle the grunt work. Include:
- **Goal** — what success looks like in 1–2 sentences.
- **Context** — the relevant facts distilled from this conversation (decisions,
  constraints, file/dir names, prior art). The worker cannot see our chat.
- **Repo/branch** — what they're working in, where to put changes.
- **Definition of done** — concrete, checkable (tests pass, file exists, etc.).
- **Cost note** — instruct workers to delegate mechanical subtasks (boilerplate,
  refactors, repetitive edits) to the cheaper opencode/DeepSeek model and reserve
  their own reasoning for the parts that need judgment.

### 4. Dispatch
```
python3 ~/.claude/skills/handoff/dispatch.py dispatch \
  --repo <url|none> --branch-base <branch> \
  --tasks /tmp/handoff-XXXX/tasks.json --brief /tmp/handoff-XXXX/BRIEF.md
```
The script validates the bundle against the contract before sending and prints a
line `JOB_ID=<id>`. Capture that id.

### 5. Report back
Tell the user, concisely:
- the **job id** and how many tasks,
- the one-liner to check on it: `/handoff status <id>`,
- that it's running on talos and they can keep working locally.

## Notes
- The bundle contract is fixed (Job Contract v1): `job.json` (id matches dir name,
  `created_at`, `repo`), `tasks.json` (`{tasks:[...]}`), optional `BRIEF.md`.
  `dispatch.py` owns `job.json` — never hand-write it.
- Results: `status` reads `outbox/<id>/status.json` (`overall_status` ∈
  succeeded/partial/failed). For git jobs, `patch <id>` pulls `changes.patch`
  back; add `--apply` to apply it to the current repo.
- If the worker is in **stub** mode (`ping` shows `kind = stub` or
  `enabled = false`), jobs complete instantly as no-ops — useful for testing the
  pipeline, but no real work happens until the CLI worker is enabled with a Claude
  token on the server.
