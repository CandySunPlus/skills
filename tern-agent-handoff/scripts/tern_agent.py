#!/usr/bin/env python3
"""Manage persistent cross-agent conversations over Tern panes."""

from __future__ import annotations

import argparse
import codecs
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator

TRANSCRIPT_WINDOW = 10
SHELL_NAMES = frozenset({"zsh", "bash", "fish", "sh", "dash", "nu", "pwsh", "powershell", "cmd"})
RUNTIME_RUNNERS = frozenset({"bun", "node", "deno", "python", "python3", "uv", "npx", "bunx", "tsx", "env"})
GENERIC_PROMPT_LINES = frozenset({">", "›", "❯", "$", "%", "#", ">>>", "..."})
KNOWN_WAIT_STATES = frozenset({"idle", "waiting_input", "working", "exited", "hibernated", "timeout"})
MAX_INLINE_PROMPT_BYTES = 8192
HOST_CHOICES = ("auto", "park", "pip", "tab", "split")
PIP_CORNERS = ("tl", "tr", "bl", "br")
DOCK_SIDES = ("left", "right", "up", "down")
DEFAULT_PIP_CORNER = "br"
DEFAULT_STARTUP_TIMEOUT = 30.0
DEFAULT_TURN_TIMEOUT = 180.0
DEFAULT_ANSWER_TIMEOUT = 120.0
DEFAULT_SEND_DELAY = 0.2
EVENT_FILTERS = "status_changed,pane_exited,pane_closed,pane_hibernated"
STATE_VERSION = 1

STOP_REASON_OUTCOMES: dict[str, str | None] = {
    "stop": "done",
    "end_turn": "done",
    "length": "length",
    "toolUse": None,
    "aborted": "aborted",
    "cancelled": "aborted",
    "canceled": "aborted",
    "error": "error",
    "failed": "error",
}


class TernAgentError(RuntimeError):
    """Domain error surfaced as structured JSON/text with non-zero exit."""

    def __init__(self, message: str, exit_code: int = 1, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.exit_code = exit_code
        self.details = details or {}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def split_passthrough(argv: list[str]) -> tuple[list[str], list[str]]:
    """Split CLI argv at the first `--` so agent flags pass through verbatim."""
    if "--" not in argv:
        return argv, []
    idx = argv.index("--")
    return argv[:idx], argv[idx + 1 :]


def extract_block_id(payload: Any) -> int | None:
    """Extract a pane/block ID strictly from Tern `split` / `new tab` JSON replies."""
    if isinstance(payload, dict):
        for key in ("block", "pane"):
            value = payload.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def find_pane_in_inspect(inspect_data: dict[str, Any], pane_id: int) -> dict[str, Any] | None:
    """Find pane metadata merged with session/tab/parked placement from `tern inspect --json`."""
    pane_info: dict[str, Any] | None = None
    for pane in inspect_data.get("panes") or []:
        if pane.get("pane") == pane_id:
            pane_info = dict(pane)
            break

    location: dict[str, Any] = {
        "session_name": None,
        "session_id": None,
        "tab_id": None,
        "tab_number": None,
        "parked": False,
        "focused": False,
        "pip": None,
    }
    found_in_tree = False
    for session in inspect_data.get("sessions") or []:
        sname = session.get("name")
        sid = session.get("id")
        for block in session.get("parked") or []:
            if block.get("id") == pane_id:
                location.update(
                    session_name=sname,
                    session_id=sid,
                    parked=True,
                    focused=bool(block.get("focused", False)),
                )
                if pane_info is None:
                    pane_info = {"pane": pane_id, **block}
                found_in_tree = True
                break
        if found_in_tree:
            break
        for tab in session.get("tabs") or []:
            for block in tab.get("blocks") or []:
                if block.get("id") == pane_id:
                    location.update(
                        session_name=sname,
                        session_id=sid,
                        tab_id=tab.get("id"),
                        tab_number=tab.get("number"),
                        parked=False,
                        focused=bool(block.get("focused", False)),
                        pip=block.get("pip"),
                    )
                    if pane_info is None:
                        pane_info = {"pane": pane_id, **block}
                    found_in_tree = True
                    break
            if found_in_tree:
                break
        if found_in_tree:
            break

    if pane_info is None:
        return None
    pane_info.update(location)
    return pane_info


def current_session_name(inspect_data: dict[str, Any], origin_pane: int | None = None) -> str | None:
    if origin_pane is not None:
        info = find_pane_in_inspect(inspect_data, origin_pane)
        if info and info.get("session_name"):
            return str(info["session_name"])
    for session in inspect_data.get("sessions") or []:
        if session.get("shown") and session.get("name"):
            return str(session["name"])
    return None


def _current_target_scope(window: str | None) -> dict[str, str]:
    sock = os.environ.get("TERN_DAEMON_SOCKET") or os.environ.get("TERN_PANE_SOCKET") or ""
    win = window if window is not None else os.environ.get("TERN_WINDOW_KEY", "")
    return {"daemon_socket": sock, "window_key": win}


def _scope_matches(record: dict[str, Any], window: str | None) -> tuple[bool, str | None]:
    curr = _current_target_scope(window)
    rec_sock = record.get("daemon_socket") or ""
    curr_sock = curr["daemon_socket"]
    if rec_sock and rec_sock != curr_sock:
        return False, f"daemon socket mismatch (recorded {rec_sock!r}, current {curr_sock!r})"
    rec_win = record.get("window_key") or ""
    curr_win = curr["window_key"]
    if rec_win and rec_win != curr_win:
        return False, f"window key mismatch (recorded {rec_win!r}, current {curr_win!r})"
    return True, None


def _parse_shlex(text: str, label: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError as exc:
        raise TernAgentError(f"Invalid quoting in {label}: {exc}", exit_code=2) from exc


def build_agent_command(
    agent: str,
    *,
    cmd: str | None = None,
    model: str | None = None,
    preset: str | None = None,
    profile: str | None = None,
    thinking: str | None = None,
    mode: str | None = None,
    yolo: bool = False,
    plain: bool = False,
    agent_args: str | None = None,
    extra_args: list[str] | None = None,
) -> str:
    """Build the POSIX shell command line used to launch the target agent."""
    if cmd and agent != "custom":
        raise TernAgentError(
            f"--cmd is only supported with --agent custom (got {agent}).",
            exit_code=2,
        )
    if agent == "custom":
        if not cmd or not cmd.strip():
            raise TernAgentError("--cmd is required when --agent custom", exit_code=2)
        base_parts = _parse_shlex(cmd, "--cmd")
    else:
        base_parts = [agent]

    if preset:
        if agent == "omp":
            base_parts += ["--preset", preset]
        else:
            raise TernAgentError(
                f"--preset is only supported for --agent omp (got {agent}); pass raw flags after `--` instead.",
                exit_code=2,
            )
    if profile:
        if agent in ("omp", "codex"):
            base_parts += ["--profile", profile]
        else:
            raise TernAgentError(
                f"--profile is only supported for omp/codex (got {agent}); pass raw flags after `--` instead.",
                exit_code=2,
            )
    if mode:
        if agent == "agy":
            base_parts += ["--mode", mode]
        elif agent == "claude":
            base_parts += ["--permission-mode", mode]
        else:
            raise TernAgentError(
                f"--mode is only supported for agy/claude (got {agent}); pass raw flags after `--` instead.",
                exit_code=2,
            )

    if agent == "omp":
        if model:
            base_parts += ["--model", model]
        if thinking:
            base_parts += ["--thinking", thinking]
        if yolo:
            raise TernAgentError(
                "--yolo has no mapped flag for omp; pass explicit omp flags after `--` instead.",
                exit_code=2,
            )
    elif agent == "agy":
        if model:
            base_parts += ["--model", model]
        if thinking:
            base_parts += ["--effort", thinking]
        if yolo:
            base_parts.append("--dangerously-skip-permissions")
    elif agent == "claude":
        if model:
            base_parts += ["--model", model]
        if thinking:
            base_parts += ["--effort", thinking]
        if yolo:
            base_parts.append("--dangerously-skip-permissions")
    elif agent == "codex":
        if model:
            base_parts += ["--model", model]
        if thinking:
            raise TernAgentError(
                "--thinking/--effort is not mapped for codex; pass raw flags after `--` instead.",
                exit_code=2,
            )
        if yolo:
            base_parts.append("--dangerously-bypass-approvals-and-sandbox")
    elif agent == "custom":
        if model or thinking or yolo:
            raise TernAgentError(
                "For --agent custom, include flags directly in --cmd or pass them after `--`.",
                exit_code=2,
            )

    if agent_args:
        base_parts += _parse_shlex(agent_args, "--agent-args")
    if extra_args:
        base_parts += list(extra_args)
    if plain:
        base_parts = ["tern", "plain", *base_parts]

    return shlex.join(base_parts)


def has_launch_overrides(
    *,
    agent: str | None = None,
    cmd: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
    preset: str | None = None,
    profile: str | None = None,
    thinking: str | None = None,
    mode: str | None = None,
    yolo: bool = False,
    plain: bool = False,
    agent_args: str | None = None,
    extra_args: list[str] | None = None,
) -> bool:
    return any([agent, cmd, cwd, model, preset, profile, thinking, mode, yolo, plain, agent_args, extra_args])


def _file_snapshot(path_str: str | None) -> dict[str, Any]:
    """Capture identity and line offset of an OMP JSONL session file."""
    if not path_str:
        return {"path": None, "ino": None, "size": 0, "lines": 0}
    try:
        st = os.stat(path_str)
        if not stat.S_ISREG(st.st_mode):
            return {"path": path_str, "ino": None, "size": 0, "lines": 0}
        with open(path_str, "rb") as fh:
            raw = fh.read()
    except OSError:
        return {"path": path_str, "ino": None, "size": 0, "lines": 0}
    line_count = raw.count(b"\n")
    if raw and not raw.endswith(b"\n"):
        line_count += 1
    return {"path": path_str, "ino": st.st_ino, "size": len(raw), "lines": line_count}


def _extract_message_text_and_tools(message: dict[str, Any]) -> tuple[list[str], list[str]]:
    texts: list[str] = []
    tools: list[str] = []
    content = message.get("content")
    if isinstance(content, str):
        if content.strip():
            texts.append(content)
        return texts, tools
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "text":
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    texts.append(text)
            elif item_type in ("toolCall", "tool_use"):
                name = item.get("name") or item.get("toolName")
                if isinstance(name, str) and name:
                    tools.append(name)
    return texts, tools


def parse_omp_session(
    path_str: str | None,
    *,
    after_line: int = 0,
    baseline_ino: int | None = None,
    baseline_size: int = 0,
) -> dict[str, Any]:
    """Parse assistant reply text, tool names, and terminal outcome from an omp JSONL file."""
    result: dict[str, Any] = {
        "exists": False,
        "ino": None,
        "size": 0,
        "line_count": 0,
        "rotated": False,
        "has_new_user": False,
        "has_new_assistant": False,
        "done": False,
        "stop_reason": None,
        "outcome": None,
        "reply": "",
        "tools_used": [],
        "messages": [],
    }
    if not path_str:
        return result
    try:
        st = os.stat(path_str)
        if not stat.S_ISREG(st.st_mode):
            return result
        raw_bytes = Path(path_str).read_bytes()
    except OSError:
        return result

    result["exists"] = True
    result["ino"] = st.st_ino
    result["size"] = len(raw_bytes)
    lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    result["line_count"] = len(lines)

    effective_after = after_line
    if after_line > 0 and (
        (baseline_ino is not None and st.st_ino != baseline_ino)
        or (baseline_size > 0 and len(raw_bytes) < baseline_size)
        or len(lines) < after_line
    ):
        result["rotated"] = True
        effective_after = 0

    turn_texts: list[str] = []
    tools_used: list[str] = []
    messages: list[dict[str, Any]] = []
    last_stop_reason: str | None = None
    saw_user = False
    saw_assistant = False

    for line in lines[effective_after:]:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") != "message":
            continue
        msg = obj.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        texts, tools = _extract_message_text_and_tools(msg)
        messages.append(
            {
                "role": role,
                "text": "\n\n".join(texts).strip(),
                "tools": tools,
                "stop_reason": msg.get("stopReason"),
            }
        )
        if role == "user":
            saw_user = True
            # Always reset at turn boundaries so queued prompts never mix replies.
            turn_texts = []
            tools_used = []
            last_stop_reason = None
            saw_assistant = False
        elif role == "assistant":
            saw_assistant = True
            turn_texts.extend(texts)
            tools_used.extend(tools)
            stop_reason = msg.get("stopReason")
            if isinstance(stop_reason, str) and stop_reason:
                last_stop_reason = stop_reason

    outcome: str | None = None
    done = False
    if saw_assistant and last_stop_reason:
        if last_stop_reason in STOP_REASON_OUTCOMES:
            outcome = STOP_REASON_OUTCOMES[last_stop_reason]
            done = outcome is not None
        else:
            outcome = last_stop_reason
            done = True

    result["has_new_user"] = saw_user
    result["has_new_assistant"] = saw_assistant
    result["stop_reason"] = last_stop_reason
    result["outcome"] = outcome
    result["done"] = done
    result["reply"] = "\n\n".join(t.strip() for t in turn_texts if t.strip()).strip()
    result["tools_used"] = list(dict.fromkeys(tools_used))
    result["messages"] = messages
    return result


def _is_chrome_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    if stripped in GENERIC_PROMPT_LINES:
        return True
    if all(ch in "─━═-┌┐└┘├┤┬┴┼╭╮╰╯│┃ " for ch in stripped):
        return True
    return False


def _is_meaningful_line(line: str) -> bool:
    return not _is_chrome_line(line)


def _strip_leading_prompt_echo(lines: list[str], prompt_text: str | None) -> list[str]:
    if not prompt_text:
        return lines
    prompt_lines = [ln.strip() for ln in prompt_text.splitlines() if ln.strip()]
    if not prompt_lines:
        return lines
    first_prompt = prompt_lines[0]
    if not lines:
        return lines

    # Inspect only the leading non-chrome window so prose containing short prompts stays intact.
    scan_limit = min(len(lines), 4)
    for idx in range(scan_limit):
        candidate = lines[idx].strip()
        if not candidate:
            continue
        cleaned = candidate.lstrip(">›❯$%# ").strip()
        if cleaned == first_prompt or (len(first_prompt) >= 24 and first_prompt[:48] in candidate):
            skip_until = idx + 1
            for pl in prompt_lines[1:]:
                if skip_until < len(lines) and lines[skip_until].strip().lstrip(">›❯$%# ").strip() == pl:
                    skip_until += 1
                else:
                    break
            return lines[skip_until:]
    return lines


def extract_capture_delta(
    baseline: str,
    current: str,
    *,
    prompt_text: str | None = None,
) -> str:
    """Extract newly rendered text between two `tern capture --surfaces --scrollback` snapshots."""
    base_lines = baseline.splitlines()
    curr_lines = current.splitlines()
    while base_lines and _is_chrome_line(base_lines[-1]):
        base_lines.pop()
    while curr_lines and _is_chrome_line(curr_lines[-1]):
        curr_lines.pop()

    start_idx = 0
    if base_lines:
        prefix = 0
        limit = min(len(base_lines), len(curr_lines))
        while prefix < limit and base_lines[prefix] == curr_lines[prefix]:
            prefix += 1
        start_idx = prefix

        if prefix < len(base_lines) // 2:
            # Find the largest meaningful suffix-to-prefix overlap (prefer >= 2 lines).
            best_end = -1
            max_k = min(len(base_lines), len(curr_lines), 12)
            for k in range(max_k, 0, -1):
                tail = base_lines[-k:]
                if not any(_is_meaningful_line(ln) for ln in tail):
                    continue
                if k == 1 and len(tail[0].strip()) < 6:
                    continue
                for idx in range(len(curr_lines) - k, -1, -1):
                    if curr_lines[idx : idx + k] == tail:
                        best_end = idx + k
                        break
                if best_end != -1:
                    break
            if best_end != -1:
                start_idx = max(start_idx, best_end)

    delta = curr_lines[start_idx:]
    while delta and _is_chrome_line(delta[0]):
        delta.pop(0)
    delta = _strip_leading_prompt_echo(delta, prompt_text)
    while delta and _is_chrome_line(delta[0]):
        delta.pop(0)
    while delta and _is_chrome_line(delta[-1]):
        delta.pop()

    return "\n".join(delta).strip()


def private_prompt_dir() -> Path:
    """Return an owner-only (0700) directory for oversized prompt files."""
    uid = os.getuid()
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        base_parent = Path(runtime_dir)
    else:
        base_parent = Path(tempfile.gettempdir())
    base_dir = base_parent / f"tern-agent-handoff-{uid}"
    if base_dir.is_symlink():
        raise TernAgentError(f"Refusing to use symlinked prompt directory: {base_dir}")
    base_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(base_dir)
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        raise TernAgentError(f"Prompt directory is not a real directory: {base_dir}")
    if st.st_uid != uid:
        raise TernAgentError(f"Prompt directory {base_dir} is not owned by uid {uid}")
    os.chmod(base_dir, 0o700)
    return base_dir


def write_large_prompt_file(peer_name: str, text: str) -> Path:
    base_dir = private_prompt_dir()
    safe_name = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in peer_name) or "peer"
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    fd, tmp_path = tempfile.mkstemp(prefix=f"{safe_name}-{ts}-", suffix=".md", dir=str(base_dir))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return Path(tmp_path)


class EventStream:
    """Non-blocking newline-framed reader over `tern events` with EOF and stderr handling."""

    def __init__(self, proc: subprocess.Popen[bytes], stderr_file: Any):
        self.proc = proc
        self.stderr_file = stderr_file
        self.stdout = proc.stdout
        self._fd: int | None = self.stdout.fileno() if self.stdout is not None else None
        if self._fd is not None:
            os.set_blocking(self._fd, False)
        self._buf = bytearray()
        self.eof = self._fd is None
        self.exit_code: int | None = None
        self.error: str | None = None

    def _pop_line(self) -> dict[str, Any] | None:
        while True:
            nl = self._buf.find(b"\n")
            if nl == -1:
                return None
            raw_line = bytes(self._buf[:nl])
            del self._buf[: nl + 1]
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue

    def _mark_eof(self) -> None:
        self.eof = True
        self._fd = None
        rc = self.proc.poll()
        if rc is None:
            try:
                rc = self.proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                rc = None
        self.exit_code = rc
        if rc not in (None, 0):
            try:
                self.stderr_file.seek(0)
                err_txt = self.stderr_file.read(512).decode("utf-8", errors="replace").strip()
            except OSError:
                err_txt = ""
            self.error = err_txt or f"tern events exited with status {rc}"

    def _fill(self) -> None:
        if self._fd is None:
            return
        while True:
            try:
                chunk = os.read(self._fd, 4096)
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                self._mark_eof()
                break
            if not chunk:
                self._mark_eof()
                break
            self._buf.extend(chunk)

    def read_event(self, timeout_s: float) -> dict[str, Any] | None:
        """Return the next decoded JSON event within `timeout_s`, or None."""
        # Always check buffered lines before calling select() so burst writes are never stranded.
        queued = self._pop_line()
        if queued is not None:
            return queued
        if self.eof or self._fd is None:
            return None

        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            self._fill()
            queued = self._pop_line()
            if queued is not None:
                return queued
            if self.eof or self._fd is None:
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([self._fd], [], [], remaining)
            if not ready:
                return None

    def drain(self, window_s: float = 0.25) -> None:
        """Discard the initial subscription snapshot burst before sending a prompt."""
        deadline = time.monotonic() + window_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.eof:
                break
            ev = self.read_event(min(0.08, remaining))
            if ev is None:
                break

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
        if self.stdout is not None:
            try:
                self.stdout.close()
            except OSError:
                pass
        if self.stderr_file is not None:
            try:
                self.stderr_file.close()
            except OSError:
                pass


def _safe_cmd_label(args: list[str]) -> str:
    """Summarize a Tern command for error messages without leaking prompt text or secrets."""
    if not args:
        return "tern"
    sub = args[0]
    if sub == "send" and len(args) >= 3:
        return f"tern send {args[1]} {args[2]}"
    if sub == "run" and len(args) >= 2:
        return f"tern run {args[1]}"
    if sub in ("agents", "new", "move") and len(args) >= 2:
        return f"tern {sub} {args[1]}"
    return f"tern {sub}"


class TernClient:
    """Thin wrapper over the `tern` CLI."""

    def __init__(self, window: str | None = None):
        self.window = window
        self._has_local_window: bool | None = None

    def _base_cmd(self, args: list[str]) -> list[str]:
        cmd = ["tern", *args]
        if self.window is not None:
            if "--" in cmd:
                idx = cmd.index("--")
                cmd[idx:idx] = ["--window", self.window]
            else:
                cmd.extend(["--window", self.window])
        return cmd

    def _run(
        self,
        args: list[str],
        *,
        check: bool = True,
        timeout: float | None = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        cmd = self._base_cmd(args)
        label = _safe_cmd_label(args)
        try:
            proc = subprocess.run(
                cmd,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise TernAgentError("`tern` CLI not found on PATH", exit_code=127) from exc
        except OSError as exc:
            raise TernAgentError(f"{label} could not start: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise TernAgentError(f"{label} timed out after {timeout}s", exit_code=124) from exc

        if check and proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip() or f"command exited {proc.returncode}"
            raise TernAgentError(f"{label} failed: {err}", exit_code=proc.returncode or 1)
        return proc

    def _run_json(self, args: list[str], *, check: bool = True, timeout: float | None = 30.0) -> Any:
        proc = self._run(args, check=check, timeout=timeout)
        if proc.returncode != 0:
            return None
        out = proc.stdout.strip()
        if not out:
            return {}
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            raise TernAgentError(f"Invalid JSON from {_safe_cmd_label(args)}") from exc

    def inspect(self) -> dict[str, Any]:
        data = self._run_json(["inspect", "--json"])
        if not isinstance(data, dict):
            raise TernAgentError("Unexpected response from `tern inspect --json`")
        return data

    def has_local_window(self, inspect_data: dict[str, Any] | None = None) -> bool:
        if self._has_local_window is not None:
            return self._has_local_window
        data = inspect_data if inspect_data is not None else self.inspect()
        for client in data.get("clients") or []:
            if client.get("controls") is True:
                self._has_local_window = True
                return True
        probe = self._run(["agents", "--json"], check=False, timeout=5.0)
        self._has_local_window = probe.returncode == 0
        return self._has_local_window

    def current_origin_pane(self, inspect_data: dict[str, Any]) -> int | None:
        env_pane = os.environ.get("TERN_PANE")
        if env_pane and env_pane.isdigit():
            pid = int(env_pane)
            if find_pane_in_inspect(inspect_data, pid) is not None:
                return pid
        for session in inspect_data.get("sessions") or []:
            if not session.get("shown"):
                continue
            for tab in session.get("tabs") or []:
                if not tab.get("shown"):
                    continue
                for block in tab.get("blocks") or []:
                    if block.get("focused") and isinstance(block.get("id"), int):
                        return block["id"]
        return None

    def process(self, pane_id: int) -> dict[str, Any]:
        data = self._run_json(["process", str(pane_id), "--json"], check=False)
        return data if isinstance(data, dict) else {}

    def split(self, target: int | str, direction: str, cwd: str, keep_open: bool = True) -> int:
        args = ["split", str(target), direction, "--cwd", cwd]
        if keep_open:
            args.append("--keep-open")
        args.append("--json")
        data = self._run_json(args)
        pane_id = extract_block_id(data)
        if pane_id is None:
            raise TernAgentError(f"Could not extract block id from `tern split --json`: {data!r}")
        return pane_id

    def new_tab(self, session_name: str | None, cwd: str, keep_open: bool = True) -> int:
        args = ["new", "tab"]
        if session_name:
            args.append(session_name)
        args.extend(["--cwd", cwd])
        if keep_open:
            args.append("--keep-open")
        args.append("--json")
        data = self._run_json(args)
        pane_id = extract_block_id(data)
        if pane_id is None:
            raise TernAgentError(f"Could not extract block id from `tern new tab --json`: {data!r}")
        return pane_id

    def move_to_new_tab(self, pane_id: int) -> tuple[bool, str]:
        proc = self._run(["move", str(pane_id), "tab", "new-tab"], check=False)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout).strip()

    def move_beside(self, pane_id: int, target: int, side: str = "right-of") -> tuple[bool, str]:
        proc = self._run(["move", str(pane_id), side, str(target)], check=False)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout).strip()

    def pip(
        self,
        pane_id: int,
        *,
        over: int | None = None,
        corner: str | None = None,
    ) -> tuple[bool, str]:
        args = ["pip", str(pane_id)]
        if over is not None:
            args.extend(["--over", str(over)])
        if corner is not None:
            args.extend(["--corner", corner])
        args.append("--json")
        proc = self._run(args, check=False)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout).strip()

    def dock(self, pane_id: int, side: str | None = None) -> tuple[bool, str]:
        args = ["dock", str(pane_id)]
        if side is not None:
            args.append(side)
        args.append("--json")
        proc = self._run(args, check=False)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout).strip()

    def run_cmd(self, pane_id: int, cmd_str: str) -> None:
        self._run(["run", str(pane_id), cmd_str])

    def keep_awake(self, pane_id: int, on: bool = True) -> tuple[bool, str]:
        proc = self._run(["keep-awake", str(pane_id), "on" if on else "off"], check=False)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout).strip()

    def wake(self, pane_id: int) -> None:
        self._run(["wake", str(pane_id)])

    def focus(self, pane_id: int) -> tuple[bool, str]:
        proc = self._run(["focus", str(pane_id)], check=False)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout).strip()

    def rename(self, target: int | str, name: str) -> tuple[bool, str]:
        proc = self._run(["rename", str(target), name], check=False)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout).strip()

    def park(self, pane_id: int) -> tuple[bool, str]:
        proc = self._run(["park", str(pane_id), "--json"], check=False)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout).strip()

    def unpark(
        self,
        pane_id: int,
        session: str | None = None,
        no_focus: bool = False,
    ) -> tuple[bool, str]:
        args = ["unpark", str(pane_id)]
        if session:
            args.append(session)
        if no_focus:
            args.append("--no-focus")
        args.append("--json")
        proc = self._run(args, check=False)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout).strip()

    def close(self, pane_id: int) -> None:
        self._run(["close", str(pane_id)])

    def send_paste(self, pane_id: int, text: str) -> None:
        # `--` prevents prompts starting with `-` or `--` from being parsed as CLI flags.
        self._run(["send", str(pane_id), "paste", "--", text])

    def send_keys(self, pane_id: int, *combos: str) -> None:
        self._run(["send", str(pane_id), "keys", *combos])

    def capture(self, pane_id: int, *, scrollback: bool = True, surfaces: bool = True) -> str:
        args = ["capture", str(pane_id)]
        if scrollback:
            args.append("--scrollback")
        if surfaces:
            args.append("--surfaces")
        proc = self._run(args, check=False, timeout=15.0)
        return proc.stdout if proc.returncode == 0 else ""

    def wait_prompt(self, pane_id: int, timeout: int = 8) -> bool:
        proc = self._run(
            ["wait", str(pane_id), "--until", "prompt", "--timeout", str(timeout)],
            check=False,
            timeout=timeout + 5.0,
        )
        return proc.returncode == 0

    def agents_list(self) -> list[dict[str, Any]]:
        data = self._run_json(["agents", "--json"], check=False, timeout=10.0)
        return data if isinstance(data, list) else []

    def agents_wait(
        self,
        pane_id: int,
        *,
        until: str = "idle,waiting_input",
        timeout: int = 180,
    ) -> dict[str, Any]:
        proc = self._run(
            ["agents", "wait", str(pane_id), "--until", until, "--timeout", str(timeout), "--json"],
            check=False,
            timeout=timeout + 15.0,
        )
        if proc.returncode == 124:
            return {"state": "timeout", "message": None, "error": (proc.stderr or proc.stdout).strip()}
        if proc.returncode != 0:
            return {"state": "error", "message": None, "error": (proc.stderr or proc.stdout).strip()}
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return {"state": "error", "message": None, "error": "Invalid JSON from `tern agents wait --json`"}
        if not isinstance(data, dict):
            return {"state": "error", "message": None, "error": "Unexpected response schema from `tern agents wait --json`"}
        state = data.get("state")
        if not isinstance(state, str) or state not in KNOWN_WAIT_STATES:
            return {"state": "error", "message": None, "error": f"Unknown state from `tern agents wait`: {state!r}"}
        msg = data.get("message")
        return {"state": state, "message": msg if isinstance(msg, str) else None, "error": None}

    def agents_transcript(self, pane_id: int, last: int = 20) -> list[dict[str, Any]] | None:
        data = self._run_json(["agents", "transcript", str(pane_id), "--last", str(last), "--json"], check=False)
        if data is None:
            return None
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("messages"), list):
            return data["messages"]
        return None

    def open_events_stream(self, filters: str = EVENT_FILTERS) -> EventStream:
        cmd = self._base_cmd(["events", "--filter", filters])
        stderr_file = tempfile.TemporaryFile()
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                bufsize=0,
            )
        except Exception:
            stderr_file.close()
            raise
        return EventStream(proc, stderr_file)


def default_state_path() -> Path:
    override = os.environ.get("TERN_AGENT_STATE_FILE")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "tern-agent-handoff" / "peers.json"


class PeerStore:
    """File-locked atomic JSON registry with per-peer operation serialization."""

    def __init__(self, path: Path | None = None):
        self.path = path or default_state_path()
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.peer_lock_dir = self.path.parent / "locks"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def _advisory_lock(self, key: str, busy_message: str) -> Iterator[None]:
        self.peer_lock_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        lock_file = self.peer_lock_dir / f"{digest}.lock"
        with lock_file.open("a+", encoding="utf-8") as lock_fh:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise TernAgentError(busy_message) from exc
            try:
                yield
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def peer_operation(self, name: str) -> Iterator[None]:
        """Serialize mutating operations for a single peer without blocking other peers."""
        with self._advisory_lock(
            f"peer:{name}",
            f"Peer '{name}' already has an operation in progress; retry after it finishes.",
        ):
            yield

    @contextmanager
    def pane_operation(self, pane_id: int) -> Iterator[None]:
        """Serialize operations targeting the same pane ID across different peer aliases."""
        with self._advisory_lock(
            f"pane:{pane_id}",
            f"Pane {pane_id} already has an operation in progress; retry after it finishes.",
        ):
            yield

    def _read_unlocked(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            raw = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise TernAgentError(f"Failed to read registry {self.path}: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TernAgentError(
                f"Registry {self.path} contains invalid JSON; preserving file for recovery."
            ) from exc
        if not isinstance(data, dict) or data.get("version") != STATE_VERSION or not isinstance(data.get("peers"), dict):
            raise TernAgentError(
                f"Registry {self.path} has unsupported schema or version; preserving file for recovery."
            )
        return data["peers"]

    def _write_unlocked(self, peers: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".peers-", suffix=".json", dir=str(self.path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"version": STATE_VERSION, "peers": peers}, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def all(self) -> dict[str, dict[str, Any]]:
        with self._locked():
            return self._read_unlocked()

    def get(self, name: str) -> dict[str, Any] | None:
        with self._locked():
            return self._read_unlocked().get(name)

    def put(self, name: str, record: dict[str, Any]) -> None:
        with self._locked():
            peers = self._read_unlocked()
            peers[name] = record
            self._write_unlocked(peers)

    def update_if_pane(self, name: str, expected_pane: int, record: dict[str, Any]) -> bool:
        with self._locked():
            peers = self._read_unlocked()
            current = peers.get(name)
            if current is None or int(current.get("pane", -1)) != expected_pane:
                return False
            peers[name] = record
            self._write_unlocked(peers)
            return True

    def delete(self, name: str) -> dict[str, Any] | None:
        with self._locked():
            peers = self._read_unlocked()
            removed = peers.pop(name, None)
            self._write_unlocked(peers)
            return removed

    def delete_if_pane(self, name: str, expected_pane: int) -> bool:
        with self._locked():
            peers = self._read_unlocked()
            current = peers.get(name)
            if current is None or int(current.get("pane", -1)) != expected_pane:
                return False
            del peers[name]
            self._write_unlocked(peers)
            return True


def _foreground_matches_agent(fg: dict[str, Any], agent: str, expected_cmd: str | None = None) -> bool:
    fg_name = Path(str(fg.get("name") or "")).name.lower()
    if not fg_name or fg_name in SHELL_NAMES:
        return False
    argv = [str(a) for a in (fg.get("argv") if isinstance(fg.get("argv"), list) else [])]
    argv0_base = Path(argv[0]).name.lower() if argv else ""

    script_base = ""
    if fg_name in RUNTIME_RUNNERS or argv0_base in RUNTIME_RUNNERS:
        is_env = fg_name == "env" or argv0_base == "env"
        for tok in argv[1:]:
            if not tok or tok.startswith("-"):
                continue
            if is_env and "=" in tok and not tok.startswith("/"):
                continue
            script_base = Path(tok).name.lower()
            break

    if agent == "omp":
        return (
            fg_name == "omp"
            or argv0_base == "omp"
            or script_base in ("omp", "omp.js", "omp.mjs")
            or script_base.startswith("omp-")
        )
    if agent == "agy":
        return (
            fg_name in ("agy", "agy-omp", "antigravity")
            or argv0_base in ("agy", "agy-omp", "antigravity")
            or script_base in ("agy", "agy.js", "agy-omp", "agy-omp.js", "agy-omp.mjs")
            or script_base.startswith(("agy-", "antigravity"))
        )
    if agent == "claude":
        return (
            fg_name == "claude"
            or argv0_base == "claude"
            or script_base in ("claude", "claude.js", "claude.mjs")
            or script_base.startswith("claude-")
        )
    if agent == "codex":
        return (
            fg_name == "codex"
            or argv0_base == "codex"
            or script_base in ("codex", "codex.js", "codex.mjs")
            or script_base.startswith("codex-")
        )
    if agent == "custom":
        if expected_cmd:
            try:
                parts = shlex.split(expected_cmd)
            except ValueError:
                parts = []
            if len(parts) >= 3 and parts[0] == "tern" and parts[1] == "plain":
                parts = parts[2:]
            if parts:
                exe = Path(parts[0]).name.lower()
                if exe and exe not in SHELL_NAMES:
                    return fg_name == exe or argv0_base == exe or script_base == exe
        return True
    return False


def _verify_live_agent(
    client: TernClient,
    pane_id: int,
    agent: str,
    *,
    local_window: bool,
    inspect_data: dict[str, Any] | None = None,
    expected_cmd: str | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Fail-closed check ensuring a pane runs the expected live non-shell agent."""
    data = inspect_data if inspect_data is not None else client.inspect()
    pane_info = find_pane_in_inspect(data, pane_id)
    if pane_info is None:
        return False, f"pane {pane_id} no longer exists", None
    if pane_info.get("exited") is not None:
        return False, f"pane {pane_id} has exited (status={pane_info['exited']})", pane_info
    if pane_info.get("hibernated"):
        return False, f"pane {pane_id} is hibernated", pane_info

    proc_info = client.process(pane_id)
    fg = proc_info.get("foreground") if isinstance(proc_info, dict) else None
    fg_name = Path(str(fg.get("name") or "")).name.lower() if isinstance(fg, dict) else ""
    if not isinstance(fg, dict) or not fg_name:
        return False, f"foreground process info unavailable for pane {pane_id}", pane_info
    if fg_name in SHELL_NAMES:
        return False, f"pane {pane_id} foreground process is shell '{fg_name}', not agent '{agent}'", pane_info
    if not _foreground_matches_agent(fg, agent, expected_cmd=expected_cmd):
        return (
            False,
            f"pane {pane_id} foreground process '{fg_name}' does not match agent '{agent}'",
            pane_info,
        )

    if local_window:
        for row in client.agents_list():
            if row.get("pane") == pane_id:
                state = row.get("state")
                if state in ("idle", "waiting_input"):
                    return True, "", pane_info
                if state == "exited":
                    return False, f"agent on pane {pane_id} exited", pane_info
                return False, f"agent on pane {pane_id} is currently {state}", pane_info

    return True, "", pane_info


def wait_agent_ready(
    client: TernClient,
    pane_id: int,
    agent: str,
    *,
    local_window: bool,
    timeout: float = DEFAULT_STARTUP_TIMEOUT,
    expected_cmd: str | None = None,
) -> dict[str, Any]:
    """Wait until positive evidence shows the launched agent is ready; fail closed on timeout."""
    deadline = time.monotonic() + timeout
    last_reason = "startup timed out"
    while time.monotonic() < deadline:
        inspect_data = client.inspect()
        pane_info = find_pane_in_inspect(inspect_data, pane_id)
        if pane_info is None:
            raise TernAgentError(f"Pane {pane_id} closed during agent startup")
        if pane_info.get("exited") is not None:
            raise TernAgentError(
                f"Agent pane {pane_id} exited with status {pane_info['exited']} during startup"
            )

        ok, reason, checked = _verify_live_agent(
            client,
            pane_id,
            agent,
            local_window=local_window,
            inspect_data=inspect_data,
            expected_cmd=expected_cmd,
        )
        last_reason = reason or last_reason
        if ok and checked is not None:
            quiet_ms = checked.get("quiet_ms", 0) or 0
            if checked.get("omp_session_file"):
                if not checked.get("working") and quiet_ms >= 300:
                    return checked
            elif local_window:
                return checked
            elif not checked.get("working") and quiet_ms >= 800:
                if agent != "omp":
                    return checked
                cap = client.capture(pane_id, scrollback=False, surfaces=True)
                if cap.strip() and quiet_ms >= 1500:
                    return checked
        time.sleep(0.4)

    raise TernAgentError(
        f"Agent '{agent}' on pane {pane_id} did not become ready within {timeout:.0f}s ({last_reason})",
        exit_code=124,
    )


def ensure_live_agent(
    client: TernClient,
    record: dict[str, Any],
    *,
    local_window: bool,
    reject_working: bool = False,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    pane_id = int(record["pane"])
    agent = record.get("agent", "omp")
    expected_cmd = record.get("command")
    scope_ok, scope_err = _scope_matches(record, client.window)
    if not scope_ok:
        raise TernAgentError(f"Peer '{record['name']}' target mismatch: {scope_err}")

    inspect_data = client.inspect()
    pane_info = find_pane_in_inspect(inspect_data, pane_id)
    if pane_info is None:
        raise TernAgentError(f"Pane {pane_id} no longer exists")
    if pane_info.get("exited") is not None:
        raise TernAgentError(f"Pane {pane_id} has exited (status={pane_info['exited']})")

    if pane_info.get("hibernated"):
        client.wake(pane_id)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            time.sleep(0.4)
            pane_info = find_pane_in_inspect(client.inspect(), pane_id)
            if pane_info is None:
                raise TernAgentError(f"Pane {pane_id} disappeared after wake")
            if not pane_info.get("hibernated"):
                break
        if pane_info.get("hibernated"):
            raise TernAgentError(f"Pane {pane_id} remained hibernated after wake")
        pane_info = wait_agent_ready(
            client, pane_id, agent, local_window=local_window, timeout=15.0, expected_cmd=expected_cmd
        )
    else:
        ok, reason, checked = _verify_live_agent(
            client,
            pane_id,
            agent,
            local_window=local_window,
            inspect_data=inspect_data,
            expected_cmd=expected_cmd,
        )
        if not ok or checked is None:
            raise TernAgentError(f"Refusing to send prompt to peer '{record['name']}': {reason}")
        pane_info = checked

    if reject_working and pane_info.get("working"):
        raise TernAgentError(f"Peer '{record['name']}' (pane {pane_id}) is still working on a previous turn.")

    awake_ok, awake_err = client.keep_awake(pane_id, True)
    if not awake_ok and warnings is not None:
        warnings.append(f"keep-awake failed on pane {pane_id}: {awake_err or 'nonzero exit'}")
    return pane_info


def prepare_payload(peer_name: str, message: str) -> tuple[str, str | None]:
    if len(message.encode("utf-8")) > MAX_INLINE_PROMPT_BYTES:
        prompt_path = write_large_prompt_file(peer_name, message)
        return f"Read and follow all instructions in {prompt_path}.", str(prompt_path)
    return message, None


def deliver_prompt(
    client: TernClient,
    peer_name: str,
    pane_id: int,
    message: str,
    *,
    send_delay: float = DEFAULT_SEND_DELAY,
) -> tuple[str, str | None]:
    payload, prompt_file = prepare_payload(peer_name, message)
    client.send_paste(pane_id, payload)
    time.sleep(send_delay)
    client.send_keys(pane_id, "Enter")
    return payload, prompt_file


def _non_echo_delta(baseline_capture: str, current_capture: str, prompt_text: str | None) -> str:
    return extract_capture_delta(baseline_capture, current_capture, prompt_text=prompt_text)


def _transcript_pairs(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(str(m.get("role") or ""), (m.get("text") or "").strip()) for m in messages]


def _new_transcript_messages(
    baseline_pairs: list[tuple[str, str]] | None,
    current_messages: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if baseline_pairs is None or current_messages is None:
        return []
    curr_pairs = _transcript_pairs(current_messages)
    if curr_pairs == baseline_pairs:
        return []
    if not baseline_pairs:
        return list(current_messages)
    base_len = len(baseline_pairs)
    if len(curr_pairs) >= base_len and curr_pairs[:base_len] == baseline_pairs:
        return current_messages[base_len:]
    max_k = min(base_len, len(curr_pairs))
    for k in range(max_k, 0, -1):
        if baseline_pairs[-k:] == curr_pairs[:k]:
            return current_messages[k:]
    return list(current_messages)


def wait_for_turn_completion(
    client: TernClient,
    pane_id: int,
    events_stream: EventStream,
    *,
    local_window: bool,
    omp_snap: dict[str, Any],
    baseline_capture: str,
    baseline_transcript_pairs: list[tuple[str, str]] | None,
    prompt_text: str | None,
    timeout: float,
) -> dict[str, Any]:
    """Wait for positive evidence that the submitted turn started and settled."""
    deadline = time.monotonic() + timeout
    saw_turn_start = False
    last_omp_path = omp_snap.get("path")
    base_ino = omp_snap.get("ino")
    base_size = omp_snap.get("size", 0)
    base_lines = omp_snap.get("lines", 0)

    def _refresh_omp_snap(pane_info: dict[str, Any]) -> None:
        nonlocal last_omp_path, base_ino, base_size, base_lines
        live_path = pane_info.get("omp_session_file")
        if live_path and live_path != last_omp_path:
            last_omp_path = live_path
            base_ino = None
            base_size = 0
            base_lines = 0

    def _check_omp_progress(pane_info: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal saw_turn_start
        _refresh_omp_snap(pane_info)
        if not last_omp_path:
            return None
        parsed = parse_omp_session(
            last_omp_path,
            after_line=base_lines,
            baseline_ino=base_ino,
            baseline_size=base_size,
        )
        if parsed["has_new_user"] or parsed["has_new_assistant"]:
            saw_turn_start = True
        if parsed["done"] and not pane_info.get("working"):
            return {
                "state": "idle",
                "outcome": parsed["outcome"] or "done",
                "wait_message": None,
                "omp_session_file": last_omp_path,
                "omp_parsed": parsed,
            }
        return None

    if local_window:
        start_deadline = min(deadline, time.monotonic() + 15.0)
        while time.monotonic() < start_deadline:
            ev = events_stream.read_event(0.25)
            if ev and ev.get("pane") == pane_id:
                kind = ev.get("event")
                state = ev.get("state")
                if kind in ("pane_exited", "pane_closed"):
                    return {"state": "exited", "outcome": None, "wait_message": None, "omp_session_file": last_omp_path}
                if kind == "pane_hibernated":
                    return {"state": "hibernated", "outcome": None, "wait_message": None, "omp_session_file": last_omp_path}
                if kind == "status_changed" and state in ("working", "waiting_input"):
                    saw_turn_start = True
                    if state == "waiting_input":
                        return {"state": "waiting_input", "outcome": None, "wait_message": None, "omp_session_file": last_omp_path}
                    break

            pane_info = find_pane_in_inspect(client.inspect(), pane_id)
            if pane_info is None or pane_info.get("exited") is not None:
                return {"state": "exited", "outcome": None, "wait_message": None, "omp_session_file": last_omp_path}
            if pane_info.get("hibernated"):
                return {"state": "hibernated", "outcome": None, "wait_message": None, "omp_session_file": last_omp_path}
            if pane_info.get("working"):
                saw_turn_start = True
                break
            omp_done = _check_omp_progress(pane_info)
            if omp_done is not None:
                return omp_done
            if saw_turn_start:
                break
            if _new_transcript_messages(
                baseline_transcript_pairs, client.agents_transcript(pane_id, last=TRANSCRIPT_WINDOW)
            ):
                saw_turn_start = True
                break

        if not saw_turn_start:
            return {
                "state": "timeout",
                "outcome": None,
                "wait_message": None,
                "error": "No evidence that the agent started processing the submitted prompt.",
                "omp_session_file": last_omp_path,
            }

        remaining = max(1, int(deadline - time.monotonic()))
        wait_res = client.agents_wait(pane_id, until="idle,waiting_input", timeout=remaining)
        state = wait_res["state"]
        return {
            "state": state,
            "outcome": "done" if state == "idle" else None,
            "wait_message": wait_res.get("message"),
            "error": wait_res.get("error"),
            "omp_session_file": last_omp_path,
        }

    # Remote daemon mode: drain buffered events even after EOF before falling back to polling.
    next_poll = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        wait_slice = min(1.0, max(0.05, remaining))
        ev = events_stream.read_event(wait_slice)
        if ev is None and events_stream.eof:
            time.sleep(min(0.4, wait_slice))

        if ev and ev.get("pane") == pane_id:
            kind = ev.get("event")
            if kind in ("pane_exited", "pane_closed"):
                return {"state": "exited", "outcome": None, "wait_message": None, "omp_session_file": last_omp_path}
            if kind == "pane_hibernated":
                return {"state": "hibernated", "outcome": None, "wait_message": None, "omp_session_file": last_omp_path}
            if kind == "status_changed":
                state = ev.get("state")
                if state == "working":
                    saw_turn_start = True
                elif state == "waiting_input":
                    return {"state": "waiting_input", "outcome": None, "wait_message": None, "omp_session_file": last_omp_path}
                elif state == "idle" and saw_turn_start:
                    return {
                        "state": "idle",
                        "outcome": ev.get("outcome") or "done",
                        "wait_message": None,
                        "omp_session_file": last_omp_path,
                    }

        if time.monotonic() >= next_poll or events_stream.eof:
            next_poll = time.monotonic() + 1.5
            pane_info = find_pane_in_inspect(client.inspect(), pane_id)
            if pane_info is None or pane_info.get("exited") is not None:
                return {"state": "exited", "outcome": None, "wait_message": None, "omp_session_file": last_omp_path}
            if pane_info.get("hibernated"):
                return {"state": "hibernated", "outcome": None, "wait_message": None, "omp_session_file": last_omp_path}

            omp_done = _check_omp_progress(pane_info)
            if omp_done is not None:
                return omp_done

            if not last_omp_path:
                quiet_ms = pane_info.get("quiet_ms", 0) or 0
                if not pane_info.get("working") and quiet_ms >= 3000:
                    curr_cap = client.capture(pane_id, scrollback=True, surfaces=True)
                    delta = _non_echo_delta(baseline_capture, curr_cap, prompt_text)
                    # Require non-echo output so a bare prompt echo never ends the turn.
                    if delta and (not saw_turn_start or quiet_ms >= 4000):
                        return {
                            "state": "idle",
                            "outcome": "done",
                            "wait_message": None,
                            "omp_session_file": last_omp_path,
                        }

    result: dict[str, Any] = {
        "state": "timeout",
        "outcome": None,
        "wait_message": None,
        "omp_session_file": last_omp_path,
    }
    if events_stream.error:
        result["error"] = events_stream.error
    return result


def extract_reply(
    client: TernClient,
    pane_id: int,
    *,
    local_window: bool,
    wait_info: dict[str, Any],
    omp_snap: dict[str, Any],
    baseline_capture: str,
    baseline_transcript_pairs: list[tuple[str, str]] | None,
    prompt_text: str | None,
) -> tuple[str, list[str], str, str | None]:
    """Return `(reply_text, tools_used, source, outcome_override)`."""
    final_omp_file = wait_info.get("omp_session_file") or omp_snap.get("path")
    base_ino = omp_snap.get("ino") if final_omp_file == omp_snap.get("path") else None
    base_size = omp_snap.get("size", 0) if final_omp_file == omp_snap.get("path") else 0
    base_lines = omp_snap.get("lines", 0) if final_omp_file == omp_snap.get("path") else 0

    if final_omp_file:
        parsed = wait_info.get("omp_parsed")
        if parsed is None or (wait_info["state"] == "idle" and not parsed.get("done")):
            deadline = time.monotonic() + (1.5 if wait_info["state"] == "idle" else 0.0)
            while True:
                parsed = parse_omp_session(
                    final_omp_file,
                    after_line=base_lines,
                    baseline_ino=base_ino,
                    baseline_size=base_size,
                )
                if parsed["done"] or time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
        if parsed and (parsed["reply"] or parsed["tools_used"] or parsed["done"]):
            return parsed["reply"], parsed["tools_used"], "omp_session_file", parsed.get("outcome")

    if local_window:
        wait_msg = wait_info.get("wait_message")
        if wait_info["state"] in ("idle", "waiting_input") and isinstance(wait_msg, str) and wait_msg.strip():
            return wait_msg.strip(), [], "tern_agents_wait", None
        transcript = client.agents_transcript(pane_id, last=TRANSCRIPT_WINDOW)
        added = _new_transcript_messages(baseline_transcript_pairs, transcript)
        for msg in reversed(added):
            if msg.get("role") == "assistant":
                text = (msg.get("text") or "").strip()
                tools = msg.get("tools") if isinstance(msg.get("tools"), list) else []
                tool_names = [
                    str(t.get("name") or t) if isinstance(t, dict) else str(t)
                    for t in tools
                ]
                if text:
                    return text, tool_names, "tern_agents_transcript", None

    current_cap = client.capture(pane_id, scrollback=True, surfaces=True)
    delta = _non_echo_delta(baseline_capture, current_cap, prompt_text)
    return delta, [], "capture_delta", None


def read_text_arg(text: str | None, file_path: str | None, label: str) -> str:
    if text is not None and file_path is not None:
        raise TernAgentError(f"Pass only one of --{label} or --{label}-file", exit_code=2)
    if file_path is not None:
        try:
            if file_path == "-":
                content = sys.stdin.read()
            else:
                path = Path(file_path).expanduser()
                if not path.is_file():
                    raise TernAgentError(f"File not found: {path}", exit_code=2)
                content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise TernAgentError(f"Could not read --{label}-file: {exc}") from exc
    elif text is not None:
        content = text
    else:
        raise TernAgentError(f"One of --{label} or --{label}-file is required", exit_code=2)
    if not content.strip():
        raise TernAgentError(f"{label} must not be empty", exit_code=2)
    return content


def _resolve_effective_host(host: str, local_window: bool) -> str:
    if host != "auto":
        return host
    if local_window:
        return "park"
    fallback = os.environ.get("TERN_AGENT_PARK_FALLBACK", "pip").strip().lower()
    if fallback not in ("tab", "pip"):
        raise TernAgentError(
            f"Invalid TERN_AGENT_PARK_FALLBACK='{fallback}' (expected 'tab' or 'pip')",
            exit_code=2,
        )
    return fallback


def _launch_in_pane(client: TernClient, pane_id: int, launch_cmd: str, warnings: list[str]) -> None:
    client.wait_prompt(pane_id, timeout=5)
    client.run_cmd(pane_id, launch_cmd)
    ok, err = client.keep_awake(pane_id, True)
    if not ok:
        warnings.append(f"keep-awake failed on pane {pane_id}: {err or 'nonzero exit'}")


def _warn_if_failed(res: tuple[bool, str], label: str, warnings: list[str]) -> None:
    ok, err = res
    if not ok:
        warnings.append(f"{label} failed: {err or 'nonzero exit'}")


def _apply_placement_after_split(
    client: TernClient,
    pane_id: int,
    name: str,
    origin_pane: int,
    *,
    desired: str,
    pip_corner: str,
    warnings: list[str],
) -> tuple[str, str | None, str | None]:
    """Place a freshly split pane; return `(actual_hosting, fallback_reason, fallback_error)`."""
    if desired == "park":
        ok, err = client.park(pane_id)
        if ok:
            _warn_if_failed(client.focus(origin_pane), f"focus origin pane {origin_pane}", warnings)
            return "parked", None, None
        reason = err or "tern park failed"
    elif desired == "pip":
        ok, err = client.pip(pane_id, over=origin_pane, corner=pip_corner)
        if ok:
            _warn_if_failed(client.focus(origin_pane), f"focus origin pane {origin_pane}", warnings)
            return "pip", None, None
        reason = err or "tern pip failed"
    else:
        return "split", None, None

    moved, move_err = client.move_to_new_tab(pane_id)
    if moved:
        _warn_if_failed(client.rename(pane_id, name), f"rename tab '{name}'", warnings)
        _warn_if_failed(client.focus(origin_pane), f"focus origin pane {origin_pane}", warnings)
        return "tab", reason, None
    return "split", reason, move_err or "tern move to new-tab failed"


def _compute_reuse_mismatch(
    record: dict[str, Any],
    *,
    agent: str | None,
    cmd: str | None,
    cwd: str | None,
    model: str | None,
    preset: str | None,
    profile: str | None,
    thinking: str | None,
    mode: str | None,
    yolo: bool,
    plain: bool,
    agent_args: str | None,
    extra_args: list[str],
) -> dict[str, Any]:
    if not has_launch_overrides(
        agent=agent,
        cmd=cmd,
        cwd=cwd,
        model=model,
        preset=preset,
        profile=profile,
        thinking=thinking,
        mode=mode,
        yolo=yolo,
        plain=plain,
        agent_args=agent_args,
        extra_args=extra_args,
    ):
        return {}

    reasons: list[str] = []
    rec_agent = record.get("agent", "omp")
    if agent is not None and agent != rec_agent:
        reasons.append(f"agent '{rec_agent}' != requested '{agent}'")
    if cwd is not None:
        req_cwd = os.path.abspath(cwd)
        if record.get("cwd") and req_cwd != os.path.abspath(str(record["cwd"])):
            reasons.append(f"cwd '{record.get('cwd')}' != requested '{req_cwd}'")

    flag_overrides = has_launch_overrides(
        cmd=cmd,
        model=model,
        preset=preset,
        profile=profile,
        thinking=thinking,
        mode=mode,
        yolo=yolo,
        plain=plain,
        agent_args=agent_args,
        extra_args=extra_args,
    )
    if flag_overrides:
        effective_agent = agent or rec_agent
        requested_cmd = build_agent_command(
            effective_agent,
            cmd=cmd,
            model=model,
            preset=preset,
            profile=profile,
            thinking=thinking,
            mode=mode,
            yolo=yolo,
            plain=plain,
            agent_args=agent_args,
            extra_args=extra_args,
        )
        if requested_cmd != record.get("command"):
            reasons.append(f"command '{record.get('command')}' != requested '{requested_cmd}'")

    if not reasons:
        return {}
    return {
        "launch_args_ignored": True,
        "note": f"Reused live peer '{record['name']}'; ignored: {'; '.join(reasons)}.",
    }


def _open_peer_unlocked(
    client: TernClient,
    store: PeerStore,
    name: str,
    *,
    agent: str | None = None,
    cmd: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
    preset: str | None = None,
    profile: str | None = None,
    thinking: str | None = None,
    mode: str | None = None,
    yolo: bool = False,
    plain: bool = False,
    host: str = "auto",
    pip_corner: str = DEFAULT_PIP_CORNER,
    agent_args: str | None = None,
    extra_args: list[str] | None = None,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
    reuse: bool = False,
) -> dict[str, Any]:
    extras = list(extra_args or [])
    effective_agent = agent or "omp"
    work_cwd = os.path.abspath(cwd or os.getcwd())
    launch_cmd = build_agent_command(
        effective_agent,
        cmd=cmd,
        model=model,
        preset=preset,
        profile=profile,
        thinking=thinking,
        mode=mode,
        yolo=yolo,
        plain=plain,
        agent_args=agent_args,
        extra_args=extras,
    )

    inspect_data = client.inspect()
    existing = store.get(name)
    if existing:
        scope_ok, scope_err = _scope_matches(existing, client.window)
        if not scope_ok:
            raise TernAgentError(
                f"Peer '{name}' is registered under a different Tern target ({scope_err}); "
                "use a different name or remove the existing registration explicitly."
            )
        pane_info = find_pane_in_inspect(inspect_data, int(existing["pane"]))
        if pane_info is not None and pane_info.get("exited") is None:
            if reuse:
                out: dict[str, Any] = {
                    **existing,
                    "reused": True,
                    "live": True,
                    "parked": bool(pane_info.get("parked", False)),
                }
                out.update(
                    _compute_reuse_mismatch(
                        existing,
                        agent=agent,
                        cmd=cmd,
                        cwd=cwd,
                        model=model,
                        preset=preset,
                        profile=profile,
                        thinking=thinking,
                        mode=mode,
                        yolo=yolo,
                        plain=plain,
                        agent_args=agent_args,
                        extra_args=extras,
                    )
                )
                return out
            raise TernAgentError(
                f"Peer '{name}' is already alive on pane {existing['pane']}. Use --reuse, call it, or close it first."
            )

    local_window = client.has_local_window(inspect_data)
    origin_pane = client.current_origin_pane(inspect_data)
    target_session = current_session_name(inspect_data, origin_pane)
    effective_host = _resolve_effective_host(host, local_window)
    hosting = "tab"
    fallback_reason: str | None = None
    fallback_error: str | None = None
    warnings: list[str] = []
    pane_id: int | None = None

    try:
        if effective_host in ("park", "pip"):
            if effective_host == "park" and (not local_window or origin_pane is None):
                pane_id = client.new_tab(target_session, cwd=work_cwd, keep_open=True)
                _warn_if_failed(client.rename(pane_id, name), f"rename tab '{name}'", warnings)
                _launch_in_pane(client, pane_id, launch_cmd, warnings)
                if origin_pane is not None:
                    _warn_if_failed(client.focus(origin_pane), f"focus origin pane {origin_pane}", warnings)
                hosting = "tab"
                fallback_reason = (
                    "no local Tern window (controls: true) on this host"
                    if not local_window
                    else "no origin pane found to split for park"
                )
            elif effective_host == "pip" and origin_pane is None:
                pane_id = client.new_tab(target_session, cwd=work_cwd, keep_open=True)
                _warn_if_failed(client.rename(pane_id, name), f"rename tab '{name}'", warnings)
                _launch_in_pane(client, pane_id, launch_cmd, warnings)
                hosting = "tab"
                fallback_reason = "no origin pane found for picture-in-picture"
            else:
                assert origin_pane is not None
                pane_id = client.split(origin_pane, "right", cwd=work_cwd, keep_open=True)
                _launch_in_pane(client, pane_id, launch_cmd, warnings)
                hosting, fallback_reason, fallback_error = _apply_placement_after_split(
                    client,
                    pane_id,
                    name,
                    origin_pane,
                    desired=effective_host,
                    pip_corner=pip_corner,
                    warnings=warnings,
                )
                if not local_window and host == "auto" and effective_host == "pip":
                    if hosting == "pip":
                        fallback_reason = "no local Tern window (controls: true) on this host; floated as picture-in-picture"
                    else:
                        fallback_reason = (
                            f"no local Tern window (controls: true) on this host; "
                            f"pip fallback failed ({fallback_reason})"
                        )
        elif effective_host == "tab":
            pane_id = client.new_tab(target_session, cwd=work_cwd, keep_open=True)
            _warn_if_failed(client.rename(pane_id, name), f"rename tab '{name}'", warnings)
            _launch_in_pane(client, pane_id, launch_cmd, warnings)
            if origin_pane is not None:
                _warn_if_failed(client.focus(origin_pane), f"focus origin pane {origin_pane}", warnings)
            hosting = "tab"
            if not local_window and host == "auto":
                fallback_reason = "no local Tern window (controls: true) on this host; opened tab in current session"
        elif effective_host == "split":
            if origin_pane is None:
                raise TernAgentError("No origin pane found to split")
            pane_id = client.split(origin_pane, "right", cwd=work_cwd, keep_open=True)
            _launch_in_pane(client, pane_id, launch_cmd, warnings)
            hosting = "split"
        else:
            raise TernAgentError(f"Unknown host mode: {effective_host}", exit_code=2)

        ready_info = wait_agent_ready(
            client,
            pane_id,
            effective_agent,
            local_window=local_window,
            timeout=startup_timeout,
            expected_cmd=launch_cmd,
        )
        if ready_info.get("session_name"):
            target_session = ready_info["session_name"]

        now = utc_now_iso()
        scope = _current_target_scope(client.window)
        record: dict[str, Any] = {
            "name": name,
            "agent": effective_agent,
            "command": launch_cmd,
            "pane": pane_id,
            "cwd": work_cwd,
            "hosting": hosting,
            "session_name": target_session,
            "origin_pane": origin_pane,
            "daemon_socket": scope["daemon_socket"],
            "window_key": scope["window_key"],
            "omp_session_file": ready_info.get("omp_session_file"),
            "created_at": now,
            "last_used_at": now,
            "turns": 0,
        }
        store.put(name, record)
    except Exception as exc:
        cleanup_err: str | None = None
        if pane_id is not None:
            try:
                client.close(pane_id)
            except Exception as cexc:
                cleanup_err = str(cexc)
            if origin_pane is not None:
                client.focus(origin_pane)
        if isinstance(exc, TernAgentError):
            details = dict(exc.details)
            if pane_id is not None:
                details["cleaned_up_pane"] = pane_id if cleanup_err is None else None
            if cleanup_err:
                details["cleanup_error"] = f"pane {pane_id}: {cleanup_err}"
            raise TernAgentError(str(exc), exit_code=exc.exit_code, details=details) from exc
        raise TernAgentError(
            f"Failed to open peer '{name}': {exc}",
            details={"cleaned_up_pane": pane_id if cleanup_err is None else None, "cleanup_error": cleanup_err},
        ) from exc

    out = {
        **record,
        "local_window": local_window,
        "parked": bool(ready_info.get("parked", hosting == "parked")),
        "live": True,
        "reused": False,
    }
    if hosting == "pip":
        out["pip_corner"] = pip_corner
    if fallback_reason:
        out["fallback_reason"] = fallback_reason
    if fallback_error:
        out["fallback_error"] = fallback_error
    if warnings:
        out["warnings"] = warnings
    return out


def open_peer(client: TernClient, store: PeerStore, name: str, **kwargs: Any) -> dict[str, Any]:
    with store.peer_operation(name):
        return _open_peer_unlocked(client, store, name, **kwargs)


def _dispatch_and_observe_unlocked(
    client: TernClient,
    store: PeerStore,
    record: dict[str, Any],
    message: str,
    *,
    wait: bool,
    timeout: float,
    keys: list[str] | None = None,
    count_turn: bool = True,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    pane_id = int(record["pane"])
    agent = record.get("agent", "omp")
    local_window = client.has_local_window()
    collected_warnings = list(warnings or [])
    with store.pane_operation(pane_id):
        pane_info = ensure_live_agent(
            client,
            record,
            local_window=local_window,
            reject_working=(keys is None),
            warnings=collected_warnings,
        )
        omp_session_file = pane_info.get("omp_session_file") or record.get("omp_session_file")

        omp_snap: dict[str, Any] = {"path": omp_session_file, "ino": None, "size": 0, "lines": 0}
        baseline_capture = ""
        baseline_transcript_pairs: list[tuple[str, str]] | None = None
        events_stream: EventStream | None = None

        try:
            if wait:
                omp_snap = _file_snapshot(omp_session_file)
                if not omp_session_file:
                    baseline_capture = client.capture(pane_id, scrollback=True, surfaces=True)
                if local_window:
                    raw_transcript = client.agents_transcript(pane_id, last=TRANSCRIPT_WINDOW)
                    baseline_transcript_pairs = (
                        _transcript_pairs(raw_transcript) if raw_transcript is not None else None
                    )
                events_stream = client.open_events_stream()
                events_stream.drain(window_s=0.25)

            sent_payload: str | None = None
            prompt_file: str | None = None
            if keys is None:
                sent_payload, prompt_file = deliver_prompt(client, record["name"], pane_id, message)
            else:
                if message:
                    sent_payload, prompt_file = prepare_payload(record["name"], message)
                    client.send_paste(pane_id, sent_payload)
                    if keys:
                        time.sleep(DEFAULT_SEND_DELAY)
                if keys:
                    client.send_keys(pane_id, *keys)

            if not wait:
                new_turns = int(record.get("turns", 0)) + (1 if count_turn else 0)
                updated = {
                    **record,
                    "omp_session_file": omp_session_file,
                    "last_used_at": utc_now_iso(),
                    "turns": new_turns,
                }
                store.update_if_pane(record["name"], pane_id, updated)
                res: dict[str, Any] = {
                    "name": record["name"],
                    "pane": pane_id,
                    "agent": agent,
                    "state": "dispatched" if count_turn else "answered",
                    "turn": new_turns,
                    "hosting": updated.get("hosting"),
                    "local_window": local_window,
                    "omp_session_file": omp_session_file,
                }
                if prompt_file:
                    res["prompt_file"] = prompt_file
                if collected_warnings:
                    res["warnings"] = collected_warnings
                return res

            assert events_stream is not None
            wait_info = wait_for_turn_completion(
                client,
                pane_id,
                events_stream,
                local_window=local_window,
                omp_snap=omp_snap,
                baseline_capture=baseline_capture,
                baseline_transcript_pairs=baseline_transcript_pairs,
                prompt_text=sent_payload,
                timeout=timeout,
            )
        finally:
            if events_stream is not None:
                events_stream.close()

        final_omp_file = wait_info.get("omp_session_file") or omp_session_file
        reply, tools_used, source, outcome_override = extract_reply(
            client,
            pane_id,
            local_window=local_window,
            wait_info=wait_info,
            omp_snap=omp_snap,
            baseline_capture=baseline_capture,
            baseline_transcript_pairs=baseline_transcript_pairs,
            prompt_text=sent_payload,
        )

        new_turns = int(record.get("turns", 0)) + (1 if count_turn else 0)
        updated = {
            **record,
            "omp_session_file": final_omp_file,
            "last_used_at": utc_now_iso(),
            "turns": new_turns,
        }
        store.update_if_pane(record["name"], pane_id, updated)

        result: dict[str, Any] = {
            "name": record["name"],
            "pane": pane_id,
            "agent": agent,
            "state": wait_info["state"],
            "outcome": outcome_override if outcome_override is not None else wait_info.get("outcome"),
            "turn": new_turns,
            "reply": reply,
            "reply_source": source,
            "tools_used": tools_used,
            "hosting": updated.get("hosting"),
            "local_window": local_window,
            "omp_session_file": final_omp_file,
        }
        if wait_info.get("error"):
            result["error"] = wait_info["error"]
        if prompt_file:
            result["prompt_file"] = prompt_file
        if collected_warnings:
            result["warnings"] = collected_warnings
        return result


def send_and_optionally_wait(
    client: TernClient,
    store: PeerStore,
    record: dict[str, Any],
    message: str,
    *,
    wait: bool,
    timeout: float,
) -> dict[str, Any]:
    with store.peer_operation(record["name"]):
        return _dispatch_and_observe_unlocked(
            client, store, record, message, wait=wait, timeout=timeout, count_turn=True
        )


def reconcile_peer(
    record: dict[str, Any],
    inspect_data: dict[str, Any],
    agents_by_pane: dict[int, dict[str, Any]],
    window: str | None = None,
) -> dict[str, Any]:
    scope_ok, scope_err = _scope_matches(record, window)
    if not scope_ok:
        return {**record, "live": False, "state": "scope_mismatch", "parked": False, "note": scope_err}
    pane_id = int(record["pane"])
    pane_info = find_pane_in_inspect(inspect_data, pane_id)
    if pane_info is None:
        return {**record, "live": False, "state": "closed", "parked": False}
    if pane_info.get("exited") is not None:
        return {
            **record,
            "live": False,
            "state": "exited",
            "exited": pane_info["exited"],
            "parked": bool(pane_info.get("parked", False)),
        }
    agent_row = agents_by_pane.get(pane_id)
    if agent_row:
        state = agent_row.get("state") or "idle"
    elif pane_info.get("hibernated"):
        state = "hibernated"
    elif pane_info.get("working"):
        state = "working"
    else:
        state = "idle"
    if pane_info.get("parked"):
        hosting = "parked"
    elif pane_info.get("pip"):
        hosting = "pip"
    else:
        hosting = record.get("hosting")
    return {
        **record,
        "live": True,
        "state": state,
        "hosting": hosting,
        "parked": bool(pane_info.get("parked", False)),
        "hibernated": bool(pane_info.get("hibernated", False)),
        "session_name": pane_info.get("session_name") or record.get("session_name"),
        "omp_session_file": pane_info.get("omp_session_file") or record.get("omp_session_file"),
    }


def _require_peer(store: PeerStore, name: str) -> dict[str, Any]:
    record = store.get(name)
    if record is None:
        raise TernAgentError(f"Unknown peer '{name}'. Run `list` or open it with `open {name}`.")
    return record


def _open_kwargs_from_args(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "agent": args.agent,
        "cmd": args.cmd,
        "cwd": args.cwd,
        "model": args.model,
        "preset": args.preset,
        "profile": args.profile,
        "thinking": args.thinking,
        "mode": args.mode,
        "yolo": args.yolo,
        "plain": args.plain,
        "host": args.host,
        "pip_corner": args.pip_corner,
        "agent_args": args.agent_args,
        "extra_args": getattr(args, "extra_args", None) or [],
        "startup_timeout": args.startup_timeout,
    }


def _resolve_or_open_for_dispatch(
    client: TernClient,
    store: PeerStore,
    name: str,
    *,
    auto_open: bool,
    open_kwargs: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Return `(live_record, reuse_notice, open_warnings)` while holding the peer lock."""
    record = store.get(name)
    alive = False
    if record is not None:
        scope_ok, scope_err = _scope_matches(record, client.window)
        if not scope_ok:
            raise TernAgentError(
                f"Peer '{name}' is registered under a different Tern target ({scope_err}); "
                "use a different name or remove the existing registration explicitly."
            )
        pane_info = find_pane_in_inspect(client.inspect(), int(record["pane"]))
        alive = pane_info is not None and pane_info.get("exited") is None

    if record is None or not alive:
        if not auto_open:
            if record is None:
                raise TernAgentError(
                    f"Unknown peer '{name}'. Pass --auto-open or run `open {name}` first."
                )
            raise TernAgentError(
                f"Peer '{name}' (pane {record['pane']}) is no longer live. Pass --auto-open or reopen it."
            )
        opened = _open_peer_unlocked(client, store, name, reuse=True, **open_kwargs)
        return _require_peer(store, name), {}, list(opened.get("warnings") or [])

    notice = _compute_reuse_mismatch(
        record,
        agent=open_kwargs["agent"],
        cmd=open_kwargs["cmd"],
        cwd=open_kwargs["cwd"],
        model=open_kwargs["model"],
        preset=open_kwargs["preset"],
        profile=open_kwargs["profile"],
        thinking=open_kwargs["thinking"],
        mode=open_kwargs["mode"],
        yolo=open_kwargs["yolo"],
        plain=open_kwargs["plain"],
        agent_args=open_kwargs["agent_args"],
        extra_args=open_kwargs["extra_args"],
    )
    return record, notice, []


def _apply_hosting_action(
    client: TernClient,
    store: PeerStore,
    record: dict[str, Any],
    *,
    action: str,
    session: str | None = None,
    focus: bool = False,
    corner: str | None = None,
    over: int | None = None,
    side: str | None = None,
) -> dict[str, Any]:
    pane_id = int(record["pane"])
    scope_ok, scope_err = _scope_matches(record, client.window)
    if not scope_ok:
        raise TernAgentError(f"Peer '{record['name']}' target mismatch: {scope_err}")

    if action == "park":
        ok, err = client.park(pane_id)
        if not ok:
            raise TernAgentError(f"Could not park '{record['name']}' (pane {pane_id}): {err}")
        updated = {**record, "hosting": "parked", "last_used_at": utc_now_iso()}
        store.update_if_pane(record["name"], pane_id, updated)
        return {"name": record["name"], "pane": pane_id, "parked": True, "hosting": "parked"}

    if action == "unpark":
        if client.has_local_window():
            ok, err = client.unpark(pane_id, session=session, no_focus=not focus)
            if not ok:
                raise TernAgentError(f"Could not unpark '{record['name']}' (pane {pane_id}): {err}")
            updated = {**record, "hosting": "tab", "last_used_at": utc_now_iso()}
            store.update_if_pane(record["name"], pane_id, updated)
            return {"name": record["name"], "pane": pane_id, "unparked": True, "focused": focus, "hosting": "tab"}
        if focus:
            ok, err = client.focus(pane_id)
            if not ok:
                raise TernAgentError(f"Could not focus '{record['name']}' (pane {pane_id}): {err}")
            return {
                "name": record["name"],
                "pane": pane_id,
                "unparked": False,
                "focused": True,
                "hosting": record.get("hosting"),
                "note": "no local Tern window; focused pane directly",
            }
        raise TernAgentError(
            "No local Tern window on this host to unpark. Pass --focus to jump to the pane directly."
        )

    if action == "pip":
        target_over = over if over is not None else record.get("origin_pane")
        inspect_data = client.inspect()
        pane_info = find_pane_in_inspect(inspect_data, pane_id)
        target_info = find_pane_in_inspect(inspect_data, int(target_over)) if target_over is not None else None
        is_cross_tab = bool(
            pane_info is not None
            and target_info is not None
            and pane_info.get("tab_id") is not None
            and pane_info.get("tab_id") != target_info.get("tab_id")
        )
        warnings: list[str] = []

        if is_cross_tab:
            assert target_over is not None
            moved, move_err = client.move_beside(pane_id, int(target_over), "right-of")
            if not moved:
                raise TernAgentError(
                    f"Could not move '{record['name']}' (pane {pane_id}) beside pane {target_over}: {move_err}"
                )
            try:
                ok, err = client.pip(pane_id, over=target_over, corner=corner)
            except Exception as exc:
                ok, err = False, str(exc)
            if ok:
                _warn_if_failed(client.focus(int(target_over)), f"focus origin pane {target_over}", warnings)
            else:
                try:
                    rolled_back, rb_err = client.move_to_new_tab(pane_id)
                except Exception as rb_exc:
                    rolled_back, rb_err = False, str(rb_exc)
                if rolled_back:
                    _warn_if_failed(client.rename(pane_id, record["name"]), f"rename tab '{record['name']}'", warnings)
                    if target_over is not None:
                        _warn_if_failed(client.focus(int(target_over)), f"focus origin pane {target_over}", warnings)
                    store.update_if_pane(
                        record["name"],
                        pane_id,
                        {**record, "hosting": "tab", "last_used_at": utc_now_iso()},
                    )
                    details = {"actual_hosting": "tab", "rolled_back": True}
                    if warnings:
                        details["warnings"] = warnings
                    raise TernAgentError(
                        f"Could not float '{record['name']}' (pane {pane_id}) as PiP after moving tabs: {err}",
                        details=details,
                    )
                store.update_if_pane(
                    record["name"],
                    pane_id,
                    {**record, "hosting": "split", "last_used_at": utc_now_iso()},
                )
                raise TernAgentError(
                    f"Could not float '{record['name']}' (pane {pane_id}) as PiP after moving tabs: {err}; "
                    f"rollback to tab failed: {rb_err}",
                    details={"actual_hosting": "split", "rolled_back": False},
                )
        else:
            ok, err = client.pip(pane_id, over=target_over, corner=corner)
            if not ok:
                raise TernAgentError(f"Could not float '{record['name']}' (pane {pane_id}) as PiP: {err}")

        updated = {**record, "hosting": "pip", "last_used_at": utc_now_iso()}
        store.update_if_pane(record["name"], pane_id, updated)
        out: dict[str, Any] = {
            "name": record["name"],
            "pane": pane_id,
            "hosting": "pip",
            "corner": corner,
            "over": target_over,
        }
        if warnings:
            out["warnings"] = warnings
        return out

    if action == "dock":
        ok, err = client.dock(pane_id, side=side)
        if not ok:
            raise TernAgentError(f"Could not dock '{record['name']}' (pane {pane_id}): {err}")
        updated = {**record, "hosting": "split", "last_used_at": utc_now_iso()}
        store.update_if_pane(record["name"], pane_id, updated)
        return {"name": record["name"], "pane": pane_id, "hosting": "split", "side": side}

    raise TernAgentError(f"Unknown hosting action: {action}")


def cmd_open(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    return open_peer(client, store, args.name, reuse=args.reuse, **_open_kwargs_from_args(args))


def cmd_adopt(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    with store.peer_operation(args.name), store.pane_operation(args.pane):
        inspect_data = client.inspect()
        all_peers = store.all()
        existing = all_peers.get(args.name)
        if existing and not args.replace:
            scope_ok, scope_err = _scope_matches(existing, client.window)
            if not scope_ok:
                raise TernAgentError(
                    f"Peer '{args.name}' is registered under a different Tern target ({scope_err}). "
                    "Pass --replace to overwrite."
                )
            old_info = find_pane_in_inspect(inspect_data, int(existing["pane"]))
            if old_info is not None and old_info.get("exited") is None and int(existing["pane"]) != args.pane:
                raise TernAgentError(
                    f"Peer '{args.name}' already tracks live pane {existing['pane']}. Pass --replace to overwrite."
                )
        for other_name, other_rec in all_peers.items():
            if other_name == args.name:
                continue
            scope_ok, _ = _scope_matches(other_rec, client.window)
            if scope_ok and int(other_rec.get("pane", -1)) == args.pane:
                raise TernAgentError(
                    f"Pane {args.pane} is already tracked by peer '{other_name}'."
                )

        local_window = client.has_local_window(inspect_data)
        ok, reason, pane_info = _verify_live_agent(
            client, args.pane, args.agent, local_window=local_window, inspect_data=inspect_data
        )
        if not ok or pane_info is None:
            raise TernAgentError(f"Cannot adopt pane {args.pane}: {reason}")

        awake_ok, awake_err = client.keep_awake(args.pane, True)
        warnings = [f"keep-awake failed on pane {args.pane}: {awake_err}"] if not awake_ok else []
        now = utc_now_iso()
        scope = _current_target_scope(client.window)
        if pane_info.get("parked"):
            hosting = "parked"
        elif pane_info.get("pip"):
            hosting = "pip"
        else:
            hosting = "adopted"
        record: dict[str, Any] = {
            "name": args.name,
            "agent": args.agent,
            "command": pane_info.get("command") or pane_info.get("program"),
            "pane": args.pane,
            "cwd": pane_info.get("cwd"),
            "hosting": hosting,
            "session_name": pane_info.get("session_name"),
            "origin_pane": client.current_origin_pane(inspect_data),
            "daemon_socket": scope["daemon_socket"],
            "window_key": scope["window_key"],
            "omp_session_file": pane_info.get("omp_session_file"),
            "created_at": now,
            "last_used_at": now,
            "turns": 0,
        }
        store.put(args.name, record)
        out = {**record, "live": True, "parked": bool(pane_info.get("parked", False))}
        if warnings:
            out["warnings"] = warnings
        return out


def cmd_call(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    message = read_text_arg(args.message, args.message_file, "message")
    kwargs = _open_kwargs_from_args(args)
    with store.peer_operation(args.name):
        record, notice, open_warnings = _resolve_or_open_for_dispatch(
            client, store, args.name, auto_open=args.auto_open, open_kwargs=kwargs
        )
        res = _dispatch_and_observe_unlocked(
            client,
            store,
            record,
            message,
            wait=not args.no_wait,
            timeout=args.timeout,
            count_turn=True,
            warnings=open_warnings,
        )
        res.update(notice)
        return res


def cmd_answer(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    if args.text is None and not args.keys:
        raise TernAgentError("Pass --text and/or --keys to `answer`", exit_code=2)
    with store.peer_operation(args.name):
        record = _require_peer(store, args.name)
        return _dispatch_and_observe_unlocked(
            client,
            store,
            record,
            args.text or "",
            wait=args.wait,
            timeout=args.timeout,
            keys=list(args.keys or []),
            count_turn=False,
        )


def cmd_handoff(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    summary = read_text_arg(args.summary, args.summary_file, "summary")
    kwargs = _open_kwargs_from_args(args)
    if args.unpark and args.focus and kwargs["host"] == "auto":
        kwargs["host"] = "split"
    with store.peer_operation(args.name):
        record, notice, open_warnings = _resolve_or_open_for_dispatch(
            client, store, args.name, auto_open=True, open_kwargs=kwargs
        )
        res = _dispatch_and_observe_unlocked(
            client,
            store,
            record,
            summary,
            wait=args.wait,
            timeout=args.timeout,
            count_turn=True,
            warnings=open_warnings,
        )
        res.update(notice)
        if args.unpark or args.focus:
            refreshed = store.get(args.name) or record
            if client.has_local_window() and refreshed.get("hosting") == "parked":
                try:
                    unpark_res = _apply_hosting_action(
                        client, store, refreshed, action="unpark", focus=args.focus
                    )
                    res["unparked"] = unpark_res["unparked"]
                    res["hosting"] = unpark_res["hosting"]
                    res["focused"] = unpark_res["focused"]
                except TernAgentError as exc:
                    res["unparked"] = False
                    res["hosting_error"] = str(exc)
                    if args.focus:
                        ok, f_err = client.focus(int(refreshed["pane"]))
                        res["focused"] = ok
                        if not ok:
                            res["focus_error"] = f_err
            elif args.focus:
                ok, f_err = client.focus(int(refreshed["pane"]))
                res["unparked"] = False
                res["focused"] = ok
                if not ok:
                    res["focus_error"] = f_err
                elif not client.has_local_window():
                    res["note"] = res.get("note") or "no local Tern window; focused pane directly"
        return res


def cmd_read(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    record = _require_peer(store, args.name)
    scope_ok, scope_err = _scope_matches(record, client.window)
    if not scope_ok:
        raise TernAgentError(f"Peer '{args.name}' target mismatch: {scope_err}")
    pane_id = int(record["pane"])
    pane_info = find_pane_in_inspect(client.inspect(), pane_id)
    if pane_info is None:
        raise TernAgentError(f"Pane {pane_id} for peer '{args.name}' is no longer open")

    if args.raw:
        return {
            "name": args.name,
            "pane": pane_id,
            "source": "capture_raw",
            "text": client.capture(pane_id, scrollback=True, surfaces=True),
        }

    omp_session_file = pane_info.get("omp_session_file") or record.get("omp_session_file")
    if omp_session_file:
        parsed = parse_omp_session(omp_session_file, after_line=0)
        if parsed["messages"]:
            return {
                "name": args.name,
                "pane": pane_id,
                "source": "omp_session_file",
                "omp_session_file": omp_session_file,
                "messages": parsed["messages"][-args.last :],
            }

    if client.has_local_window():
        transcript = client.agents_transcript(pane_id, last=args.last)
        if transcript:
            return {
                "name": args.name,
                "pane": pane_id,
                "source": "tern_agents_transcript",
                "messages": transcript,
            }

    return {
        "name": args.name,
        "pane": pane_id,
        "source": "capture_raw",
        "text": client.capture(pane_id, scrollback=True, surfaces=True),
    }


def cmd_list(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    # Snapshot registry before inspecting Tern so concurrently opened peers are never pruned.
    peers = store.all()
    inspect_data = client.inspect()
    local_window = client.has_local_window(inspect_data)
    agents_by_pane: dict[int, dict[str, Any]] = {}
    if local_window:
        for row in client.agents_list():
            if isinstance(row.get("pane"), int):
                agents_by_pane[row["pane"]] = row

    rows: list[dict[str, Any]] = []
    pruned: list[str] = []
    for name, record in sorted(peers.items()):
        row = reconcile_peer(record, inspect_data, agents_by_pane, window=client.window)
        if args.prune and not row["live"] and row["state"] != "scope_mismatch":
            try:
                with store.peer_operation(name):
                    if store.delete_if_pane(name, int(record["pane"])):
                        pruned.append(name)
                        continue
            except TernAgentError:
                pass
        rows.append(row)

    out: dict[str, Any] = {"local_window": local_window, "peers": rows}
    if pruned:
        out["pruned"] = pruned
    return out


def cmd_park(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    with store.peer_operation(args.name):
        return _apply_hosting_action(client, store, _require_peer(store, args.name), action="park")


def cmd_unpark(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    with store.peer_operation(args.name):
        return _apply_hosting_action(
            client, store, _require_peer(store, args.name), action="unpark", session=args.session, focus=args.focus
        )


def cmd_pip(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    with store.peer_operation(args.name):
        return _apply_hosting_action(
            client, store, _require_peer(store, args.name), action="pip", corner=args.corner, over=args.over
        )


def cmd_dock(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    with store.peer_operation(args.name):
        return _apply_hosting_action(client, store, _require_peer(store, args.name), action="dock", side=args.side)


def cmd_close(args: argparse.Namespace, client: TernClient, store: PeerStore) -> dict[str, Any]:
    selectors = int(bool(args.name)) + int(bool(args.all)) + int(bool(args.prune))
    if selectors != 1:
        raise TernAgentError("Pass exactly one of a peer name, --all, or --prune", exit_code=2)

    if args.prune:
        peers = store.all()
        inspect_data = client.inspect()
        removed: list[str] = []
        for name, record in list(peers.items()):
            scope_ok, _ = _scope_matches(record, client.window)
            if not scope_ok:
                continue
            pane_info = find_pane_in_inspect(inspect_data, int(record["pane"]))
            if pane_info is None or pane_info.get("exited") is not None:
                try:
                    with store.peer_operation(name):
                        if store.delete_if_pane(name, int(record["pane"])):
                            removed.append(name)
                except TernAgentError:
                    continue
        return {"pruned": removed}

    targets = list(store.all().keys()) if args.all else [args.name]
    closed: list[dict[str, Any]] = []
    for name in targets:
        with store.peer_operation(name):
            record = store.get(name)
            if record is None:
                if args.all:
                    continue
                raise TernAgentError(f"Unknown peer '{name}'. Run `list` or open it with `open {name}`.")
            scope_ok, scope_err = _scope_matches(record, client.window)
            if not scope_ok:
                raise TernAgentError(f"Refusing to close '{name}': {scope_err}")
            pane_id = int(record["pane"])
            with store.pane_operation(pane_id):
                inspect_data = client.inspect()
                pane_info = find_pane_in_inspect(inspect_data, pane_id)
                if pane_info is not None:
                    client.close(pane_id)
                store.delete_if_pane(name, pane_id)
                closed.append({"name": name, "pane": pane_id, "was_open": pane_info is not None})
    return {"closed": closed}


def _add_open_options(parser: argparse.ArgumentParser, *, default_agent: str | None) -> None:
    parser.add_argument("--agent", choices=("omp", "agy", "claude", "codex", "custom"), default=default_agent)
    parser.add_argument("--cmd", help="Raw launch command (required when --agent custom)")
    parser.add_argument("--cwd", help="Working directory for the peer pane (default: current directory)")
    parser.add_argument("--model", help="Model name passed to the peer agent")
    parser.add_argument("--preset", help="Model preset (omp --preset)")
    parser.add_argument("--profile", help="Isolated profile (omp/codex --profile)")
    parser.add_argument(
        "--thinking",
        "--effort",
        dest="thinking",
        help="Thinking/effort level (omp --thinking, agy/claude --effort)",
    )
    parser.add_argument("--mode", help="Execution/permission mode (agy --mode, claude --permission-mode)")
    parser.add_argument("--yolo", action="store_true", help="Pass the agent's auto-approve flag")
    parser.add_argument("--plain", action="store_true", help="Prefix command with `tern plain`")
    parser.add_argument(
        "--host",
        choices=HOST_CHOICES,
        default="auto",
        help="Placement: auto (park locally, else pip/TERN_AGENT_PARK_FALLBACK), park, pip, tab, split",
    )
    parser.add_argument("--pip-corner", choices=PIP_CORNERS, default=DEFAULT_PIP_CORNER)
    parser.add_argument("--agent-args", help="Extra arguments parsed via shlex and appended to the launch command")
    parser.add_argument("--startup-timeout", type=float, default=DEFAULT_STARTUP_TIMEOUT)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tern_agent.py",
        description=(
            "Persistent cross-agent call and handoff helper over Tern panes. "
            "Pass verbatim agent flags after `--` on open/call/handoff."
        ),
    )
    parser.add_argument("--window", help="Target Tern window key")
    parser.add_argument(
        "--text",
        dest="text_output",
        action="store_true",
        help="Print compact human-readable output instead of JSON",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_open = sub.add_parser("open", help="Launch and host a named peer agent pane")
    p_open.add_argument("name")
    _add_open_options(p_open, default_agent="omp")
    p_open.add_argument("--reuse", action="store_true", help="Return existing live peer instead of failing")

    p_adopt = sub.add_parser("adopt", help="Register an existing Tern agent pane for reuse")
    p_adopt.add_argument("name")
    p_adopt.add_argument("--pane", type=int, required=True)
    p_adopt.add_argument("--agent", choices=("omp", "agy", "claude", "codex", "custom"), default="omp")
    p_adopt.add_argument("--replace", action="store_true", help="Replace an existing live registration with this name")

    p_call = sub.add_parser("call", help="Send a prompt to a peer agent and reuse its live session")
    p_call.add_argument("name")
    p_call.add_argument("--message")
    p_call.add_argument("--message-file", help="Path to prompt file, or '-' for stdin")
    p_call.add_argument("--timeout", type=float, default=DEFAULT_TURN_TIMEOUT)
    p_call.add_argument("--no-wait", action="store_true")
    p_call.add_argument("--auto-open", action="store_true")
    _add_open_options(p_call, default_agent=None)

    p_answer = sub.add_parser("answer", help="Reply to a peer stuck in waiting_input")
    p_answer.add_argument("name")
    p_answer.add_argument("--text", help="Text pasted into the peer pane")
    p_answer.add_argument("--keys", nargs="+", help="Key combos sent after optional text (e.g. Enter)")
    wait_grp = p_answer.add_mutually_exclusive_group()
    wait_grp.add_argument("--wait", dest="wait", action="store_true", default=True)
    wait_grp.add_argument("--no-wait", dest="wait", action="store_false")
    p_answer.add_argument("--timeout", type=float, default=DEFAULT_ANSWER_TIMEOUT)

    p_handoff = sub.add_parser("handoff", help="Transfer a session brief to a new or existing peer")
    p_handoff.add_argument("name")
    p_handoff.add_argument("--summary")
    p_handoff.add_argument("--summary-file", help="Path to handoff summary file, or '-' for stdin")
    p_handoff.add_argument("--unpark", action="store_true", help="Unpark target pane after handoff")
    p_handoff.add_argument("--focus", action="store_true", help="Focus target pane after handoff")
    p_handoff.add_argument("--wait", action="store_true", help="Wait for the peer turn to finish")
    p_handoff.add_argument("--timeout", type=float, default=DEFAULT_TURN_TIMEOUT)
    _add_open_options(p_handoff, default_agent=None)

    p_read = sub.add_parser("read", help="Read recent messages or raw capture from a peer")
    p_read.add_argument("name")
    p_read.add_argument("--last", type=int, default=6)
    p_read.add_argument("--raw", action="store_true")

    p_list = sub.add_parser("list", help="List peers reconciled with live Tern state")
    p_list.add_argument("--prune", action="store_true")

    p_park = sub.add_parser("park", help="Park a peer pane")
    p_park.add_argument("name")

    p_unpark = sub.add_parser("unpark", help="Unpark a peer pane")
    p_unpark.add_argument("name")
    p_unpark.add_argument("--session")
    p_unpark.add_argument("--focus", action="store_true")

    p_pip = sub.add_parser("pip", help="Float a peer pane as a picture in picture")
    p_pip.add_argument("name")
    p_pip.add_argument("--corner", choices=PIP_CORNERS, default=DEFAULT_PIP_CORNER)
    p_pip.add_argument("--over", type=int, help="Owner pane id to float over")

    p_dock = sub.add_parser("dock", help="Dock a picture-in-picture peer back into a split")
    p_dock.add_argument("name")
    p_dock.add_argument("side", nargs="?", choices=DOCK_SIDES)

    p_close = sub.add_parser("close", help="Close a peer pane and remove it from the registry")
    p_close.add_argument("name", nargs="?")
    p_close.add_argument("--all", action="store_true")
    p_close.add_argument("--prune", action="store_true")

    return parser


def format_text(command: str, data: dict[str, Any]) -> str:
    if command == "list":
        mode = "local" if data.get("local_window") else "remote-daemon"
        lines = [f"mode: {mode}"]
        for p in data.get("peers") or []:
            lines.append(
                f"- {p['name']} [{p['agent']}] pane={p['pane']} state={p['state']} "
                f"hosting={p.get('hosting')} turns={p.get('turns', 0)}"
            )
        return "\n".join(lines)
    if command in ("call", "answer", "handoff") and "reply" in data:
        header = f"{data.get('name')} pane={data.get('pane')} state={data.get('state')} turn={data.get('turn', '-')}"
        body = data.get("reply") or ""
        return f"{header}\n{body}".strip()
    return json.dumps(data, ensure_ascii=False, indent=2)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    cli_argv, extra_args = split_passthrough(raw_argv)
    parser = build_parser()
    args = parser.parse_args(cli_argv)
    if extra_args and args.command not in ("open", "call", "handoff"):
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"Passthrough args after `--` are only supported on open/call/handoff (got {args.command})",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    args.extra_args = extra_args
    client = TernClient(window=args.window)
    store = PeerStore()

    dispatch = {
        "open": cmd_open,
        "adopt": cmd_adopt,
        "call": cmd_call,
        "answer": cmd_answer,
        "handoff": cmd_handoff,
        "read": cmd_read,
        "list": cmd_list,
        "park": cmd_park,
        "unpark": cmd_unpark,
        "pip": cmd_pip,
        "dock": cmd_dock,
        "close": cmd_close,
    }
    try:
        data = dispatch[args.command](args, client, store)
    except TernAgentError as exc:
        print(json.dumps({"ok": False, "error": str(exc), **exc.details}, ensure_ascii=False), file=sys.stderr)
        return exc.exit_code
    except subprocess.TimeoutExpired:
        print(json.dumps({"ok": False, "error": "tern subprocess timed out"}, ensure_ascii=False), file=sys.stderr)
        return 124
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    if args.text_output:
        print(format_text(args.command, data))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
