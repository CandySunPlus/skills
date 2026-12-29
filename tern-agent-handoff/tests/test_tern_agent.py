#!/usr/bin/env python3
"""Unit and regression tests for tern_agent.py (stdlib unittest + real OS pipes)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "tern_agent.py"
SPEC = importlib.util.spec_from_file_location("tern_agent", SCRIPT_PATH)
assert SPEC and SPEC.loader
tern_agent = importlib.util.module_from_spec(SPEC)
sys.modules["tern_agent"] = tern_agent
SPEC.loader.exec_module(tern_agent)


def make_inspect(
    *,
    controls: bool = False,
    sessions: list[dict] | None = None,
    panes: list[dict] | None = None,
) -> dict:
    return {
        "sessions": sessions if sessions is not None else [
            {
                "id": 1,
                "name": "main",
                "shown": True,
                "tabs": [
                    {
                        "id": 10,
                        "number": 1,
                        "shown": True,
                        "blocks": [{"id": 100, "focused": True, "title": "caller"}],
                    }
                ],
                "parked": [],
            }
        ],
        "panes": panes if panes is not None else [
            {
                "pane": 100,
                "program": "/bin/zsh",
                "cwd": "/work",
                "exited": None,
                "hibernated": False,
                "working": False,
                "quiet_ms": 2000,
                "omp_session_file": None,
            }
        ],
        "clients": [{"conn": 1, "kind": "local" if controls else "remote", "controls": controls}],
    }


class PipeEventStream:
    """Real OS-pipe EventStream fixture exercising EventStream buffering, EOF, and draining."""

    def __init__(self, initial_bytes: bytes = b"", *, close_writer: bool = False, returncode: int | None = None):
        r_fd, w_fd = os.pipe()
        self._r = os.fdopen(r_fd, "rb", buffering=0)
        self._w_fd = w_fd
        self._returncode = returncode
        self.stderr_file = tempfile.TemporaryFile()
        if initial_bytes:
            os.write(self._w_fd, initial_bytes)
        if close_writer:
            os.close(self._w_fd)
            self._w_fd = -1

        class _FakeProc:
            def __init__(self_proc, stdout_obj, get_rc):
                self_proc.stdout = stdout_obj
                self_proc._get_rc = get_rc

            def poll(self_proc):
                return self_proc._get_rc()

            def wait(self_proc, timeout=None):
                rc = self_proc._get_rc()
                return 0 if rc is None else rc

            def terminate(self_proc):
                pass

            def kill(self_proc):
                pass

        self.proc = _FakeProc(self._r, lambda: self._returncode)
        self.stream = tern_agent.EventStream(self.proc, self.stderr_file)

    def push(self, obj: dict | bytes) -> None:
        raw = obj if isinstance(obj, bytes) else (json.dumps(obj) + "\n").encode("utf-8")
        os.write(self._w_fd, raw)

    def finish(self, returncode: int = 0, stderr_bytes: bytes = b"") -> None:
        self._returncode = returncode
        if stderr_bytes:
            self.stderr_file.write(stderr_bytes)
            self.stderr_file.flush()
        if self._w_fd != -1:
            os.close(self._w_fd)
            self._w_fd = -1

    def close(self) -> None:
        if self._w_fd != -1:
            os.close(self._w_fd)
            self._w_fd = -1
        self.stream.close()


class HelpersAndSecurityTest(unittest.TestCase):
    def test_extract_block_id_strict(self):
        self.assertEqual(tern_agent.extract_block_id({"session": 1, "tab": 2, "block": 42}), 42)
        self.assertEqual(tern_agent.extract_block_id({"pane": 77}), 77)
        # Never confuse a top-level session/tab id for a pane id
        self.assertIsNone(tern_agent.extract_block_id({"id": 99}))
        self.assertIsNone(tern_agent.extract_block_id({"ok": True}))

    def test_split_passthrough(self):
        cli, extra = tern_agent.split_passthrough(["open", "p1", "--agent", "omp", "--", "--preset", "codex"])
        self.assertEqual(cli, ["open", "p1", "--agent", "omp"])
        self.assertEqual(extra, ["--preset", "codex"])
        with mock.patch("sys.stderr", new=io.StringIO()):
            rc = tern_agent.main(["list", "--", "--foo"])
        self.assertEqual(rc, 2)

    def test_build_agent_command_and_strict_rejections(self):
        self.assertEqual(
            tern_agent.build_agent_command(
                "omp",
                preset="codex",
                profile="work",
                model="m1",
                thinking="high",
                extra_args=["--no-lsp"],
            ),
            "omp --preset codex --profile work --model m1 --thinking high --no-lsp",
        )
        self.assertEqual(
            tern_agent.build_agent_command("agy", model="m2", thinking="max", mode="auto", yolo=True, plain=True),
            "tern plain agy --mode auto --model m2 --effort max --dangerously-skip-permissions",
        )
        self.assertEqual(
            tern_agent.build_agent_command(
                "claude", thinking="high", mode="plan", yolo=True, agent_args="--resume abc"
            ),
            "claude --permission-mode plan --effort high --dangerously-skip-permissions --resume abc",
        )
        self.assertEqual(
            tern_agent.build_agent_command("codex", profile="review", yolo=True, extra_args=["-s", "read-only"]),
            "codex --profile review --dangerously-bypass-approvals-and-sandbox -s read-only",
        )
        for bad_kwargs in (
            {"agent": "custom"},
            {"agent": "omp", "yolo": True},
            {"agent": "omp", "cmd": "something"},
            {"agent": "claude", "preset": "codex"},
            {"agent": "agy", "profile": "work"},
            {"agent": "omp", "mode": "plan"},
            {"agent": "codex", "thinking": "high"},
            {"agent": "omp", "agent_args": "'unterminated"},
        ):
            with self.assertRaises(tern_agent.TernAgentError):
                tern_agent.build_agent_command(**bad_kwargs)

    def test_send_paste_uses_double_dash_and_window_before_separator(self):
        client = tern_agent.TernClient(window="win2")
        self.assertEqual(
            client._base_cmd(["send", "42", "paste", "--", "--bullet"]),
            ["tern", "send", "42", "paste", "--window", "win2", "--", "--bullet"],
        )
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as mrun:
            client.send_paste(42, "--hello")
        called_cmd = mrun.call_args[0][0]
        self.assertIn("--", called_cmd)
        self.assertEqual(called_cmd[-1], "--hello")
        self.assertLess(called_cmd.index("--window"), called_cmd.index("--"))

    def test_error_messages_do_not_leak_paste_payload(self):
        client = tern_agent.TernClient()
        secret = "SUPER-SECRET-TOKEN-999"
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=1, stdout="", stderr="boom")):
            with self.assertRaises(tern_agent.TernAgentError) as ctx:
                client.send_paste(42, secret)
        self.assertNotIn(secret, str(ctx.exception))
        self.assertIn("tern send 42 paste failed", str(ctx.exception))

        with mock.patch("subprocess.run", side_effect=FileNotFoundError()):
            with self.assertRaises(tern_agent.TernAgentError) as ctx2:
                client.inspect()
        self.assertEqual(ctx2.exception.exit_code, 127)

    def test_private_large_prompt_files_unique_and_0600(self):
        big = "X" * (tern_agent.MAX_INLINE_PROMPT_BYTES + 50)
        with tempfile.TemporaryDirectory() as rt:
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": rt}):
                _, p1 = tern_agent.prepare_payload("same/name", big)
                _, p2 = tern_agent.prepare_payload("same_name", big + "Y")
                assert p1 and p2
                self.assertNotEqual(p1, p2)
                self.assertEqual(stat.S_IMODE(os.stat(Path(p1).parent).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.stat(p1).st_mode), 0o600)
                self.assertEqual(Path(p1).read_text(encoding="utf-8"), big)
                self.assertEqual(Path(p2).read_text(encoding="utf-8"), big + "Y")

    def test_parse_omp_session_incremental_turn_reset_and_outcomes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sess.jsonl"
            records = [
                {"type": "session", "id": "s1"},
                {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "turn A"}]}},
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "stopReason": "stop",
                        "content": [{"type": "text", "text": "reply A"}],
                    },
                },
                {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "turn B"}]}},
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "stopReason": "toolUse",
                        "content": [{"type": "toolCall", "name": "read"}, {"type": "text", "text": "Working."}],
                    },
                },
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "stopReason": "aborted",
                        "content": [{"type": "text", "text": "Stopped."}],
                    },
                },
            ]
            p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            # Incremental offset containing tail of A + all of B must discard A
            parsed = tern_agent.parse_omp_session(str(p), after_line=2)
            self.assertTrue(parsed["done"])
            self.assertEqual(parsed["outcome"], "aborted")
            self.assertNotIn("reply A", parsed["reply"])
            self.assertEqual(parsed["reply"], "Working.\n\nStopped.")
            self.assertEqual(parsed["tools_used"], ["read"])

            # Truncation / smaller size resets cleanly to 0
            truncated = tern_agent.parse_omp_session(str(p), after_line=20, baseline_size=999999)
            self.assertTrue(truncated["rotated"])
            self.assertEqual(truncated["outcome"], "aborted")

    def test_extract_capture_delta_preserves_reply_with_repeated_prompt_and_short_input(self):
        base = "Welcome\nline A\nline B\n> \n"
        curr = "line A\nline B\n> yes\nyes, that is correct.\n> \n"
        delta = tern_agent.extract_capture_delta(base, curr, prompt_text="yes")
        self.assertEqual(delta, "yes, that is correct.")


class EventStreamAndStoreTest(unittest.TestCase):
    def test_event_stream_burst_single_write_both_consumed(self):
        burst = (
            json.dumps({"event": "status_changed", "pane": 7, "state": "working"}) + "\n"
            + json.dumps({"event": "status_changed", "pane": 7, "state": "idle", "outcome": "done"}) + "\n"
        ).encode("utf-8")
        pipe = PipeEventStream(initial_bytes=burst)
        try:
            ev1 = pipe.stream.read_event(0.2)
            ev2 = pipe.stream.read_event(0.2)
            self.assertEqual(ev1, {"event": "status_changed", "pane": 7, "state": "working"})
            self.assertEqual(ev2, {"event": "status_changed", "pane": 7, "state": "idle", "outcome": "done"})
        finally:
            pipe.close()

    def test_event_stream_eof_drains_buffered_events_before_stopping(self):
        burst = (
            json.dumps({"event": "status_changed", "pane": 7, "state": "working"}) + "\n"
            + json.dumps({"event": "status_changed", "pane": 7, "state": "idle", "outcome": "done"}) + "\n"
        ).encode("utf-8")
        pipe = PipeEventStream(initial_bytes=burst, close_writer=True, returncode=0)
        try:
            ev1 = pipe.stream.read_event(0.2)
            ev2 = pipe.stream.read_event(0.2)
            ev3 = pipe.stream.read_event(0.2)
            self.assertEqual(ev1, {"event": "status_changed", "pane": 7, "state": "working"})
            self.assertEqual(ev2, {"event": "status_changed", "pane": 7, "state": "idle", "outcome": "done"})
            self.assertIsNone(ev3)
            self.assertTrue(pipe.stream.eof)
        finally:
            pipe.close()

    def test_event_stream_eof_and_malformed_json(self):
        pipe = PipeEventStream(initial_bytes=b"not-json\n", close_writer=False)
        try:
            pipe.finish(returncode=2, stderr_bytes=b"bad filter")
            ev = pipe.stream.read_event(0.2)
            self.assertIsNone(ev)
            self.assertTrue(pipe.stream.eof)
            self.assertEqual(pipe.stream.error, "bad filter")
        finally:
            pipe.close()

    def test_store_corrupt_registry_preserved_and_peer_lock_serializes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "peers.json"
            path.write_text("{corrupt", encoding="utf-8")
            store = tern_agent.PeerStore(path)
            with self.assertRaises(tern_agent.TernAgentError):
                store.put("new", {"pane": 1})
            self.assertEqual(path.read_text(encoding="utf-8"), "{corrupt")

            with store.peer_operation("busy"):
                with self.assertRaises(tern_agent.TernAgentError):
                    with store.peer_operation("busy"):
                        pass

    def test_conditional_update_does_not_resurrect_closed_peer(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = tern_agent.PeerStore(Path(tmp) / "peers.json")
            store.put("p", {"name": "p", "pane": 10})
            store.delete_if_pane("p", 10)
            self.assertFalse(store.update_if_pane("p", 10, {"name": "p", "pane": 10, "turns": 2}))
            self.assertIsNone(store.get("p"))


class WorkflowRegressionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = tern_agent.PeerStore(Path(self.tmp.name) / "peers.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_wait_agent_ready_fails_closed_on_shell(self):
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.inspect.return_value = make_inspect(
            controls=False,
            panes=[{"pane": 200, "exited": None, "hibernated": False, "working": False, "quiet_ms": 5000}],
        )
        client.process.return_value = {"foreground": {"name": "zsh"}}
        with self.assertRaises(tern_agent.TernAgentError) as ctx:
            tern_agent.wait_agent_ready(client, 200, "omp", local_window=False, timeout=0.5)
        self.assertEqual(ctx.exception.exit_code, 124)
        self.assertIn("shell 'zsh'", str(ctx.exception))

    def test_ensure_live_agent_refuses_shell_after_agent_exit(self):
        rec = {"name": "p", "agent": "omp", "pane": 200, "daemon_socket": "", "window_key": ""}
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.window = None
        client.inspect.return_value = make_inspect(
            controls=False,
            panes=[{"pane": 200, "exited": None, "hibernated": False, "working": False, "omp_session_file": "/old.jsonl"}],
        )
        client.process.return_value = {"foreground": {"name": "zsh"}}
        with self.assertRaises(tern_agent.TernAgentError) as ctx:
            tern_agent.ensure_live_agent(client, rec, local_window=False)
        self.assertIn("shell 'zsh'", str(ctx.exception))

    def test_open_failure_cleans_up_orphan_pane(self):
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.window = None
        client.inspect.return_value = make_inspect(controls=False)
        client.has_local_window.return_value = False
        client.current_origin_pane.return_value = 100
        client.split.return_value = 300
        client.keep_awake.return_value = (True, "")
        client.pip.return_value = (True, "")
        client.focus.return_value = (True, "")
        with mock.patch.object(tern_agent, "wait_agent_ready", side_effect=tern_agent.TernAgentError("boom")):
            with self.assertRaises(tern_agent.TernAgentError) as ctx:
                tern_agent.open_peer(client, self.store, "orphan", agent="omp", cwd="/work")
        client.close.assert_called_once_with(300)
        client.focus.assert_called_with(100)
        self.assertEqual(ctx.exception.details.get("cleaned_up_pane"), 300)
        self.assertIsNone(self.store.get("orphan"))

    def test_open_pip_failure_with_failed_move_persists_split(self):
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.window = None
        inspect_main = make_inspect(controls=False)
        inspect_after = make_inspect(
            controls=False,
            panes=[
                *inspect_main["panes"],
                {"pane": 401, "exited": None, "hibernated": False, "working": False, "quiet_ms": 1000},
            ],
        )
        client.inspect.side_effect = [inspect_main, inspect_after, inspect_after]
        client.has_local_window.return_value = False
        client.current_origin_pane.return_value = 100
        client.split.return_value = 401
        client.keep_awake.return_value = (False, "unsupported")
        client.pip.return_value = (False, "pip refused")
        client.move_to_new_tab.return_value = (False, "move refused")
        client.process.return_value = {"foreground": {"name": "agy", "argv": ["agy"]}}

        res = tern_agent.open_peer(client, self.store, "p-split", agent="agy", cwd="/work", host="pip")
        self.assertEqual(res["hosting"], "split")
        self.assertEqual(res["fallback_reason"], "pip refused")
        self.assertEqual(res["fallback_error"], "move refused")
        self.assertTrue(any("keep-awake failed" in w for w in res.get("warnings", [])))
        self.assertEqual(self.store.get("p-split")["hosting"], "split")

    def test_auto_host_remote_defaults_to_pip_and_respects_tab_env_override(self):
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.window = None
        inspect_main = make_inspect(controls=False)
        inspect_after = make_inspect(
            controls=False,
            panes=[
                *inspect_main["panes"],
                {"pane": 402, "exited": None, "hibernated": False, "working": False, "quiet_ms": 1000},
            ],
        )
        client.inspect.side_effect = [inspect_main, inspect_after]
        client.has_local_window.return_value = False
        client.current_origin_pane.return_value = 100
        client.split.return_value = 402
        client.keep_awake.return_value = (True, "")
        client.pip.return_value = (True, "")
        client.focus.return_value = (True, "")
        client.process.return_value = {"foreground": {"name": "agy", "argv": ["agy"]}}

        with mock.patch.dict(os.environ, {}, clear=True):
            res_pip = tern_agent.open_peer(client, self.store, "auto-pip", agent="agy", cwd="/work")
        self.assertEqual(res_pip["hosting"], "pip")
        self.assertIn("picture-in-picture", res_pip["fallback_reason"])
        client.pip.assert_called_once_with(402, over=100, corner="br")

        client.inspect.side_effect = [inspect_main, inspect_after]
        client.new_tab.return_value = 403
        client.rename.return_value = (True, "")
        inspect_tab = make_inspect(
            controls=False,
            panes=[
                *inspect_main["panes"],
                {"pane": 403, "exited": None, "hibernated": False, "working": False, "quiet_ms": 1000},
            ],
        )
        client.inspect.side_effect = [inspect_main, inspect_tab]
        with mock.patch.dict(os.environ, {"TERN_AGENT_PARK_FALLBACK": "tab"}):
            res_tab = tern_agent.open_peer(client, self.store, "auto-tab", agent="agy", cwd="/work")
        self.assertEqual(res_tab["hosting"], "tab")
        client.new_tab.assert_called_once_with("main", cwd="/work", keep_open=True)

    def test_foreground_verification_local_idle_and_strict_matching(self):
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.inspect.return_value = make_inspect(
            controls=True,
            panes=[{"pane": 200, "exited": None, "hibernated": False, "working": False}],
        )
        client.agents_list.return_value = [{"pane": 200, "state": "idle"}]

        # Missing foreground must fail even when local agents_list reports idle
        client.process.return_value = {}
        ok, reason, _ = tern_agent._verify_live_agent(client, 200, "claude", local_window=True)
        self.assertFalse(ok)
        self.assertIn("unavailable", reason)

        # `nvim claude.md` must NOT match agent 'claude'
        client.process.return_value = {"foreground": {"name": "nvim", "argv": ["nvim", "claude.md"]}}
        ok2, reason2, _ = tern_agent._verify_live_agent(client, 200, "claude", local_window=True)
        self.assertFalse(ok2)
        self.assertIn("does not match", reason2)

        # Real bun-wrapped `agy-omp.js` MUST match agent 'agy'
        client.process.return_value = {
            "foreground": {"name": "bun", "argv": ["/usr/bin/bun", "/home/u/.local/share/agy-omp/bin/agy-omp.js"]}
        }
        ok3, _, _ = tern_agent._verify_live_agent(client, 200, "agy", local_window=True)
        self.assertTrue(ok3)

    def test_pip_command_moves_tab_hosted_peer_beside_origin_before_floating(self):
        self.store.put(
            "tab-peer",
            {
                "name": "tab-peer",
                "agent": "omp",
                "command": "omp",
                "pane": 700,
                "origin_pane": 100,
                "hosting": "tab",
                "daemon_socket": "",
                "window_key": "",
            },
        )
        same_tab_inspect = make_inspect(
            controls=False,
            sessions=[
                {
                    "id": 1,
                    "name": "main",
                    "shown": True,
                    "tabs": [
                        {
                            "id": 10,
                            "number": 1,
                            "shown": True,
                            "blocks": [{"id": 100, "focused": True}, {"id": 700, "focused": False}],
                        }
                    ],
                    "parked": [],
                }
            ],
            panes=[
                {"pane": 100, "exited": None},
                {"pane": 700, "exited": None},
            ],
        )
        cross_tab_inspect = make_inspect(
            controls=False,
            sessions=[
                {
                    "id": 1,
                    "name": "main",
                    "shown": True,
                    "tabs": [
                        {"id": 10, "number": 1, "shown": True, "blocks": [{"id": 100, "focused": True}]},
                        {"id": 11, "number": 2, "shown": False, "blocks": [{"id": 700, "focused": False}]},
                    ],
                    "parked": [],
                }
            ],
            panes=[
                {"pane": 100, "exited": None},
                {"pane": 700, "exited": None},
            ],
        )
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.window = None
        args = tern_agent.build_parser().parse_args(["pip", "tab-peer", "--corner", "br"])

        # Same-tab pip failure must NOT call move_beside
        client.inspect.return_value = same_tab_inspect
        client.pip.return_value = (False, "cannot pip")
        with self.assertRaises(tern_agent.TernAgentError):
            tern_agent.cmd_pip(args, client, self.store)
        client.move_beside.assert_not_called()

        # Cross-tab move succeeds + pip succeeds + focus warning propagated
        client.inspect.return_value = cross_tab_inspect
        client.move_beside.return_value = (True, "")
        client.pip.return_value = (True, "")
        client.focus.return_value = (False, "focus denied")
        res = tern_agent.cmd_pip(args, client, self.store)
        self.assertEqual(res["hosting"], "pip")
        client.move_beside.assert_called_once_with(700, 100, "right-of")
        self.assertTrue(any("focus origin pane" in w for w in res.get("warnings", [])))
        self.assertEqual(self.store.get("tab-peer")["hosting"], "pip")

        # Cross-tab move succeeds + pip retry fails + rollback to tab fails -> persists split
        client.pip.return_value = (False, "pip denied")
        client.move_to_new_tab.return_value = (False, "rb denied")
        with self.assertRaises(tern_agent.TernAgentError) as ctx_rb:
            tern_agent.cmd_pip(args, client, self.store)
        self.assertEqual(ctx_rb.exception.details.get("actual_hosting"), "split")
        self.assertEqual(self.store.get("tab-peer")["hosting"], "split")

        # Cross-tab move succeeds + pip retry raises timeout -> rolls back to tab
        self.store.put("tab-peer", {**self.store.get("tab-peer"), "hosting": "tab"})
        client.pip.side_effect = tern_agent.TernAgentError("tern pip timed out", exit_code=124)
        client.move_to_new_tab.return_value = (True, "")
        client.rename.return_value = (True, "")
        client.focus.return_value = (True, "")
        with self.assertRaises(tern_agent.TernAgentError) as ctx_exc:
            tern_agent.cmd_pip(args, client, self.store)
        self.assertTrue(ctx_exc.exception.details.get("rolled_back"))
        self.assertEqual(self.store.get("tab-peer")["hosting"], "tab")

    def test_auto_open_propagates_warnings_and_rejects_scope_mismatch(self):
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.window = None
        client.has_local_window.return_value = False
        client.current_origin_pane.return_value = 100
        client.inspect.return_value = make_inspect(
            controls=False,
            panes=[
                {"pane": 100, "exited": None, "hibernated": False, "working": False, "quiet_ms": 1000},
                {"pane": 800, "exited": None, "hibernated": False, "working": False, "quiet_ms": 1000},
            ],
        )
        client.split.return_value = 800
        client.keep_awake.return_value = (False, "awake denied")
        client.pip.return_value = (True, "")
        client.focus.return_value = (False, "focus denied")
        client.process.return_value = {"foreground": {"name": "agy", "argv": ["agy"]}}

        args = tern_agent.build_parser().parse_args(
            ["call", "warn-peer", "--auto-open", "--agent", "agy", "--message", "hi", "--no-wait"]
        )
        args.extra_args = []
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(tern_agent.time, "sleep"):
            res = tern_agent.cmd_call(args, client, self.store)
        self.assertGreaterEqual(len(res.get("warnings", [])), 2)
        self.assertTrue(any("keep-awake failed" in w for w in res["warnings"]))
        self.assertTrue(any("focus origin pane" in w for w in res["warnings"]))

        # Scope mismatch with --auto-open must fail explicitly instead of overwriting
        self.store.put(
            "scoped",
            {
                "name": "scoped",
                "agent": "agy",
                "command": "agy",
                "pane": 900,
                "daemon_socket": "/other/daemon.sock",
                "window_key": "",
            },
        )
        args_bad = tern_agent.build_parser().parse_args(
            ["call", "scoped", "--auto-open", "--agent", "agy", "--message", "hi", "--no-wait"]
        )
        args_bad.extra_args = []
        with mock.patch.dict(os.environ, {"TERN_DAEMON_SOCKET": "/curr/daemon.sock"}):
            with self.assertRaises(tern_agent.TernAgentError) as ctx:
                tern_agent.cmd_call(args_bad, client, self.store)
        self.assertIn("different Tern target", str(ctx.exception))
        self.assertEqual(self.store.get("scoped")["pane"], 900)

    def test_local_wait_rejects_stale_idle_when_no_turn_starts(self):
        pipe = PipeEventStream()
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.inspect.return_value = make_inspect(
            controls=True,
            panes=[{"pane": 200, "exited": None, "hibernated": False, "working": False, "quiet_ms": 100}],
        )
        client.agents_transcript.return_value = [{"role": "assistant", "text": "old reply"}]
        base_pairs = tern_agent._transcript_pairs([{"role": "assistant", "text": "old reply"}])
        try:
            res = tern_agent.wait_for_turn_completion(
                client,
                200,
                pipe.stream,
                local_window=True,
                omp_snap={"path": None, "ino": None, "size": 0, "lines": 0},
                baseline_capture="",
                baseline_transcript_pairs=base_pairs,
                prompt_text="new q",
                timeout=0.35,
            )
        finally:
            pipe.close()
        self.assertEqual(res["state"], "timeout")
        client.agents_wait.assert_not_called()

    def test_transcript_fallback_requires_new_assistant_message(self):
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.capture.return_value = ""
        base_msgs = [
            {"role": "user", "text": "q1"},
            {"role": "assistant", "text": "old reply"},
        ]
        base_pairs = tern_agent._transcript_pairs(base_msgs)
        # Only a new user message appended must NOT return the old assistant message
        client.agents_transcript.return_value = [*base_msgs, {"role": "user", "text": "q2"}]
        reply, _, source, _ = tern_agent.extract_reply(
            client,
            200,
            local_window=True,
            wait_info={"state": "idle", "wait_message": None, "omp_session_file": None},
            omp_snap={"path": None, "ino": None, "size": 0, "lines": 0},
            baseline_capture="",
            baseline_transcript_pairs=base_pairs,
            prompt_text="q2",
        )
        self.assertEqual(source, "capture_delta")
        self.assertEqual(reply, "")

        # A genuinely new assistant message (even with repeated text) MUST be returned
        client.agents_transcript.return_value = [
            *base_msgs,
            {"role": "user", "text": "q2"},
            {"role": "assistant", "text": "old reply"},
        ]
        reply2, _, source2, _ = tern_agent.extract_reply(
            client,
            200,
            local_window=True,
            wait_info={"state": "idle", "wait_message": None, "omp_session_file": None},
            omp_snap={"path": None, "ino": None, "size": 0, "lines": 0},
            baseline_capture="",
            baseline_transcript_pairs=base_pairs,
            prompt_text="q2",
        )
        self.assertEqual(source2, "tern_agents_transcript")
        self.assertEqual(reply2, "old reply")

        # Unavailable baseline (None) must NOT treat historical messages as new
        reply3, _, source3, _ = tern_agent.extract_reply(
            client,
            200,
            local_window=True,
            wait_info={"state": "idle", "wait_message": None, "omp_session_file": None},
            omp_snap={"path": None, "ino": None, "size": 0, "lines": 0},
            baseline_capture="",
            baseline_transcript_pairs=None,
            prompt_text="q2",
        )
        self.assertEqual(source3, "capture_delta")
        self.assertEqual(reply3, "")

    def test_ensure_live_agent_rejects_wrong_process_missing_proc_and_scope_mismatch(self):
        rec = {"name": "p", "agent": "omp", "pane": 200, "daemon_socket": "/run/tern.sock", "window_key": ""}
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.window = None
        client.inspect.return_value = make_inspect(
            controls=False,
            panes=[{"pane": 200, "exited": None, "hibernated": False, "working": False, "omp_session_file": "/old.jsonl"}],
        )
        # Missing daemon socket when record has one must fail closed
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(tern_agent.TernAgentError) as ctx_scope:
                tern_agent.ensure_live_agent(client, rec, local_window=False)
        self.assertIn("daemon socket mismatch", str(ctx_scope.exception))

        rec_no_sock = {**rec, "daemon_socket": ""}
        # Missing foreground process info with stale omp_session_file must fail closed
        client.process.return_value = {}
        with self.assertRaises(tern_agent.TernAgentError) as ctx_proc:
            tern_agent.ensure_live_agent(client, rec_no_sock, local_window=False)
        self.assertIn("unavailable", str(ctx_proc.exception))

        # Unrelated non-shell process (e.g. nvim) must fail closed
        client.process.return_value = {"foreground": {"name": "nvim", "argv": ["nvim", "file.py"]}}
        with self.assertRaises(tern_agent.TernAgentError) as ctx_wrong:
            tern_agent.ensure_live_agent(client, rec_no_sock, local_window=False)
        self.assertIn("does not match agent 'omp'", str(ctx_wrong.exception))

        # Working pane refuses overlapping dispatch
        client.inspect.return_value = make_inspect(
            controls=False,
            panes=[{"pane": 200, "exited": None, "hibernated": False, "working": True}],
        )
        client.process.return_value = {"foreground": {"name": "omp", "argv": ["omp"]}}
        with self.assertRaises(tern_agent.TernAgentError) as ctx_busy:
            tern_agent.ensure_live_agent(client, rec_no_sock, local_window=False, reject_working=True)
        self.assertIn("still working", str(ctx_busy.exception))

    def test_adopt_rejects_duplicate_live_pane_owner(self):
        self.store.put(
            "owner",
            {"name": "owner", "agent": "omp", "pane": 500, "daemon_socket": "", "window_key": ""},
        )
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.window = None
        client.inspect.return_value = make_inspect(
            controls=False,
            panes=[{"pane": 500, "exited": None, "hibernated": False, "working": False}],
        )
        args = tern_agent.build_parser().parse_args(["adopt", "alias", "--pane", "500", "--agent", "omp"])
        with self.assertRaises(tern_agent.TernAgentError) as ctx:
            tern_agent.cmd_adopt(args, client, self.store)
        self.assertIn("already tracked by peer 'owner'", str(ctx.exception))

        # Scope mismatch without --replace must fail instead of overwriting
        self.store.put(
            "foreign",
            {"name": "foreign", "agent": "omp", "pane": 501, "daemon_socket": "/other.sock", "window_key": ""},
        )
        args_scope = tern_agent.build_parser().parse_args(["adopt", "foreign", "--pane", "500", "--agent", "omp"])
        with mock.patch.dict(os.environ, {"TERN_DAEMON_SOCKET": "/curr.sock"}):
            with self.assertRaises(tern_agent.TernAgentError) as ctx_scope:
                tern_agent.cmd_adopt(args_scope, client, self.store)
        self.assertIn("different Tern target", str(ctx_scope.exception))
        self.assertEqual(self.store.get("foreign")["pane"], 501)

    def test_remote_prompt_echo_does_not_complete_turn_but_real_output_does(self):
        # Force EOF so capture polling runs immediately and actually exercises echo rejection.
        pipe = PipeEventStream(close_writer=True, returncode=0)
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.inspect.return_value = make_inspect(
            controls=False,
            panes=[{"pane": 300, "exited": None, "hibernated": False, "working": False, "quiet_ms": 5000}],
        )
        client.capture.return_value = "Welcome\n> hello world\n"
        try:
            res_echo = tern_agent.wait_for_turn_completion(
                client,
                300,
                pipe.stream,
                local_window=False,
                omp_snap={"path": None, "ino": None, "size": 0, "lines": 0},
                baseline_capture="Welcome\n> ",
                baseline_transcript_pairs=[],
                prompt_text="hello world",
                timeout=0.35,
            )
            self.assertTrue(client.capture.called)
            self.assertEqual(res_echo["state"], "timeout")
        finally:
            pipe.close()

        # Genuine non-echo assistant output after EOF must complete via capture fallback.
        pipe2 = PipeEventStream(close_writer=True, returncode=0)
        client.capture.reset_mock()
        client.capture.return_value = "Welcome\n> hello world\nREAL ANSWER\n"
        try:
            res_ok = tern_agent.wait_for_turn_completion(
                client,
                300,
                pipe2.stream,
                local_window=False,
                omp_snap={"path": None, "ino": None, "size": 0, "lines": 0},
                baseline_capture="Welcome\n> ",
                baseline_transcript_pairs=[],
                prompt_text="hello world",
                timeout=1.0,
            )
            self.assertTrue(client.capture.called)
            self.assertEqual(res_ok["state"], "idle")
            self.assertEqual(res_ok["outcome"], "done")
        finally:
            pipe2.close()

    def test_agents_wait_timeout_diagnostic_never_becomes_reply(self):
        client = tern_agent.TernClient()
        with mock.patch(
            "subprocess.run",
            return_value=mock.Mock(returncode=124, stdout="", stderr="timed out waiting"),
        ):
            res = client.agents_wait(200, timeout=1)
        self.assertEqual(res["state"], "timeout")
        self.assertIsNone(res["message"])
        self.assertEqual(res["error"], "timed out waiting")

        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="{bad", stderr="")):
            bad = client.agents_wait(200, timeout=1)
        self.assertEqual(bad["state"], "error")

    def test_main_answer_text_outputs_json_and_close_rejects_ambiguous_flags(self):
        state_file = Path(self.tmp.name) / "peers.json"
        store = tern_agent.PeerStore(state_file)
        store.put(
            "peer1",
            {
                "name": "peer1",
                "agent": "agy",
                "command": "agy",
                "pane": 500,
                "cwd": "/repo",
                "hosting": "tab",
                "daemon_socket": "",
                "window_key": "",
                "omp_session_file": None,
                "turns": 0,
            },
        )
        fake_inspect = make_inspect(
            controls=False,
            panes=[{"pane": 500, "exited": None, "hibernated": False, "working": False, "quiet_ms": 100}],
        )
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"TERN_AGENT_STATE_FILE": str(state_file)}), mock.patch.object(
            tern_agent.TernClient, "inspect", return_value=fake_inspect
        ), mock.patch.object(
            tern_agent.TernClient, "has_local_window", return_value=False
        ), mock.patch.object(
            tern_agent.TernClient, "process", return_value={"foreground": {"name": "agy", "argv": ["agy"]}}
        ), mock.patch.object(
            tern_agent.TernClient, "keep_awake", return_value=(True, "")
        ), mock.patch.object(
            tern_agent.TernClient, "send_paste"
        ), mock.patch.object(
            tern_agent.TernClient, "send_keys"
        ), mock.patch("sys.stdout", new=buf):
            rc = tern_agent.main(["answer", "peer1", "--text", "1", "--keys", "Enter", "--no-wait"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["state"], "answered")

        err_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"TERN_AGENT_STATE_FILE": str(state_file)}), mock.patch.object(
            tern_agent.TernClient, "inspect", return_value=fake_inspect
        ), mock.patch("sys.stderr", new=err_buf):
            rc_bad = tern_agent.main(["close", "peer1", "--all"])
        self.assertEqual(rc_bad, 2)
        self.assertIn("exactly one", err_buf.getvalue())

    def test_reuse_agent_mismatch_and_handoff_unpark_persists_hosting(self):
        self.store.put(
            "rev",
            {
                "name": "rev",
                "agent": "claude",
                "command": "claude",
                "pane": 600,
                "cwd": "/repo",
                "hosting": "parked",
                "daemon_socket": "",
                "window_key": "",
                "omp_session_file": None,
                "turns": 0,
            },
        )
        client = mock.MagicMock(spec=tern_agent.TernClient)
        client.window = None
        client.inspect.return_value = make_inspect(
            controls=True,
            panes=[{"pane": 600, "exited": None, "hibernated": False, "working": False, "quiet_ms": 100}],
        )
        client.has_local_window.return_value = True
        client.process.return_value = {"foreground": {"name": "claude", "argv": ["claude"]}}
        client.keep_awake.return_value = (True, "")
        client.unpark.return_value = (True, "")

        args = tern_agent.build_parser().parse_args(
            ["handoff", "rev", "--agent", "codex", "--summary", "take over", "--unpark", "--focus"]
        )
        args.extra_args = []
        res = tern_agent.cmd_handoff(args, client, self.store)
        self.assertTrue(res["launch_args_ignored"])
        self.assertIn("claude", res["note"])
        self.assertTrue(res["unparked"])
        self.assertEqual(self.store.get("rev")["hosting"], "tab")


if __name__ == "__main__":
    unittest.main()
