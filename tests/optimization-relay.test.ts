import { afterAll, expect, test } from "bun:test";
import { execFileSync, spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const repoRoot = realpathSync(join(import.meta.dir, ".."));
const skillPath = join(repoRoot, "omp/.gemini/config/skills/optimization-relay/SKILL.md");
const agentsPath = join(repoRoot, "omp/.gemini/config/AGENTS.md");
const tempDirs: string[] = [];

afterAll(() => {
	for (const dir of tempDirs) {
		rmSync(dir, { recursive: true, force: true });
	}
});

function extractWorkflowScript(): string {
	const markdown = readFileSync(skillPath, "utf8");
	const match = markdown.match(/```python\n([\s\S]*?)\n```/);
	expect(match).not.toBeNull();
	return match![1];
}

function makeTempDir(prefix: string): string {
	const dir = realpathSync(mkdtempSync(join(tmpdir(), prefix)));
	tempDirs.push(dir);
	return dir;
}

function git(cwd: string, ...args: string[]): string {
	return execFileSync("git", ["-c", "core.hooksPath=/dev/null", ...args], {
		cwd,
		encoding: "utf8",
		env: {
			...process.env,
			GIT_CONFIG_NOSYSTEM: "1",
			GIT_CONFIG_GLOBAL: "/dev/null",
			GIT_TERMINAL_PROMPT: "0",
			GIT_OPTIONAL_LOCKS: "0",
		},
	});
}

function initFixtureRepo(): { repo: string; base: string } {
	const repo = makeTempDir("relay-fixture-");
	git(repo, "init", "-q");
	writeFileSync(join(repo, "cost.txt"), "100\n");
	writeFileSync(join(repo, "old.txt"), "old\n");
	writeFileSync(
		join(repo, "bench.py"),
		"from pathlib import Path\nprint('METRIC=' + Path('cost.txt').read_text().strip())\n",
	);
	git(repo, "add", ".");
	git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base");
	const base = git(repo, "rev-parse", "HEAD").trim();
	return { repo, base };
}

function makePatch(repo: string, mutatePy: string, allowedPaths: string[]): string {
	const work = makeTempDir("relay-patchgen-");
	const cloneDir = join(work, "worker");
	git(work, "clone", "-q", repo, cloneDir);
	const py = `
import os, subprocess
from pathlib import Path
repo = Path(${JSON.stringify(cloneDir)})
${mutatePy}
`;
	const res = spawnSync("python3", ["-c", py], { cwd: cloneDir, encoding: "utf8" });
	if (res.status !== 0) {
		throw new Error(`mutate failed: ${res.stderr}`);
	}
	git(cloneDir, "add", "-A", "--", ...allowedPaths);
	return git(
		cloneDir,
		"diff",
		"--cached",
		"--binary",
		"--full-index",
		"--no-renames",
		"HEAD",
		"--",
		...allowedPaths,
	);
}

interface RelayRunResult {
	status: number;
	stdout: string;
	stderr: string;
	json: Record<string, unknown> | null;
}

function runEmbeddedRelay(argsObj: Record<string, unknown>, harnessPy: string): RelayRunResult {
	const script = extractWorkflowScript();
	const indented = script
		.split("\n")
		.map(line => (line ? `    ${line}` : ""))
		.join("\n");

	const runner = `
import asyncio, json, sys

class BudgetExceeded(Exception):
    pass

args = json.loads(${JSON.stringify(JSON.stringify(argsObj))})
logs = []
def log(*parts):
    logs.append(" ".join(str(p) for p in parts))
def phase(name):
    logs.append(f"PHASE:{name}")
def tokens_used(scope=None):
    return {"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 100, "total_tokens": 115}

${harnessPy}

async def __relay_main__():
${indented}

asyncio.run(__relay_main__())
`;

	const res = spawnSync("python3", ["-c", runner], {
		cwd: String(argsObj.repo_root),
		encoding: "utf8",
	});
	let parsed: Record<string, unknown> | null = null;
	if (res.status === 0 && res.stdout.trim()) {
		parsed = JSON.parse(res.stdout) as Record<string, unknown>;
	}
	return { status: res.status ?? 1, stdout: res.stdout, stderr: res.stderr, json: parsed };
}

test("AGENTS.md scopes overnight SOTA relay routing to fast automated scores", () => {
	const text = readFileSync(agentsPath, "utf8");
	expect(text).toContain("overnight SOTA climbs with a fast automated score");
});

test("rejects stale, forged, out-of-scope, symlink, and non-finite candidates; promotes lead-verified winner", () => {
	const { repo, base } = initFixtureRepo();
	const logPath = join(makeTempDir("relay-log-"), "verified.jsonl");

	// Valid patch: includes staged intermediate edit, new text + binary files, deletion, and ignores scratch.txt.
	const validPatch = makePatch(
		repo,
		`
(repo / "cost.txt").write_text("95\\n")
subprocess.run(["git", "add", "cost.txt"], cwd=repo, check=True)
(repo / "cost.txt").write_text("80\\n")
(repo / "old.txt").unlink()
(repo / "pkg").mkdir()
(repo / "pkg" / "new.txt").write_text("hello\\n")
(repo / "pkg" / "sample.bin").write_bytes(b"\\x00\\x01\\xff")
(repo / "scratch.txt").write_text("ignored\\n")
`,
		["cost.txt", "old.txt", "pkg"],
	);
	expect(validPatch).not.toContain("scratch.txt");
	expect(validPatch).toContain("GIT binary patch");

	// Stale patch that cannot apply cleanly to HEAD.
	const stalePatch = validPatch.replace("-100\n", "-105\n").replace("+80\n", "+60\n");

	// Forged claim: worker claims 55, actual benchmark measures 110 (worse than baseline 100).
	const lyingPatch = makePatch(repo, `(repo / "cost.txt").write_text("110\\n")`, ["cost.txt"]);

	// Out-of-scope patch modifying bench.py.
	const scopePatch = makePatch(
		repo,
		`(repo / "cost.txt").write_text("40\\n")\n(repo / "bench.py").write_text("print('METRIC=1')\\n")`,
		["cost.txt", "bench.py"],
	);

	// Symlink nested inside allowed directory prefix pkg/.
	const symlinkPatch = makePatch(
		repo,
		`(repo / "cost.txt").write_text("50\\n")\n(repo / "pkg").mkdir()\nos.symlink("/etc/hosts", repo / "pkg" / "escape")`,
		["cost.txt", "pkg"],
	);

	// Non-finite metric (-inf).
	const nonFinitePatch = makePatch(repo, `(repo / "cost.txt").write_text("-inf\\n")`, ["cost.txt"]);

	const responses = [
		{ verified: true, metric: 55, approach_tag: "forged", summary: "lies", patch: lyingPatch },
		{ verified: true, metric: 60, approach_tag: "stale", summary: "stale", patch: stalePatch },
		{ verified: true, metric: 1, approach_tag: "scope", summary: "modifies bench", patch: scopePatch },
		{ verified: true, metric: 50, approach_tag: "symlink", summary: "nested link", patch: symlinkPatch },
		{ verified: true, metric: 10, approach_tag: "nan", summary: "neg inf", patch: nonFinitePatch },
		{ verified: true, metric: 80, approach_tag: "real-win", summary: "valid full diff", patch: validPatch },
	];

	const harness = `
responses = json.loads(${JSON.stringify(JSON.stringify(responses))})
call_idx = 0
async def agent(prompt=None, schema=None, role=None, workspace="inherit", model=None):
    global call_idx
    r = responses[call_idx]
    call_idx += 1
    return r
async def parallel(items, fn):
    return await asyncio.gather(*(fn(item) for item in items))
async def with_budget(fn, **kwargs):
    return await fn(object())
`;

	const res = runEmbeddedRelay(
		{
			repo_root: repo,
			target_path: "cost.txt",
			allowed_paths: ["cost.txt", "old.txt", "pkg"],
			bench_cmd: "python3 bench.py",
			constraints: "keep bench.py untouched",
			direction: "min",
			waves: 1,
			stretch_pcts: [5, 10, 15, 20, 25, 30],
			use_stuck_judge: false,
			log_path: logPath,
		},
		harness,
	);

	expect(res.status).toBe(0);
	expect(res.json).not.toBeNull();
	const out = res.json!;
	expect(out.base_commit).toBe(base);
	expect(out.stopped_by_budget).toBe(false);

	const frontier = out.frontier as Array<{ metric: number; approach_tag: string }>;
	expect(frontier[0]).toMatchObject({ metric: 80, approach_tag: "real-win" });
	expect(frontier.map(f => f.approach_tag)).toEqual(["real-win", "baseline"]);

	const rejected = out.rejected as Array<{ reason: string }>;
	const reasons = rejected.map(r => r.reason);
	expect(reasons).toContain("no_gain_over_baseline");
	expect(reasons).toContain("apply_check_failed");
	expect(reasons).toContain("outside_scope(bench.py)");
	expect(reasons).toContain("unsupported_mode(120000:pkg/escape)");
	expect(reasons).toContain("invalid_metric");

	const logged = readFileSync(logPath, "utf8")
		.trim()
		.split("\n")
		.map(line => JSON.parse(line) as { metric: number; approach_tag: string; base_commit: string });
	expect(logged).toHaveLength(1);
	expect(logged[0]).toMatchObject({ base_commit: base, metric: 80, approach_tag: "real-win" });
});

test("preserves completed wave-2 leg across BudgetExceeded and keeps wave-1 winner", () => {
	const { repo } = initFixtureRepo();
	const patch75 = makePatch(repo, `(repo / "cost.txt").write_text("75\\n")`, ["cost.txt"]);
	const patch70 = makePatch(repo, `(repo / "cost.txt").write_text("70\\n")`, ["cost.txt"]);
	const patchBogus = patch70.replace("-100\n", "-999\n");

	const harness = `
patch75 = ${JSON.stringify(patch75)}
patch70 = ${JSON.stringify(patch70)}
patchBogus = ${JSON.stringify(patchBogus)}

async def agent(prompt=None, schema=None, role=None, workspace="inherit", model=None):
    if role.startswith("W1L1"):
        return {"verified": True, "metric": 75, "approach_tag": "w1", "summary": "wave 1 win", "patch": patch75}
    if role.startswith("W1L2") or role.startswith("W1L3"):
        return {"verified": False, "metric": 99, "approach_tag": "w1-fail", "summary": "failed", "patch": ""}
    if role.startswith("W2L1"):
        return {"verified": True, "metric": 70, "approach_tag": "w2", "summary": "wave 2 win", "patch": patch70}
    if role.startswith("W2L2"):
        # Stale high claim completes before sibling hits budget; must still be rejected on drain.
        return {"verified": True, "metric": 50, "approach_tag": "w2-stale", "summary": "stale", "patch": patchBogus}
    await asyncio.sleep(0.05)
    raise asyncio.CancelledError("budget hit")

async def parallel(items, fn):
    tasks = [asyncio.create_task(fn(item)) for item in items]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        raise

async def with_budget(fn, **kwargs):
    try:
        return await fn(object())
    except asyncio.CancelledError as exc:
        raise BudgetExceeded(str(exc)) from exc
`;

	const res = runEmbeddedRelay(
		{
			repo_root: repo,
			target_path: "cost.txt",
			bench_cmd: "python3 bench.py",
			constraints: "none",
			baseline: 100,
			direction: "min",
			waves: 2,
			stretch_pcts: [5, 10, 15],
			use_stuck_judge: false,
		},
		harness,
	);

	expect(res.status).toBe(0);
	const out = res.json!;
	expect(out.stopped_by_budget).toBe(true);
	const frontier = out.frontier as Array<{ metric: number; approach_tag: string }>;
	expect(frontier[0]).toMatchObject({ metric: 70, approach_tag: "w2" });
	expect(frontier[1]).toMatchObject({ metric: 75, approach_tag: "w1" });
	const rejected = out.rejected as Array<{ reason: string }>;
	expect(rejected.map(r => r.reason)).toContain("apply_check_failed");
});

test("rejects dirty working tree at start and keeps frontier[0] in 2-leg reset waves", () => {
	const { repo } = initFixtureRepo();
	writeFileSync(join(repo, "uncommitted.txt"), "dirty\n");

	const dirtyRes = runEmbeddedRelay(
		{
			repo_root: repo,
			target_path: "cost.txt",
			bench_cmd: "python3 bench.py",
			constraints: "none",
			baseline: 100,
			waves: 1,
			stretch_pcts: [5, 10],
			use_stuck_judge: false,
		},
		`
async def agent(**kwargs): raise AssertionError("should not run")
async def parallel(items, fn): return []
async def with_budget(fn, **kwargs): return await fn(object())
`,
	);
	expect(dirtyRes.status).not.toBe(0);
	expect(dirtyRes.stderr).toContain("uncommitted changes");

	// Clean tree and verify 2-leg wave >= 5 preserves frontier[0] while reserving slot 1 for clean-reset.
	rmSync(join(repo, "uncommitted.txt"));
	const patch80 = makePatch(repo, `(repo / "cost.txt").write_text("80\\n")`, ["cost.txt"]);
	const patch85 = makePatch(repo, `(repo / "cost.txt").write_text("85\\n")`, ["cost.txt"]);

	const harness = `
seen_roles = []
patch80 = ${JSON.stringify(patch80)}
patch85 = ${JSON.stringify(patch85)}
async def agent(prompt=None, schema=None, role=None, workspace="inherit", model=None):
    seen_roles.append(role)
    if role.startswith("W1L1"):
        return {"verified": True, "metric": 80, "approach_tag": "alpha", "summary": "a", "patch": patch80}
    if role.startswith("W1L2"):
        return {"verified": True, "metric": 85, "approach_tag": "beta", "summary": "b", "patch": patch85}
    return {"verified": False, "metric": 99, "approach_tag": "noop", "summary": "noop", "patch": ""}
async def parallel(items, fn):
    return await asyncio.gather(*(fn(item) for item in items))
async def with_budget(fn, **kwargs):
    res = await fn(object())
    res["seen_roles"] = seen_roles
    return res
`;

	const cleanRes = runEmbeddedRelay(
		{
			repo_root: repo,
			target_path: "cost.txt",
			bench_cmd: "python3 bench.py",
			constraints: "none",
			baseline: 100,
			waves: 5,
			stretch_pcts: [5, 10],
			use_stuck_judge: false,
		},
		harness,
	);
	expect(cleanRes.status).toBe(0);
	const roles = cleanRes.json!.seen_roles as string[];
	expect(roles.filter(r => r.startsWith("W5"))).toEqual([
		"W5L1 (alpha, 5%)",
		"W5L2 (clean-reset, 10%)",
	]);
});
