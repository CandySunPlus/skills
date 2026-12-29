"""Exercise the actual CLI entry point against a deterministic Tern double."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
SCRIPT = BASE / "scripts" / "handoff.py"
SPEC = importlib.util.spec_from_file_location("handoff", SCRIPT)
handoff = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(handoff)
FAKE = r'''#!/usr/bin/env python3
import sys, os, json
from pathlib import Path
p=Path(os.environ["FAKE_STATE"])
state=json.loads(p.read_text())
a=sys.argv[1:]
op=a.pop(0)
if "--window" in a:
    i=a.index("--window"); assert a[i+1]=="w1"; del a[i:i+2]
if op=="agents":
    if a[0]=="transcript": result=state["messages"]
    elif a[0]=="wait": result=state["child"]
    else: result=[state["source"]]+([state["child"]] if state.get("child") else [])
elif op=="split":
    assert a[:2]==["10","right"],a
    assert a[a.index("--")+1:]==["omp","--preset","deep"],a
    state["split_count"]=state.get("split_count",0)+1
    state["child"]={"pane":11,"host":state.get("new_host",0),"window":"w1","state":"idle","model":"GPT Astra","cwd":state["source"]["cwd"]}
    result={"block":11,"tab":1,"session":1}
elif op=="send":
    assert a[0]=="11",a
    if a[1]=="paste":
        assert a[2]=="--",a
        state["draft"]=a[3]
    else:
        assert a[1:]==["keys","Enter"],a
        text=state.pop("draft")
        if not state.get("drop_prompt"):
            state["messages"].append({"role":"user","text":text})
            req=text.splitlines()[0]
            if req.endswith("START"):
                state["child"]["state"]="working"
            elif state.get("needs_input"):
                state["child"]["state"]="waiting_input"
            else:
                if "prospective successor" in text:
                    kind="READY"
                else:
                    kind="RESULT"
                tail=req.rsplit(" ",1)[0]+" "+kind
                if state.get("wrong_result"): tail="TERN-HANDOFF old RESULT"
                state["messages"].append({"role":"assistant","text":tail+"\nverified evidence"})
    result={}
elif op=="park":
    assert a[0]=="11"; state["parked"]=True; result={}
else: raise SystemExit("unexpected op "+op)
p.write_text(json.dumps(state))
print(json.dumps(result))
'''


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.state_path = self.root / "state.json"
        self.fake = self.root / "tern"
        self.fake.write_text(FAKE)
        self.fake.chmod(0o700)
        self.state = {"source": {"pane": 10, "host": 0, "window": "w1", "state": "working",
                                 "cwd": str(self.root)}, "messages": []}
        self.save()

    def save(self):
        self.state_path.write_text(json.dumps(self.state))

    def state_now(self):
        return json.loads(self.state_path.read_text())

    def cli(self, *args, text=None):
        env = {**os.environ, "TERN_EXE": str(self.fake), "TERN_PANE": "10",
               "FAKE_STATE": str(self.state_path)}
        p = subprocess.run([sys.executable, str(SCRIPT), *args], input=text,
                           cwd=self.root, env=env, capture_output=True, text=True, timeout=15)
        try:
            rows = [json.loads(line) for line in p.stdout.splitlines()]
        except ValueError:
            self.fail(p.stdout + p.stderr)
        self.assertTrue(rows, p.stderr)
        return p.returncode, rows[-1], rows

    def dispatch(self, mode="call"):
        return self.cli("dispatch", "--mode", mode, "--cwd", str(self.root),
                        "--ready-timeout", "1", "--", "omp", "--preset", "deep",
                        text="Inspect changes without editing.")

    def collect(self, mode, ident, timeout="3"):
        return self.cli("collect", "--mode", mode, "--pane", "11", "--id", ident,
                        "--window", "w1", "--timeout", timeout)

    def release(self, ident):
        return self.cli("release", "--pane", "11", "--id", ident,
                        "--window", "w1", "--ready-timeout", "1")

    def followup(self, previous_id):
        return self.cli("followup", "--pane", "11", "--previous-id", previous_id,
                        "--window", "w1", "--ready-timeout", "1", text="Review the fixed diff")

    def test_call_from_dispatch_to_verified_result(self):
        rc, row, _ = self.dispatch()
        self.assertEqual((rc, row["state"], row["pane"], row["parked"]), (0, "submitted", "11", True))
        rc, result, _ = self.collect("call", row["id"])
        self.assertEqual((rc, result["state"]), (0, "completed"))
        self.assertIn("verified evidence", result["result"])
        self.assertTrue(self.state_now()["parked"])

    def test_followup_reuses_same_pane_and_enforces_two_round_limit(self):
        rc, first, _ = self.dispatch()
        self.assertEqual(rc, 0)
        rc, _, _ = self.collect("call", first["id"])
        self.assertEqual(rc, 0)
        rc, second, _ = self.followup(first["id"])
        self.assertEqual((rc, second["state"], second["pane"], second["round"], second["reused"]),
                         (0, "submitted", first["pane"], 2, True))
        self.assertEqual(first["workflow_id"], second["workflow_id"])
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.state_now()["split_count"], 1)
        rc, result, _ = self.collect("call", second["id"])
        self.assertEqual((rc, result["state"]), (0, "completed"))
        rc, blocked, _ = self.followup(second["id"])
        self.assertEqual((rc, blocked["state"]), (3, "budget_exhausted"))
        self.assertEqual(self.state_now()["split_count"], 1)
        self.assertEqual(sum(m["role"] == "user" for m in self.state_now()["messages"]), 2)

    def test_followup_refuses_stale_previous_turn(self):
        rc, first, _ = self.dispatch()
        self.assertEqual(rc, 0)
        rc, _, _ = self.followup(first["id"])
        self.assertEqual(rc, 0)
        rc, row, _ = self.followup(first["id"])
        self.assertEqual((rc, row["state"]), (1, "error"))
        self.assertEqual(sum(m["role"] == "user" for m in self.state_now()["messages"]), 2)

    def test_handoff_requires_ready_and_release_is_idempotent(self):
        rc, row, _ = self.dispatch("handoff")
        self.assertEqual(rc, 0)
        ident = row["id"]
        rc, ack, _ = self.collect("handoff", ident)
        self.assertEqual((rc, ack["state"]), (0, "ready"))
        self.assertEqual(self.state_now()["child"]["state"], "idle")
        rc, accepted, _ = self.release(ident)
        self.assertEqual((rc, accepted["state"]), (0, "accepted"))
        self.assertEqual(self.state_now()["child"]["state"], "working")
        rc, again, _ = self.release(ident)
        self.assertEqual((rc, again["state"]), (0, "accepted"))
        self.assertEqual(sum(m["role"] == "user" for m in self.state_now()["messages"]), 2)

    def test_waiting_input_is_not_completion(self):
        self.state["needs_input"] = True; self.save()
        rc, row, _ = self.dispatch()
        self.assertEqual(rc, 0)
        rc, result, _ = self.collect("call", row["id"])
        self.assertEqual((rc, result["state"]), (2, "waiting_input"))

    def test_wrong_host_never_gets_task(self):
        self.state["new_host"] = 2; self.save()
        rc, row, _ = self.dispatch()
        self.assertEqual((rc, row["state"]), (1, "blocked"))
        self.assertFalse(self.state_now()["messages"])

    def test_unconfirmed_send_is_not_retried(self):
        self.state["drop_prompt"] = True; self.save()
        rc, row, _ = self.dispatch()
        self.assertEqual((rc, row["state"]), (1, "submission_unconfirmed"))
        self.assertFalse(self.state_now().get("parked"))

    def test_stale_idle_wrong_marker_never_completes(self):
        self.state["wrong_result"] = True; self.save()
        rc, row, _ = self.dispatch()
        self.assertEqual(rc, 0)
        rc, result, _ = self.collect("call", row["id"], "1")
        self.assertEqual((rc, result["state"]), (124, "timeout"))

    def test_no_release_without_ack(self):
        rc, row, _ = self.dispatch("call")
        self.assertEqual(rc, 0)
        rc, result, _ = self.release(row["id"])
        self.assertEqual((rc, result["state"]), (1, "not_ready"))
        self.assertEqual(sum(m["role"] == "user" for m in self.state_now()["messages"]), 1)


class Protocol(unittest.TestCase):
    def test_call_is_one_bounded_delegation(self):
        prompt = handoff.prompt_for("call", "test", "Review only")
        self.assertIn("single delegation", prompt)
        self.assertIn("do not independently dispatch another Agent", prompt)
        self.assertIn("TERN-HANDOFF test RESULT", prompt)

    def test_stale_tool_and_user_echo_do_not_count(self):
        request = "TERN-HANDOFF test REQUEST"
        result = "TERN-HANDOFF test RESULT"
        self.assertIsNone(handoff.response([{"role":"assistant","text":result},
            {"role":"user","text":request}, {"role":"tool","text":result}], request, result))
        self.assertIsNone(handoff.response([{"role":"user","text":request},
            {"role":"assistant","text":result}, {"role":"user","text":"another turn"}], request,result))
        self.assertEqual(handoff.response([{"role":"user","text":request},
            {"role":"assistant","text":result+"\nok"}], request,result), result+"\nok")

    def test_large_task_uses_private_temporary_directory(self):
        text = "a" * (handoff.INLINE_LIMIT + 1)
        pointer, directory = handoff.task_text(text, "test")
        self.addCleanup(lambda: __import__("shutil").rmtree(directory))
        self.assertEqual((Path(directory) / "task.md").read_text(), text)
        self.assertEqual(Path(directory).stat().st_mode & 0o777, 0o700)
        self.assertIn(directory, pointer)
        self.assertEqual(handoff.task_text("small", "test"), ("small", None))



class WslBridgeTests(unittest.TestCase):
    def test_real_id_roundtrip_and_park_tag(self):
        native = 3616362463233
        gui = 4573969254449153
        self.assertEqual(handoff.native_pane(gui), native)
        self.assertIsNone(handoff.native_pane(native))
        ter = handoff.Tern()
        bridge = object.__new__(handoff.WslWindow)
        bridge.tern = ter
        row = {"pane": native, "_gui_pane": gui, "host": 1, "window": "", "cwd": "/tmp"}
        with patch.object(bridge, "route"), patch.object(bridge, "invoke", return_value={"ok": True}) as invoke, patch.object(ter, "run", return_value={"sessions": [{"parked": [{"pane": native}]}]}):
            bridge.park(row)
            invoke.assert_called_once_with("ctl", "park", "block", str((1 << 56) | native),
                                           window="", control=True)

    def test_wsl_matches_native_ids_and_cwd_only(self):
        native = 3616362463233
        gui = 4573969254449153
        ter = handoff.Tern()
        bridge = object.__new__(handoff.WslWindow)
        bridge.tern = ter
        rows = [{"pane": gui, "host": 1, "window": "", "cwd": "/tmp"},
                {"pane": gui, "host": 1, "window": "", "cwd": "/wrong"},
                {"pane": native, "host": 0, "window": "", "cwd": "/tmp"}]
        with patch.object(bridge, "invoke", return_value=rows), patch.object(ter, "run", return_value={"panes": [{"pane": native, "cwd": "/tmp"}]}):
            self.assertEqual(bridge.rows(), [{**rows[0], "pane": native, "_gui_pane": gui}])

    def test_wsl_refuses_ambiguous_window(self):
        ter = handoff.Tern()
        native = 3616362463233
        ter.wsl = object()
        with patch.object(ter, "agents", return_value=[{"pane": native}, {"pane": native}]):
            with self.assertRaises(handoff.HandoffError):
                ter.agent(native)

if __name__ == "__main__":
    unittest.main()
