#!/usr/bin/env python3
"""Tern pane handoff; no daemon, database or persistent task state."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

PREFIX = "TERN-HANDOFF"
INLINE_LIMIT = 14 * 1024
class HandoffError(Exception):
    pass


def emit(state, **fields):
    print(json.dumps({"state": state, **fields}, ensure_ascii=False), flush=True)


def marker(task_id, kind):
    return f"{PREFIX} {task_id} {kind}"


def has_line(text, line):
    return isinstance(text, str) and line in (part.strip() for part in text.splitlines())


def positive_id(value):
    if not str(value).isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError("pane ID must be a positive integer")
    return str(value)


def task_id(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError):
        raise argparse.ArgumentTypeError("task ID must be a UUID")


class Tern:
    def __init__(self, window=None):
        self.window = window or ""
        self.exe = os.environ.get("TERN_EXE") or "tern"

    def run(self, *args, timeout=15, parse=False):
        words = [self.exe, *args]
        if self.window:
            # Window flag belongs before -- (used for verbatim prompt / launch argv).
            words[2:2] = ["--window", self.window]
        try:
            p = subprocess.run(words, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise HandoffError(f"Tern {args[0]} unavailable or timed out: {e}") from e
        if p.returncode:
            reason = p.stderr.strip() or p.stdout.strip()
            raise HandoffError(f"Tern {args[0]} exited {p.returncode}: {reason[:600]}")
        if parse:
            try:
                return json.loads(p.stdout)
            except json.JSONDecodeError as e:
                raise HandoffError(f"Tern {args[0]} did not return JSON") from e
        return p.stdout

    def agents(self):
        rows = self.run("agents", "--json", parse=True)
        if not isinstance(rows, list):
            raise HandoffError("unexpected Tern agents JSON")
        return rows

    def agent(self, pane, *, missing_ok=False):
        rows = [r for r in self.agents() if str(r.get("pane")) == str(pane)]
        if len(rows) == 1:
            return rows[0]
        if not rows and missing_ok:
            return None
        raise HandoffError(f"pane {pane} is not a unique Agent in this window")

    def transcript(self, pane):
        rows = self.run("agents", "transcript", str(pane), "--last", "200", "--json", parse=True)
        if not isinstance(rows, list):
            raise HandoffError("unexpected Tern transcript JSON")
        return rows

    def send(self, pane, text):
        # Never re-send after an uncertain paste or Return. Knowledge of the
        # emitted CLI success alone cannot prove native chat accepted a prompt.
        self.run("send", str(pane), "paste", "--", text)
        self.run("send", str(pane), "keys", "Enter")

    def wait(self, pane, seconds):
        return self.run("agents", "wait", str(pane), "--until", "idle,waiting_input",
                        "--timeout", str(seconds), "--json", timeout=seconds + 4, parse=True)


def request_present(messages, line):
    return any(m.get("role") == "user" and has_line(m.get("text"), line) for m in messages)


def response(messages, request, wanted):
    """Accept a new assistant reply after the exact user request, not a tool
    result, user echo, or an earlier turn. A later user message invalidates
    the candidate (an operator intervened)."""
    indexes = [i for i, m in enumerate(messages)
               if m.get("role") == "user" and has_line(m.get("text"), request)]
    if len(indexes) != 1:
        return None
    tail = messages[indexes[0] + 1:]
    if any(m.get("role") == "user" for m in tail):
        return None
    assistants = [m.get("text", "") for m in tail if m.get("role") == "assistant"]
    if not assistants:
        return None
    text = assistants[-1]
    if not isinstance(text, str) or not text.strip():
        return None
    if text.strip().splitlines()[0].strip() != wanted:
        return None
    return text


def workflow_line(workflow_id, round_no, limit, source):
    return f"TERN-HANDOFF-WORKFLOW {workflow_id} ROUND {round_no}/{limit} SOURCE {source}"


def previous_workflow(messages, ident):
    req = marker(ident, "REQUEST")
    if not response(messages, req, marker(ident, "RESULT")):
        raise HandoffError("previous call is not a verified completed turn")
    text = next(m["text"] for m in messages
                if m.get("role") == "user" and has_line(m.get("text"), req))
    matches = [re.fullmatch(r"TERN-HANDOFF-WORKFLOW ([0-9a-f-]+) ROUND (\d+)/(\d+) SOURCE (\d+)", line.strip())
               for line in text.splitlines()]
    matches = [m for m in matches if m]
    if len(matches) != 1:
        raise HandoffError("previous call has no unique workflow receipt; do not guess a session")
    root, round_no, limit, source = matches[0].groups()
    return task_id(root), int(round_no), int(limit), source


def prompt_for(mode, ident, task, workflow=None):
    req = marker(ident, "REQUEST")
    if mode == "call":
        receipt = (workflow + "\n") if workflow else ""
        return (f"{req}\n{receipt}You are a delegated Agent. Follow the task and its scope. "
                "The caller retains ownership. Complete this single delegation and return to the caller; "
                "do not independently dispatch another Agent, request a new review round, or message another pane "
                "unless the task explicitly authorizes that separate delegation. Return a final response whose first line is exactly:\n"
                f"{marker(ident, 'RESULT')}\nThen report outcome, evidence, remaining issues and files changed. "
                "Do not claim checks you did not run.\n\nTASK:\n" + task)
    return (f"{req}\nYou are the prospective successor. Read the task, inspect the specified project "
            "and verify its branch, state, scope and access without modifying it. "
            "If you can take over, respond with the exact first line:\n"
            f"{marker(ident, 'READY')}\n"
            "Summarize the state you checked. Stop this turn. Do not begin implementation "
            f"until a new user message contains the exact line {marker(ident, 'START')}. "
            "If not ready, explain the blocker without the READY marker.\n\nTASK:\n" + task)


def task_text(task, ident):
    if len(task.encode("utf-8")) <= INLINE_LIMIT:
        return task, None
    root = Path(tempfile.mkdtemp(prefix=f"tern-agent-handoff-{ident}-"))
    path = root / "task.md"
    path.write_text(task, encoding="utf-8")
    return f"Read the complete task from this same-host file before acting: {path}", str(root)


def git_root(path):
    try:
        p = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=5)
        return Path(p.stdout.strip()).resolve() if p.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def check_project(source, cwd):
    source_cwd = source.get("cwd")
    if not source_cwd:
        raise HandoffError("source Agent did not report a cwd; cannot confirm the same project")
    origin = Path(source_cwd).expanduser().resolve()
    if not origin.is_dir() or not cwd.is_dir():
        raise HandoffError("source and target directories must be accessible on the same host")
    root = git_root(origin)
    if root:
        if git_root(cwd) != root:
            raise HandoffError("target must use the source Agent's same Git working tree")
    elif cwd != origin:
        raise HandoffError("without a Git repository, use the exact source directory")


def ready_agent(tern, pane, source, deadline, expect_model):
    while time.monotonic() < deadline:
        row = tern.agent(pane, missing_ok=True)
        if row:
            if "host" not in source or "host" not in row or row["host"] != source["host"]:
                raise HandoffError("could not confirm source and target are on the same Host")
            if row.get("state") in ("waiting_input", "exited"):
                raise HandoffError(f"new Agent is {row['state']}; inspect it in Tern")
            if row.get("state") == "idle":
                if expect_model and expect_model.casefold() not in str(row.get("model") or "").casefold():
                    # Model chip can arrive after the first idle snapshot.
                    time.sleep(0.5)
                    continue
                messages = tern.transcript(pane)
                if any(m.get("role") == "user" for m in messages):
                    raise HandoffError("target already has user turns; refusing to reuse it")
                return row
        time.sleep(0.5)
    raise HandoffError("new Agent/model not ready; inspect the pane (do not blindly start another)")


def observe_submission(tern, pane, req, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if request_present(tern.transcript(pane), req):
            return True
        row = tern.agent(pane)
        if row.get("state") in ("waiting_input", "exited"):
            return False
        time.sleep(0.5)
    return False


def dispatch(args):
    if not args.command:
        raise HandoffError("specify the target Agent launch command after --")
    command = args.command[1:] if args.command[0] == "--" else args.command
    if not command:
        raise HandoffError("empty launch command")
    if any(x in ("--resume", "--continue", "--fork") for x in command[1:]):
        raise HandoffError("start a fresh Agent instead of resuming a session")
    ident = str(uuid.uuid4())
    task = sys.stdin.read().strip()
    if not task:
        raise HandoffError("task must be provided on stdin")
    tern = Tern(args.window)
    source = args.source or os.environ.get("TERN_PANE")
    if not source or not source.isdigit() or int(source) < 1:
        raise HandoffError("specify --source or run inside an identifiable Tern Agent")
    src = tern.agent(source)
    tern.window = tern.window or str(src.get("window") or "")
    cwd = Path(args.cwd).expanduser().resolve()
    check_project(src, cwd)
    text, temp = task_text(task, ident)
    info = {"id": ident, "mode": args.mode, "source": source, "window": tern.window,
            "temp_dir": temp}
    workflow = None
    if args.mode == "call":
        info.update(workflow_id=ident, round=1, max_rounds=args.max_rounds)
        workflow = workflow_line(ident, 1, args.max_rounds, source)
    emit("creating", **info)
    new = tern.run("split", source, "right", "--cwd", str(cwd), "--json", "--", *command, parse=True)
    pane = positive_id(new["block"])
    if pane == source:
        raise HandoffError("Tern returned the source pane instead of a new pane")
    info["pane"] = pane
    emit("created", **info)
    try:
        ready_agent(tern, pane, src, time.monotonic() + args.ready_timeout, args.expect_model)
        tern.send(pane, prompt_for(args.mode, ident, text, workflow))
        if not observe_submission(tern, pane, marker(ident, "REQUEST"), args.ready_timeout):
            emit("submission_unconfirmed", **info, note="Inspect in Tern; do not resend automatically")
            return 1
        parked = False
        if not args.no_park:
            try:
                tern.run("park", pane)
                parked = True
            except HandoffError as e:
                emit("park_unavailable", **info, note=str(e))
        emit("submitted", **info, parked=parked)
        return 0
    except HandoffError as e:
        emit("blocked", **info, note=str(e))
        return 1


def followup(args):
    """Only the caller of a verified call can continue its existing session."""
    tern = Tern(args.window)
    pane, previous = args.pane, args.previous_id
    source = args.source or os.environ.get("TERN_PANE")
    if not source or not source.isdigit() or int(source) < 1 or source == pane:
        raise HandoffError("identify the original source Agent, not the target pane")
    src = tern.agent(source)
    tern.window = tern.window or str(src.get("window") or "")
    target = tern.agent(pane)
    if "host" not in src or "host" not in target or src["host"] != target["host"]:
        raise HandoffError("could not confirm same Host for this follow-up")
    cwd = Path(args.cwd).expanduser().resolve()
    check_project(src, cwd)
    check_project(target, cwd)
    if target.get("state") != "idle":
        raise HandoffError("target must be idle before sending another turn")
    if args.expect_model and args.expect_model.casefold() not in str(target.get("model") or "").casefold():
        raise HandoffError("target model no longer matches the requested model")
    root, round_no, limit, owner = previous_workflow(tern.transcript(pane), previous)
    if owner != source:
        raise HandoffError("only the original caller can continue this workflow")
    info = {"workflow_id": root, "round": round_no, "max_rounds": limit, "pane": pane,
            "source": source, "window": tern.window, "previous_id": previous}
    if round_no >= limit:
        emit("budget_exhausted", **info, note="No further review round; report remaining findings")
        return 3
    task = sys.stdin.read().strip()
    if not task:
        raise HandoffError("follow-up task must be provided on stdin")
    ident = str(uuid.uuid4())
    text, temp = task_text(task, ident)
    info.update(id=ident, mode="call", round=round_no+1, temp_dir=temp)
    emit("sending", **info)
    try:
        tern.send(pane, prompt_for("call", ident, text, workflow_line(root, round_no+1, limit, source)))
        if observe_submission(tern, pane, marker(ident, "REQUEST"), args.ready_timeout):
            emit("submitted", **info, reused=True)
            return 0
    except HandoffError as e:
        emit("submission_unconfirmed", **info, note=str(e))
        return 1
    emit("submission_unconfirmed", **info, note="Inspect same pane; do not resend automatically")
    return 1


def collect(args):
    tern = Tern(args.window)
    req = marker(args.id, "REQUEST")
    want = marker(args.id, "RESULT" if args.mode == "call" else "READY")
    info = {"id": args.id, "pane": args.pane, "mode": args.mode, "window": tern.window}
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        seconds = max(1, min(30, int(deadline - time.monotonic())))
        row = tern.agent(args.pane)
        if row.get("state") == "exited":
            emit("exited", **info); return 1
        if row.get("state") == "waiting_input":
            emit("waiting_input", **info); return 2
        if row.get("state") == "idle":
            result = response(tern.transcript(args.pane), req, want)
            if result:
                emit("completed" if args.mode == "call" else "ready", **info, result=result)
                return 0
        try:
            row = tern.wait(args.pane, seconds)
        except HandoffError as e:
            if "exited 124" not in str(e):
                emit("blocked", **info, note=str(e)); return 1
            continue
        if row.get("state") == "waiting_input":
            emit("waiting_input", **info); return 2
        # A stale idle is not a result. Give the actual transcript time to arrive.
        time.sleep(0.5)
    emit("timeout", **info, note="Collect again with the same id; do not resend")
    return 124


def release(args):
    tern = Tern(args.window)
    info = {"pane": args.pane, "id": args.id, "window": tern.window}
    start = marker(args.id, "START")
    messages = tern.transcript(args.pane)
    if request_present(messages, start):
        emit("accepted", **info, note="START was already observed; no duplicate send")
        return 0
    if tern.agent(args.pane).get("state") != "idle" or not response(
        messages, marker(args.id, "REQUEST"), marker(args.id, "READY")
    ):
        emit("not_ready", **info, note="No matching completed READY turn; keep sender paused")
        return 1
    try:
        tern.send(args.pane, start + "\nThe caller has stopped writing and transfers task ownership. "
                  "Continue the agreed task within its authorized scope.")
        if observe_submission(tern, args.pane, start, args.ready_timeout):
            emit("accepted", **info)
            return 0
    except HandoffError as e:
        emit("release_unconfirmed", **info, note=str(e))
        return 1
    emit("release_unconfirmed", **info, note="Keep sender paused; inspect transcript, do not blindly resend")
    return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    p = subs.add_parser("dispatch", help="start a new Agent, send stdin, park")
    p.add_argument("--mode", choices=("call", "handoff"), required=True)
    p.add_argument("--source", type=positive_id)
    p.add_argument("--window")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--expect-model", help="optional substring of the displayed target model")
    p.add_argument("--ready-timeout", type=int, default=45)
    p.add_argument("--max-rounds", type=int, default=2, help="call workflow's total rounds including first")
    p.add_argument("--no-park", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p = subs.add_parser("followup", help="continue a completed call in the same Agent session, within its budget")
    p.add_argument("--pane", type=positive_id, required=True)
    p.add_argument("--previous-id", type=task_id, required=True)
    p.add_argument("--source", type=positive_id)
    p.add_argument("--window")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--expect-model")
    p.add_argument("--ready-timeout", type=int, default=45)
    p = subs.add_parser("collect", help="verify matching result or READY reply")
    p.add_argument("--mode", choices=("call", "handoff"), required=True)
    p.add_argument("--pane", type=positive_id, required=True)
    p.add_argument("--id", type=task_id, required=True)
    p.add_argument("--window")
    p.add_argument("--timeout", type=int, default=300)
    p = subs.add_parser("release", help="commit a confirmed handoff after sender stops writing")
    p.add_argument("--pane", type=positive_id, required=True)
    p.add_argument("--id", type=task_id, required=True)
    p.add_argument("--window")
    p.add_argument("--ready-timeout", type=int, default=45)
    args = parser.parse_args()
    if any(getattr(args, name, 1) <= 0 for name in ("timeout", "ready_timeout", "max_rounds")):
        parser.error("timeouts and round budget must be positive")
    try:
        return {"dispatch": dispatch, "followup": followup, "collect": collect, "release": release}[args.action](args)
    except (HandoffError, KeyError, ValueError, OSError) as e:
        emit("error", note=str(e))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
