#!/usr/bin/env python3
"""Hermes dispatcher — the mechanical half of the /handoff skill.

Builds a Job Contract v1 bundle from a task list + brief, validates it locally
(mirroring the daemon's validate.py so we fail fast on the Mac instead of getting
a failure bundle back), ships it to the Hermes server, and queries job status.

The model (Claude on the Mac) authors tasks.json and BRIEF.md; this script owns
everything deterministic: job id, timestamps, job.json, transport, and polling.

Transport uses an ssh alias and the service-user-owned data root on the server.
Configure both with the HERMES_SSH / HERMES_DATA / HERMES_USER env vars (see the
setup README). The defaults below are placeholders — set HERMES_SSH to your own
ssh host alias (an entry in ~/.ssh/config) before first use.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SSH_HOST = os.environ.get("HERMES_SSH", "hermes-server")   # placeholder: set HERMES_SSH to your ssh alias
DATA_ROOT = os.environ.get("HERMES_DATA", "/srv/hermes")
SERVICE_USER = os.environ.get("HERMES_USER", "hermes")     # placeholder: set HERMES_USER to your service user
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]


# ---- helpers ---------------------------------------------------------------

def die(msg: str, code: int = 1):
    print(f"handoff: {msg}", file=sys.stderr)
    sys.exit(code)


def now_iso() -> str:
    return dt.datetime.now(tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_job_id() -> str:
    stamp = dt.datetime.now(tz=dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"off-{stamp}-{secrets.token_hex(3)}"


def ssh(remote_cmd: str, *, capture: bool = True, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ssh", *SSH_OPTS, SSH_HOST, remote_cmd],
        capture_output=capture, text=True, check=check,
    )


def scp_dir(local_dir: Path, remote_dir: str):
    subprocess.run(
        ["scp", *SSH_OPTS, "-r", str(local_dir), f"{SSH_HOST}:{remote_dir}"],
        check=True, capture_output=True, text=True,
    )


# ---- repo guarantee --------------------------------------------------------
# A job needs a real git repo to land in: the worker branches off `branch_base`
# and the result is returned as a diff against it. A "scratch" (--repo none) job
# has nowhere to diff against, so its output is committed inside the ephemeral
# work dir and LOST when Hermes reaps it. To make every job retrievable we
# guarantee a repo exists: if the caller didn't supply one, auto-create a fresh
# GitHub repo (seeded with one commit on the base branch) and use that.

def _have(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def _gh_ready() -> tuple[bool, str]:
    """Return (ok, detail). ok only if gh is installed AND authenticated."""
    if not _have("gh"):
        return False, "gh CLI not installed (https://cli.github.com)"
    r = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
    if r.returncode != 0:
        return False, "gh not authenticated — run `gh auth login`"
    return True, ""


def _slugify(name: str) -> str:
    keep = [c if (c.isalnum() or c in "-_.") else "-" for c in name.strip().lower()]
    slug = "".join(keep).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug or "handoff-project"


def ensure_repo(repo_arg: str, *, repo_name: str | None, private: bool,
                branch_base: str, auto_create: bool) -> str | None:
    """Resolve --repo into a usable git URL, creating a repo if needed.

    Returns a git URL, or None ONLY when the caller explicitly opted out of repo
    creation (true throwaway job). Exits with a clear message on any failure.
    """
    repo_arg = (repo_arg or "").strip()
    low = repo_arg.lower()

    # Explicit, real repo URL → use as-is.
    if low not in ("", "none", "scratch", "null"):
        if not repo_arg.startswith(("http://", "https://", "git@", "ssh://", "file://")):
            die(f"--repo must be a git URL or 'none' (got: {repo_arg})")
        return repo_arg

    # No repo supplied. Either opt out explicitly, or auto-create one.
    if not auto_create:
        return None

    ok, detail = _gh_ready()
    if not ok:
        die("no --repo given and cannot auto-create one: " + detail +
            "\n  Fix gh, or pass --repo <git-url>, or pass --no-create for a "
            "throwaway job (its output will NOT be retrievable).")

    # Determine owner + a non-colliding repo name.
    acct = subprocess.run(
        ["gh", "api", "user", "--jq", ".login"], capture_output=True, text=True)
    owner = acct.stdout.strip()
    if acct.returncode != 0 or not owner:
        die("could not determine GitHub account from gh: " + (acct.stderr or "").strip())

    base = _slugify(repo_name or "handoff")
    name = base
    # Avoid clobbering an existing repo: suffix -2, -3, … if taken.
    for i in range(2, 50):
        exists = subprocess.run(
            ["gh", "repo", "view", f"{owner}/{name}"],
            capture_output=True, text=True).returncode == 0
        if not exists:
            break
        name = f"{base}-{i}"
    else:
        die(f"could not find a free repo name near '{base}' under {owner}")

    vis = "--private" if private else "--public"
    print(f"handoff: no --repo given; creating {vis.strip('-')} repo {owner}/{name} …",
          file=sys.stderr)

    tmp = Path(tempfile.mkdtemp(prefix="handoff-seed-"))
    try:
        # Seed one commit on the base branch so the worker has something to diff
        # against — this is exactly the gap that makes scratch jobs unretrievable.
        (tmp / "README.md").write_text(
            f"# {name}\n\n_Repo auto-created by the /handoff skill to receive job output._\n",
            encoding="utf-8")
        (tmp / ".gitignore").write_text(
            "node_modules/\ndist/\n.env\n.DS_Store\n", encoding="utf-8")
        env = {**os.environ,
               "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "handoff"),
               "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "handoff@local"),
               "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "handoff"),
               "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "handoff@local")}
        def g(*args):
            r = subprocess.run(["git", "-C", str(tmp), *args],
                               capture_output=True, text=True, env=env)
            if r.returncode != 0:
                die(f"git {' '.join(args)} failed: {(r.stderr or r.stdout).strip()}")
        g("init", "-q")
        g("checkout", "-q", "-B", branch_base)
        g("add", "-A")
        g("commit", "-q", "-m", "Seed repo (auto-created by /handoff)")
        # Create the remote from this dir and push the seed commit.
        cr = subprocess.run(
            ["gh", "repo", "create", f"{owner}/{name}", vis,
             "--source", str(tmp), "--remote", "origin", "--push"],
            capture_output=True, text=True, env=env)
        if cr.returncode != 0:
            die("gh repo create failed: " + (cr.stderr or cr.stdout).strip())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    url = f"https://github.com/{owner}/{name}.git"
    print(f"handoff: created {url} (seeded on '{branch_base}')", file=sys.stderr)
    return url


# ---- local contract validation (mirror of daemon validate.py) --------------

def validate_tasks(obj) -> list[dict]:
    """Validate {tasks:[...]} structurally; return the task list. Raises ValueError."""
    if not isinstance(obj, dict) or "tasks" not in obj:
        raise ValueError("tasks.json must be an object with a 'tasks' key")
    tasks = obj["tasks"]
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("tasks.json 'tasks' must be a non-empty list")
    seen: set[str] = set()
    ids = set()
    for t in tasks:
        if not isinstance(t, dict):
            raise ValueError("each task must be an object")
        tid = t.get("id")
        if not isinstance(tid, str) or not tid:
            raise ValueError("each task needs a non-empty string 'id'")
        if tid in seen:
            raise ValueError(f"duplicate task id '{tid}'")
        seen.add(tid)
        ids.add(tid)
        title = t.get("title")
        if not isinstance(title, str) or not title:
            raise ValueError(f"task '{tid}' needs a non-empty string 'title'")
        deps = t.get("depends_on", [])
        if deps is None:
            deps = []
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            raise ValueError(f"task '{tid}' 'depends_on' must be a list of strings")
        prompt = t.get("prompt") or t.get("description")
        if not isinstance(prompt, str) or not prompt.strip():
            print(f"handoff: warning: task '{tid}' has an empty prompt/description",
                  file=sys.stderr)
    # warn (don't fail) on dangling deps — the daemon tolerates/skip them
    for t in tasks:
        for d in t.get("depends_on", []) or []:
            if d not in ids:
                print(f"handoff: warning: task '{t['id']}' depends on unknown task '{d}'",
                      file=sys.stderr)
    return tasks


# ---- subcommands -----------------------------------------------------------

def cmd_dispatch(a):
    tasks_path = Path(a.tasks)
    if not tasks_path.is_file():
        die(f"tasks file not found: {tasks_path}")
    try:
        tasks_obj = json.loads(tasks_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        die(f"tasks.json is not valid JSON: {e}")
    try:
        validate_tasks(tasks_obj)
    except ValueError as e:
        die(str(e))

    brief_text = ""
    if a.brief:
        brief_path = Path(a.brief)
        if not brief_path.is_file():
            die(f"brief file not found: {brief_path}")
        brief_text = brief_path.read_text(encoding="utf-8")

    repo_url = ensure_repo(
        a.repo,
        repo_name=a.repo_name,
        private=a.private,
        branch_base=a.branch_base,
        auto_create=not a.no_create,
    )

    job_id = a.id or new_job_id()
    job = {
        "id": job_id,
        "created_at": now_iso(),
        "source": "claude-code/handoff",
        "repo": {
            "url": repo_url,
            "branch_base": a.branch_base,
            "branch_work": a.branch_work or f"hermes/{job_id}",
        },
    }

    tmp = Path(tempfile.mkdtemp(prefix="handoff-"))
    try:
        bundle = tmp / job_id
        bundle.mkdir()
        (bundle / "job.json").write_text(json.dumps(job, indent=2), encoding="utf-8")
        (bundle / "tasks.json").write_text(json.dumps(tasks_obj, indent=2), encoding="utf-8")
        if brief_text:
            (bundle / "BRIEF.md").write_text(brief_text, encoding="utf-8")

        # Ship: scp into staging/, then chown to the service user and atomic-mv to inbox/.
        try:
            scp_dir(bundle, f"{DATA_ROOT}/staging/")
            ssh(f"chown -R {SERVICE_USER}:{SERVICE_USER} {DATA_ROOT}/staging/{job_id} && "
                f"mv {DATA_ROOT}/staging/{job_id} {DATA_ROOT}/inbox/{job_id}")
        except subprocess.CalledProcessError as e:
            die(f"dispatch failed over ssh/scp: {e.stderr or e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    n = len(tasks_obj["tasks"])
    mode = "scratch" if repo_url is None else repo_url
    print(f"Dispatched job {job_id} ({n} task{'s' if n != 1 else ''}) → {mode}")
    print(f"  check:  python3 {sys.argv[0]} status {job_id}")
    # machine-readable line for the skill to capture
    print(f"JOB_ID={job_id}")


def _fetch_status(job_id: str):
    r = ssh(f"cat {DATA_ROOT}/outbox/{job_id}/status.json 2>/dev/null || true")
    out = r.stdout.strip()
    if not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def _stage_of(job_id: str) -> str | None:
    # Trailing `; true` so the command exits 0 even when the last `[ -d ]` test is
    # false (otherwise a job not in outbox makes ssh return non-zero and raise).
    r = ssh(
        "for s in inbox queue work outbox; do "
        f"[ -d {DATA_ROOT}/$s/{job_id} ] && echo $s; done; true"
    )
    stages = r.stdout.split()
    return stages[-1] if stages else None


# ---- live progress (client-side, no daemon changes) ------------------------
# A job's status.json only lands when it finishes. While it's in `work/`, we
# derive progress from artifacts the worker already leaves behind: one log file
# per task (created when the task starts; newest = running, older = done, absent
# = queued), tasks.json (the full ordered plan), and — for ETAs — per-task-id
# durations from the most recent finished job. One ssh round-trip gathers it all
# via a small remote python helper that emits a single JSON blob.

# Remote helper: prints one JSON object describing live progress for a work job.
_LIVE_PROBE = r'''
import json, os, sys, glob
root, jid = sys.argv[1], sys.argv[2]
wd = os.path.join(root, "work", jid)
out = {"found": os.path.isdir(wd)}
if out["found"]:
    # authoritative progress.json (written by the daemon at task boundaries),
    # if the running daemon is a version that emits it. None for older runs.
    try:
        out["progress"] = json.load(open(os.path.join(wd, "progress.json")))
    except Exception:
        out["progress"] = None
    # planned tasks (ordered) from tasks.json
    try:
        tasks = json.load(open(os.path.join(wd, "tasks.json")))["tasks"]
        out["tasks"] = [{"id": t["id"], "title": t.get("title", "")} for t in tasks]
    except Exception:
        out["tasks"] = []
    # per-task logs: name -> {mtime, size}
    logs = {}
    for p in glob.glob(os.path.join(wd, "logs", "*.log")):
        b = os.path.basename(p)[:-4]
        try:
            stt = os.stat(p)
            logs[b] = {"mtime": stt.st_mtime, "size": stt.st_size}
        except OSError:
            pass
    out["logs"] = logs
    out["now"] = __import__("time").time()
    # tail of the most-recently-touched task log (the running one)
    running = max((b for b in logs if b != "job"),
                  key=lambda b: logs[b]["mtime"], default=None)
    out["running"] = running
    if running:
        try:
            with open(os.path.join(wd, "logs", running + ".log"),
                      encoding="utf-8", errors="replace") as f:
                out["tail"] = f.readlines()[-12:]
        except OSError:
            out["tail"] = []
# ETA reference: durations by task-id from the newest finished job's status.json
durs = {}
obx = os.path.join(root, "outbox")
try:
    cands = sorted(glob.glob(os.path.join(obx, "*", "status.json")),
                   key=os.path.getmtime, reverse=True)
    for sp in cands:
        try:
            stj = json.load(open(sp))
        except Exception:
            continue
        if stj.get("job_id") == jid:
            continue  # skip this same job
        for t in stj.get("tasks", []):
            if t.get("id") not in durs and isinstance(t.get("duration_sec"), int):
                durs[t["id"]] = t["duration_sec"]
        if durs:
            break
except Exception:
    pass
out["durations"] = durs
print(json.dumps(out))
'''


def _fetch_live_progress(job_id: str) -> dict | None:
    """One ssh round-trip → live progress dict, or None if the work dir is gone."""
    # Pass the helper on stdin to python3 on the server; args after `-` are argv.
    try:
        r = subprocess.run(
            ["ssh", *SSH_OPTS, SSH_HOST, f"python3 - {DATA_ROOT} {job_id}"],
            input=_LIVE_PROBE, capture_output=True, text=True, check=True,
        )
    except subprocess.CalledProcessError:
        return None
    try:
        d = json.loads(r.stdout.strip())
    except json.JSONDecodeError:
        return None
    return d if d.get("found") else None


def _fmt_dur(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def _fmt_clock(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, tz=dt.timezone.utc).strftime("%H:%M:%S")


def _iso_to_epoch(s):
    if not s:
        return None
    try:
        return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except Exception:
        return None


def _render_live_progress(p: dict, job_id: str, stage: str) -> None:
    tasks = p.get("tasks") or []
    logs = p.get("logs") or {}
    durs = p.get("durations") or {}
    now = p.get("now") or 0.0
    prog = p.get("progress")

    # Prefer the daemon's authoritative progress.json when present: exact statuses
    # and timestamps, not inferred from log mtimes. Synthesize the same `started`
    # map + `running` id the log-based path produces, so the rest is shared.
    if prog and prog.get("tasks"):
        src = "live(progress.json)"
        started = {}
        running = prog.get("current")
        for t in prog["tasks"]:
            ep = _iso_to_epoch(t.get("ended_at")) or _iso_to_epoch(t.get("started_at"))
            if t.get("status") in ("ok", "failed", "skipped") or t["id"] == running:
                if ep:
                    started[t["id"]] = {"mtime": ep, "size": 0}
                elif t["id"] == running:
                    started[t["id"]] = {"mtime": now, "size": 0}
        # carry exact per-task status for marker rendering
        status_by_id = {t["id"]: t.get("status") for t in prog["tasks"]}
    else:
        src = "live(logs)"
        # Classify each planned task. A log file appears when a task starts; tasks
        # run sequentially, so every started-but-not-running task is done.
        started = {b: m for b, m in logs.items() if b != "job"}
        running = p.get("running")
        status_by_id = None

    done_ct = sum(1 for t in tasks if t["id"] in started and t["id"] != running)
    total = len(tasks)

    # ETA for the remaining tasks (running + queued), from reference durations.
    remaining_ids = []
    hit_running = running is None
    for t in tasks:
        tid = t["id"]
        if tid == running:
            hit_running = True
            remaining_ids.append(tid)
        elif tid not in started:
            remaining_ids.append(tid)
    # subtract elapsed time already spent on the running task
    eta = 0.0
    have_all = True
    for tid in remaining_ids:
        d = durs.get(tid)
        if d is None:
            have_all = False
            continue
        eta += d
    if running and running in started:
        eta -= min(now - started[running]["mtime"], durs.get(running, 0))
    eta = max(eta, 0.0)

    pct = int(done_ct / total * 100) if total else 0
    head = f"Job {job_id}: RUNNING ({stage}) — {done_ct}/{total} tasks ({pct}%)"
    if running:
        head += f", on '{running}'"
    if eta > 0:
        head += f"  ·  ~{_fmt_dur(eta)} left" + ("" if have_all else " (partial est.)")
    print(head)

    for t in tasks:
        tid = t["id"]
        title = t.get("title", "")
        exact = status_by_id.get(tid) if status_by_id else None
        if exact == "failed":
            when = f" {_fmt_clock(started[tid]['mtime'])}" if tid in started else ""
            mark, note = "✗", f"FAILED{when}"
        elif exact == "skipped":
            mark, note = "–", "skipped"
        elif tid == running:
            el = now - started[tid]["mtime"] if tid in started else 0
            ref = durs.get(tid)
            of = f"/~{_fmt_dur(ref)}" if ref else ""
            mark, note = "⟳", f"running… {_fmt_dur(el)}{of}"
        elif tid in started:  # done (ok), or inferred-done in the log fallback
            mark, note = "✓", f"done {_fmt_clock(started[tid]['mtime'])}"
        else:
            ref = durs.get(tid)
            mark, note = "·", ("queued" + (f" (~{_fmt_dur(ref)})" if ref else ""))
        # title can be long; keep the line readable
        short = title if len(title) <= 64 else title[:61] + "…"
        print(f"    [{mark}] {tid:<16} {short}   — {note}")

    tail = p.get("tail") or []
    if running and tail:
        print(f"\n  ── live: {running}.log (last {len(tail)} lines) "
              + "─" * max(0, 40 - len(running)))
        for ln in tail:
            print("  │ " + ln.rstrip("\n"))
    print(f"\n  [{src}]  refresh: python3 {sys.argv[0]} status {job_id}    "
          f"full log: python3 {sys.argv[0]} logs {job_id} <task>")


def cmd_status(a):
    job_id = a.job_id
    if not job_id:
        r = ssh(f"ls -1t {DATA_ROOT}/outbox 2>/dev/null | head -1")
        job_id = r.stdout.strip()
        if not job_id:
            print("No finished jobs in outbox yet. Try: handoff list")
            return

    st = _fetch_status(job_id)
    if st is None:
        stage = _stage_of(job_id)
        if not stage:
            die(f"job '{job_id}' not found in any stage")
        # Live progress report while the job runs (no status.json yet).
        if stage == "work":
            prog = _fetch_live_progress(job_id)
            if prog:
                _render_live_progress(prog, job_id, stage)
                return
        print(f"Job {job_id}: still {stage.upper()} (no result yet) — re-run status shortly.")
        return
    _print_status(st, job_id)


def _print_status(st: dict, job_id: str):
    icon = {"ok": "✓", "failed": "✗", "skipped": "–"}
    overall = st.get("overall_status", "?").upper()
    print(f"Job {st.get('job_id', job_id)}: {overall}")
    w = st.get("worker", {})
    print(f"  worker: {w.get('kind','?')} v{w.get('version','?')}   "
          f"started {st.get('started_at','?')}  finished {st.get('finished_at','?')}")
    c = st.get("counts", {})
    print(f"  tasks: {c.get('ok',0)} ok / {c.get('failed',0)} failed / "
          f"{c.get('skipped',0)} skipped (of {c.get('total',0)})")
    for t in st.get("tasks", []):
        mark = icon.get(t.get("status"), "?")
        dur = t.get("duration_sec")
        durs = f" ({dur}s)" if dur is not None else ""
        line = f"    [{mark}] {t.get('id')}  {t.get('title','')}{durs}"
        extra = t.get("error") or t.get("skip_reason")
        if extra:
            line += f"   — {extra}"
        print(line)
    repo = st.get("repo")
    if repo:
        print(f"  repo: {repo.get('mode')} {repo.get('url') or ''}"
              f"@{repo.get('branch_base')} → {repo.get('branch_work')}")
        base, head = (repo.get("base_sha") or "")[:8], (repo.get("head_sha") or "")[:8]
        if base or head:
            print(f"        base {base or '—'}  head {head or '—'}  "
                  f"patch: {'yes' if repo.get('has_patch') else 'no'}")
        if repo.get("has_patch"):
            print(f"  patch:  python3 {sys.argv[0]} patch {job_id}")
    if st.get("error"):
        print(f"  error: {st['error']}")
    print(f"  logs:   python3 {sys.argv[0]} logs {job_id}")


def cmd_wait(a):
    """Block until the job reaches outbox, then print its status.

    Meant to be run as a background task in a Claude Code session: when it exits,
    the harness re-invokes Claude with the final result. Exit code encodes the
    outcome (0 succeeded, 2 failed/partial, 3 timed out) for scripting.
    """
    job_id = a.job_id
    if _stage_of(job_id) is None and _fetch_status(job_id) is None:
        die(f"job '{job_id}' not found in any stage")
    deadline = time.time() + a.timeout
    while True:
        st = _fetch_status(job_id)
        if st is not None:
            _print_status(st, job_id)
            sys.exit(0 if st.get("overall_status") == "succeeded" else 2)
        if time.time() >= deadline:
            print(f"Job {job_id}: still running after {a.timeout}s (stopped waiting).")
            sys.exit(3)
        time.sleep(a.interval)


def cmd_list(a):
    r = ssh(
        "for s in inbox queue work outbox; do "
        f"for d in {DATA_ROOT}/$s/*/; do [ -d \"$d\" ] && echo \"$s $(basename \"$d\")\"; done; "
        "done; true"
    )
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    if not lines:
        print("No jobs in any stage.")
        return
    print(f"{'STAGE':<8} JOB")
    for ln in lines:
        stage, _, jid = ln.partition(" ")
        print(f"{stage.upper():<8} {jid}")


def cmd_logs(a):
    rel = f"logs/{a.task}.log" if a.task else "logs/job.log"
    r = ssh(f"cat {DATA_ROOT}/outbox/{a.job_id}/{rel} 2>/dev/null || "
            f"cat {DATA_ROOT}/work/{a.job_id}/{rel} 2>/dev/null || true")
    if r.stdout.strip():
        sys.stdout.write(r.stdout)
    else:
        die(f"no log '{rel}' for job '{a.job_id}'")


def cmd_patch(a):
    st = _fetch_status(a.job_id)
    if not st or not (st.get("repo") or {}).get("has_patch"):
        die(f"job '{a.job_id}' has no patch")
    dest = Path(a.out or f"{a.job_id}.patch")
    subprocess.run(
        ["scp", *SSH_OPTS, f"{SSH_HOST}:{DATA_ROOT}/outbox/{a.job_id}/changes.patch", str(dest)],
        check=True, capture_output=True, text=True,
    )
    print(f"Saved patch → {dest}")
    if a.apply:
        try:
            subprocess.run(["git", "apply", "--3way", str(dest)], check=True)
            print("Applied to working tree (git apply --3way).")
        except subprocess.CalledProcessError:
            die("git apply failed — apply manually or resolve conflicts")


def cmd_ping(a):
    try:
        r = ssh(
            f"echo SSH_OK; systemctl is-active hermes; "
            f"grep -E '^(kind|enabled)' /opt/hermes/config.toml; "
            f"test -f {DATA_ROOT}/.env && (grep -oE '^(DEEPSEEK_API_KEY|GITHUB_TOKEN|CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY)=' {DATA_ROOT}/.env | sed 's/=$//')"
        )
    except subprocess.CalledProcessError as e:
        die(f"cannot reach server: {e.stderr or e}")
    print(r.stdout.rstrip())


def main():
    p = argparse.ArgumentParser(prog="handoff-dispatch", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("dispatch", help="build + ship a job bundle")
    d.add_argument("--tasks", required=True, help="path to tasks.json")
    d.add_argument("--brief", help="path to BRIEF.md")
    d.add_argument("--repo", default="none",
                   help="git URL; if omitted/'none', a repo is auto-created (use --no-create to opt out)")
    d.add_argument("--repo-name", default=None,
                   help="name for an auto-created repo (default: derived/'handoff')")
    d.add_argument("--private", action="store_true",
                   help="make the auto-created repo private (default: public)")
    d.add_argument("--no-create", action="store_true",
                   help="do NOT auto-create a repo for a scratch job (output won't be retrievable)")
    d.add_argument("--branch-base", default="main")
    d.add_argument("--branch-work", default="")
    d.add_argument("--id", help="override job id (default: auto)")
    d.set_defaults(func=cmd_dispatch)

    s = sub.add_parser("status", help="show a job's status (default: latest)")
    s.add_argument("job_id", nargs="?")
    s.set_defaults(func=cmd_status)

    w = sub.add_parser("wait", help="block until a job finishes (for in-session watching)")
    w.add_argument("job_id")
    w.add_argument("--timeout", type=int, default=1800, help="give up after N seconds")
    w.add_argument("--interval", type=int, default=10, help="poll every N seconds")
    w.set_defaults(func=cmd_wait)

    sub.add_parser("list", help="list jobs across all stages").set_defaults(func=cmd_list)

    lg = sub.add_parser("logs", help="print a job/task log")
    lg.add_argument("job_id")
    lg.add_argument("task", nargs="?", help="task id (default: whole-job log)")
    lg.set_defaults(func=cmd_logs)

    pt = sub.add_parser("patch", help="fetch (and optionally apply) a job's patch")
    pt.add_argument("job_id")
    pt.add_argument("--out", help="output path (default: <id>.patch)")
    pt.add_argument("--apply", action="store_true", help="git apply to the current repo")
    pt.set_defaults(func=cmd_patch)

    sub.add_parser("ping", help="check server/daemon/worker readiness").set_defaults(func=cmd_ping)

    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
