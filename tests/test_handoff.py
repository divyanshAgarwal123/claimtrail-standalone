"""Handoff behavior, policy pinning and native Codex hook I/O."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "src/handoff.py"


@unittest.skipUnless(os.name == "posix", "handoff uses a POSIX workspace lock")
class HandoffTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name).resolve()
        self.source = self.repo / "work.txt"
        self.source.write_text("ok")
        self.policy = self.repo / "policy.json"
        self.spec = {
            "check_id": "fixture", "scope": ["work.txt"],
            "command": [sys.executable, "-c",
                        "from pathlib import Path; raise SystemExit(Path('work.txt').read_text() == 'fail')"],
        }
        self.policy.write_text(json.dumps(self.spec))
        self.state = self.repo / ".claimtrail"

    def command(self, action, code=0, env=None):
        result = subprocess.run(
            [sys.executable, "-B", str(CLI), action, "--policy", str(self.policy)],
            cwd=self.repo, env={**os.environ, "CLAIMTRAIL_ALLOWED_ROOT": str(self.repo), **(env or {})},
            capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def hook(self, installed, event, **fields):
        handler = json.loads(Path(installed["hooks"]).read_text())["hooks"][event][-1]["hooks"][0]
        payload = {"hook_event_name": event, "cwd": str(self.repo), "session_id": "sample", "turn_id": "turn"}
        result = subprocess.run(shlex.split(handler["command"]), cwd=self.repo, text=True, capture_output=True,
                                input=json.dumps({**payload, **fields}), check=True)
        return json.loads(result.stdout)

    def test_missing_reused_and_stale(self):
        first = self.command("handoff")
        self.assertEqual(first["initial"]["status"], "missing")
        saved = (self.state / "receipt.json").read_bytes()
        self.assertEqual(self.command("handoff")["action"], "reused_receipt")
        self.assertEqual((self.state / "receipt.json").read_bytes(), saved)
        self.source.write_text("different")
        record = self.command("handoff")
        self.assertEqual(record["action"], "ran_configured_check")
        self.assertEqual(record["initial"]["changed_paths"], ["work.txt"])
        self.assertTrue(record["ready"])

    def test_handoff_reuses_utf8_receipt_under_c_locale(self):
        self.spec["description"] = "Vérifier les tests"
        self.policy.write_text(json.dumps(self.spec, ensure_ascii=False), encoding="utf-8")
        env = {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}
        self.assertTrue(self.command("handoff", env=env)["ready"])
        self.assertEqual(self.command("handoff", env=env)["action"], "reused_receipt")

    def test_failed_result_holds_without_rerun(self):
        self.source.write_text("fail")
        self.assertEqual(self.command("check", code=1)["result"]["status"], "failed")
        self.assertEqual(self.command("handoff", code=1)["action"], "held")

    def test_handoff_preserves_a_saved_launch_error_without_rerunning(self):
        self.spec["command"] = ["./missing-check"]
        self.policy.write_text(json.dumps(self.spec))
        captured = self.command("check", code=1)["result"]
        self.assertEqual(captured["status"], "launch_error")
        self.assertIn("missing-check", captured["reason"])
        saved = (self.state / "receipt.json").read_bytes()

        handoff = self.command("handoff", code=1)

        self.assertEqual(handoff["action"], "held")
        self.assertEqual(handoff["result"]["status"], captured["status"])
        self.assertEqual(handoff["result"]["reason"], captured["reason"])
        self.assertEqual((self.state / "receipt.json").read_bytes(), saved)

    def test_runtime_change_forces_a_new_check(self):
        self.command("check", env={"TZ": "UTC"})
        record = self.command("handoff", env={"TZ": "America/New_York"})
        self.assertEqual(record["initial"]["status"], "runtime_mismatch")
        self.assertEqual(record["action"], "ran_configured_check")

    def test_installer_preserves_existing_hooks_and_registers_once(self):
        hooks = self.repo / ".codex/hooks.json"
        hooks.parent.mkdir()
        hooks.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo existing"}]}]}}))
        self.command("install-codex")
        installed = self.command("install-codex")
        handlers = json.loads(hooks.read_text())["hooks"]["Stop"]
        self.assertEqual(len(handlers), 2)
        self.assertEqual(handlers[0]["hooks"][0]["command"], "echo existing")
        self.assertIn("additionalContext", self.hook(installed, "SessionStart")["hookSpecificOutput"])
        self.assertEqual(self.hook(installed, "Stop"), {})
        self.assertEqual(json.loads((self.state / "handoff.json").read_text())["trigger"], "Stop")
        self.spec["command"] = [sys.executable, "-c", "raise SystemExit(10)"]
        self.policy.write_text(json.dumps(self.spec))
        self.assertIn("policy changed", self.hook(installed, "Stop")["systemMessage"])

    def test_stop_requests_one_status_update_and_skips_plan_mode(self):
        installed = self.command("install-codex")
        self.assertEqual(self.hook(installed, "Stop", permission_mode="plan"), {})
        self.assertFalse(self.state.exists())
        self.source.write_text("fail")
        self.assertEqual(self.hook(installed, "Stop")["decision"], "block")
        self.assertNotIn("decision", self.hook(installed, "Stop", stop_hook_active=True))

    def test_stop_reports_a_changed_policy_in_one_continuation(self):
        installed = self.command("install-codex")
        self.spec["description"] = "Changed after installation"
        self.policy.write_text(json.dumps(self.spec))

        first = self.hook(installed, "Stop")
        self.assertEqual(first["decision"], "block")
        self.assertIn("invalid", first["reason"])
        self.assertIn("policy changed", first["systemMessage"])
        repeated = self.hook(installed, "Stop", stop_hook_active=True)
        self.assertNotIn("decision", repeated)
        self.assertIn("policy changed", repeated["systemMessage"])
        self.assertFalse(self.state.exists())

    def test_corrupt_receipt_is_held_and_can_be_recaptured(self):
        self.command("check")
        (self.state / "receipt.json").write_text("{")
        self.assertEqual(self.command("handoff", code=1)["result"]["status"], "invalid")
        self.assertTrue(self.command("check")["ready"])

    def test_state_inside_scoped_root_requires_exclusion(self):
        self.spec["scope"] = ["."]
        self.policy.write_text(json.dumps(self.spec))
        self.assertIn("exclude .claimtrail", self.command("handoff", code=2)["result"]["reason"])

    def test_preview_reports_scope_without_running_the_check_or_writing_a_receipt(self):
        self.spec["scope"] = ["work.txt", "missing.txt"]
        self.spec["command"] = [sys.executable, "-c", "open('executed', 'w').close()"]
        self.policy.write_text(json.dumps(self.spec))

        preview = self.command("preview", code=1)

        self.assertEqual(preview, {"check_id": "fixture", "files": ["work.txt"],
                                   "missing_roots": ["missing.txt"]})
        (self.repo / "missing.txt").touch()
        self.assertEqual(self.command("preview")["files"], ["missing.txt", "work.txt"])
        self.assertFalse((self.repo / "executed").exists())
        self.assertFalse(self.state.exists())

    def test_doctor_reports_the_executable_using_the_policy_path_without_running_it(self):
        tools = self.repo / "tools"
        tools.mkdir()
        runner = tools / "test-runner"
        runner.write_text("#!/bin/sh\ntouch executed\n")
        self.spec.update(command=[runner.name], env={"PATH": "tools"})
        self.policy.write_text(json.dumps(self.spec))

        self.assertIsNone(self.command("doctor", code=1)["resolved_executable"])
        runner.chmod(0o700)
        self.assertEqual(self.command("doctor"), {"check_id": "fixture", "executable": runner.name,
                                                  "resolved_executable": str(runner)})
        self.assertFalse((self.repo / "executed").exists())
        self.assertFalse(self.state.exists())

    def test_doctor_accepts_an_explicit_repo_relative_executable(self):
        runner = self.repo / "test-runner"
        runner.write_text("#!/bin/sh\nexit 0\n")
        runner.chmod(0o700)
        self.spec["command"] = ["./test-runner"]
        self.policy.write_text(json.dumps(self.spec))

        self.assertEqual(self.command("doctor")["resolved_executable"], str(runner))
