---
name: tern-agent-handoff
description: Call, continue multi-turn dialogue with, or hand off work to another coding agent (`omp`, `agy`, `claude`, `codex`) in a reusable Tern pane (parked card, picture-in-picture, or tab). Use when delegating, asking for review/second opinion, handing off a session, or managing live Tern peer agents (交给/呼叫/追问其他 agent、画中画或停泊窗格协作、交接会话).
---

# Tern Agent Handoff

Drive persistent peer agents over Tern panes via `SCRIPT=<skill_dir>/scripts/tern_agent.py`. Every subcommand emits JSON by default (`--text` for compact human output); run `python3 "$SCRIPT" <subcommand> --help` for full flags.

## Workflow

1. **Check live peers first.** Run `python3 "$SCRIPT" list` (`--prune` drops dead entries). Reuse the same `<name>` for follow-up turns; use `adopt <name> --pane <id> --agent <agent>` to attach an already-open non-shell pane.
2. **Keep one pane per agent/config; fan out via subagents.** Open a single Tern pane per target agent/config (named by role and config, e.g. `omp-codex`, `claude-plan`, since reuse preserves the launch command) and open a second pane only when a different agent or launch config is needed. When work splits into parallel tracks, instruct that single peer to spawn its own **subagents** inside the prompt or handoff brief. Pass agent flags via shortcuts (`--preset`, `--profile`, `--model`, `--thinking`/`--effort`, `--mode`, `--yolo`) or verbatim after `--`; verify unfamiliar flags with `<agent> --help` and `omp` preset names under `modelPresets:` in `~/.omp/agent/config.yml`.
3. **Choose `call` or `handoff`.**
   - **`call` (caller keeps ownership):** Run `python3 "$SCRIPT" call <name> --auto-open --agent <agent> --message-file - <<'EOF'`. Pass multiline prompts or prompts containing backticks/`$` through single-quoted heredoc stdin (`--message-file -`) or a file so the shell preserves them verbatim. For heavy review or subagent tasks, raise `--timeout` (e.g. `300`).
   - **`handoff` (transfer ownership):** Hand off to a single target peer; write a self-contained brief to `$TMPDIR` (or `/tmp`) with timestamp + staleness note, goal and verified state, paths/URLs to existing artifacts, suggested skills, explicit instructions to use **subagents** for parallel subtasks, and secrets redacted. Dispatch with `python3 "$SCRIPT" handoff <name> --summary-file <path> --agent <agent>` (stays parked/backgrounded by default; add `--unpark --focus` when the user wants immediate takeover).
4. **Act on the JSON result.** Check `warnings` and `launch_args_ignored` whenever present, then branch on `state`:
   - `idle`: Integrate `reply` (and `tools_used` when present).
   - `waiting_input`: Inspect with `read <name> --raw`; resolve safe clarifications via `answer <name> --text "..." --keys Enter`, and surface permissions or destructive choices to the user.
   - `timeout`: Run `read <name> --last 6` and `read <name> --raw` first to check whether the reply just finished before re-sending.
   - `exited` / `hibernated`: Inspect with `read <name> --raw` before reopening.
5. **Manage lifecycle intentionally.** Keep peers alive while follow-up turns remain likely; run `close <name>` (or `close --all` / `close --prune`) when collaboration ends or the user asks to clean up.

## Subcommands

`open`, `adopt`, `call`, `answer`, `handoff`, `read`, `list`, `park`, `unpark`, `pip`, `dock`, `close`.

Default `--host auto` parks on local Tern windows and floats as picture-in-picture remotely (falling back to a tab in the current session); override with `--host pip|tab|split` or `TERN_AGENT_PARK_FALLBACK=tab`.

## Reference

Read [`references/tern-capabilities.md`](references/tern-capabilities.md) when hitting local-vs-remote host differences, agent-specific flag mappings or `--` passthrough examples, `waiting_input` recovery, `scope_mismatch`/`warnings`, or timeout/hibernation troubleshooting.
