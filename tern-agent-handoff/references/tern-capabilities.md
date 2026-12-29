# Tern Capabilities & Agent Adapters

Reference consulted only when handling local-vs-remote differences, `waiting_input` recovery, or agent-specific launch flags.

## Local Window vs Remote Host Mode

Tern splits responsibility between two processes:

- **Session daemon** (owns PTYs, scrollback, `tern ls`/`inspect`/`new`/`split`/`send`/`capture`/`events`/`keep-awake`/`wake`/`focus`/`close`). Works identically on local desktops and remote SSH/WSL hosts.
- **GUI window** (owns parked cards, `cx.agents`, and `tern ctl`). Only a window running on the **same machine** with `controls: true` handles `tern park`, `tern unpark`, `tern agents`, and `tern ctl`.

| Capability | Local Tern window (`controls: true`) | Remote daemon host (e.g. WSL/SSH viewed remotely) |
| --- | --- | --- |
| Peer hosting | `tern split` + `tern park` into session's parked card deck (`--host auto`) | Picture in Picture over origin pane (`--host auto` default; falls back to current-session **tab** if `pip` fails or `TERN_AGENT_PARK_FALLBACK=tab`) |
| Hibernation guard | `tern keep-awake on` + auto `tern wake` | `tern keep-awake on` + auto `tern wake` |
| Turn waiting | `tern events` start gate + `tern agents wait --until idle,waiting_input` | `tern events --filter status_changed,pane_exited,pane_closed,pane_hibernated` + fallback poll |
| Reply extraction | `omp_session_file` JSONL → `tern agents wait/transcript` → `capture --surfaces` | `omp_session_file` JSONL → `capture --surfaces --scrollback` delta |
| `park` / `unpark` | Native card deck (`tern park` / `tern unpark`) | `park` unavailable; `unpark --focus` jumps to the pane via `tern focus` |
| `pip` / `dock` | Floats/docks pane (`tern pip` / `tern dock`) | Supported at daemon level (works remotely too; `open --host pip` keeps the caller's tab name intact) |

`tern_agent.py` detects `controls: true` in `tern inspect --json` (falling back to probing `tern agents --json`) and switches modes automatically.

## Agent Adapter Matrix

| `--agent` | Default command | Native surface | Primary reply source | Mapped shortcuts | `--yolo` expands to |
| --- | --- | --- | --- | --- | --- |
| `omp` | `omp` | Tern TSP native chat | `omp_session_file` JSONL (lossless) | `--preset`, `--profile`, `--model`, `--thinking`/`--effort` | *(rejected; pass explicit flags after `--`)* |
| `agy` | `agy` | ACP chat (when enabled) or TUI | `tern agents` / `capture --surfaces` delta | `--model`, `--thinking`/`--effort`, `--mode` | `--dangerously-skip-permissions` |
| `claude` | `claude` | ACP chat (when enabled) or TUI | `tern agents` / `capture --surfaces` delta | `--model`, `--thinking`/`--effort`, `--mode` (`--permission-mode`) | `--dangerously-skip-permissions` |
| `codex` | `codex` | ACP chat (when enabled) or TUI | `tern agents` / `capture --surfaces` delta | `--model`, `--profile` | `--dangerously-bypass-approvals-and-sandbox` |
| `custom` | `--cmd <cmd>` | Depends on command | `tern agents` / `capture --surfaces` delta | *(pass in `--cmd` or after `--`)* | *(pass in `--cmd` or after `--`)* |

- Unsupported convenience flags raise an explicit error instead of being silently dropped.
- `omp` presets live under `modelPresets:` in `~/.omp/agent/config.yml` (check key names before launching with `--preset`).
- Pass multiline prompts or prompts containing backticks/`$` via `--message-file - <<'EOF'` (single-quoted heredoc) or a file so the shell preserves them verbatim.
- Append any agent-native flags verbatim after `--` (or via `--agent-args "..."`):
  - `open omp-codex --agent omp -- --preset codex --thinking high`
  - `open omp-plan --agent omp -- --plan-yolo --no-lsp`
  - `open claude-plan --agent claude -- --effort high --permission-mode plan`
  - `open codex-ro --agent codex -- --profile review -s read-only -a never`
  - `open agy-plan --agent agy -- --mode plan --effort high`
- Pass `--plain` to prefix `tern plain` when an agent's native TSP/ACP surface interferes with pasting or key submission.

## Handling `waiting_input`

When `call` returns `"state": "waiting_input"`:

1. Read the visible prompt with `read <name> --raw` (or `read <name>`) to inspect the exact question or permission card.
2. Answer with `answer <name>`:
   - Option selection or short text: `answer <name> --text "1" --keys Enter`
   - Bare confirmation: `answer <name> --keys Enter`
   - Cancel / abort prompt: `answer <name> --keys Escape`
3. Wait defaults to on (`--wait`); pass `--no-wait` to return immediately after sending.

Surface permissions/destructive confirmations to the user instead of auto-approving them.

## Troubleshooting

| Symptom | Cause | Action |
| --- | --- | --- |
| `no Tern window on this machine shows this pane` | Running on a remote host (WSL/SSH) whose GUI window lives on another device | Automatic fallback floats the peer as PiP over the origin pane (falling back to a background tab in the current session if `pip` fails or `TERN_AGENT_PARK_FALLBACK=tab`). |
| `launch_args_ignored: true` | `open --reuse` or `call` targeted a live peer with different launch flags | Reuse keeps the running process; open a new `<name>` or `close` and reopen with the new flags. |
| Pane shows `hibernated` | Daemon slept an idle pane | `call` and `answer` automatically run `tern wake` and re-apply `tern keep-awake on`. |
| `state: "timeout"` | Turn exceeded `--timeout` (default 180s) | Run `read <name> --last 6` (structured transcript) and `read <name> --raw` first to check whether the reply just finished or awaits input before re-sending. |
| `scope_mismatch` | Existing registration belongs to a different `daemon_socket` or `window_key` | Pick a different `<name>`, pass `--replace` on `adopt`, or remove the stale entry explicitly; `--auto-open` refuses to overwrite it. |
| `warnings` field present | Non-fatal `keep-awake`, `focus`, or `rename` call returned nonzero | Inspect the listed warnings; pane interaction succeeded, though hibernation protection, tab title, or focus restoration may need manual follow-up. |
| Prompt > 8 KiB | Long handoff brief risks PTY paste buffer issues | `tern_agent.py` writes the full text via `mkstemp` (mode `0600`) inside owner-only dir `$XDG_RUNTIME_DIR/tern-agent-handoff-<uid>` (or `$TMPDIR/tern-agent-handoff-<uid>`, mode `0700`) and sends a pointer prompt automatically. |
| Stale entry in `list` | Pane was closed outside `tern_agent.py` | Run `list --prune` or `close --prune`, then reopen `<name>`. |
| Shell prompt didn't settle before launch | Shell lacks OSC 133 integration | `wait_prompt` falls through after 5s and still runs the launch command via `tern run`. |
