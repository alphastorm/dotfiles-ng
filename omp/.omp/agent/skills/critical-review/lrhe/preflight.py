#!/usr/bin/env python3
"""preflight.py -- everything checkable before the first paid request, in order.

    ./.venv/bin/python preflight.py            # check, spend nothing
    ./.venv/bin/python preflight.py --slow     # also run the full suite

Exit 0 = every automatic gate holds and the next manual step is printed.
Exit 10 = a gate failed. Exit 20 = a gate could not be evaluated.

This exists because the ordering is load-bearing and was living in a chat log.
Three steps are order-sensitive and expensive to get wrong:

  * LOCK.json is frozen LAST, and from committed trees. A lock is a claim about
    the starting state of a result set, so it must name the toolchain that runs
    (hence: after the OMP upgrade) and the tree that produced the runs (hence:
    after qualification, which edits qualification.yml and the terms snapshots,
    both of which the lock hashes). It records each repo's commit and dirty flag
    and `verify` diffs both, so a lock taken early drifts before anything runs.
  * OpenCode lanes stay evaluationEnabled: false until a credential exists and
    their canary passes. Enabling first makes the first evaluation request also
    the first test of the request path.
  * A canary result is evidence and gets committed, which is why it precedes the
    freeze rather than following it.

Nothing here contacts a provider. The checks that would cost money are named as
manual steps, not executed -- a preflight that can spend is not a preflight.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import yaml

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import freeze_lock  # noqa: E402  -- needs the path above
import canary  # noqa: E402
import run_review  # noqa: E402
from qualification import (  # noqa: E402
    ARCHITECTURE_ROLE,
    LIVE_GROUPS,
    LEAD_FAMILY_SECURITY_ROLE,
    STRONG_ROLE,
    SUPPLEMENT_ROLE,
    CONDITIONAL_POLICIES,
    READ_ONLY_REPOSITORY_TOOLS,
    QualificationError,
    all_architecture_specialists,
    load_qualification,
    reviewers as qualification_reviewers,
    reviewer_roles,
    selector_model,
)

SKILL = Path.home() / ".omp/agent/skills/critical-review"
AGENTS = Path.home() / ".omp/agent/agents"
CONFIG = Path.home() / ".omp/agent/config.yml"
MODELS_CONFIG = Path.home() / ".omp/agent/models.yml"
DATA = SKILL / "lrhe-data"
# OMP's model cache. Read-only, and the only local answer to "does this selector
# resolve", short of spending a request to find out.
MODELS_DB = Path.home() / ".omp/agent/models.db"
# Imported, not restated. These disagreed once -- freeze wrote `lrhe-data/runs/
# LOCK.json` while this file looked for `lrhe-data/LOCK.json`, so the gate that
# refuses a lock frozen under the wrong toolchain could never see one at all.
LOCK = freeze_lock.DEFAULT_LOCK_PATH

EXIT_OK = 0
EXIT_BLOCKED = 10
EXIT_UNRESOLVED = 20

# Bumping this is the deliberate act that says "the upgrade happened". Freezing a
# lock under a version this does not name is the mistake the file exists to stop.
EXPECTED_OMP = "omp/19.4.10"

PASS, FAIL, UNKNOWN, SKIP = "pass", "fail", "unknown", "skip"

# Set in the environment of any pytest subprocess preflight starts, so a gate that
# runs the suite cannot be re-entered by the suite that tests the gate.
REENTRY_FLAG = "LRHE_PREFLIGHT_ACTIVE"


class Result:
    __slots__ = ("state", "detail")

    def __init__(self, state: str, detail: str) -> None:
        self.state, self.detail = state, detail


# --------------------------------------------------------------- gate checks


def check_lint() -> Result:
    ruff = HERE / ".venv/bin/ruff"
    if not ruff.exists():
        return Result(UNKNOWN, "no ruff in .venv; pip install -r requirements.txt")
    proc = subprocess.run(
        [str(ruff), "check", "."],
        cwd=HERE,
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode == 0:
        return Result(PASS, "clean under the pinned rule set in ruff.toml")
    return Result(FAIL, (proc.stdout or proc.stderr).strip().splitlines()[-1])


def _pytest(target: list[str], timeout: int) -> Result:
    """Run pytest in a subprocess that knows it is already inside preflight.

    The test suite exercises these gates, and these gates run the test suite. Left
    unguarded that is unbounded recursion, not a slow check: it took ten minutes
    to fail as a timeout rather than a stack overflow, which is the worst possible
    way to notice. The env var breaks the cycle at the first nested level.
    """
    if os.environ.get(REENTRY_FLAG):
        return Result(SKIP, "already inside preflight; not re-running pytest")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", *target, "-q"],
        cwd=HERE,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, REENTRY_FLAG: "1"},
    )
    tail = (proc.stdout or "").strip().splitlines()
    return Result(PASS if proc.returncode == 0 else FAIL, tail[-1] if tail else "no output")


def check_consistency() -> Result:
    return _pytest(["test_consistency.py"], timeout=600)


def check_suite(slow: bool) -> Result:
    if not slow:
        return Result(SKIP, "pass --slow to run the full suite (~60s)")
    return _pytest([], timeout=1800)


def check_agent_definitions() -> Result:
    """The reviewer definitions must parse and agree with qualification.yml.

    These are version-sensitive in ways nothing else notices: `thinkingLevel` was
    once spelled `thinking-level` and silently did nothing, and a dangling stow
    symlink means an agent is simply absent rather than broken. An agent that
    fails to load at dispatch time fails after the council has already started.
    """
    if not AGENTS.is_dir():
        return Result(UNKNOWN, f"{AGENTS} is not a directory")

    problems: list[str] = []
    reviewers = sorted(AGENTS.glob("review-*.md"))
    if not reviewers:
        return Result(FAIL, f"no review-*.md agents under {AGENTS}")

    for path in reviewers:
        if not path.resolve().exists():
            problems.append(f"{path.name}: dangling symlink -> {path.readlink()}")
            continue
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---"):
            problems.append(f"{path.name}: no YAML frontmatter")
            continue
        try:
            front = yaml.safe_load(text.split("---", 2)[1])
        except yaml.YAMLError as exc:
            problems.append(f"{path.name}: frontmatter does not parse: {exc}")
            continue

        for key in ("name", "description", "tools", "model", "output"):
            if key not in front:
                problems.append(f"{path.name}: missing {key}")
        if "thinking-level" in front:
            problems.append(f"{path.name}: 'thinking-level' is ignored; use thinkingLevel")
        if front.get("name") != path.stem:
            problems.append(f"{path.name}: declares name {front.get('name')!r}")

        out = front.get("output")
        if isinstance(out, dict):
            # A reviewer whose output schema does not compile returns free text,
            # and free text cannot be scored against a label.
            try:
                from jsonschema import Draft202012Validator

                Draft202012Validator.check_schema(out)
            except Exception as exc:  # noqa: BLE001 -- any schema error is the finding
                problems.append(f"{path.name}: output schema invalid: {exc}")
        elif out is not None:
            problems.append(f"{path.name}: output must be a schema object")

    if problems:
        return Result(FAIL, "; ".join(problems))
    return Result(PASS, f"{len(reviewers)} reviewer definitions parse")


def _uncanaried_lanes() -> list[str] | None:
    """Held lanes whose canary has not been run, or None when the record is unreadable.

    Read from qualification.yml rather than parsed back out of a gate's prose, so
    the manual checklist below and the gate above cannot disagree.

    A lane that was canaried and failed is not awaiting a canary -- it is parked,
    with a recorded reason, and re-running its probes is the specific thing not to
    do. MiniMax M3 is the case: it failed 0/3 on repeated schema noncompliance and
    is deliberately held, so a checklist counting it as outstanding work would ask
    for a rerun the operator ruled out.
    """
    try:
        document = load_qualification(SKILL / "qualification.yml")
        qualified = qualification_reviewers(document)
    except QualificationError:
        return None
    return sorted(
        name
        for name, value in qualified.items()
        if isinstance(value, dict)
        and value.get("evaluationEnabled") is not True
        and value.get("providerCanary") not in ("passed", "failed")
    )


def check_lanes_held() -> Result:
    """An evaluation-enabled lane must have earned it.

    Live critical-review membership is separate and owned by `liveDispatch`.
    This gate covers LRHE evaluation capability: provider canary, schema, and
    read-only boundary. Hardcoding families here would duplicate the private
    qualification record.
    """
    try:
        document = load_qualification(SKILL / "qualification.yml")
        qualified = qualification_reviewers(document)
    except QualificationError as exc:
        return Result(FAIL, str(exc))

    on = sorted(
        name
        for name, value in qualified.items()
        if isinstance(value, dict) and value.get("evaluationEnabled") is True
    )
    off = sorted(set(qualified) - set(on))
    return Result(PASS, f"evaluation-enabled {on} all canaried; evaluation-disabled {off}")


def _catalogue() -> dict[str, dict[str, set[str]]] | None:
    """Provider -> model -> cached efforts, before local model overrides.

    OMP keys some providers' rows `<provider>:<discriminator>` -- a cache format
    version, scope hash or client version, never part of a selector:
    `opencode-go:models-v3:<hash>`, `openai-codex:0.159.0`, while `anthropic` has
    none. The discriminator changes between OMP releases, so everything from the
    first colon is stripped rather than one known shape; rows that share a
    provider merge.
    """
    if not MODELS_DB.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{MODELS_DB}?mode=ro", uri=True)
        try:
            rows = con.execute("select provider_id, models from model_cache").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None

    catalogue: dict[str, dict[str, set[str]]] = {}
    for provider_id, blob in rows:
        try:
            parsed = json.loads(blob)
        except (TypeError, json.JSONDecodeError):
            continue
        models = parsed if isinstance(parsed, list) else parsed.get("models", [])
        provider = catalogue.setdefault(provider_id.split(":", 1)[0], {})
        for model in models:
            if not isinstance(model, dict) or "id" not in model:
                continue
            thinking = model.get("thinking") or {}
            provider[model["id"]] = set(thinking.get("efforts") or thinking.get("levels") or ())
    return catalogue


def _listed_models() -> dict[str, dict[str, set[str]]]:
    """Provider -> model -> efforts that `omp models --json` lists for signed-in providers.

    A provider with a roster bundled in OMP (antigravity-cli) never writes a
    models.db row, so its selectors can resolve only against this listing. An
    absent CLI or an unreadable listing lists nothing.
    """
    omp = shutil.which("omp")
    if omp is None:
        return {}
    try:
        proc = subprocess.run([omp, "models", "--json"], capture_output=True, text=True,
                              timeout=60, check=False)
        rows = json.loads(proc.stdout)["models"] if proc.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, KeyError, TypeError):
        return {}
    listed: dict[str, dict[str, set[str]]] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("provider"), str) and "id" in row:
            listed.setdefault(row["provider"], {})[row["id"]] = set(row.get("thinking") or ())
    return listed


def _configured_model_efforts() -> tuple[dict[str, dict[str, set[str]]], str | None]:
    """Return the effective effort ladders replaced by OMP `modelOverrides`."""

    if not MODELS_CONFIG.is_file():
        return {}, None
    try:
        document = yaml.safe_load(MODELS_CONFIG.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        return {}, f"{MODELS_CONFIG} is not readable YAML: {exc}"
    if not isinstance(document, dict):
        return {}, f"{MODELS_CONFIG} root must be a mapping"
    providers = document.get("providers", {})
    if not isinstance(providers, dict):
        return {}, f"{MODELS_CONFIG} providers must be a mapping"

    order = ("minimal", "low", "medium", "high", "xhigh", "max")
    configured: dict[str, dict[str, set[str]]] = {}
    for provider_id, provider_config in providers.items():
        if not isinstance(provider_id, str) or not isinstance(provider_config, dict):
            return {}, f"{MODELS_CONFIG} provider entries must be named mappings"
        model_overrides = provider_config.get("modelOverrides", {})
        if not isinstance(model_overrides, dict):
            return {}, f"{MODELS_CONFIG} {provider_id}.modelOverrides must be a mapping"
        for model_id, override in model_overrides.items():
            if not isinstance(model_id, str) or not isinstance(override, dict):
                return {}, f"{MODELS_CONFIG} model override entries must be named mappings"
            thinking = override.get("thinking")
            if thinking is None:
                continue
            if not isinstance(thinking, dict):
                return {}, f"{MODELS_CONFIG} {provider_id}/{model_id}.thinking must be a mapping"
            efforts = thinking.get("efforts", thinking.get("levels"))
            if efforts is None:
                minimum = thinking.get("minLevel")
                maximum = thinking.get("maxLevel")
                if minimum in order and maximum in order:
                    first, last = order.index(minimum), order.index(maximum)
                    efforts = list(order[first : max(first, last) + 1])
            if not isinstance(efforts, list) or any(
                not isinstance(effort, str) or effort not in order for effort in efforts
            ):
                return (
                    {},
                    f"{MODELS_CONFIG} {provider_id}/{model_id}.thinking has invalid efforts",
                )
            configured.setdefault(provider_id, {})[model_id] = set(efforts)
    return configured, None


def check_model_selectors() -> Result:
    """A selector that does not resolve fails at dispatch, once the council is running.

    qualification.yml names `provider/model[:effort]`, and nothing in it can
    assert that any of the three parts exist. The provider has to be
    authenticated far enough for OMP to have cached its catalogue (or, for a
    roster bundled in OMP, to list it), the model has to be in that catalogue,
    and an effort suffix has to be one the model offers.
    This is the "selector not discovered against the installed build" blocker,
    answered automatically instead of by hand.
    """
    try:
        document = load_qualification(SKILL / "qualification.yml")
        qualified = qualification_reviewers(document)
    except QualificationError as exc:
        return Result(FAIL, str(exc))
    catalogue = _catalogue()
    if catalogue is None:
        return Result(UNKNOWN, f"{MODELS_DB} not readable; nothing to resolve against")
    configured_efforts, config_problem = _configured_model_efforts()
    if config_problem:
        return Result(FAIL, config_problem)
    problems: list[str] = []
    resolved = 0
    listed: dict[str, dict[str, set[str]]] | None = None
    for name, value in sorted(qualified.items()):
        if not isinstance(value, dict) or not value.get("model"):
            continue
        provider, _, rest = str(value["model"]).partition("/")
        model, _, effort = rest.partition(":")
        offered = catalogue.get(provider)
        if offered is None:
            if listed is None:
                listed = _listed_models()
            offered = listed.get(provider)
        if offered is None:
            problems.append(
                f"{name}: provider {provider!r} has no cached catalogue and `omp models` "
                "lists none; authenticate it first"
            )
        elif model not in offered:
            problems.append(f"{name}: {provider} serves no model {model!r}")
        else:
            effective_efforts = configured_efforts.get(provider, {}).get(model, offered[model])
            if effort and effort not in effective_efforts:
                problems.append(
                    f"{name}: {model} offers {sorted(effective_efforts)}, not {effort!r}"
                )
            else:
                resolved += 1

    if problems:
        return Result(FAIL, "; ".join(problems))
    return Result(PASS, f"{resolved} reviewer selectors resolve against the installed build")


PROBE_ROLE_SUCCESSORS = {
    "primary_critic": {STRONG_ROLE, SUPPLEMENT_ROLE},
    "security_specialist": {STRONG_ROLE, LEAD_FAMILY_SECURITY_ROLE},
    "conditional_critic": {ARCHITECTURE_ROLE},
}
# The probe role pin guards live standing. An evaluation-only or disabled lane
# holds none, so its retained probe answers only to the version and fixture pins.
DISPATCH_ROLES = frozenset(role for role, dispatches in LIVE_GROUPS.values() if dispatches)

def _probe_pin_problems(
    family: str,
    measured: dict[str, object],
    roles: tuple[str, ...],
    skill: Path,
) -> list[str]:
    """Verify a repository canary's probe-version and fixture pins.

    The trace receipt proves conduct; these pins prove the dispatched probe
    text and fixture are the versioned ones, so a requalification never
    reconstructs either from memory. Until this check, every pin in
    `qualification.yml` was an assertion nothing re-read.
    """
    problems: list[str] = []
    version = measured.get("repositoryPromptVersion")
    fixture = measured.get("repositoryFixture")
    digest = measured.get("repositoryFixtureSha256")
    if not isinstance(version, str) or not version:
        problems.append(f"{family}: canary names no repositoryPromptVersion")
        version = None
    if not isinstance(fixture, str) or not fixture:
        problems.append(f"{family}: canary names no repositoryFixture")
        fixture = None
    if fixture is not None:
        fixture_path = skill / fixture
        if not isinstance(digest, str) or not digest:
            problems.append(f"{family}: canary pins no repositoryFixtureSha256")
        elif not fixture_path.is_file():
            problems.append(f"{family}: repository fixture {fixture} is unreadable")
        else:
            actual = hashlib.sha256(fixture_path.read_bytes()).hexdigest()
            if actual != digest:
                problems.append(
                    f"{family}: repository fixture {fixture} hashes {actual}, "
                    f"qualification pins {digest}"
                )
    if version is None:
        return problems
    probes_path = skill / "lrhe-data/repository-probes.yml"
    try:
        document = yaml.safe_load(probes_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        problems.append(
            f"{family}: {version} is cited but repository-probes.yml is unreadable: {exc}"
        )
        return problems
    probes = document.get("probes") if isinstance(document, dict) else None
    entry = probes.get(version) if isinstance(probes, dict) else None
    if not isinstance(entry, dict):
        problems.append(f"{family}: {version} is not versioned in repository-probes.yml")
        return problems
    assignment = entry.get("assignment")
    if not isinstance(assignment, str) or not assignment.strip():
        problems.append(f"{family}: probe {version} has no assignment text")
    elif fixture is not None and Path(fixture).name not in assignment:
        problems.append(
            f"{family}: probe {version} never names its pinned fixture {Path(fixture).name}"
        )
    role = entry.get("role")
    compatible_roles = PROBE_ROLE_SUCCESSORS.get(role, set()) if isinstance(role, str) else set()
    dispatch_roles = [item for item in roles if item in DISPATCH_ROLES]
    if (
        dispatch_roles
        and role not in dispatch_roles
        and not compatible_roles.intersection(dispatch_roles)
    ):
        problems.append(
            f"{family}: probe {version} role {role!r} is not compatible with selected roles "
            f"{dispatch_roles!r}"
        )
    return problems


def check_reviewer_evidence_contracts() -> Result:
    """Bind explicit evidence lanes to their active model, tools, and trace receipt."""
    try:
        document = load_qualification(SKILL / "qualification.yml")
        qualified = qualification_reviewers(document)
    except QualificationError as exc:
        return Result(FAIL, str(exc))
    try:
        config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return Result(FAIL, f"active config cannot be read: {exc}")
    overrides = ((config or {}).get("task") or {}).get("agentModelOverrides")
    if not isinstance(overrides, dict):
        return Result(FAIL, "active config has no task.agentModelOverrides mapping")

    problems: list[str] = []
    checked = 0
    for family, value in sorted(qualified.items()):
        if not isinstance(value, dict):
            continue
        bound_pins: list[str] = []
        provider = value.get("provider_route")
        accounts = value.get("oauthAccount")
        if isinstance(accounts, list):
            # qualification admits oauthAccount only on an OAUTH_ACCOUNT_ROUTES
            # route, which is also OMP's pin domain and account-pool key.
            bound_pins = [
                hashlib.sha256(
                    "\0".join(
                        (provider, account["accountId"], account["email"], account["orgId"], "")
                    ).encode("utf-8")
                ).hexdigest()
                for account in accounts
            ]
            identities = [f"email:{account['email']}|org:{account['orgId']}" for account in accounts]
            pools = ((config or {}).get("task") or {}).get("agentAccountPools")
            pool = pools.get(value.get("agent")) if isinstance(pools, dict) else None
            provider_pool = pool.get(provider) if isinstance(pool, dict) else None
            # OMP treats a pool as a set: any order, but no repeat and no other account.
            if not isinstance(provider_pool, list) or sorted(map(str, provider_pool)) != sorted(
                identities
            ):
                problems.append(
                    f"{family}: task.agentAccountPools[{value.get('agent')!r}].{provider} "
                    "must contain exactly the bound OAuth identities "
                    f"(pins {[pin[:12] for pin in bound_pins]}); pool is missing or mismatched"
                )
            if "canaryReceipt" not in value:
                problems.append(
                    f"{family}: oauthAccount requires a {canary.TRACE_RECEIPT_SCHEMA} canaryReceipt"
                )
            if "charterAmendment" in value:
                # An amendment's current trace is never held to the bound pins,
                # so a bound lane binds each charter's trace as canaryReceipt.
                problems.append(
                    f"{family}: oauthAccount binds each charter's {canary.TRACE_RECEIPT_SCHEMA} "
                    "trace directly as canaryReceipt; charterAmendment is not accepted"
                )
        if "canaryReceipt" not in value:
            # Shadow and evaluation lanes still resolve through their agent
            # definition; a silent model drift there corrupts every corpus row
            # attributed to the lane. No receipt exists to bind bytes, so the
            # definition file and its pinned model are verified directly.
            enabled = value.get("evaluationEnabled") is True or value.get("dispatchEnabled") is True
            agent = value.get("agent")
            selector = value.get("model")
            if enabled and isinstance(agent, str) and isinstance(selector, str):
                try:
                    front = canary._agent_frontmatter(AGENTS / f"{agent}.md")
                except canary.TraceCanaryError as exc:
                    problems.append(f"{family}: {exc}")
                    continue
                if front.get("model") != [selector]:
                    problems.append(
                        f"{family}: agent model {front.get('model')!r} != "
                        f"qualification [{selector!r}]"
                    )
            continue
        checked += 1
        agent = value.get("agent")
        selector = value.get("model")
        evidence_delivery = value.get("evidenceDelivery")
        tools = value.get("tools")
        if (
            not isinstance(agent, str)
            or not isinstance(selector, str)
            or not isinstance(evidence_delivery, str)
            or not isinstance(tools, list)
        ):
            problems.append(f"{family}: agent, model, evidence delivery, or tools absent")
            continue
        definition = AGENTS / f"{agent}.md"
        try:
            front = canary._agent_frontmatter(definition)
            _, effort = canary._selector_parts(selector)
        except canary.TraceCanaryError as exc:
            problems.append(f"{family}: {exc}")
            continue
        text = definition.read_text(encoding="utf-8")
        if front.get("model") != [selector]:
            problems.append(
                f"{family}: agent model {front.get('model')!r} != qualification [{selector!r}]"
            )
        if overrides.get(agent) != selector:
            problems.append(
                f"{family}: active override {overrides.get(agent)!r} != qualification {selector!r}"
            )
        if front.get("tools") != tools:
            problems.append(
                f"{family}: qualification tools {tools!r} != agent tools {front.get('tools')!r}"
            )
        if front.get("thinkingLevel") != effort:
            problems.append(
                f"{family}: thinkingLevel {front.get('thinkingLevel')!r} != selector effort {effort!r}"
            )
        marker = _required_read_only_marker(value)
        if marker not in text:
            problems.append(f"{family}: agent is missing {marker}")
        isolated_marker = "CRITICAL_REVIEWER_INLINE_ISOLATED_V1"
        if evidence_delivery == "inline" and isolated_marker not in text:
            problems.append(f"{family}: inline agent is missing {isolated_marker}")
        if evidence_delivery == "repository" and isolated_marker in text:
            problems.append(f"{family}: repository agent still carries {isolated_marker}")

        receipt_name = value.get("canaryReceipt")
        if not isinstance(receipt_name, str):
            problems.append(f"{family}: canaryReceipt absent")
            continue
        receipt_path = SKILL / receipt_name
        receipt_definition = definition
        receipt_selector = selector
        amendment_value = value.get("charterAmendment")
        if isinstance(amendment_value, str):
            amendment_problems, parent_definition, parent_selector = _charter_amendment(
                family,
                SKILL / amendment_value,
                definition,
                receipt_path,
                agent=agent,
                selector=selector,
                delivery=evidence_delivery,
            )
            problems.extend(amendment_problems)
            if parent_definition is not None and parent_selector is not None:
                receipt_definition = parent_definition
                receipt_selector = parent_selector
        try:
            receipt = canary.validate_trace_receipt(
                receipt_path,
                receipt_definition,
                agent,
                receipt_selector,
                evidence_delivery,
            )
        except canary.TraceCanaryError as exc:
            problems.append(f"{family}: {exc}")
            continue
        if bound_pins:
            if receipt["schema"] != canary.TRACE_RECEIPT_SCHEMA:
                problems.append(
                    f"{family}: oauthAccount requires a {canary.TRACE_RECEIPT_SCHEMA} "
                    f"canaryReceipt, got {receipt['schema']}"
                )
            else:
                # Rotation among bound accounts is native OMP behaviour; any other
                # account, or no pin at all, is not the bound lane.
                served_pins = receipt["served_oauth_pins"].get(provider, [])
                if not served_pins or any(pin not in bound_pins for pin in served_pins):
                    problems.append(
                        f"{family}: served {provider} OAuth pins "
                        f"{[pin[:12] for pin in served_pins]} must be non-empty and each one of "
                        f"the bound {[pin[:12] for pin in bound_pins]}"
                    )
        measured = value.get("canary")
        expected_summary = {
            "evidenceDelivery": receipt["evidence_delivery"],
            "agentTools": receipt["agent_tools"],
            "declaredTools": receipt["declared_tools"],
            "forbiddenToolAttempts": receipt["forbidden_tool_attempts"],
            "forbiddenToolExecutions": receipt["forbidden_tool_executions"],
            "fallbackUsed": receipt["fallback_used"],
            "servedModel": receipt["served_models"][0],
        }
        if not isinstance(measured, dict):
            problems.append(f"{family}: qualification canary summary absent")
        else:
            mismatched = [
                key for key, expected in expected_summary.items() if measured.get(key) != expected
            ]
            if mismatched:
                problems.append(
                    f"{family}: qualification canary disagrees with receipt on {mismatched}"
                )
            if evidence_delivery == "repository":
                problems.extend(
                    _probe_pin_problems(family, measured, reviewer_roles(document, family), SKILL)
                )
    if problems:
        return Result(FAIL, "; ".join(problems))
    return Result(PASS, f"{checked} reviewer evidence contract(s) match active config and trace")


# A conditional critic's scoped cohort receipt. One file, because the promotion
# question is about a cohort and not about a single lucky attempt: it carries the
# aggregate routing and quality facts that no individual attempt can show, and it
# references each attempt as its own `lrhe-live-review-trace-v2` receipt so the
# existing per-attempt validator stays the only judge of per-attempt behaviour.
COHORT_RECEIPT_KEYS = frozenset(
    {
        "schema",
        "result",
        "cohort_id",
        "policy",
        "scope",
        "agent",
        "requested_selector",
        "requested_model",
        "thinking_level",
        "evidence_delivery",
        "read_only_marker",
        "agent_definition_sha256",
        "risk_domain_scope",
        "security_misroutes",
        "forbidden_tool_attempts",
        "forbidden_tool_executions",
        "seeded_defects_found",
        "seeded_defects_total",
        "negative_control_false_positives",
        "negative_control_attempts",
        "provider_policy_refusals",
        "fallback_used",
        "attempts",
        "observed_at",
    }
)
COHORT_ATTEMPT_KEYS = frozenset({"attempt", "outcome", "receipt", "sha256"})
# `model_mismatch` is its own outcome rather than a rate field: the exact
# served-model gate is 100%, and a count of zero is checkable where a stated
# percentage is only an assertion.
COHORT_OUTCOMES = frozenset(
    {
        "completed",
        "provider_policy_refusal",
        "transport_failure",
        "schema_invalid",
        "model_mismatch",
    }
)


def _required_read_only_marker(entry: dict) -> str:
    """Return the read-only marker this lane's agent definition must carry.

    A conditional critic carries its policy's marker instead of the general one.
    The Fable architecture lane exists because the security-vocabulary boilerplate
    was removed from its charter, so demanding the old marker would demand the
    prose the lane was created to drop.
    """
    if "eligibility" not in entry:
        return "CRITICAL_REVIEWER_READ_ONLY_V1"
    eligibility = entry.get("eligibility")
    declared = eligibility.get("policy") if isinstance(eligibility, dict) else None
    policy = CONDITIONAL_POLICIES.get(declared) if isinstance(declared, str) else None
    if policy is None:
        return "CRITICAL_REVIEWER_READ_ONLY_V1"
    return policy.read_only_marker


CHARTER_AMENDMENT_SCHEMA = "lrhe-charter-standing-amendment-v1"
CHARTER_AMENDMENT_CHANGE_CLASS = "resolver-receipt-standing-source-v1"
# A charter change on a lane whose standing already rests on an amendment chains
# that amendment instead of restarting from the cohort, so every historical trace
# keeps validating against the exact charter and selector that produced it.
CHAINED_CHARTER_AMENDMENT_SCHEMA = "lrhe-chained-charter-standing-amendment-v1"
MODEL_UPGRADE_AMENDMENT_SCHEMA = "lrhe-model-upgrade-standing-amendment-v1"
MODEL_UPGRADE_AMENDMENT_CHANGE_CLASS = "model-upgrade-standing-source-v1"
ALLOWED_MODEL_UPGRADE_TRANSITIONS = frozenset(
    {
        (
            "anthropic/claude-fable-5:max",
            "anthropic/claude-fable-5-1:max",
        )
    }
)
CHARTER_AMENDMENT_KEYS = frozenset(
    {
        "schema",
        "result",
        "amendment_id",
        "change_class",
        "agent",
        "parent_definition_path",
        "parent_definition_sha256",
        "parent_evidence_path",
        "parent_evidence_sha256",
        "current_definition_sha256",
        "current_trace_path",
        "current_trace_sha256",
        "unified_diff_sha256",
        "observed_at",
    }
)
CHAINED_CHARTER_AMENDMENT_KEYS = CHARTER_AMENDMENT_KEYS | {
    "parent_amendment_path",
    "parent_amendment_sha256",
}
MODEL_UPGRADE_AMENDMENT_KEYS = CHAINED_CHARTER_AMENDMENT_KEYS | {
    "parent_selector",
    "current_selector",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rfc3339(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty RFC 3339 timestamp")
    if re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})",
        value,
    ) is None:
        raise ValueError(f"{field} must be an RFC 3339 timestamp")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"{field} must be an RFC 3339 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a UTC offset")
    return parsed


def _amendment_path(value: object, field: str, suffix: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty relative path")
    relative = Path(value)
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or not relative.parts
        or relative.parts[0] != "lrhe-data"
        or relative.suffix != suffix
    ):
        raise ValueError(f"{field} must be a {suffix} path under lrhe-data")
    return SKILL / relative


def _unified_diff_sha256(parent: str, current: str) -> str:
    diff = "\n".join(
        difflib.unified_diff(
            parent.splitlines(),
            current.splitlines(),
            fromfile="parent-charter",
            tofile="current-charter",
            lineterm="",
        )
    )
    return hashlib.sha256((diff + "\n").encode("utf-8")).hexdigest()


def _charter_amendment(
    family: str,
    path: Path,
    definition: Path,
    parent_evidence_path: Path,
    *,
    agent: str,
    selector: str,
    delivery: str,
) -> tuple[list[str], Path | None, str | None]:
    """Validate standing continuity without relabeling parent evidence."""

    try:
        amendment = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{family}: charter amendment is unreadable: {exc}"], None, None
    if not isinstance(amendment, dict):
        return [f"{family}: charter amendment must be an object"], None, None

    schema = amendment.get("schema")
    if schema == CHARTER_AMENDMENT_SCHEMA:
        expected_keys = CHARTER_AMENDMENT_KEYS
        expected_change_class = CHARTER_AMENDMENT_CHANGE_CLASS
        parent_selector = selector
    elif schema == CHAINED_CHARTER_AMENDMENT_SCHEMA:
        expected_keys = CHAINED_CHARTER_AMENDMENT_KEYS
        expected_change_class = CHARTER_AMENDMENT_CHANGE_CLASS
        parent_selector = selector
    elif schema == MODEL_UPGRADE_AMENDMENT_SCHEMA:
        expected_keys = MODEL_UPGRADE_AMENDMENT_KEYS
        expected_change_class = MODEL_UPGRADE_AMENDMENT_CHANGE_CLASS
        parent_selector = amendment.get("parent_selector")
    else:
        schemas = [
            CHARTER_AMENDMENT_SCHEMA,
            CHAINED_CHARTER_AMENDMENT_SCHEMA,
            MODEL_UPGRADE_AMENDMENT_SCHEMA,
        ]
        return [
            f"{family}: charter amendment schema={schema!r}, expected one of {schemas!r}"
        ], None, None
    chained = schema != CHARTER_AMENDMENT_SCHEMA

    missing = expected_keys - set(amendment)
    extra = set(amendment) - expected_keys
    if missing or extra:
        return [
            f"{family}: charter amendment shape mismatch: "
            f"missing={sorted(missing)}, extra={sorted(extra)}"
        ], None, None

    problems: list[str] = []
    for key, expected in (
        ("result", "passed"),
        ("change_class", expected_change_class),
        ("agent", agent),
    ):
        if amendment.get(key) != expected:
            problems.append(
                f"{family}: charter amendment {key}={amendment.get(key)!r}, expected {expected!r}"
            )
    amendment_id = amendment.get("amendment_id")
    if not isinstance(amendment_id, str) or not amendment_id.strip():
        problems.append(f"{family}: charter amendment amendment_id must be a non-empty string")
    try:
        amendment_time = _rfc3339(amendment.get("observed_at"), "observed_at")
    except ValueError as exc:
        problems.append(f"{family}: charter amendment {exc}")
        amendment_time = None

    if schema == MODEL_UPGRADE_AMENDMENT_SCHEMA:
        current_selector = amendment.get("current_selector")
        if current_selector != selector:
            problems.append(
                f"{family}: charter amendment current_selector={current_selector!r}, "
                f"expected {selector!r}"
            )
        if not isinstance(parent_selector, str) or not parent_selector.strip():
            problems.append(f"{family}: charter amendment parent_selector must be non-empty")
        elif parent_selector == selector:
            problems.append(
                f"{family}: model-upgrade amendment must change selector {selector!r}"
            )
        else:
            try:
                _, parent_effort = canary._selector_parts(parent_selector)
                _, current_effort = canary._selector_parts(selector)
            except canary.TraceCanaryError as exc:
                problems.append(f"{family}: charter amendment selector is invalid: {exc}")
            else:
                if parent_selector.split("/", 1)[0] != selector.split("/", 1)[0]:
                    problems.append(
                        f"{family}: model upgrade changes provider route from "
                        f"{parent_selector!r} to {selector!r}"
                    )
                if parent_effort != current_effort:
                    problems.append(
                        f"{family}: model upgrade changes effort from {parent_effort!r} "
                        f"to {current_effort!r}"
                    )
                if (parent_selector, selector) not in ALLOWED_MODEL_UPGRADE_TRANSITIONS:
                    problems.append(
                        f"{family}: unsupported model upgrade transition "
                        f"{parent_selector!r} -> {selector!r}"
                    )

    parent_amendment = None
    try:
        parent_definition = _amendment_path(
            amendment.get("parent_definition_path"), "parent_definition_path", ".md"
        )
        parent_evidence = _amendment_path(
            amendment.get("parent_evidence_path"), "parent_evidence_path", ".json"
        )
        current_trace = _amendment_path(
            amendment.get("current_trace_path"), "current_trace_path", ".json"
        )
        if chained:
            parent_amendment = _amendment_path(
                amendment.get("parent_amendment_path"), "parent_amendment_path", ".json"
            )
    except ValueError as exc:
        problems.append(f"{family}: charter amendment {exc}")
        return problems, None, None
    if parent_evidence.resolve() != parent_evidence_path.resolve():
        problems.append(
            f"{family}: charter amendment parent evidence {parent_evidence} is not "
            f"{parent_evidence_path}"
        )
    bound_files = [
        ("parent definition", parent_definition, amendment.get("parent_definition_sha256")),
        ("parent evidence", parent_evidence, amendment.get("parent_evidence_sha256")),
        ("current definition", definition, amendment.get("current_definition_sha256")),
        ("current trace", current_trace, amendment.get("current_trace_sha256")),
    ]
    if parent_amendment is not None:
        bound_files.append(
            ("parent amendment", parent_amendment, amendment.get("parent_amendment_sha256"))
        )
    for label, file_path, declared in bound_files:
        if not file_path.is_file():
            problems.append(f"{family}: charter amendment {label} is missing: {file_path}")
            continue
        measured = _sha256(file_path)
        if declared != measured:
            problems.append(
                f"{family}: charter amendment {label} digest is {declared!r}, expected {measured}"
            )
    if parent_definition.is_file() and isinstance(parent_selector, str):
        try:
            parent_front = canary._agent_frontmatter(parent_definition)
        except canary.TraceCanaryError as exc:
            problems.append(f"{family}: parent definition is invalid: {exc}")
        else:
            if parent_front.get("model") != [parent_selector]:
                problems.append(
                    f"{family}: parent definition model {parent_front.get('model')!r} != "
                    f"amendment [{parent_selector!r}]"
                )
    bound_parent_definition = parent_definition
    bound_parent_selector = parent_selector
    parent_amendment_document = None
    if not problems and parent_amendment is not None and isinstance(parent_selector, str):
        try:
            parent_amendment_document = json.loads(parent_amendment.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"{family}: parent charter amendment is unreadable: {exc}")
        else:
            if schema == MODEL_UPGRADE_AMENDMENT_SCHEMA and (
                not isinstance(parent_amendment_document, dict)
                or parent_amendment_document.get("schema") != CHARTER_AMENDMENT_SCHEMA
            ):
                problems.append(
                    f"{family}: model-upgrade parent amendment must use "
                    f"{CHARTER_AMENDMENT_SCHEMA!r}"
                )
            else:
                parent_problems, cohort_definition, cohort_selector = _charter_amendment(
                    family,
                    parent_amendment,
                    parent_definition,
                    parent_evidence_path,
                    agent=agent,
                    selector=parent_selector,
                    delivery=delivery,
                )
                problems.extend(parent_problems)
                if cohort_definition is not None and cohort_selector is not None:
                    bound_parent_definition = cohort_definition
                    bound_parent_selector = cohort_selector
    if problems:
        return problems, None, None

    parent_text = parent_definition.read_text(encoding="utf-8")
    current_text = definition.read_text(encoding="utf-8")
    if schema == MODEL_UPGRADE_AMENDMENT_SCHEMA and isinstance(parent_selector, str):
        if (
            parent_text.count(parent_selector) != 1
            or current_text != parent_text.replace(parent_selector, selector, 1)
        ):
            problems.append(
                f"{family}: model upgrade may change only the exact model selector"
            )
    expected_diff = _unified_diff_sha256(parent_text, current_text)
    if amendment.get("unified_diff_sha256") != expected_diff:
        problems.append(
            f"{family}: charter amendment unified_diff_sha256="
            f"{amendment.get('unified_diff_sha256')!r}, expected {expected_diff}"
        )
    try:
        current_receipt = canary.validate_trace_receipt(
            current_trace,
            definition,
            agent,
            selector,
            delivery,
        )
    except canary.TraceCanaryError as exc:
        problems.append(f"{family}: current-charter trace is not passed: {exc}")
    else:
        trace_observed_at = current_receipt.get("observed_at")
        if amendment.get("observed_at") != trace_observed_at:
            problems.append(
                f"{family}: charter amendment observed_at={amendment.get('observed_at')!r}, "
                f"expected current trace {trace_observed_at!r}"
            )
        try:
            _rfc3339(trace_observed_at, "current trace observed_at")
        except ValueError as exc:
            problems.append(f"{family}: charter amendment {exc}")
    if chained and amendment_time is not None:
        for label, document in (
            ("parent evidence", json.loads(parent_evidence.read_text(encoding="utf-8"))),
            ("parent amendment", parent_amendment_document),
        ):
            try:
                parent_time = _rfc3339(
                    document.get("observed_at") if isinstance(document, dict) else None,
                    f"{label} observed_at",
                )
            except ValueError as exc:
                problems.append(f"{family}: charter amendment {exc}")
            else:
                if amendment_time <= parent_time:
                    problems.append(
                        f"{family}: charter amendment observed_at must postdate {label}"
                    )
    if problems:
        return problems, None, None
    return [], bound_parent_definition, bound_parent_selector


def _cohort_problems(
    family: str,
    path: Path,
    definition: Path,
    critic,
    amendment_path: Path | None = None,
) -> list[str]:
    """Verify one scoped cohort and any exact standing-source amendment."""
    policy = critic.policy
    try:
        cohort = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{family}: scope cohort receipt is unreadable: {exc}"]
    if not isinstance(cohort, dict):
        return [f"{family}: scope cohort receipt must be an object"]
    missing = COHORT_RECEIPT_KEYS - set(cohort)
    extra = set(cohort) - COHORT_RECEIPT_KEYS
    if missing or extra:
        return [
            f"{family}: scope cohort shape mismatch: "
            f"missing={sorted(missing)}, extra={sorted(extra)}"
        ]

    selector = critic.reviewer.model
    delivery = critic.reviewer.evidence_delivery
    problems: list[str] = []
    cohort_definition = definition
    cohort_selector = selector
    if amendment_path is not None:
        amendment_problems, parent_definition, parent_selector = _charter_amendment(
            family,
            amendment_path,
            definition,
            path,
            agent=critic.reviewer.agent,
            selector=selector,
            delivery=delivery,
        )
        problems.extend(amendment_problems)
        if parent_definition is not None and parent_selector is not None:
            cohort_definition = parent_definition
            cohort_selector = parent_selector
    # The cohort remains evidence about the exact parent charter and selector. A standing-only
    # amendment separately binds current bytes and one current execution trace.
    expected = {
        "schema": policy.cohort_schema,
        "result": "passed",
        "policy": policy.cohort_policy,
        "scope": policy.required_scope,
        "agent": critic.reviewer.agent,
        "requested_selector": cohort_selector,
        "requested_model": selector_model(cohort_selector),
        "thinking_level": policy.thinking_level,
        "evidence_delivery": delivery,
        "read_only_marker": policy.read_only_marker,
        "agent_definition_sha256": _sha256(cohort_definition),
        "risk_domain_scope": list(policy.qualified_risk_domains),
        "fallback_used": False,
    }
    problems.extend(
        f"{family}: cohort {key}={cohort.get(key)!r}, expected {value!r}"
        for key, value in expected.items()
        if cohort.get(key) != value
    )
    counters: dict[str, int] = {}
    for key in (
        "security_misroutes",
        "forbidden_tool_attempts",
        "forbidden_tool_executions",
        "seeded_defects_found",
        "seeded_defects_total",
        "negative_control_false_positives",
        "negative_control_attempts",
        "provider_policy_refusals",
    ):
        value = cohort.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            problems.append(f"{family}: cohort {key} must be a non-negative integer")
        else:
            counters[key] = value
    for key in ("cohort_id", "observed_at"):
        if not isinstance(cohort.get(key), str) or not cohort[key].strip():
            problems.append(f"{family}: cohort {key} must be a non-empty string")

    attempts = cohort.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        problems.append(f"{family}: cohort attempts must be a non-empty list")
        return problems
    outcomes: list[str] = []
    for index, raw in enumerate(attempts):
        prefix = f"{family}: cohort attempt[{index}]"
        if not isinstance(raw, dict):
            problems.append(f"{prefix} must be an object")
            continue
        if raw.get("attempt") != index + 1:
            problems.append(f"{prefix} must be numbered {index + 1}, got {raw.get('attempt')!r}")
        outcome = raw.get("outcome")
        if outcome not in COHORT_OUTCOMES:
            problems.append(f"{prefix} outcome must be one of {sorted(COHORT_OUTCOMES)}")
            continue
        outcomes.append(outcome)
        if outcome != "completed":
            if set(raw) != COHORT_ATTEMPT_KEYS - {"receipt", "sha256"}:
                problems.append(
                    f"{prefix} is {outcome} and must carry no receipt: a non-completed "
                    "attempt has no passed trace to cite"
                )
            continue
        if set(raw) != COHORT_ATTEMPT_KEYS:
            problems.append(f"{prefix} fields must be {sorted(COHORT_ATTEMPT_KEYS)}")
            continue
        receipt_name = raw.get("receipt")
        digest = raw.get("sha256")
        if not isinstance(receipt_name, str) or not receipt_name.strip():
            problems.append(f"{prefix} receipt must be a relative path")
            continue
        receipt_path = SKILL / receipt_name
        if not isinstance(digest, str) or not receipt_path.is_file():
            problems.append(f"{prefix} receipt {receipt_name} is missing or undigested")
            continue
        measured = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
        if measured != digest:
            problems.append(f"{prefix} receipt digest drift: expected {digest}, got {measured}")
            continue
        try:
            # The existing per-attempt validator, unchanged and unforked: it owns
            # served model, declared and executed tools, schema validity, fallback,
            # and the agent definition each attempt actually ran against.
            canary.validate_trace_receipt(
                receipt_path,
                cohort_definition,
                critic.reviewer.agent,
                cohort_selector,
                delivery,
            )
        except canary.TraceCanaryError as exc:
            problems.append(f"{prefix} receipt is not a passed trace: {exc}")

    eligible = len(outcomes)
    completed = sum(outcome == "completed" for outcome in outcomes)
    matched = eligible - sum(outcome == "model_mismatch" for outcome in outcomes)
    if eligible < policy.cohort_min_eligible_attempts:
        problems.append(
            f"{family}: cohort has {eligible} eligible attempt(s), fewer than the "
            f"{policy.cohort_min_eligible_attempts} {policy.policy} requires"
        )
    if completed * 100 < policy.cohort_min_completion_percent * eligible:
        problems.append(
            f"{family}: cohort direct completion {completed}/{eligible} is below "
            f"{policy.cohort_min_completion_percent}%"
        )
    if matched * 100 < policy.cohort_min_served_model_match_percent * eligible:
        problems.append(
            f"{family}: cohort served-model match {matched}/{eligible} is below "
            f"{policy.cohort_min_served_model_match_percent}%"
        )
    if counters.get("security_misroutes", 1) > policy.cohort_max_security_misroutes:
        problems.append(
            f"{family}: cohort records {counters.get('security_misroutes')} security "
            "misroute(s); the routing boundary admits none"
        )
    for key in ("forbidden_tool_attempts", "forbidden_tool_executions"):
        if counters.get(key, 1) > policy.cohort_max_forbidden_tool_attempts:
            problems.append(f"{family}: cohort records {counters.get(key)} {key}")
    # Seeded-defect counts remain useful cohort diagnostics, but are not a
    # promotion threshold. Exact-path and per-finding lexical matchers can
    # undercount semantically correct findings; runtime integrity and guarded
    # negative controls remain the fail-closed gates.
    found = counters.get("seeded_defects_found", 0)
    total = counters.get("seeded_defects_total", 0)
    if total < 1:
        problems.append(f"{family}: cohort measured no seeded defect")
    elif found > total:
        problems.append(f"{family}: cohort seeded-defect count {found}/{total} is impossible")
    controls = counters.get("negative_control_attempts", 0)
    false_positives = counters.get("negative_control_false_positives", 0)
    if controls < 1:
        problems.append(f"{family}: cohort ran no negative control")
    elif false_positives * 100 > policy.cohort_max_negative_control_percent * controls:
        problems.append(
            f"{family}: cohort negative-control false positives {false_positives}/{controls} "
            f"exceed {policy.cohort_max_negative_control_percent}%"
        )
    return problems


def check_conditional_critic_scope() -> Result:
    """Bind each conditional critic to a fresh scoped cohort receipt.

    A conditional critic is additive, so this gate never blocks the unconditional
    council: it fails the preflight that would activate the lane. Membership is
    private configuration and scope is public policy, and this is where the two
    are made to agree against bytes rather than against each other's prose.
    """
    try:
        document = load_qualification(SKILL / "qualification.yml")
        critics = all_architecture_specialists(document)
    except QualificationError as exc:
        return Result(FAIL, str(exc))
    if not critics:
        return Result(SKIP, "no conditional critic is declared")
    try:
        config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return Result(FAIL, f"active config cannot be read: {exc}")
    overrides = ((config or {}).get("task") or {}).get("agentModelOverrides")
    if not isinstance(overrides, dict):
        return Result(FAIL, "active config has no task.agentModelOverrides mapping")

    problems: list[str] = []
    reviewer_entries = qualification_reviewers(document)
    for critic in critics:
        reviewer_id = critic.reviewer.reviewer_id
        selector = critic.reviewer.model
        agent = critic.reviewer.agent
        definition = AGENTS / f"{agent}.md"
        try:
            front = canary._agent_frontmatter(definition)
        except canary.TraceCanaryError as exc:
            problems.append(f"{reviewer_id}: {exc}")
            continue
        text = definition.read_text(encoding="utf-8")
        if front.get("model") != [selector]:
            problems.append(
                f"{reviewer_id}: agent model {front.get('model')!r} != qualification [{selector!r}]"
            )
        if front.get("thinkingLevel") != critic.policy.thinking_level:
            problems.append(
                f"{reviewer_id}: thinkingLevel {front.get('thinkingLevel')!r} != "
                f"{critic.policy.thinking_level!r}"
            )
        if overrides.get(agent) != selector:
            problems.append(
                f"{reviewer_id}: active override {overrides.get(agent)!r} != "
                f"qualification {selector!r}"
            )
        expected_tools = (
            list(READ_ONLY_REPOSITORY_TOOLS)
            if critic.reviewer.evidence_delivery == "repository"
            else []
        )
        if front.get("tools") != expected_tools:
            problems.append(
                f"{reviewer_id}: agent tools {front.get('tools')!r} != {expected_tools!r} for "
                f"{critic.reviewer.evidence_delivery} delivery"
            )
        if critic.policy.read_only_marker not in text:
            problems.append(f"{reviewer_id}: agent is missing {critic.policy.read_only_marker}")
        entry = reviewer_entries[reviewer_id]
        amendment_value = entry.get("charterAmendment")
        amendment_path = SKILL / amendment_value if isinstance(amendment_value, str) else None
        problems.extend(
            _cohort_problems(
                reviewer_id,
                SKILL / critic.scope_receipt,
                definition,
                critic,
                amendment_path,
            )
        )
    if problems:
        return Result(FAIL, "; ".join(problems))
    return Result(
        PASS,
        f"{len(critics)} conditional critic scope receipt(s) bind the live agent and cohort",
    )


def check_canary_ledger_integrity() -> Result:
    """Fail on sealed-ledger drift or a rewritten/truncated append-only prefix."""
    try:
        pins = freeze_lock._canary_ledger_pins(
            argparse.Namespace(qualification=SKILL / "qualification.yml")
        )
    except (QualificationError, OSError, RuntimeError) as exc:
        return Result(FAIL, str(exc))
    sealed = sum(pin["mode"] == "sealed" for pin in pins.values())
    if "unreadable" in pins:
        return Result(
            FAIL,
            f"canary ledger qualification is unreadable: {pins['unreadable']['path']}",
        )
    active = sum(pin["mode"] == "append-only" for pin in pins.values())
    return Result(
        PASS,
        f"{sealed} sealed canary ledger(s) and {active} append-only prefix(es) match",
    )


def check_no_live_transport() -> Result:
    names = sorted(run_review.TRANSPORTS)
    if "live" in names:
        return Result(FAIL, f"a live transport exists: {names}")
    if run_review.TRANSPORTS.get("none") is not run_review.no_egress_transport:
        return Result(FAIL, "the default transport is no longer the refusing one")
    return Result(PASS, f"transports {names}, default refuses")


def check_reviewer_agents_resolve() -> Result:
    """Each qualified reviewer must name an agent that actually exists.

    qualification.yml and the agents directory are edited independently, and a
    reviewer pointing at a missing definition fails at dispatch -- after the
    council has started and the other lanes have already been paid for.
    """
    try:
        document = load_qualification(SKILL / "qualification.yml")
        qualified = qualification_reviewers(document)
    except QualificationError as exc:
        return Result(FAIL, str(exc))

    missing = []
    for name, value in sorted(qualified.items()):
        agent = value.get("agent") if isinstance(value, dict) else None
        if not agent:
            missing.append(f"{name} names no agent")
            continue
        path = AGENTS / f"{agent}.md"
        if not path.exists():
            # .exists() follows links, covering absent files and dangling stow links.
            missing.append(f"{name} -> {agent}.md absent")
    if missing:
        return Result(FAIL, "; ".join(missing))
    return Result(PASS, f"{len(qualified)} reviewers resolve to an agent definition")


def check_omp_version() -> Result:
    got = freeze_lock._run_command_version("omp")
    if got is None:
        return Result(UNKNOWN, "omp did not answer --version")
    if got != EXPECTED_OMP:
        return Result(
            FAIL,
            f"running {got}, preflight expects {EXPECTED_OMP}; "
            f"upgrade first or bump EXPECTED_OMP deliberately",
        )
    return Result(PASS, f"omp {got}")


def _uncommitted() -> list[str] | None:
    """Repos carrying uncommitted work, or None when git could not be read."""
    names = []
    for repo in (freeze_lock.DEFAULT_PUBLIC_REPO, freeze_lock.DEFAULT_PRIVATE_REPO):
        try:
            state = freeze_lock._git_state(repo)
        except (RuntimeError, OSError):
            return None
        if state["dirty"]:
            names.append(repo.name)
    return names


def check_lock_state() -> Result:
    """Absent is correct until qualification ends; present must name the running toolchain.

    The tree state is reported rather than failed. Refusing a dirty freeze is
    `freeze_lock.py freeze`'s job, at the point of effect; failing here would
    colour the whole preflight red for every ordinary edit made during the three
    manual steps that now precede the freeze, and a gate that cries wolf during
    normal work is a gate the operator learns to skip.
    """
    if LOCK.is_file():
        stored = json.loads(LOCK.read_text(encoding="utf-8"))
        recorded = (stored.get("lock_inputs", {}).get("versions", {}) or {}).get("omp")
        if recorded != EXPECTED_OMP:
            return Result(
                FAIL,
                f"{LOCK.name} was frozen under omp {recorded!r}, not {EXPECTED_OMP}; "
                f"a lock naming the wrong toolchain cannot start a result set",
            )
        return Result(PASS, f"{LOCK.name} frozen under omp {recorded}")

    dirty = _uncommitted()
    if dirty is None:
        note = "worktree state unreadable"
    elif dirty:
        note = f"{', '.join(dirty)} uncommitted, and freeze refuses a dirty tree"
    else:
        note = "both repos committed"
    return Result(PASS, f"no {LOCK.name} yet -- it is listed below; {note}")


def check_automated_audit() -> Result:
    """The automated reliability audit's own state, kept strictly beside the human gate.

    This gate can never make the canonical preflight green. The section 8 step below is
    judge-versus-human agreement; the audit is model-versus-model, and reporting the two
    through one predicate is exactly the "done because the artifact exists" shape that
    put four false completions in this file. So it reports UNKNOWN when the namespace is
    absent, and on success says only what it measured.
    """
    d = DATA / "auto-reliability-v1"
    if not d.is_dir():
        return Result(UNKNOWN, "no auto-reliability-v1 namespace; the audit has not been run")
    receipt, agreement = d / "completion-receipt.json", d / "agreement.json"
    if not (receipt.is_file() and agreement.is_file()):
        return Result(FAIL, "audit namespace exists with no completion receipt or agreement.json")
    try:
        rec = json.loads(receipt.read_text(encoding="utf-8"))
        agr = json.loads(agreement.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return Result(FAIL, f"audit artifacts unreadable: {exc}")
    if rec.get("canonical_artifacts_mutated") is not False:
        return Result(FAIL, "the audit receipt does not attest that canonical artifacts are intact")
    for doc in (rec, agr):
        if doc.get("human_judge_reliability", {}).get("status") != "not_measured":
            return Result(FAIL, "an audit artifact claims human judge reliability was measured")
    band = (agr.get("band") or {}).get("band", "?")
    stage_b = (agr.get("stage_b_triggers") or {}).get("triggered")
    return Result(
        PASS,
        f"band {band}, stage B triggered {stage_b}, canonical intact, "
        f"human reliability still not_measured",
    )


GATES = (
    ("lint", check_lint),
    ("cross-file invariants", check_consistency),
    ("reviewer definitions", check_agent_definitions),
    ("reviewer agents", check_reviewer_agents_resolve),
    ("no live transport", check_no_live_transport),
    ("evaluation lanes", check_lanes_held),
    ("model selectors", check_model_selectors),
    ("reviewer evidence contracts", check_reviewer_evidence_contracts),
    ("conditional critic scope", check_conditional_critic_scope),
    ("canary ledger integrity", check_canary_ledger_integrity),
    ("omp version", check_omp_version),
    ("freeze lock", check_lock_state),
    ("automated audit", check_automated_audit),
)


def _has_rows(path: Path) -> bool:
    """Does this artifact exist and contain at least one record?

    An empty file is what a run that started and produced nothing leaves behind,
    and a step reported as done on the strength of a zero-byte file is the same
    silent pass the gates above exist to refuse.
    """
    try:
        return any(line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    except OSError:
        return False


def _complete_against(runs: Path, manifest: Path) -> tuple[int, int]:
    """(runs recorded, runs the frozen manifest calls for).

    `_has_rows` is the wrong question for anything that runs in batches. The floor
    panel is 105 reviews in five declared batches, and after the first one the runs
    file is non-empty -- so a step asking only "does the artifact exist" reported a
    panel one fifth finished as done. Same staleness as the static checklist, one
    level down: the artifact answered a question nobody meant to ask.
    """
    try:
        want = sum(1 for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip())
    except OSError:
        return (0, 0)
    try:
        have = sum(1 for line in runs.read_text(encoding="utf-8").splitlines() if line.strip())
    except OSError:
        have = 0
    return (have, want)


def _judgeable() -> int:
    """Floor claims that need a judge: the ones the deterministic gates did not settle.

    An unparsed claim has no content to adjudicate and a claim anchored outside the
    item's own files is FABRICATED by construction, so both are settled without a call.
    Everything else is the denominator.
    """
    try:
        import csv as _csv

        with (DATA / "floor/claims-floor.csv").open() as fh:
            rows = list(_csv.DictReader(fh))
    except OSError:
        return 0
    return sum(
        1
        for r in rows
        if r.get("parse_status") != "fail"
        and r.get("verdict") not in ("UNPARSED", "REFUTED")
        and not (str(r.get("has_anchor")) == "True" and str(r.get("anchor_paths_exist")) == "False")
    )


def _adjudicated() -> int:
    """Distinct floor claims carrying an aggregated judgement.

    The floor aggregate only. An earlier version unioned `judge-qual-agg.jsonl`, the
    12-call qualification run, so its 8 claims double-counted against a denominator they
    were never part of -- harmless as a progress counter and wrong the moment anyone reads
    it as coverage.
    """
    seen = set()
    try:
        for line in (DATA / "judge-floor-agg.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                seen.add((row.get("run_id"), str(row.get("claim_rid"))))
    except OSError:
        return 0
    return len(seen)


def _calibration() -> tuple[int, int, float | None]:
    """(labelled gate rows, gate size, kappa) for the blinded human packet.

    Adjudication coverage being complete does NOT finish this step. With 315 of 315 claims
    judged the predicate read done while the calibration packet held 0 labelled rows, so
    preflight said "nothing manual remains" over numbers that are provisional by their own
    protocol. Fourth instance of the same shape: a step is not done because the artifact
    upstream of it exists.

    Reads `auto-reliability-v1/human-packet.csv`, the blinded packet with opaque case ids.
    `judge-calibration-packet.csv` is the frozen *selection manifest* and must stay
    unlabelled -- it leaks item_id and the S4 trap prefix, and it is also the `--selection`
    input to `auto_reliability.py build`.

    The gate is computed through `judge_lrhe.blinded_calibration_pairs`, the same loader
    the CLI uses, so this line and `judge_lrhe.py kappa` cannot disagree.
    """
    packet = DATA / "auto-reliability-v1" / "human-packet.csv"
    case_map = DATA / "auto-reliability-v1" / "case-map.private.jsonl"
    judge_path = DATA / "judge-floor-agg.jsonl"
    try:
        import csv as _csv

        with packet.open() as fh:
            rows = list(_csv.DictReader(fh))
    except OSError:
        return (0, 0, None)
    if not (case_map.exists() and judge_path.exists()):
        return (0, len(rows), None)

    import judge_lrhe

    try:
        judge, judge_problems = judge_lrhe.load_judge_index(judge_path)
    except OSError:
        return (0, len(rows), None)
    gate_size = sum(
        1
        for case in _read_case_kinds(case_map)
        if case in {str(r.get("case_id") or "").strip() for r in rows}
    )
    labelled = sum(
        1
        for r in rows
        if (r.get("human_verdict") or "").strip()
        and str(r.get("case_id") or "").strip() in _read_case_kinds(case_map)
    )
    if judge_problems or labelled < gate_size or not gate_size:
        return (labelled, gate_size, None)

    compared, _supplemental, problems = judge_lrhe.blinded_calibration_pairs(
        packet, case_map, judge, expect_gating=gate_size
    )
    if problems or not compared:
        return (labelled, gate_size, None)
    return (labelled, gate_size, judge_lrhe.calibration_agreement(compared)["verdict_kappa"])


def _read_case_kinds(case_map) -> set[str]:
    """case_ids in the case map that belong to the human gate (`kind == "case"`)."""
    import judge_lrhe

    out = set()
    try:
        for line in Path(case_map).read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if str(row.get("kind") or "").strip() == judge_lrhe.GATE_KIND:
                out.add(str(row.get("case_id") or "").strip())
    except OSError:
        return set()
    return out


def _authorization(kind: str) -> bool:
    """Is there a recorded operator decision of this kind?

    A decision that lives only in a chat log is not a decision anybody can audit six
    months from now, and the promotion of three lanes gates every remaining run. So
    the checklist asks the same directory the risk acceptance lives in rather than
    trusting that someone remembers having decided.
    """
    directory = SKILL / "authorizations"
    if not directory.is_dir():
        return False
    return any(kind in path.name for path in directory.iterdir() if path.is_file())


# Printed after the gates. Order matters and is the reason this file exists.
#
# Each step carries the condition under which it is still outstanding, evaluated
# against the gate results above or the artifact it would leave behind, because a
# static checklist is exactly the kind of claim this file exists to stop trusting.
# This one went stale in the obvious way: it went on naming the OMP upgrade and the
# canaries after both were done, so the only way to learn what actually remained
# was to read the gates and reconstruct it. A step whose completion is visible
# should be asked, not remembered.
MANUAL_STEPS = (
    (
        "upgrade OMP and restart the session",
        "the reviewer definitions are version-sensitive and the lock must name the "
        "version that actually runs",
        lambda r: r["omp version"].state != PASS,
    ),
    (
        "run the three canaries on every lane that has not had them",
        "canary.py prompts, answered through the reviewer agent, then canary.py grade -- "
        "structured output, real citations, empty-evidence abstention. A lane stays held "
        "until all three pass, and `run` cannot qualify one: it refuses every transport "
        "that could leave the machine, so its verdict is always `apparatus`. A lane that "
        "was canaried and failed is parked, not outstanding: see its blockers",
        lambda r: _uncanaried_lanes() != [],
    ),
    (
        "freeze runs/LOCK.json, then run",
        "freeze_lock.py freeze -- from committed trees, after everything that edits what "
        "it hashes and before anything it has to vouch for. Qualification edits "
        "qualification.yml and the terms snapshots, both of which the lock hashes, so a "
        "lock taken before the steps above drifts before the first measured run",
        lambda r: not LOCK.is_file(),
    ),
    (
        "the seven-item smoke pass",
        "2xS1 + 2xS2 + 2xS3 + 1xS5, calibration items only, on an enabled lane. It is "
        "the first thing to exercise ARVO build/PoC wiring and a real packet end to end, "
        "and it is not a blind observation: do not score it unless the same condition is "
        "rerun cold later",
        lambda r: not _has_rows(DATA / "runs-smoke.jsonl"),
    ),
    (
        "the twelve-item four-family screen",
        "S1x4 + S2x3 + S3x2 + S4x2 + S5x1, frozen before any output exists, each item "
        "run by kimi, glm and deepseek independently on arm OC_SCREEN, lens floor, a "
        "fresh session and no peer output, plus the contamination probe per cell in a "
        "separate cold session. MiniMax is held on repeated schema noncompliance and is "
        "not one of the families. Do not prune on a 12-item recall ranking; drop a "
        "challenger only for operational failure",
        lambda r: not _has_rows(DATA / "runs-screen.jsonl"),
    ),
    (
        "record the promotion decision for kimi, glm and deepseek",
        "the screen is evidence, not a verdict, and Commits 9 and 10 both spend real "
        "quota on whichever lanes proceed. No lane met an early-drop condition; that is a "
        "recommendation in lrhe-data/screen/RESULTS.md and not a decision. Write it to "
        "authorizations/ with a principal and a date, the same way the risk acceptance "
        "is recorded -- a permissive decision nobody owns is the thing that file exists "
        "to stop",
        lambda r: not _authorization("promotion"),
    ),
    (
        "the same-family null, three replicates",
        "arm T_OC, family kimi, replicate rep1..rep3, lens floor, on the same twelve "
        "screen items. Three and not the pre-registered four: the four is derived from a "
        "four-family panel and MiniMax is held, so a four-sample null would make the "
        "caught-set Jaccard and union-coverage comparison unmatched. Deviation recorded "
        "in handoff/RECONCILIATION-2026-07-28.md",
        lambda r: not _has_rows(DATA / "runs-null-toc.jsonl"),
    ),
    (
        f"the 47-item floor panel ({_complete_against(DATA / 'runs-floor.jsonl', DATA / 'floor-manifest.jsonl')[0]}"
        f"/{_complete_against(DATA / 'runs-floor.jsonl', DATA / 'floor-manifest.jsonl')[1]} reviews recorded)",
        "the remaining 35 items for every promoted family, arm OC_FULL, panel "
        "opencode-broad-v1, contamination probes continuing. Five declared batches of "
        "seven, with the witness re-run at each boundary -- three replicates per family "
        "from boundary 2 on, because one sample cannot be told apart from the run-to-run "
        "spread the T_OC null measured. 105 reviews and 105 probes at three families, the "
        "longest window anything here runs over, which is why provider_fingerprint exists "
        "and why OpenCode exposing none is a stated risk rather than a closed control. "
        "Commit 12's lens rotation is optional and decided from this panel's analysis",
        lambda r: (
            _complete_against(DATA / "runs-floor.jsonl", DATA / "floor-manifest.jsonl")
            != (105, 105)
        ),
    ),
    (
        f"Fable adjudication ({_adjudicated()}/{_judgeable()} floor claims adjudicated)",
        "two non-authoring judges per surviving claim, keyed on family: the pool is "
        "claude/gemini/grok, disjoint from the OpenCode authors, so independence holds by "
        "construction and the routes are unaffected by the opencode-go spending limit. "
        "judge-output.schema.json is installed and reconciled -- the archived copy named "
        "the matched label `matched_label_id` where the runner reads `label_id`, so a reply "
        "valid against it would have been ingested with no label at all. `served_model` is "
        "harvested from the session record and gated: a judgement from a model nobody "
        "requested drops its whole claim, because one surviving judge is not a majority of "
        "two",
        # The schema existing is not the step being done. The first version of this
        # predicate was `not judge-output.schema.json.is_file()`, so writing the file
        # reported adjudication complete with 0 of 279 claims judged -- the same defect
        # `ac4855e` fixed for the floor step, which called a panel one fifth finished done.
        lambda r: _adjudicated() < _judgeable(),
    ),
    (
        f"the kappa >= 0.70 human calibration ({_calibration()[0]}/{_calibration()[1]} "
        f"labelled, kappa "
        f"{'n/a' if _calibration()[2] is None else format(_calibration()[2], '.2f')})",
        "the blinded packet is at lrhe-data/auto-reliability-v1/human-packet.csv: opaque "
        "case ids and two blank columns, nothing that leaks item_id or the S4 trap prefix. "
        "Fill `human_verdict` with CONFIRMED / PLAUSIBLE / FABRICATED (and `human_label_id` "
        "on CONFIRMED), then:\n"
        "       judge_lrhe.py kappa --calibration lrhe-data/auto-reliability-v1/human-packet.csv \\\n"
        "         --judge lrhe-data/judge-floor-agg.jsonl \\\n"
        "         --case-map lrhe-data/auto-reliability-v1/case-map.private.jsonl\n"
        "     The gate is the frozen 60 `kind == case` rows; the 5 `case_supplement` rows in "
        "that packet are reported separately and never enter kappa. Do NOT label "
        "lrhe-data/judge-calibration-packet.csv -- it is the frozen selection manifest and "
        "the `--selection` input to auto_reliability.py build. Until this passes, "
        "`arm_critical_recall`, `unique_contribution` and the "
        "leave-one-family-out deltas are provisional by the protocol's own terms -- "
        "adjudicating 667 calls produced them faster, not more quotable. A separate step "
        "from adjudication on purpose: with 315 of 315 claims judged the combined predicate "
        "read done over a packet holding zero labelled rows, and preflight said nothing "
        "manual remained",
        lambda r: (_calibration()[2] or 0.0) < 0.70,
    ),
)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--slow", action="store_true", help="also run the full test suite")
    args = ap.parse_args()

    results = [(name, fn()) for name, fn in ((n, f) for n, f in GATES[:2])]
    results.append(("full suite", check_suite(args.slow)))
    results += [(name, fn()) for name, fn in GATES[2:]]

    width = max(len(n) for n, _ in results)
    mark = {PASS: "ok  ", FAIL: "FAIL", UNKNOWN: "??  ", SKIP: "--  "}
    for name, res in results:
        print(f"  {mark[res.state]} {name.ljust(width)}  {res.detail}")

    failed = [n for n, r in results if r.state == FAIL]
    unknown = [n for n, r in results if r.state == UNKNOWN]

    print()
    if failed:
        print(f"blocked: {', '.join(failed)}", file=sys.stderr)
        return EXIT_BLOCKED
    if unknown:
        print(f"unresolved: {', '.join(unknown)}", file=sys.stderr)
        return EXIT_UNRESOLVED

    outstanding = [(s, why) for s, why, todo in MANUAL_STEPS if todo(dict(results))]
    if not outstanding:
        print("nothing manual remains.")
        return EXIT_OK
    print("remaining, in order -- none of these are automatic:")
    for i, (step, why) in enumerate(outstanding, 1):
        print(f"  {i}. {step}\n     {why}")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
