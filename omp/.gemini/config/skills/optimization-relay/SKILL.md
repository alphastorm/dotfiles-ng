---
name: optimization-relay
description: >-
  Run metric-driven iterative optimization, kernel/benchmark/pipeline tuning, or
  overnight SOTA climbs using a `run_workflow` swarm-of-relays. Activate when a
  fast automated objective score exists and a solo loop would suffer from
  context poisoning or local-optimum lock-in; do not use for deterministic
  multi-file engineering or tasks with expensive per-leg setup.
---

# Optimization Relay (`run_workflow`)

Long solo optimization loops degrade over time: dead ends, ad-hoc sweep scripts,
and stale beliefs accumulate in context and trap later turns in micro-polishing
a local optimum (plasticity decay). Grounded in Paradigm's *Swarm Scaling Laws*,
an optimization relay replaces one long trajectory with short waves of
`N=4–8` independent parallel legs in ephemeral `workspace="branch"` checkouts,
passing only a minimal artifact handoff between waves.

## When to use vs When NOT to use

| Situation | Use `optimization-relay`? | Alternative |
| --- | --- | --- |
| Fast automated score (seconds to ~1 min), incremental hill-climbing signal, bumpy local optima (kernels, SQL/query plans, compilers, algorithms, retrieval/eval pipelines, overnight SOTA climbs) | **Yes** | — |
| Deterministic or stateful multi-file engineering with coupled contracts, migrations, or rollout state | **No** | `/swarm` (when user-invoked) or `invoke_subagent` with an Engineering Resume Packet |
| Slow or expensive per-leg setup (multi-minute clean builds, heavy theorem/formal proofs, or warm environments where discarding the workspace destroys the budget) | **No** | Persistent single branch or `/goal` with stateful checkpoints |
| No reliable automated verifier (subjective quality or self-reported scores) | **No** | Human-in-the-loop review or explicit eval harness first |

## Relay protocol

1. **Minimal handoff only**: Give each leg only the target file/area, the seed
   unified diff (if any), the verified baseline score, the exact verifier/benchmark
   command, hard correctness constraints, and that leg's stretch target. Omit
   tuning logs, hypotheses, and failed experiment history.
2. **Structural workspace hygiene & complete diff export**: Run every leg with
   `workspace="branch"`. Antigravity deletes each branch workspace when
   `await agent(...)` exits, so ad-hoc sweep scripts and scratch notes cannot
   leak into future waves. Require each leg to remove scratch files, stage the
   allowed paths relative to `HEAD`, and return a complete binary-safe patch
   (`git add -A -- <allowed_paths> && git diff --cached --binary --full-index --no-renames HEAD -- <allowed_paths>`),
   claimed metric, and concise structural approach tag via `finish` `schema`.
3. **Lead-side verification & pre-join capture**: Never promote or seed from
   unverified worker claims. Capture each leg's result immediately when
   `await agent(...)` resolves (before `parallel(...)` can cancel siblings on
   `BudgetExceeded`), then verify candidates serially in a clean detached
   worktree pinned to `BASE_COMMIT`: check `git apply --index --check`, enforce
   `allowed_paths` and reject symlink/gitlink modes (`120000`/`160000`), run
   `BENCH_CMD`, and require a finite numeric score. Optionally append verified
   winners to a scratch JSONL file (`log_path`) for crash durability.
4. **Zero cross-talk and staggered stretch targets**: Workers in a wave never
   see sibling attempts. Fan out across `N=4–8` legs (or 2 for a cheap pilot)
   with staggered targets (for example `-5%`, `-10%`, `-15%`, `-20%` latency or
   `+5%`, `+10%`, `+15%`, `+20%` score) so conservative legs bank steady
   improvements while aggressive legs force algorithmic rewrites instead of
   constant tweaking.
5. **Frontier diversity and anti-plasticity-decay**: Keep the top 2–3
   **structurally distinct** candidates (deduplicated by approach tag) rather
   than near-clones of one winner. Past wave 4–6, reserve 1–2 non-primary legs
   per wave for the clean initial baseline or a runner-up frontier branch to
   escape premature polishing lock-in (never displacing `frontier[0]` when
   running small 2-leg waves).
6. **Optional cheap stuck-judge (`model="flash"`)**: Between waves, run one
   `model="flash"` agent over compact recent wave summaries to classify whether
   gains are structural or parameter-sweep polishing. When stuck polishing,
   widen stretch targets and inject clean-baseline and runner-up seeds.
7. **Hard budget caps**: Wrap the relay in
   `with_budget(run_relay, max_tokens=..., max_agents=..., max_seconds=...)`.
   `tokens_used(scope)["total_tokens"]` **includes `cache_read_tokens`**, which
   usually dominates multi-turn tool-using runs; size `max_tokens` for observed
   `total_tokens` and always pair with `max_agents` and `max_seconds`. Put
   `except BudgetExceeded: raise` before any `except Exception` block, and never
   catch `BaseException` or `asyncio.CancelledError`. On `BudgetExceeded`, drain
   and verify any completed legs already captured before returning the frontier.

## Workflow skeleton (`run_workflow`)

Save this script to your conversation scratch directory and launch it with
`run_workflow(ScriptPath=..., Args={...}, Description="...")`:

```python
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import tempfile

TARGET_PATH = args["target_path"]            # e.g. "src/kernel.py"
ALLOWED_PATHS = list(args.get("allowed_paths") or [TARGET_PATH])
BENCH_CMD = args["bench_cmd"]                # e.g. "pytest -q && python3 bench.py"
CONSTRAINTS = args["constraints"]            # hard correctness/API invariants
DIRECTION = args.get("direction", "min")     # "min" (lower better) or "max"
if DIRECTION not in ("min", "max"):
    raise ValueError(f"direction must be 'min' or 'max', got {DIRECTION!r}")
METRIC_REGEX = args.get("metric_regex")      # optional regex with capture group 1
VERIFY_TIMEOUT = int(args.get("verify_timeout", 300))
LOG_PATH = args.get("log_path")              # optional JSONL path for crash durability
WAVES = int(args.get("waves", 6))
STRETCH_PCTS = args.get("stretch_pcts", [5, 10, 15, 20])  # N=2..8 legs/wave
FRONTIER_K = int(args.get("frontier_k", 3))
SOLVER_MODEL = args.get("solver_model", "inherit")
USE_STUCK_JUDGE = bool(args.get("use_stuck_judge", True))
MAX_TOKENS = int(args.get("max_tokens", 12_000_000))      # includes cache_read_tokens
MAX_AGENTS = int(args.get("max_agents", WAVES * (len(STRETCH_PCTS) + 1)))
MAX_SECONDS = int(args.get("max_seconds", 3600))
REPO_ROOT = os.path.realpath(args.get("repo_root") or os.getcwd())

CANDIDATE_SCHEMA = {
    "type": "object",
    "properties": {
        "verified": {"type": "boolean"},
        "metric": {"type": "number"},
        "approach_tag": {"type": "string"},
        "summary": {"type": "string"},
        "patch": {"type": "string"},
    },
    "required": ["verified", "metric", "approach_tag", "summary", "patch"],
}

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "stuck_polishing": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["stuck_polishing", "reason"],
}


def run_git(repo, *git_args, data=None, check=True):
    env = os.environ.copy()
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", *git_args],
        cwd=repo,
        env=env,
        input=data,
        capture_output=True,
        check=check,
        timeout=60,
    )


def normalize_rel(path):
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


NORMALIZED_ALLOWED = [normalize_rel(p) for p in ALLOWED_PATHS if normalize_rel(p)]
if not NORMALIZED_ALLOWED:
    raise ValueError("allowed_paths must contain at least one relative path")


def path_allowed(path):
    norm = normalize_rel(path)
    if not norm or norm.startswith("/") or ".." in norm.split("/"):
        return False
    return any(norm == p or norm.startswith(p + "/") for p in NORMALIZED_ALLOWED)


def parse_metric(stdout):
    if METRIC_REGEX:
        matches = list(re.finditer(METRIC_REGEX, stdout))
        if not matches:
            return None
        match = matches[-1]
        raw = match.group(1) if match.lastindex else match.group(0)
    else:
        tagged = re.findall(r"(?m)^\s*METRIC\s*=\s*([^\s]+)\s*$", stdout)
        if tagged:
            raw = tagged[-1]
        else:
            lines = [line.strip() for line in stdout.splitlines() if line.strip()]
            if not lines:
                return None
            raw = lines[-1]
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def is_better(a, b):
    if not (math.isfinite(a) and math.isfinite(b)):
        return False
    return a < b if DIRECTION == "min" else a > b


if not args.get("allow_dirty", False):
    dirty = run_git(REPO_ROOT, "status", "--porcelain").stdout.decode("utf-8", "replace").strip()
    if dirty:
        raise RuntimeError("Repository has uncommitted changes; commit or stash before starting a relay.")

BASE_COMMIT = run_git(REPO_ROOT, "rev-parse", "HEAD").stdout.decode().strip()


def run_benchmark(workdir):
    try:
        proc = subprocess.run(
            BENCH_CMD,
            shell=True,
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=VERIFY_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return False, None, "bench_timeout"
    if proc.returncode != 0:
        return False, None, f"bench_failed(rc={proc.returncode})"
    score = parse_metric(proc.stdout)
    if score is None:
        return False, None, "invalid_metric"
    return True, score, "ok"


def verify_candidate(patch_text):
    if not isinstance(patch_text, str) or not patch_text.strip():
        return False, None, "empty_patch"
    patch_bytes = (patch_text if patch_text.endswith("\n") else patch_text + "\n").encode("utf-8")
    tmp_parent = os.path.realpath(tempfile.mkdtemp(prefix="relay-verify-"))
    wt_dir = os.path.join(tmp_parent, "wt")
    try:
        run_git(REPO_ROOT, "worktree", "add", "--detach", "-q", wt_dir, BASE_COMMIT)
        if run_git(wt_dir, "apply", "--index", "--check", "-", data=patch_bytes, check=False).returncode != 0:
            return False, None, "apply_check_failed"
        if run_git(wt_dir, "apply", "--index", "-", data=patch_bytes, check=False).returncode != 0:
            return False, None, "apply_failed"
        raw = run_git(wt_dir, "diff", "--cached", "--raw", "--no-renames", "-z", BASE_COMMIT).stdout
        parts = raw.split(b"\0")
        changed = []
        for i in range(0, len(parts) - 1, 2):
            meta = parts[i].decode("utf-8", "replace")
            rel = parts[i + 1].decode("utf-8", "replace")
            if not meta.startswith(":"):
                continue
            fields = meta[1:].split()
            if len(fields) < 5:
                continue
            new_mode = fields[1]
            if new_mode in ("120000", "160000"):
                return False, None, f"unsupported_mode({new_mode}:{rel})"
            if not path_allowed(rel):
                return False, None, f"outside_scope({rel})"
            changed.append(rel)
        if not changed:
            return False, None, "no_changes"
        return run_benchmark(wt_dir)
    finally:
        run_git(REPO_ROOT, "worktree", "remove", "--force", wt_dir, check=False)
        shutil.rmtree(tmp_parent, ignore_errors=True)


def measure_clean_baseline():
    tmp_parent = os.path.realpath(tempfile.mkdtemp(prefix="relay-base-"))
    wt_dir = os.path.join(tmp_parent, "wt")
    try:
        run_git(REPO_ROOT, "worktree", "add", "--detach", "-q", wt_dir, BASE_COMMIT)
        ok, score, reason = run_benchmark(wt_dir)
        if not ok or score is None:
            raise RuntimeError(f"Failed to measure baseline at {BASE_COMMIT}: {reason}")
        return score
    finally:
        run_git(REPO_ROOT, "worktree", "remove", "--force", wt_dir, check=False)
        shutil.rmtree(tmp_parent, ignore_errors=True)


BASELINE_METRIC = float(args["baseline"]) if "baseline" in args and args["baseline"] is not None else measure_clean_baseline()
if not math.isfinite(BASELINE_METRIC):
    raise ValueError(f"baseline must be finite, got {BASELINE_METRIC!r}")

clean_baseline = {
    "metric": BASELINE_METRIC,
    "approach_tag": "baseline",
    "summary": "clean initial baseline",
    "patch": "",
}
state = {"frontier": [clean_baseline], "history": [], "rejected": []}
pending_results = []


def persist_verified(record):
    if not LOG_PATH:
        return
    os.makedirs(os.path.dirname(os.path.abspath(LOG_PATH)), exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, allow_nan=False) + "\n")


def target_for(metric, pct):
    factor = (1.0 - pct / 100.0) if DIRECTION == "min" else (1.0 + pct / 100.0)
    return round(metric * factor, 6)


def select_frontier(pool):
    ordered = sorted(pool, key=lambda c: c["metric"], reverse=(DIRECTION == "max"))
    kept = []
    seen_tags = set()
    for cand in ordered:
        tag = cand["approach_tag"].strip().lower() or "untagged"
        if tag in seen_tags:
            continue
        seen_tags.add(tag)
        kept.append(cand)
        if len(kept) >= FRONTIER_K:
            break
    return kept or [clean_baseline]


def build_leg_prompt(seed, stretch_pct):
    goal = target_for(seed["metric"], stretch_pct)
    direction_word = "lower" if DIRECTION == "min" else "higher"
    path_args = " ".join(shlex.quote(p) for p in NORMALIZED_ALLOWED)
    seed_block = (
        f"Apply this clean starting patch first (`git apply`):\n"
        f"--- SEED PATCH ---\n{seed['patch']}\n--- END SEED PATCH ---"
        if seed["patch"].strip()
        else f"Start directly from clean repository HEAD ({BASE_COMMIT[:12]}, no seed patch)."
    )
    return (
        f"Optimize `{TARGET_PATH}` ({direction_word} metric is better).\n"
        f"- Allowed paths to modify: {', '.join(NORMALIZED_ALLOWED)}\n"
        f"- Starting verified metric: {seed['metric']}\n"
        f"- Stretch target: {goal} ({stretch_pct}% improvement; attempt structural/algorithmic wins, not minor tweaks)\n"
        f"- Verifier & benchmark command: `{BENCH_CMD}`\n"
        f"- Hard constraints: {CONSTRAINTS}\n\n"
        f"{seed_block}\n\n"
        "Rules:\n"
        "1. Work only inside this isolated branch checkout and modify only the allowed paths. Remove any temporary sweep/profiling scripts before exporting.\n"
        "2. Run the exact verifier/benchmark command on your final clean state and record the observed metric.\n"
        f"3. Export the complete diff from HEAD using: `git add -A -- {path_args} && git diff --cached --binary --full-index --no-renames HEAD -- {path_args}`.\n"
        "4. Call `finish` with `verified=true` only if all constraints pass, a short structural `approach_tag` "
        "(e.g. 'tiled-simd', 'radix-pass'), a one-sentence `summary`, and that exact diff in `patch`."
    )


def plan_wave_jobs(wave, frontier, stuck_polishing):
    inject_reset = (wave > 4) or stuck_polishing
    jobs = []
    for idx, base_pct in enumerate(STRETCH_PCTS):
        pct = base_pct + (5 if stuck_polishing else 0)
        if inject_reset and idx > 0 and idx == len(STRETCH_PCTS) - 1:
            seed, label = clean_baseline, "clean-reset"
        elif inject_reset and idx > 0 and len(frontier) > 1 and idx == len(STRETCH_PCTS) - 2:
            seed, label = frontier[1], "runner-up"
        else:
            seed = frontier[idx % len(frontier)]
            label = seed["approach_tag"]
        jobs.append({
            "wave": wave,
            "role": f"W{wave}L{idx + 1} ({label}, {pct}%)",
            "prompt": build_leg_prompt(seed, pct),
        })
    return jobs


def drain_and_verify(wave_label):
    batch = list(pending_results)
    pending_results.clear()
    # Replay best-claimed candidates first; treat worker scores strictly as ordering hints.
    def claim_key(item):
        val = item["result"].get("metric")
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            return -val if DIRECTION == "max" else val
        return float("inf")

    verified = []
    for item in sorted(batch, key=claim_key):
        res = item["result"]
        role = item["role"]
        if not res.get("verified"):
            state["rejected"].append({"role": role, "reason": "worker_unverified"})
            continue
        ok, measured, reason = verify_candidate(res.get("patch", ""))
        if not ok or measured is None:
            log(f"rejected {role}: {reason}")
            state["rejected"].append({"role": role, "reason": reason})
            continue
        if not is_better(measured, clean_baseline["metric"]):
            log(f"rejected {role}: no_gain_over_baseline ({measured})")
            state["rejected"].append({"role": role, "reason": "no_gain_over_baseline", "metric": measured})
            continue
        cand = {
            "wave": item["wave"],
            "metric": measured,
            "claimed_metric": res.get("metric"),
            "approach_tag": res["approach_tag"],
            "summary": res["summary"],
            "patch": res["patch"],
        }
        verified.append(cand)
        persist_verified({"base_commit": BASE_COMMIT, **cand})

    if verified:
        best_wave = sorted(verified, key=lambda c: c["metric"], reverse=(DIRECTION == "max"))[0]
        state["history"].append({
            "wave": wave_label,
            "metric": best_wave["metric"],
            "approach_tag": best_wave["approach_tag"],
            "summary": best_wave["summary"],
        })
        state["frontier"] = select_frontier(state["frontier"] + verified)
    return verified


async def run_leg(job):
    try:
        res = await agent(
            job["prompt"],
            schema=CANDIDATE_SCHEMA,
            role=job["role"],
            workspace="branch",
            model=SOLVER_MODEL,
        )
    except BudgetExceeded:
        raise
    except Exception as exc:
        log(f"leg failed ({job['role']}): {exc}")
        return None
    if res:
        pending_results.append({"wave": job["wave"], "role": job["role"], "result": res})
    return res


async def check_stuck_polishing(history):
    prompt = (
        "Inspect these recent optimization wave winners (oldest to newest) and decide whether "
        "recent legs are stuck in parameter-sweep polishing of one local optimum rather than "
        "making structural/algorithmic changes:\n"
        f"{json.dumps(history[-12:], indent=2)}"
    )
    try:
        return await agent(
            prompt,
            schema=JUDGE_SCHEMA,
            role="Stuck judge",
            model="flash",
        )
    except BudgetExceeded:
        raise
    except Exception as exc:
        log(f"stuck judge skipped: {exc}")
        return {"stuck_polishing": False, "reason": "judge error"}


async def run_relay(scope):
    stuck_polishing = False
    for wave in range(1, WAVES + 1):
        phase(f"Wave {wave}")
        jobs = plan_wave_jobs(wave, state["frontier"], stuck_polishing)
        await parallel(jobs, run_leg)
        valid = drain_and_verify(wave)

        usage = tokens_used(scope)
        log(
            f"wave {wave}: {len(valid)}/{len(jobs)} lead-verified, "
            f"best={state['frontier'][0]['metric']} ({state['frontier'][0]['approach_tag']}), "
            f"total_tokens={usage['total_tokens']} (cache_read={usage['cache_read_tokens']})"
        )

        if USE_STUCK_JUDGE and wave >= 2 and len(state["history"]) >= 2:
            verdict = await check_stuck_polishing(state["history"])
            stuck_polishing = bool(verdict["stuck_polishing"])
            log(f"stuck_polishing={stuck_polishing}: {verdict['reason']}")

    return {
        "stopped_by_budget": False,
        "base_commit": BASE_COMMIT,
        "frontier": state["frontier"],
        "history": state["history"],
        "rejected": state["rejected"],
        "tokens": tokens_used(scope),
    }


try:
    output = await with_budget(
        run_relay,
        max_tokens=MAX_TOKENS,
        max_agents=MAX_AGENTS,
        max_seconds=MAX_SECONDS,
    )
except BudgetExceeded as exc:
    log("stopped by budget:", exc)
    recovered = drain_and_verify("budget-stop")
    log(f"recovered {len(recovered)} lead-verified candidate(s) from interrupted wave")
    output = {
        "stopped_by_budget": True,
        "base_commit": BASE_COMMIT,
        "frontier": state["frontier"],
        "history": state["history"],
        "rejected": state["rejected"],
        "tokens": tokens_used(),
    }

print(json.dumps(output, indent=2))
```

## Post-relay integration

Because every leg ran in an ephemeral `workspace="branch"`, the main workspace
remains untouched when the workflow finishes:

1. Verify `git rev-parse HEAD` still matches `output["base_commit"]` (if the
   integration base moved, re-run verification on the new base).
2. Inspect the winning `frontier[0]` patch (and runner-up alternatives if
   tradeoffs differ).
3. Apply the selected patch to the real workspace (`git apply`) and run the
   authoritative verifier and benchmark suite once to confirm the reported
   metric directly before keeping or committing it.
