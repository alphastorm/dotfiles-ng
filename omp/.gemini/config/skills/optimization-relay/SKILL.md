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
2. **Structural workspace hygiene**: Run every leg with `workspace="branch"`.
   Antigravity deletes each branch workspace when `await agent(...)` exits, so
   ad-hoc sweep scripts and scratch notes cannot leak into future waves. Require
   each leg to return *only* a clean target diff, observed metric, and concise
   structural approach tag via `finish` `schema`.
3. **Zero cross-talk and staggered stretch targets**: Workers in a wave never
   see sibling attempts. Fan out across `N=4–8` legs with staggered targets
   (for example `-5%`, `-10%`, `-15%`, `-20%` latency or `+5%`, `+10%`, `+15%`,
   `+20%` score) so conservative legs bank steady improvements while aggressive
   legs force algorithmic rewrites instead of constant tweaking.
4. **Frontier diversity and anti-plasticity-decay**: Keep the top 2–3
   **structurally distinct** candidates (deduplicated by approach tag) rather
   than near-clones of one winner. Past wave 4–6, reserve 1–2 legs per wave for
   the clean initial baseline or a runner-up frontier branch to escape premature
   polishing lock-in.
5. **Optional cheap stuck-judge (`model="flash"`)**: Between waves, run one
   `model="flash"` agent over compact recent wave summaries to classify whether
   gains are structural or parameter-sweep polishing. When stuck polishing,
   widen stretch targets and inject clean-baseline and runner-up seeds.
6. **Hard budget caps**: Wrap the relay in
   `with_budget(run_relay, max_tokens=..., max_agents=..., max_seconds=...)`.
   `tokens_used(scope)["total_tokens"]` **includes `cache_read_tokens`**, which
   usually dominates multi-turn tool-using runs; size `max_tokens` for observed
   `total_tokens` and always pair with `max_agents` and `max_seconds`. Put
   `except BudgetExceeded: raise` before any `except Exception` block, and never
   catch `BaseException` or `asyncio.CancelledError`.

## Workflow skeleton (`run_workflow`)

Save this script to your conversation scratch directory and launch it with
`run_workflow(ScriptPath=..., Args={...}, Description="...")`:

```python
import json

TARGET_PATH = args["target_path"]            # e.g. "src/kernel.py"
BENCH_CMD = args["bench_cmd"]                # e.g. "pytest -q && python3 bench.py"
CONSTRAINTS = args["constraints"]            # hard correctness/API invariants
BASELINE_METRIC = float(args["baseline"])    # verified starting score
DIRECTION = args.get("direction", "min")     # "min" (lower better) or "max"
WAVES = int(args.get("waves", 6))
STRETCH_PCTS = args.get("stretch_pcts", [5, 10, 15, 20])  # N=4..8 legs/wave
FRONTIER_K = int(args.get("frontier_k", 3))
SOLVER_MODEL = args.get("solver_model", "inherit")
USE_STUCK_JUDGE = bool(args.get("use_stuck_judge", True))
MAX_TOKENS = int(args.get("max_tokens", 12_000_000))      # includes cache_read_tokens
MAX_AGENTS = int(args.get("max_agents", WAVES * (len(STRETCH_PCTS) + 1)))
MAX_SECONDS = int(args.get("max_seconds", 3600))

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

clean_baseline = {
    "metric": BASELINE_METRIC,
    "approach_tag": "baseline",
    "summary": "clean initial baseline",
    "patch": "",
}
state = {"frontier": [clean_baseline], "history": []}


def is_better(a, b):
    return a < b if DIRECTION == "min" else a > b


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
    seed_block = (
        f"Apply this clean starting patch first (`git apply`):\n"
        f"--- SEED PATCH ---\n{seed['patch']}\n--- END SEED PATCH ---"
        if seed["patch"].strip()
        else "Start directly from clean repository HEAD (no seed patch)."
    )
    return (
        f"Optimize `{TARGET_PATH}` ({direction_word} metric is better).\n"
        f"- Starting verified metric: {seed['metric']}\n"
        f"- Stretch target: {goal} ({stretch_pct}% improvement; attempt structural/algorithmic wins, not minor tweaks)\n"
        f"- Verifier & benchmark command: `{BENCH_CMD}`\n"
        f"- Hard constraints: {CONSTRAINTS}\n\n"
        f"{seed_block}\n\n"
        "Rules:\n"
        "1. Work only inside this isolated branch checkout. Remove any temporary sweep/profiling scripts before diffing.\n"
        "2. Run the exact verifier/benchmark command on your final clean state and record the exact observed metric.\n"
        "3. Call `finish` with `verified=true` only if all constraints pass, a short structural `approach_tag` "
        "(e.g. 'tiled-simd', 'radix-pass'), a one-sentence `summary`, and the exact `git diff` in `patch`."
    )


async def run_leg(job):
    try:
        return await agent(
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
        frontier = state["frontier"]
        inject_reset = (wave > 4) or stuck_polishing
        jobs = []
        for idx, base_pct in enumerate(STRETCH_PCTS):
            pct = base_pct + (5 if stuck_polishing else 0)
            if inject_reset and idx == len(STRETCH_PCTS) - 1:
                seed, label = clean_baseline, "clean-reset"
            elif inject_reset and len(frontier) > 1 and idx == len(STRETCH_PCTS) - 2:
                seed, label = frontier[1], "runner-up"
            else:
                seed = frontier[idx % len(frontier)]
                label = seed["approach_tag"]
            jobs.append({
                "role": f"W{wave}L{idx + 1} ({label}, {pct}%)",
                "prompt": build_leg_prompt(seed, pct),
            })

        results = await parallel(jobs, run_leg)
        valid = [
            r for r in results
            if r and r["verified"] and r["patch"].strip() and is_better(r["metric"], clean_baseline["metric"])
        ]
        if valid:
            best_wave = sorted(valid, key=lambda c: c["metric"], reverse=(DIRECTION == "max"))[0]
            state["history"].append({
                "wave": wave,
                "metric": best_wave["metric"],
                "approach_tag": best_wave["approach_tag"],
                "summary": best_wave["summary"],
            })
            state["frontier"] = select_frontier(frontier + valid)

        usage = tokens_used(scope)
        log(
            f"wave {wave}: {len(valid)}/{len(jobs)} verified, "
            f"best={state['frontier'][0]['metric']} ({state['frontier'][0]['approach_tag']}), "
            f"total_tokens={usage['total_tokens']} (cache_read={usage['cache_read_tokens']})"
        )

        if USE_STUCK_JUDGE and wave >= 2 and len(state["history"]) >= 2:
            verdict = await check_stuck_polishing(state["history"])
            stuck_polishing = bool(verdict["stuck_polishing"])
            log(f"stuck_polishing={stuck_polishing}: {verdict['reason']}")

    return {
        "stopped_by_budget": False,
        "frontier": state["frontier"],
        "history": state["history"],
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
    output = {
        "stopped_by_budget": True,
        "frontier": state["frontier"],
        "history": state["history"],
        "tokens": tokens_used(),
    }

print(json.dumps(output, indent=2))
```

## Post-relay integration

Because every leg ran in an ephemeral `workspace="branch"`, the main workspace
remains untouched when the workflow finishes:

1. Inspect the winning `frontier[0]` patch (and runner-up alternatives if
   tradeoffs differ).
2. Apply the selected patch to the real workspace (`git apply`) and run the
   authoritative verifier and benchmark suite once to confirm the reported
   metric directly before keeping or committing it.
