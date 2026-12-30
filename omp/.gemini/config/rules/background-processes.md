---
trigger: model_decision
description: "Applies when starting long-running servers, watchers, tunnels, SSH sessions, or independent builds that must stay alive across turns or user steering"
---

# Persistent background processes

Long-lived support processes (dev servers, tunnels, watchers, persistent SSH sessions, independent builds) should not be trapped inside a turn's short-lived task tree where turn cancellation kills them.

- **Builds or tests whose result the lead needs**: prefer a managed non-daemon `run_command` task with `NotificationTimeoutSeconds` so completion wakes the session automatically. A Tern pane keeps a process alive, but the lead will not automatically receive its exit status; if a pane is still necessary, arrange a separate completion signal and retain the log and exit status.

- **Inside Tern (`TERN_PANE_SOCKET` is set)**: prefer launching long-running commands in a Tern daemon-managed pane rather than an agent background command:
  - New tab: `tern new tab --keep-open --cwd <dir> -- <command>`
  - Dedicated background session: `tern new session bg --keep-open --cwd <dir> -- <command>`
  - Pass `--end-on-success` (instead of `--keep-open`) on `tern new tab` or `tern new session` for tasks that should close automatically on exit 0 (ending the session) while staying open to inspect on failure.
  - Inspect and control with `tern ls --json`, `tern capture <block>`, `tern run <block> <cmd>`, `tern process <block>`, `tern close <block>` (to close a pane/block), and `tern kill session <session>` (to kill an entire session).
  - Tern's session daemon owns these panes outside the agent's process tree, so they survive turn cancellation, steering, and agent restarts while remaining directly inspectable by the user.
- **Outside Tern**: use `run_command` with `IsDaemon: true` for normal support daemons, or detach explicitly (`nohup <cmd> </dev/null ><logfile> 2>&1 &` with a recorded PID file) when a process must outlive session cancellation.
- **macOS terminal sandbox PID checks**: `/bin/ps` is setuid-root, so Seatbelt rejects it with `operation not permitted` (exit `127`) and blocks `pgrep`. Never treat a failed sandboxed `ps -p <pid>` as proof a process is dead — use `kill -0 <pid>` for owned PIDs or run `ps` with `BypassSandbox: true`.
- Always report the pane/session handle or PID and log path so the user can inspect or stop the process cleanly.
