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

The full reusable workflow script lives alongside this skill at
`./scripts/relay_template.py` (`~/.gemini/config/skills/optimization-relay/scripts/relay_template.py`).
Run it directly (or copy/customize into `/tmp/<run-id>/`) with
`run_workflow(ScriptPath=..., Args={...}, Description="...")`.

Required `Args`:
- `target_path` (str): primary file or directory to optimize (e.g. `"src/kernel.py"`).
- `bench_cmd` (str): verifier + benchmark command (prints `METRIC=<num>`, last line, or matches `metric_regex`).
- `constraints` (str): hard correctness/API invariants.

Optional `Args`:
- `allowed_paths` (list[str], default `[target_path]`), `direction` (`"min"` | `"max"`, default `"min"`), `metric_regex` (str), `baseline` (float; measured in a clean worktree if omitted), `verify_timeout` (int, default `300`), `log_path` (str), `waves` (int, default `6`), `stretch_pcts` (list[int], default `[5, 10, 15, 20]`), `frontier_k` (int, default `3`), `solver_model` (str, default `"inherit"`), `use_stuck_judge` (bool, default `True`), `max_tokens` (int, default `12_000_000`), `max_agents` (int), `max_seconds` (int, default `3600`), `repo_root` (str), `allow_dirty` (bool, default `False`).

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
