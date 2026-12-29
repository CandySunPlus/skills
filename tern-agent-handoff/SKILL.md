---
name: tern-agent-handoff
description: Open or reuse a parked Tern agent pane (`omp`, `agy`, `claude`, `codex`, custom) to call another agent for multi-turn dialogue, hand off a conversation via Tern, or inspect/answer/unpark/close existing Tern peer agents.
---

# Tern Agent Handoff

Persistent cross-agent communication over Tern panes. Keep peer agents alive under a stable `<name>` so follow-up turns reuse the same live session instead of cold-starting.

Set `SCRIPT=<skill_dir>/scripts/tern_agent.py`. All commands emit JSON by default (`--text` for compact human output).

## `call` vs `handoff`

- **`call`**: Caller keeps ownership, sends a focused prompt or follow-up question, waits for the turn to settle, and integrates `reply` back into the current conversation.
- **`handoff`**: Transfers ownership with a self-contained brief so the target agent continues independently. Keeps the target parked/backgrounded by default; pass `--unpark --focus` only when the user wants immediate visual takeover.

## Workflow

1. **Check before spawning.** Run `python3 "$SCRIPT" list` to see live peers (add `--prune` to drop closed ones). Reuse an existing `<name>` for follow-up turns; use `adopt <name> --pane <id> --agent <agent>` to attach an already-open pane.
2. **Assemble launch flags when opening.** Use distinct `<name>` per config (e.g. `omp-codex`, `claude-plan`), because reusing a live peer preserves its original command. Use shortcuts (`--preset`, `--profile`, `--model`, `--thinking`/`--effort`, `--mode`, `--yolo`) or append any agent flags verbatim after `--` (e.g. `open omp-codex --agent omp -- --preset codex --thinking high`). When a requested flag or preset name is unfamiliar, check `<agent> --help` (or `~/.omp/agent/config.yml` for `omp` presets) before launching.
3. **Host cleanly.** Default `--host auto` parks into the card deck on a local Tern window; when `park` is unavailable (e.g. remote WSL/SSH), it floats as **Picture in Picture** (`pip`) over the origin pane by default (falling back to a background **tab in the current session** if `pip` fails, never an extra session). Override with `TERN_AGENT_PARK_FALLBACK=tab`, `--host tab`, `--host pip [--pip-corner br]`, or `--host split`.
4. **Send the turn.** Call `python3 "$SCRIPT" call <name> --auto-open --agent <agent> --message "..."` (or `--message-file <path>` / `-` for stdin). On reuse, check if `"launch_args_ignored": true` is returned.
5. **Act on `state`.**
   - `idle`: Read `reply` (and `tools_used` when present). Continue multi-turn dialogue by calling the same `<name>` again.
   - `waiting_input`: Inspect with `read <name> --raw`, then resolve safe clarifications with `answer <name> --text "..." --keys Enter` or escalate approvals/decisions to the user.
   - `timeout` / `exited` / `hibernated`: Inspect with `read <name> --raw` before re-sending or reopening.
6. **Hand off when transferring work.** Write a brief to a temp file (`$TMPDIR` or `/tmp`) containing: current timestamp + staleness note, goal and verified state, paths/URLs to existing artifacts (reference instead of duplicating), suggested skills, and secrets redacted. Dispatch with `python3 "$SCRIPT" handoff <name> --summary-file <path> --agent <agent>`.
7. **Keep or close.** Leave peers alive while further follow-ups are likely; run `close <name>` (or `close --prune`) once the collaboration is done or the user requests cleanup.

## Commands

| Subcommand | Purpose |
| --- | --- |
| `open <name> [-- <args...>]` | Launch and host a named peer (`--agent`, `--host auto\|park\|pip\|tab\|split`, `--pip-corner`, `--preset`, `--profile`, `--model`, `--thinking`/`--effort`, `--mode`, `--yolo`, `--reuse`) |
| `adopt <name> --pane <id>` | Register an already-running non-shell Tern agent pane (`--replace` to overwrite live name) |
| `call <name> [-- <args...>]` | Send a prompt and wait for the reply (`--auto-open`, `--message`/`--message-file`, `--timeout`, `--no-wait`) |
| `answer <name>` | Respond to `waiting_input` (`--text`, `--keys`, `--wait`/`--no-wait`) |
| `handoff <name> [-- <args...>]` | Send a handoff brief (non-blocking by default; `--wait`, `--unpark`, `--focus`) |
| `read <name>` | Read recent messages (`--last N`) or raw terminal/surface output (`--raw`) |
| `list` | Reconcile registered peers with live Tern state (`--prune`) |
| `park <name>` / `unpark <name>` | Move peer into/out of parked cards (`unpark --focus` falls back to `tern focus` remotely) |
| `pip <name>` / `dock <name>` | Float peer as Picture in Picture (`--corner tl\|tr\|bl\|br`, `--over PANE`) or dock back into a split |
| `close <name>` | Close a peer pane (exactly one of `<name>`, `--all`, or `--prune`) |

Run `python3 "$SCRIPT" <subcommand> --help` for full flags.

## Reference

Read [`references/tern-capabilities.md`](references/tern-capabilities.md) when hitting local-vs-remote host differences, `waiting_input` recovery, agent-specific launch flags (`--plain`, `--mode`, `--yolo`), or hibernation/timeout troubleshooting.
