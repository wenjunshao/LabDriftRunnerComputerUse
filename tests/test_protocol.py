import base64
import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from lab_runner.cli import parser
from lab_runner.config import Config, DEFAULT_ENDPOINT, DEFAULT_PROMPT, add_experiment, experiments
from lab_runner.decisions import parse_decision
from lab_runner.documents import read
from lab_runner.foundry import FoundryClient, FoundryError, _credential, endpoint_options, request_payload, response_parts
from lab_runner.runner import RunLimits, actions_for, final_status, run, select_window, validate
from lab_runner.runtime import RunBudget, RunJournal, RunLimitExceeded
from lab_runner.skills import load
from lab_runner.windows import Screen, Window, WindowsDriver, png


def screenshot_call(response_id):
    return {"id": response_id, "status": "in_progress", "output": [
        {"type": "computer_call", "call_id": f"call-{response_id}", "actions": [{"type": "screenshot"}]}]}


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.window = Window(1, "Lab Drift Demo", "msedge.exe")
        pixels = bytes(4 * 4 * 3)
        self.screen = Screen(4, 4, png(4, 4, 12, pixels), self.window)

    def test_native_request_and_followup(self):
        config = Config()
        initial = request_payload(config, [{"role": "user"}], "instructions")
        self.assertEqual(initial["tools"], [{"type": "computer"}])
        self.assertEqual(initial["model"], "gpt-6.1-terra")
        self.assertEqual(initial["instructions"], "instructions")
        followup = request_payload(config, [{"call_id": "a"}], previous="response-id")
        self.assertEqual(followup["previous_response_id"], "response-id")
        self.assertNotIn("instructions", followup)

    def test_azure_openai_v1_endpoint_and_deployment(self):
        self.assertEqual(Config().endpoint, "https://aif-labrunner-prod-wus3.cognitiveservices.azure.com/openai/v1/responses")
        self.assertEqual(Config().model, "gpt-6.1-terra")
        base, query = endpoint_options(DEFAULT_ENDPOINT)
        self.assertEqual(base, "https://aif-labrunner-prod-wus3.cognitiveservices.azure.com/openai/v1/")
        self.assertEqual(query, {})

    def test_url_only_command_and_default_prompt(self):
        args = parser().parse_args(["run", "https://example.test/lab?token=private"])
        self.assertEqual(args.name, "https://example.test/lab?token=private")
        self.assertIsNone(args.prompt)
        self.assertIsNone(args.window)
        self.assertIn("右侧", DEFAULT_PROMPT)
        self.assertIn("Next", DEFAULT_PROMPT)
        self.assertIn("左侧", DEFAULT_PROMPT)

    def test_removed_cli_features_are_not_accepted(self):
        for args in (["demo"], ["gateway"], ["run", "--gateway", "https://example.test"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser().parse_args(args)

    def test_url_selects_changed_or_foreground_browser(self):
        old = Window(1, "old", "msedge.exe")
        changed = Window(1, "Lab page", "msedge.exe")
        with patch("lab_runner.runner.open_url"), patch("lab_runner.runner.time.sleep"):
            class Driver:
                def __init__(self):
                    self.calls = 0
                def windows(self):
                    self.calls += 1
                    return [old] if self.calls == 1 else [changed]
                def foreground_browser(self):
                    return changed
            self.assertEqual(select_window(Driver(), None, "https://example.test/lab"), changed)

    def test_exact_openai_request_url(self):
        import httpx2
        from openai import OpenAI
        base, query = endpoint_options(DEFAULT_ENDPOINT)
        seen = []
        def handler(request):
            seen.append(str(request.url))
            return httpx2.Response(200, json={"id": "resp_1", "output": []})
        with httpx2.Client(transport=httpx2.MockTransport(handler)) as transport:
            with OpenAI(api_key="fake-test-token", base_url=base, default_query=query, http_client=transport) as client:
                client.responses.create(model="gpt-6.1-terra", input="test")
        self.assertEqual(seen, [DEFAULT_ENDPOINT])

    def test_existing_agent_reference_does_not_create_agent(self):
        payload = request_payload(Config(agent="existing"), [], previous="id")
        self.assertEqual(payload["extra_body"], {"agent_reference": {"name": "existing", "type": "agent_reference"}})
        self.assertNotIn("model", payload)

    def test_managed_identity_for_azure(self):
        with patch("azure.identity.ManagedIdentityCredential") as credential:
            _credential(Config(client_id="user-assigned", auth="managed-identity"))
            credential.assert_called_once_with(client_id="user-assigned")

    def test_local_azure_cli_identity(self):
        with patch("lab_runner.foundry.shutil.which", return_value="az"), patch("azure.identity.AzureCliCredential") as credential:
            _credential(Config(auth="cli"))
            credential.assert_called_once_with(process_timeout=30)
            _credential(Config())
            self.assertEqual(credential.call_count, 2)

    def test_auto_prefers_managed_identity_on_azure(self):
        with patch.dict(os.environ, {"IDENTITY_ENDPOINT": "http://127.0.0.1:1234"}, clear=True), patch("azure.identity.ManagedIdentityCredential") as credential:
            _credential(Config())
            credential.assert_called_once_with()

    def test_batch_actions_and_legacy_action(self):
        self.assertEqual(actions_for({"actions": [{"type": "click"}, {"type": "wait"}]}), [{"type": "click"}, {"type": "wait"}])
        self.assertEqual(actions_for({"action": {"type": "wait"}}), [{"type": "wait"}])
        with self.assertRaises(ValueError):
            actions_for({"actions": "invalid"})

    def test_model_key_names_and_plus_chord(self):
        from lab_runner.windows import key_code, key_codes
        self.assertEqual(key_code("+"), 187)
        self.assertEqual(key_codes(["CTRL", "+"]), [(17, 0, 0), (16, 0, 0), (187, 0, 0)])
        self.assertEqual(key_codes(["CTRL++"]), [(17, 0, 0), (16, 0, 0), (187, 0, 0)])
        self.assertEqual(key_codes(["CTRL+SHIFT+P"]), [(17, 0, 0), (16, 0, 0), (80, 0, 0)])
        self.assertEqual(key_codes(["ARROWDOWN"]), [(40, 0, 0)])
        self.assertEqual(key_codes(["-"]), [(189, 0, 0)])

    def test_driver_preserves_long_wait_and_caps_at_hard_limit(self):
        driver = WindowsDriver.__new__(WindowsDriver)
        driver.user = SimpleNamespace(GetForegroundWindow=lambda: self.window.hwnd)
        with patch("lab_runner.windows.time.sleep") as sleep:
            for action, expected in (({"type": "wait"}, 1), ({"type": "wait", "duration": 15}, 15),
                                     ({"type": "wait", "duration": 60}, 60), ({"type": "wait", "duration": 180}, 120)):
                with self.subTest(action=action):
                    driver.action(self.window, action, self.screen)
                    sleep.assert_called_with(expected)
        with self.assertRaises(ValueError):
            driver.action(self.window, {"type": "wait", "duration": -1}, self.screen)

    def test_ascii_text_uses_remote_compatible_keys_and_preserves_case(self):
        driver = WindowsDriver.__new__(WindowsDriver)
        with patch.object(driver, "send_key") as send:
            driver.type_text("aA:@\n")
        self.assertEqual([call.args for call in send.call_args_list], [
            (65, 0, 0), (65, 0, 2),
            (16, 0, 0), (65, 0, 0), (65, 0, 2), (16, 0, 2),
            (16, 0, 0), (186, 0, 0), (186, 0, 2), (16, 0, 2),
            (16, 0, 0), (50, 0, 0), (50, 0, 2), (16, 0, 2),
            (13, 0, 0), (13, 0, 2),
        ])

    def test_non_ascii_text_preserves_unicode_input(self):
        driver = WindowsDriver.__new__(WindowsDriver)
        with patch.object(driver, "send_key") as send:
            driver.type_text("\u4e2d")
        self.assertEqual([call.args for call in send.call_args_list],
                         [(0, 0x4e2d, 4), (0, 0x4e2d, 6)])

    def test_batch_captures_once_without_fixed_wait(self):
        order = []
        screen = self.screen
        class Driver:
            def select(self, title):
                return screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                order.append("capture")
                return screen
            def action(self, window, action, screen):
                order.append("action")
        responses = [
            {"id": "batch", "output": [{"type": "computer_call", "call_id": "keys",
                "actions": [{"type": "keypress", "keys": ["A"]},
                            {"type": "keypress", "keys": ["B"]}]}]},
            {"id": "done", "output_text": "LAB_RESULT: PASSED: visible result"},
        ]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.time.sleep") as sleep:
            client.return_value.request.side_effect = responses
            status, path = run(Config(), Driver(), "task", "document")
            self.assertEqual(status, "passed")
            self.assertEqual(order, ["capture", "action", "action", "capture"])
            sleep.assert_not_called()
            report_data = json.loads(path.read_text(encoding="utf-8"))
            events = [json.loads(line) for line in (path.parent / report_data["events_file"])
                      .read_text(encoding="utf-8").splitlines()]
            finished = [event for event in events if event.get("event") == "model_request_finished"]
            self.assertEqual(len(finished), 2)
            self.assertTrue(all(event["elapsed_seconds"] >= 0 for event in finished))
            self.assertEqual(report_data["model_requests"]["count"], 2)
            self.assertFalse(any(event.get("event") in {
                "model_request_started", "model_request_finished", "screenshot_captured"}
                for event in report_data["steps"]))
            self.assertFalse((path.parent / "screenshots").exists())

    def test_run_limits_validate_time_and_action_budgets(self):
        for values in ({"step_timeout_seconds": 0}, {"request_timeout_seconds": float("inf")},
                       {"max_wait_seconds": 121}, {"max_actions": 0}, {"max_step_retries": -1}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                RunLimits(**values)

    def test_loading_uses_ai_wait_once_and_preserves_operation_budget_and_timing(self):
        now = [0.0]
        executed = []
        def action(window, item, screen):
            executed.append(item)
            now[0] += item.get("duration", 0) if item["type"] == "wait" else (
                12 if item["type"] == "click" else 0)
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen, action=action)
        responses = []
        for i in range(7):
            responses.append({"id": f"wait-{i}", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "LAB_DECISION: " +
                    json.dumps({"state": "loading", "step_id": "generate", "step_title": "Generate app",
                                "document_location": "Exercise 2 Task 1 Step 2",
                                "evidence": "agent running", "wait_seconds": 30 if i == 0 else 20})}]},
                {"type": "computer_call", "call_id": f"wait-call-{i}",
                 "actions": [{"type": "wait", "duration": 1}, {"type": "click", "x": 2, "y": 2}]},
                {"type": "computer_call", "call_id": f"observe-{i}",
                 "actions": [{"type": "wait"}]}]})
        responses.extend([
            {"id": "click", "output": [
                {"type": "message", "content": [{"type": "output_text", "text":
                    'LAB_DECISION: {"state":"acting","step_id":"generate","evidence":"result ready","wait_seconds":15}'}]},
                {"type": "computer_call", "call_id": "click", "actions": [{"type": "click", "x": 2, "y": 2}]}]},
            {"id": "done", "output_text":
                'LAB_DECISION: {"state":"completed","step_id":"generate","evidence":"result verified"}\nLAB_RESULT: PASSED'},
        ])
        def request(payload, timeout):
            now[0] += 5
            return responses.pop(0)
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.time.monotonic", side_effect=lambda: now[0]), \
             patch("lab_runner.runner.RunBudget", side_effect=lambda limits: RunBudget(limits, clock=lambda: now[0])), \
             patch("lab_runner.runner.log") as log:
            client.return_value.request.side_effect = request
            status, path = run(Config(), driver, "task", "document",
                               limits=RunLimits(max_actions=1, max_actions_per_step=1, max_wait_seconds=20))
            self.assertEqual(status, "passed")
            self.assertEqual([a["duration"] for a in executed if a["type"] == "wait"], [20] * 7 + [15])
            self.assertEqual([a["type"] for a in executed[-2:]], ["click", "wait"])
            self.assertEqual(len([a for a in executed if a["type"] == "click"]), 1)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["action_count"], 1)
            self.assertEqual(data["timing"], {"model_request_seconds": 45,
                                             "action_execution_seconds": 12, "scheduled_wait_seconds": 155})
            step = data["document_steps"][0]
            self.assertEqual(step["document_location"], "Exercise 2 Task 1 Step 2")
            self.assertEqual(step["state"], "completed")
            self.assertGreaterEqual(step["elapsed_seconds"], 140)
            state = json.loads((path.parent / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["document_steps"], data["document_steps"])
            self.assertTrue(any("步骤核验" in call.args[0] for call in log.call_args_list))
            self.assertTrue(any("AI 建议等待 15 秒；Python 实际等待 15 秒" in call.args[0]
                                for call in log.call_args_list))
            waits = [e for e in data["steps"] if e.get("event") == "wait_scheduled"]
            self.assertEqual([e["requested_seconds"] for e in waits], [30] + [20] * 6 + [15])
            self.assertEqual(waits[0]["wait_seconds"], 20)
            self.assertTrue(any("AI 建议等待 30 秒；Python 实际等待 20 秒" in call.args[0]
                                for call in log.call_args_list))

    def test_browser_navigation_shortcuts_reject_remaining_batch_without_input(self):
        for keys in (["CTRL", "T"], ["CTRL+SHIFT+TAB"], ["CTRL", "L"], ["ALT", "D"],
                     ["CTRL", "W"], ["CTRL", "N"], ["ALT", "TAB"], ["F6"]):
            with self.subTest(keys=keys), self.assertRaisesRegex(ValueError, "实验范围"):
                validate({"type": "keypress", "keys": keys}, self.screen)
        actions = []
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen,
                                 action=lambda window, action, screen: actions.append(action))
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = [
                {"id": "unsafe", "output": [{"type": "computer_call", "call_id": "unsafe", "actions": [
                    {"type": "keypress", "keys": ["CTRL", "T"]},
                    {"type": "type", "text": "https://unrelated.test"}]},
                    {"type": "computer_call", "call_id": "unsafe-next", "actions": [
                        {"type": "keypress", "keys": ["ENTER"]}]}]},
                {"id": "done", "output_text": "LAB_RESULT: BLOCKED: cannot locate VM"},
            ]
            status, path = run(Config(), driver, "task", "document", limits=RunLimits(max_step_retries=0))
            self.assertEqual(status, "blocked")
            self.assertEqual(actions, [])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["action_count"], 0)
            followup = client.return_value.request.call_args_list[1].args[0]
            self.assertIn("实验范围", str(followup["input"]))

    def test_wait_action_requires_explicit_ai_duration(self):
        for action in ({"type": "wait"}, {"type": "wait", "duration": 0}):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "等待时间"):
                validate(action, self.screen)
        validate({"type": "wait", "duration": 15}, self.screen)

    def test_short_ui_and_long_task_waits_delay_next_model_request_exactly(self):
        for seconds in (0.5, 60):
            with self.subTest(seconds=seconds):
                now = [0.0]
                requested_at = []
                def action(window, item, screen):
                    if item["type"] == "wait":
                        now[0] += item["duration"]
                driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                         capture=lambda window: self.screen, action=action)
                responses = [
                    {"id": "waiting", "output": [
                        {"type": "message", "content": [{"type": "output_text", "text": "LAB_DECISION: " +
                            json.dumps({"state": "loading", "step_id": "task", "evidence": "pending",
                                        "wait_seconds": seconds})}]},
                        {"type": "computer_call", "call_id": "wait", "actions": [{"type": "wait"}]}]},
                    {"id": "done", "output_text":
                        'LAB_DECISION: {"state":"completed","step_id":"task","evidence":"result visible"}\nLAB_RESULT: PASSED'},
                ]
                def request(payload, timeout):
                    requested_at.append(now[0])
                    return responses.pop(0)
                with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
                     patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
                     patch("lab_runner.runner.RunBudget", side_effect=lambda limits: RunBudget(limits, clock=lambda: now[0])):
                    client.return_value.request.side_effect = request
                    status, path = run(Config(), driver, "task", "document")
                    self.assertEqual(status, "passed")
                    self.assertEqual(requested_at, [0, seconds])
                    data = json.loads(path.read_text(encoding="utf-8"))
                    waits = [e for e in data["steps"] if e.get("event") == "wait_scheduled"]
                    self.assertEqual(waits[0]["wait_seconds"], seconds)

    def test_unchanged_input_feedback_requests_observation_not_blind_retry(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                captures = [0]
                actions = []
                def capture(window):
                    captures[0] += 1
                    return replace(self.screen, png=b"changed") if changed and captures[0] > 1 else self.screen
                driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                         capture=capture,
                                         action=lambda window, action, screen: actions.append(action))
                with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
                     patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
                     patch("lab_runner.runner.log") as log, patch("lab_runner.runner.time.sleep") as sleep:
                    client.return_value.request.side_effect = [
                        {"id": "input", "output": [{"type": "computer_call", "call_id": "input", "actions": [
                            {"type": "click", "x": 2, "y": 1}]}]},
                        {"id": "done", "output_text": "LAB_RESULT: PASSED: visible result"},
                    ]
                    status, _ = run(Config(), driver, "task", "document")
                    self.assertEqual(status, "passed")
                    self.assertEqual(len(actions), 1)
                    sleep.assert_not_called()
                    followup = client.return_value.request.call_args_list[1].args[0]["input"]
                    self.assertEqual("不证明动作失败" in str(followup), not changed)
                    self.assertTrue(any("click (2, 1)" in call.args[0] for call in log.call_args_list))

    def test_observation_waits_still_stop_at_step_deadline(self):
        now = [0.0]
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen,
                                 action=lambda window, item, screen: now.__setitem__(0, now[0] + item["duration"]))
        response = {"id": "wait", "output": [
            {"type": "message", "content": [{"type": "output_text", "text":
                'LAB_DECISION: {"state":"loading","step_id":"generate","evidence":"running","wait_seconds":20}'}]},
            {"type": "computer_call", "call_id": "wait", "actions": [{"type": "wait"}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.RunBudget", side_effect=lambda limits: RunBudget(limits, clock=lambda: now[0])):
            client.return_value.request.return_value = response
            status, path = run(Config(), driver, "task", "document", limits=RunLimits(step_timeout_seconds=40))
            self.assertEqual(status, "blocked")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["stop_reason"], "step_timeout")
            self.assertEqual(data["action_count"], 0)
            self.assertEqual(client.return_value.request.call_count, 2)

    def test_run_budget_caps_waits_and_enforces_step_deadline(self):
        now = [10.0]
        limits = RunLimits(step_timeout_seconds=3,
                           max_wait_seconds=2, max_actions=2)
        budget = RunBudget(limits, clock=lambda: now[0])
        self.assertEqual(budget.wait_duration(10, "step-1"), 2)
        now[0] += 3
        with self.assertRaises(RunLimitExceeded) as caught:
            budget.remaining("step-1")
        self.assertEqual(caught.exception.reason, "step_timeout")

    def test_long_experiment_has_no_total_deadline_but_steps_remain_bounded(self):
        now = [0.0]
        budget = RunBudget(RunLimits(step_timeout_seconds=900, max_wait_seconds=120),
                           clock=lambda: now[0])
        for index in range(5):
            step_id = f"step-{index}"
            budget.begin_step(step_id)
            now[0] += 899
            self.assertEqual(budget.wait_duration(15, step_id), 1)
            budget.mark_step_completed(step_id)
        self.assertGreater(budget.elapsed(), 3600)
        budget.begin_step("step-5")
        self.assertEqual(budget.request_timeout("step-5"), 120)
        self.assertEqual(budget.wait_duration(15, "step-5"), 15)
        budget.consume_action("step-5")
        now[0] += 900
        with self.assertRaises(RunLimitExceeded) as caught:
            budget.remaining("step-5")
        self.assertEqual(caught.exception.reason, "step_timeout")

    def test_transition_between_steps_still_has_deadline(self):
        now = [0.0]
        budget = RunBudget(RunLimits(step_timeout_seconds=10), clock=lambda: now[0])
        budget.begin_step("step-1")
        budget.mark_step_completed("step-1")
        now[0] = 9
        self.assertEqual(budget.wait_duration(5, "step-1"), 1)
        now[0] = 10
        with self.assertRaises(RunLimitExceeded) as caught:
            budget.remaining("step-1")
        self.assertEqual(caught.exception.reason, "step_timeout")
        self.assertIn("下一步骤", str(caught.exception))

    def test_unverified_step_id_changes_do_not_reset_step_budgets(self):
        now = [10.0]
        limits = RunLimits(step_timeout_seconds=10,
                           max_actions=10, max_actions_per_step=1)
        budget = RunBudget(limits, clock=lambda: now[0])
        budget.consume_action("step-1")
        now[0] += 2
        self.assertEqual(budget.remaining("invented-step"), 8)
        with self.assertRaises(RunLimitExceeded) as caught:
            budget.consume_action("invented-step")
        self.assertEqual(caught.exception.reason, "budget_exhausted")

        next_budget = RunBudget(limits, clock=lambda: now[0])
        next_budget.remaining("step-1")
        next_budget.mark_step_completed("step-1")
        next_budget.request_timeout("step-1")
        next_budget.begin_step("step-1")
        next_budget.consume_action("step-1")
        self.assertIsNone(next_budget.active_step_key)
        self.assertEqual(next_budget.remaining("step-2"), 10)
        next_budget.begin_step("step-2")
        next_budget.consume_action("step-2")
        self.assertEqual(next_budget.step_actions["step-2"], 1)

    def test_verified_progress_does_not_rebind_budget_to_completed_step(self):
        screen = self.screen
        actions = []
        driver = SimpleNamespace(select=lambda title: screen.window, focus=lambda window: None,
                                 capture=lambda window: screen,
                                 action=lambda window, action, image: actions.append(action))
        responses = []
        for index in range(3):
            step_id = f"step-{index}"
            responses.append({"id": f"acting-{index}", "output": [
                {"type": "message", "content": [{"type": "output_text", "text":
                    f'LAB_DECISION: {json.dumps({"state": "acting", "step_id": step_id, "evidence": "button visible"})}'}]},
                {"type": "computer_call", "call_id": f"click-{index}",
                 "actions": [{"type": "click", "x": 2, "y": 2}]}]})
            responses.append({"id": f"verified-{index}", "output": [
                {"type": "message", "content": [{"type": "output_text", "text":
                    f'LAB_DECISION: {json.dumps({"state": "step_passed", "step_id": step_id, "evidence": "result visible"})}'}]},
                {"type": "computer_call", "call_id": f"scroll-{index}",
                 "actions": [{"type": "scroll", "x": 2, "y": 2, "scroll_y": 100}]}]})
        responses.append({"id": "done", "output_text":
                          'LAB_DECISION: {"state":"completed","step_id":"step-2","evidence":"all results visible"}\n'
                          'LAB_RESULT: PASSED'})
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = responses
            status, path = run(Config(), driver, "task", "document",
                               limits=RunLimits(max_actions_per_step=1))
            self.assertEqual(status, "passed")
            self.assertEqual(len(actions), 6)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["action_count"], 6)

    def test_decision_parser_requires_structured_loading_and_document_issue(self):
        loading = parse_decision(
            'LAB_DECISION: {"state":"loading","step_id":"step-1","evidence":"spinner","wait_seconds":8}')
        self.assertEqual(loading["wait_seconds"], 8)
        with self.assertRaises(ValueError):
            parse_decision('LAB_DECISION: {"state":"loading","step_id":"step-1"}')
        mismatch = parse_decision(
            'LAB_DECISION: {"state":"document_mismatch","step_id":"step-1","evidence":"error",'
            '"document_issue":{"category":"missing_step","expected":"done","observed":"error",'
            '"suggested_correction":"add retry step"}}')
        self.assertEqual(mismatch["document_issue"]["category"], "missing_step")
        with self.assertRaises(ValueError):
            parse_decision('LAB_DECISION: not-json')
        with self.assertRaises(ValueError):
            parse_decision('LAB_DECISION: {"state":[]}')
        self.assertEqual(parse_decision('LAB_DECISION: {"state":"acting"}\r\n')["state"], "acting")

    def test_duplicate_decisions_replan_without_executing_ambiguous_actions(self):
        actions = []
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen,
                                 action=lambda window, action, screen: actions.append(action))
        duplicate = {"id": "ambiguous", "output": [
            {"type": "message", "content": [{"type": "output_text", "text":
                'LAB_STEP_ID: wrong-step\n'
                'LAB_DECISION: {"state":"acting","step_id":"wrong-step","evidence":"first"}\n'
                'LAB_DECISION: {"state":"loading","step_id":"wrong-step","evidence":"second","wait_seconds":5}'}]},
            {"type": "computer_call", "call_id": "unsafe", "actions": [
                {"type": "click", "x": 2, "y": 2}]}]}
        verified = {"id": "verified", "output_text":
                    'LAB_DECISION: {"state":"step_passed","step_id":"step-1","evidence":"result visible"}'}
        passed = {"id": "done", "output_text":
                  'LAB_DECISION: {"state":"completed","step_id":"step-2","evidence":"result visible"}\n'
                  'LAB_RESULT: PASSED'}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = [verified, duplicate, passed]
            status, path = run(Config(), driver, "task", "document")
            self.assertEqual(status, "passed")
            self.assertEqual(actions, [])
            retry = client.return_value.request.call_args_list[2].args[0]
            self.assertNotIn("previous_response_id", retry)
            self.assertEqual([item["type"] for item in retry["input"][0]["content"]],
                             ["input_text", "input_image"])
            self.assertIn("未执行", retry["input"][0]["content"][0]["text"])
            self.assertIn('"completed_steps": ["step-1"]', retry["input"][0]["content"][0]["text"])
            data = json.loads(path.read_text(encoding="utf-8"))
            errors = [event for event in data["steps"] if event.get("event") == "decision_protocol_error"]
            self.assertEqual(errors[0]["decision_count"], 2)
            self.assertEqual(errors[0]["rejected_call_count"], 1)
            self.assertEqual(errors[0]["step_id"], "step-1")
            self.assertEqual(data["action_count"], 0)

    def test_decision_protocol_repairs_are_bounded(self):
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen)
        duplicate = {"id": "ambiguous", "output_text":
                     'LAB_DECISION: {"state":"acting"}\nLAB_DECISION: {"state":"uncertain"}'}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.return_value = duplicate
            status, path = run(Config(), driver, "task", "document",
                               limits=RunLimits(max_empty_refreshes=2))
            self.assertEqual(status, "failed")
            self.assertEqual(client.return_value.request.call_count, 3)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["stop_reason"], "protocol_error")
            self.assertEqual(len([e for e in data["steps"]
                                  if e.get("event") == "decision_protocol_error"]), 3)

    def test_run_journal_keeps_event_history_and_atomic_state_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            journal = RunJournal(Path(temp))
            with patch.object(journal, "_write_state", wraps=journal._write_state) as write:
                journal.record({"event": "action_started"},
                               state_updates={"current_step_id": "step-1", "step_status": "acting"})
                write.assert_called_once()
            self.assertEqual(json.loads(journal.path.read_text(encoding="utf-8").splitlines()[0])["sequence"], 1)
            state = json.loads(journal.state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["current_step_id"], "step-1")
            self.assertEqual(state["last_event_sequence"], 1)
            self.assertFalse(journal.state_path.with_suffix(".tmp").exists())

    def test_action_and_snapshot_are_persisted_before_execution(self):
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            def action(window, item, screen):
                state_path = next((Path(temp) / "runs").glob("*/state.json"))
                state = json.loads(state_path.read_text(encoding="utf-8"))
                events = [json.loads(line) for line in
                          (state_path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertEqual(state["step_status"], "acting")
                self.assertEqual(state["last_action"]["type"], "click")
                self.assertEqual(events[-1]["event"], "action_started")
                self.assertEqual(state["last_event_sequence"], events[-1]["sequence"])
                raise RuntimeError("interrupted during action")

            driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                     capture=lambda window: self.screen, action=action)
            client.return_value.request.return_value = {"id": "action", "output": [
                {"type": "computer_call", "call_id": "click", "actions": [
                    {"type": "click", "x": 2, "y": 2}]}]}
            status, path = run(Config(), driver, "task", "document")
            self.assertEqual(status, "failed")
            events = [json.loads(line) for line in
                      (path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(event["event"] == "action_started" for event in events))
            self.assertFalse(any(event["event"] == "action_executed" for event in events))

    def test_recoverable_key_error_is_sent_back_to_model(self):
        class Driver:
            def __init__(self, screen):
                self.screen = screen
            def select(self, title):
                return self.screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self.screen
            def action(self, window, action, screen):
                pass
        responses = [
            {"id": "response-1", "status": "in_progress", "output": [{"type": "computer_call", "call_id": "call-1", "actions": [{"type": "keypress", "keys": ["UNKNOWN"]}]}]},
            {"id": "response-2", "status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：已看到结果"}]}]},
        ]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = responses
            status, _ = run(Config(), Driver(self.screen), "继续", "步骤一")
            self.assertEqual(status, "passed")
            followup = client.return_value.request.call_args_list[1].args[0]["input"]
            self.assertEqual(followup[0]["call_id"], "call-1")
            self.assertEqual(followup[0]["output"]["type"], "computer_screenshot")
            self.assertIn("本地动作未执行", followup[1]["content"][0]["text"])

    def test_coordinate_and_read_only_guards(self):
        validate({"type": "click", "x": 2, "y": 2}, self.screen)
        with self.assertRaises(ValueError):
            validate({"type": "click", "x": 4, "y": 2}, self.screen)
        with self.assertRaises(ValueError):
            validate({"type": "click", "x": 2, "y": 2}, self.screen, True)

    def test_final_status_requires_visible_evidence(self):
        self.assertEqual(final_status({}, "LAB_RESULT: PASSED：看到绿色成功标记"), "passed")
        self.assertEqual(final_status({}, "LAB_RESULT: BLOCKED：页面加载中"), "blocked")
        self.assertEqual(final_status({}, "设备授权失败。\nLAB_RESULT: FAILED"), "failed")
        self.assertIsNone(final_status({}, "已完成"))
        self.assertIsNone(final_status({}, "LAB_RESULT: PASSED"))
        self.assertIsNone(final_status({}, "LAB_STEP_ID: signin-1\nLAB_RESULT: FAILED"))
        self.assertEqual(final_status({"status": "failed"}, ""), "blocked")

    def test_document_text_and_missing_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "lab.md"
            path.write_text("步骤一\n步骤二", encoding="utf-8")
            self.assertIn("步骤二", read([str(path)]))
        self.assertIn("右侧画面", read(["screen"]))
        with self.assertRaises(ValueError):
            read(["not-present.md"])

    def test_named_experiment_is_saved_locally(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "labs.local.json"
            add_experiment("my-lab", {"url": "https://example.test/lab"}, path)
            self.assertEqual(experiments(path)["my-lab"]["url"], "https://example.test/lab")
            with self.assertRaises(ValueError):
                add_experiment("my-lab", {}, path)

    def test_local_experiments_work_without_shared_registry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.assertEqual(experiments(root / "labs.json"), {})
            add_experiment("demo", {"url": "https://example.test/lab"}, root / "labs.local.json")
            self.assertIn("demo", experiments(root / "labs.json"))

    def test_experiment_auditor_skill_loaded(self):
        text = load()
        self.assertIn("Sandbox 实验文档审计", text)
        self.assertIn("LAB_DECISION", text)
        self.assertIn("suggested_correction", text)

    def test_multiline_document_copy_paste_is_in_model_instructions(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                executed.append(action)

        self_screen = self.screen
        executed = []
        copy = {"type": "click", "x": 3, "y": 1}
        focus = {"type": "click", "x": 1, "y": 1}
        paste = {"type": "keypress", "keys": ["CTRL", "V"]}
        responses = [
            {"id": "copy", "status": "in_progress", "output": [
                {"type": "computer_call", "call_id": "copy-call", "actions": [copy]}]},
            {"id": "paste", "status": "in_progress", "output": [
                {"type": "computer_call", "call_id": "paste-call", "actions": [focus, paste]}]},
            {"id": "done", "status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：已确认完成"}]}]},
        ]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.time.sleep"):
            client.return_value.request.side_effect = responses
            status, _ = run(Config(), Driver(), "继续", "输入文档中的多行文本")
            self.assertEqual(status, "passed")
            self.assertEqual(executed, [copy, focus, paste])
            instructions = client.return_value.request.call_args_list[0].args[0]["instructions"]
            self.assertIn("Copy", instructions)
            self.assertIn("Ctrl+V", instructions)
            self.assertIn("不要点击文档的 Type", instructions)
            self.assertIn("提交前", instructions)
            self.assertIn("不要在同一批动作中粘贴后立即按 Enter", instructions)
            self.assertIn("跨虚拟机剪贴板不可用", instructions)

    def test_lab_steps_do_not_trigger_keyword_approval(self):
        class Driver:
            def __init__(self, screen):
                self.screen = screen
                self.actions = []
            def select(self, title):
                return self.screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self.screen
            def action(self, window, action, screen):
                self.actions.append(action)

        driver = Driver(self.screen)
        action = {"type": "type", "text": "https://example.test/confirm"}
        responses = [
            {"id": "response-1", "status": "in_progress", "output": [
                {"type": "computer_call", "call_id": "call-1", "actions": [action]}]},
            {"id": "response-2", "status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：实验完成"}]}]},
        ]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.approve") as approve, patch("lab_runner.runner.time.sleep"):
            client.return_value.request.side_effect = responses
            status, _ = run(Config(), driver, "继续实验", "访问实验网站")
            self.assertEqual(status, "passed")
            self.assertEqual(driver.actions, [action])
            approve.assert_not_called()
            instructions = client.return_value.request.call_args_list[0].args[0]["instructions"]
            self.assertIn("用户已授权执行实验文档要求的操作", instructions)
            self.assertNotIn("外部访问及其他配置的高风险动作，必须获得明确批准", instructions)

    def test_platform_safety_check_still_requires_approval(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                self_test.fail("安全检查被拒绝后不得执行动作")

        self_screen = self.screen
        self_test = self
        response = {"id": "response-1", "status": "in_progress", "output": [
            {"type": "computer_call", "call_id": "call-1", "actions": [{"type": "click", "x": 2, "y": 2}],
             "pending_safety_checks": [{"code": "check", "message": "需要确认"}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.approve", return_value=False) as approve:
            client.return_value.request.return_value = response
            status, _ = run(Config(), Driver(), "继续实验", "实验文档")
            self.assertEqual(status, "blocked")
            approve.assert_called_once()

    def test_response_output(self):
        calls, text = response_parts({"output": [{"type": "computer_call", "call_id": "x"},
                                                 {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]})
        self.assertEqual(calls[0]["call_id"], "x")
        self.assertEqual(text, "ok")

    @unittest.skipUnless(__import__("os").name == "nt", "Windows input layout")
    def test_windows_input_layout(self):
        import ctypes
        from lab_runner.windows import INPUT
        self.assertEqual(ctypes.sizeof(INPUT), 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)

    def test_live_loop_sends_single_screenshot_and_matching_call_id(self):
        class Driver:
            def __init__(self, screen):
                self.screen = screen
                self.actions = []
            def select(self, title):
                return self.screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self.screen
            def action(self, window, action, screen):
                self.actions.append(action)

        driver = Driver(self.screen)
        responses = [
            {"id": "response-1", "status": "in_progress", "output": [{"type": "computer_call", "call_id": "call-1", "actions": [{"type": "click", "x": 2, "y": 2}]}]},
            {"id": "response-2", "status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：绿色成功标记"}]}]},
        ]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = responses
            status, path = run(Config(), driver, "点击开始", "步骤一")
            self.assertEqual(status, "passed")
            first, second = client.return_value.request.call_args_list
            initial = first.args[0]["input"][0]["content"]
            self.assertEqual(sum(item["type"] == "input_image" for item in initial), 1)
            self.assertTrue(initial[1]["image_url"].startswith("data:image/png;base64,"))
            followup = second.args[0]
            self.assertEqual(followup["previous_response_id"], "response-1")
            self.assertIn("实验不设总时限", followup["instructions"])
            self.assertIn("LAB_DECISION", followup["instructions"])
            self.assertEqual(followup["input"][0]["call_id"], "call-1")
            self.assertEqual(followup["input"][0]["output"]["type"], "computer_screenshot")
            self.assertTrue(path.exists())

    def test_ai_loading_wait_is_capped_by_python_and_reobserved(self):
        class Driver:
            def __init__(self):
                self.captures = 0
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                self.captures += 1
                return self_screen

        self_screen = self.screen
        loading = {"id": "loading", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text":
                'LAB_DECISION: {"state":"loading","step_id":"step-1","evidence":"spinner","wait_seconds":9}'}]}]}
        passed = {"id": "passed", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text":
                'LAB_DECISION: {"state":"completed","step_id":"step-1","evidence":"result is visible"}\n'
                "LAB_RESULT: PASSED：结果可见"}]}]}
        limits = RunLimits(step_timeout_seconds=30,
                           request_timeout_seconds=5, max_wait_seconds=2)
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.time.sleep") as sleep:
            client.return_value.request.side_effect = [loading, passed]
            status, path = run(Config(), Driver(), "继续", "步骤一", limits=limits)
            self.assertEqual(status, "passed")
            sleep.assert_called_once_with(2)
            report_data = json.loads(path.read_text(encoding="utf-8"))
            wait_event = next(item for item in report_data["steps"] if item["event"] == "wait_scheduled")
            self.assertEqual(wait_event["requested_seconds"], 9)
            self.assertEqual(wait_event["wait_seconds"], 2)
            self.assertEqual(report_data["stop_reason"], "completed")

    def test_document_mismatch_is_recorded_and_recovery_can_complete(self):
        class Driver:
            def __init__(self):
                self.actions = []
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                self.actions.append(action)

        self_screen = self.screen
        driver = Driver()
        mismatch = {"id": "mismatch", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text":
                'LAB_DECISION: {"state":"document_mismatch","step_id":"exercise-1.step-2",'
                '"evidence":"页面显示超时","document_issue":{"category":"missing_step",'
                '"expected":"成功提示","observed":"超时页面","suggested_correction":"增加等待后重试说明"},'
                '"confidence":"high"}'}]}]}
        recovery = {"id": "recovery", "status": "in_progress", "output": [
            {"type": "message", "content": [{"type": "output_text", "text":
                'LAB_DECISION: {"state":"recovering","step_id":"exercise-1.step-2","evidence":"按错误提示恢复"}'}]},
            {"type": "computer_call", "call_id": "recover", "actions": [
                {"type": "click", "x": 2, "y": 2}]}]}
        passed = {"id": "passed", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text":
                'LAB_DECISION: {"state":"completed","step_id":"exercise-1.step-2","evidence":"成功提示可见"}\n'
                "LAB_RESULT: PASSED：恢复后结果可见"}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = [mismatch, recovery, passed]
            status, path = run(Config(), driver, "检查步骤", "点击后应出现成功提示", save_screenshots=True)
            self.assertEqual(status, "passed")
            self.assertEqual(len(driver.actions), 1)
            report_data = json.loads(path.read_text(encoding="utf-8"))
            audit = report_data["document_audit"]
            self.assertEqual(audit["status"], "issues_found")
            self.assertEqual(audit["findings"][0]["category"], "missing_step")
            self.assertEqual(audit["findings"][0]["suggested_correction"], "增加等待后重试说明")
            self.assertEqual(audit["findings"][0]["screenshot"], "screenshots/screen-000.png")
            self.assertNotIn("document correction", report_data)

    def test_repeated_actions_stop_at_python_action_budget(self):
        class Driver:
            def __init__(self):
                self.actions = []
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                self.actions.append(action)

        self_screen = self.screen
        driver = Driver()
        action = {"id": "action", "status": "in_progress", "output": [
            {"type": "computer_call", "call_id": "click", "actions": [
                {"type": "click", "x": 2, "y": 2}]}]}
        limits = RunLimits(step_timeout_seconds=30,
                           request_timeout_seconds=5, max_actions=1)
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.return_value = action
            status, path = run(Config(), driver, "继续", "步骤一", limits=limits)
            self.assertEqual(status, "blocked")
            self.assertEqual(len(driver.actions), 1)
            report_data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(report_data["stop_reason"], "budget_exhausted")

    def test_long_experiment_continues_until_explicit_result(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                pass

        self_screen = self.screen
        responses = [
            {"id": f"response-{i}", "status": "in_progress", "output": [
                {"type": "computer_call", "call_id": f"call-{i}", "actions": [{"type": "wait"}]}]}
            for i in range(65)
        ]
        summary = {"completed_steps": ["步骤一"], "current_step": "步骤二",
                   "current_state": "正在执行", "next_step": "继续步骤二"}
        responses.insert(39, {"id": "checkpoint", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(summary, ensure_ascii=False)}]}]})
        responses.extend([
            {"id": "response-progress", "status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "正在检查下一步骤"}]}]},
            screenshot_call("response-screenshot"),
            {"id": "response-final", "status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：全部步骤的结果已显示"}]}]},
        ])
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.log"):
            client.return_value.request.side_effect = responses
            status, _ = run(Config(), Driver(), "继续", "实验文档")
            self.assertEqual(status, "passed")
            self.assertEqual(client.return_value.request.call_count, 69)
            followup = client.return_value.request.call_args_list[-2].args[0]
            self.assertEqual(followup["previous_response_id"], "response-progress")
            self.assertIn("实验不设总时限", followup["instructions"])
            self.assertEqual([item["type"] for item in followup["input"][0]["content"]], ["input_text"])
            screenshot_output = client.return_value.request.call_args.args[0]
            self.assertEqual(screenshot_output["previous_response_id"], "response-screenshot")
            self.assertEqual(screenshot_output["input"][0]["output"]["type"], "computer_screenshot")

    def test_long_experiment_rotates_context_with_progress_and_latest_screenshot(self):
        class Driver:
            def __init__(self):
                self.captures = 0
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                self.captures += 1
                return replace(self_screen, png=f"image-{self.captures}".encode())
            def action(self, window, action, screen):
                pass

        self_screen = self.screen
        driver = Driver()
        state = {"images": 0, "max_images": 0, "calls": 0, "summaries": 0, "starts": []}

        def request(payload, timeout=None):
            if "previous_response_id" not in payload:
                state["images"] = 1
                state["starts"].append(payload)
                self.assertEqual(len(payload["input"][0]["content"]), 2)
                self.assertEqual(payload["input"][0]["content"][1]["type"], "input_image")
                encoded = base64.b64encode(f"image-{driver.captures}".encode()).decode()
                self.assertEqual(payload["input"][0]["content"][1]["image_url"], f"data:image/png;base64,{encoded}")
            else:
                state["images"] += sum(item.get("type") == "computer_call_output" for item in payload["input"])
            state["max_images"] = max(state["max_images"], state["images"])
            if state["images"] > 50:
                raise RuntimeError("服务端图片数量超限")
            if payload.get("tool_choice") == "none":
                state["summaries"] += 1
                summary = {"completed_steps": [f"已完成-{i}" for i in range(1, state["summaries"] + 1)],
                           "current_step": "当前步骤", "current_state": "当前画面状态",
                           "next_step": "下一步骤"}
                return {"id": f"summary-{state['summaries']}", "status": "completed", "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": json.dumps(summary, ensure_ascii=False)}]}]}
            if state["calls"] == 85:
                return {"id": "final", "status": "completed", "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：实验完成"}]}]}
            state["calls"] += 1
            return screenshot_call(f"response-{state['calls']}")

        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.log"):
            client.return_value.request.side_effect = request
            status, _ = run(Config(), driver, "任务目标", "文档步骤")
            self.assertEqual(status, "passed")
            self.assertEqual(state["summaries"], 2)
            self.assertEqual(state["max_images"], 40)
            self.assertEqual(len(state["starts"]), state["summaries"] + 1)
            for index, start in enumerate(state["starts"][1:], 1):
                text = start["input"][0]["content"][0]["text"]
                self.assertIn("任务目标", text)
                self.assertIn("文档步骤", text)
                for completed in range(1, index + 1):
                    self.assertIn(f"已完成-{completed}", text)
                self.assertIn("当前画面状态", text)
                self.assertIn("下一步骤", text)
            checkpoint_payload = next(call.args[0] for call in client.return_value.request.call_args_list
                                      if call.args[0].get("tool_choice") == "none")
            import httpx2
            from openai import OpenAI
            sent = []
            def handler(request):
                sent.append(json.loads(request.content))
                return httpx2.Response(200, json={"id": "checkpoint", "object": "response",
                                                  "status": "completed", "output": []})
            with httpx2.Client(transport=httpx2.MockTransport(handler)) as transport:
                with OpenAI(api_key="fake-test-token", base_url="https://example.test/openai/v1/",
                            http_client=transport) as sdk:
                    sdk.responses.create(**checkpoint_payload)
            self.assertEqual(sent[0]["tool_choice"], "none")
            self.assertIn("previous_response_id", sent[0])
            self.assertEqual(sent[0]["input"][0]["type"], "computer_call_output")

    def test_step_checkpoint_requires_more_than_eight_screenshots(self):
        for captures, expected in ((7, False), (8, True)):
            with self.subTest(captures=captures), tempfile.TemporaryDirectory() as temp:
                captured = [0]
                def capture(window):
                    captured[0] += 1
                    return replace(self.screen, png=f"image-{captured[0]}".encode())
                driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                         capture=capture,
                                         action=lambda window, action, screen: None)
                responses = []
                for index in range(captures):
                    response = screenshot_call(f"image-{index}")
                    response["output"].insert(0, {"type": "message", "content": [{"type": "output_text",
                        "text": 'LAB_DECISION: {"state":"acting","step_id":"step-1","evidence":"working"}'}]})
                    responses.append(response)
                responses.append({"id": "verified", "output_text":
                    'LAB_DECISION: {"state":"step_passed","step_id":"step-1","evidence":"verified"}'})
                if expected:
                    responses.append({"id": "summary", "output_text": json.dumps({
                        "completed_steps": ["step-1"], "current_step": "step-1",
                        "current_state": "verified", "next_step": "continue"})})
                responses.append({"id": "done", "output_text":
                    'LAB_DECISION: {"state":"completed","step_id":"step-2","evidence":"finished"}\n'
                    'LAB_RESULT: PASSED'})
                with patch("lab_runner.runner.FoundryClient") as client, \
                     patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
                     patch("lab_runner.runner.log"):
                    client.return_value.request.side_effect = responses
                    status, path = run(Config(), driver, "task", "document")
                    self.assertEqual(status, "passed")
                    payloads = [call.args[0] for call in client.return_value.request.call_args_list]
                    summaries = [payload for payload in payloads if payload.get("tool_choice") == "none"]
                    self.assertEqual(len(summaries), int(expected))
                    events = [json.loads(line) for line in
                              (path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                    requests = [event for event in events if event["event"] == "session_checkpoint_requested"]
                    if expected:
                        self.assertEqual((requests[0]["reason"], requests[0]["step_images"]), ("step_images", 9))
                        self.assertEqual(summaries[0]["previous_response_id"], "verified")
                        restart = payloads[payloads.index(summaries[0]) + 1]
                        self.assertNotIn("previous_response_id", restart)
                        self.assertIn('"completed_steps": ["step-1"]', restart["input"][0]["content"][0]["text"])
                        encoded = base64.b64encode(f"image-{captured[0]}".encode()).decode()
                        self.assertEqual(restart["input"][0]["content"][1]["image_url"],
                                         f"data:image/png;base64,{encoded}")
                    else:
                        self.assertEqual(requests, [])

    def test_checkpoint_interval_counts_screenshots_across_steps(self):
        for last_count, expected in ((5, False), (6, True)):
            with self.subTest(last_count=last_count), tempfile.TemporaryDirectory() as temp:
                driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                         capture=lambda window: self.screen,
                                         action=lambda window, action, screen: None)
                responses = []
                for step, count in enumerate((6, 6, 6, last_count)):
                    for index in range(count):
                        response = screenshot_call(f"image-{step}-{index}")
                        response["output"].insert(0, {"type": "message", "content": [{
                            "type": "output_text", "text": "LAB_DECISION: " + json.dumps({
                                "state": "acting", "step_id": f"step-{step}", "evidence": "working"})}]})
                        responses.append(response)
                    responses.append({"id": f"verified-{step}", "output_text": "LAB_DECISION: " + json.dumps({
                        "state": "step_passed", "step_id": f"step-{step}", "evidence": "verified"})})
                if expected:
                    responses.append({"id": "summary", "output_text": json.dumps({
                        "completed_steps": [], "current_step": "step-3",
                        "current_state": "verified", "next_step": "continue"})})
                responses.append({"id": "done", "output_text":
                    'LAB_DECISION: {"state":"completed","step_id":"step-4","evidence":"finished"}\n'
                    'LAB_RESULT: PASSED'})
                with patch("lab_runner.runner.FoundryClient") as client, \
                     patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
                     patch("lab_runner.runner.log"):
                    client.return_value.request.side_effect = responses
                    status, path = run(Config(), driver, "task", "document")
                    self.assertEqual(status, "passed")
                    events = [json.loads(line) for line in
                              (path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                    requests = [event for event in events if event["event"] == "session_checkpoint_requested"]
                    self.assertEqual(len(requests), int(expected))
                    if expected:
                        self.assertEqual(requests[0]["reason"], "checkpoint_interval")
                        self.assertEqual(requests[0]["images_since_checkpoint"], 25)
                        payload = next(call.args[0] for call in client.return_value.request.call_args_list
                                       if call.args[0].get("tool_choice") == "none")
                        self.assertEqual(payload["previous_response_id"], "verified-3")

    def test_step_checkpoint_preserves_tool_results_recovery_and_budget(self):
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen,
                                 action=lambda window, action, screen: None)
        mismatch = {"id": "mismatch", "output_text": "LAB_DECISION: " + json.dumps({
            "state": "document_mismatch", "step_id": "step-1", "evidence": "unexpected screen",
            "document_issue": {"category": "stale_instruction", "expected": "old",
                               "observed": "new", "suggested_correction": "update"}})}
        blocked = {"id": "blocked", "output_text":
                   'LAB_DECISION: {"state":"blocked","step_id":"step-1","evidence":"needs repair"}'}
        recovery = {"id": "repair", "output": [
            {"type": "message", "content": [{"type": "output_text", "text":
                'LAB_DECISION: {"state":"recovering","step_id":"step-1","evidence":"repair"}\n'
                'LAB_RECOVERY_NOTE: adjusted the visible setting'}]},
            {"type": "computer_call", "call_id": "repair-call",
             "actions": [{"type": "click", "x": 2, "y": 2}]}]}
        verified = {"id": "verified", "output": [
            {"type": "message", "content": [{"type": "output_text", "text":
                'LAB_DECISION: {"state":"step_passed","step_id":"step-1","evidence":"repaired"}'}]},
            {"type": "computer_call", "call_id": "next-call",
             "actions": [{"type": "click", "x": 1, "y": 1}]},
            {"type": "computer_call", "call_id": "view-call",
             "actions": [{"type": "screenshot"}]}]}
        summary = {"id": "summary", "output_text": json.dumps({
            "completed_steps": [], "current_step": "step-1", "current_state": "repaired",
            "next_step": "continue"})}
        extra_action = {"id": "extra", "output": [{"type": "computer_call", "call_id": "extra-call",
                       "actions": [{"type": "click", "x": 1, "y": 1}]}]}
        responses = [mismatch, blocked, screenshot_call("refresh"), recovery]
        responses += [screenshot_call(f"observe-{i}") for i in range(6)]
        responses += [verified, summary, extra_action]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.log"):
            client.return_value.request.side_effect = responses
            status, path = run(Config(), driver, "task", "document", limits=RunLimits(max_actions=2))
            self.assertEqual(status, "blocked")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["stop_reason"], "budget_exhausted")
            self.assertEqual(data["action_count"], 2)
            self.assertEqual(data["document_audit"]["findings"][0]["observed"], "new")
            payloads = [call.args[0] for call in client.return_value.request.call_args_list]
            summary_index = next(i for i, payload in enumerate(payloads) if payload.get("tool_choice") == "none")
            self.assertEqual(payloads[summary_index]["previous_response_id"], "verified")
            self.assertEqual([item["call_id"] for item in payloads[summary_index]["input"]
                              if item.get("type") == "computer_call_output"], ["next-call", "view-call"])
            restart = payloads[summary_index + 1]
            self.assertNotIn("previous_response_id", restart)
            progress = restart["input"][0]["content"][0]["text"]
            self.assertIn('"completed_steps": ["step-1"]', progress)
            self.assertIn('"step-1": 1', progress)
            self.assertIn("adjusted the visible setting", progress)
            self.assertIn('"action": "click"', progress)
            self.assertIn('"observed": "new"', progress)

    def test_checkpoint_interval_resets_after_summary_not_protocol_repair(self):
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen,
                                 action=lambda window, action, screen: None)
        responses = []
        for step, count in enumerate((6, 6, 5, 6, 6, 6, 6, 6)):
            for index in range(count):
                response = screenshot_call(f"image-{step}-{index}")
                response["output"].insert(0, {"type": "message", "content": [{
                    "type": "output_text", "text": "LAB_DECISION: " + json.dumps({
                        "state": "acting", "step_id": f"step-{step}", "evidence": "working"})}]})
                responses.append(response)
            responses.append({"id": f"verified-{step}", "output_text": "LAB_DECISION: " + json.dumps({
                "state": "step_passed", "step_id": f"step-{step}", "evidence": "verified"})})
            if step == 1:
                responses.append({"id": "invalid", "output_text":
                    'LAB_DECISION: {"state":"acting"}\nLAB_DECISION: {"state":"uncertain"}'})
            if step in (3, 7):
                responses.append({"id": f"summary-{step}", "output_text": json.dumps({
                    "completed_steps": [], "current_step": f"step-{step}",
                    "current_state": "verified", "next_step": "continue"})})
        responses.append({"id": "done", "output_text":
            'LAB_DECISION: {"state":"completed","step_id":"step-8","evidence":"finished"}\n'
            'LAB_RESULT: PASSED'})
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.log"):
            client.return_value.request.side_effect = responses
            status, path = run(Config(), driver, "task", "document")
            self.assertEqual(status, "passed")
            events = [json.loads(line) for line in
                      (path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            requests = [event for event in events if event["event"] == "session_checkpoint_requested"]
            self.assertEqual([(event["reason"], event["images_since_checkpoint"]) for event in requests],
                             [("checkpoint_interval", 25), ("checkpoint_interval", 25)])
            self.assertEqual([event["step_id"] for event in requests], ["step-3", "step-7"])
            self.assertTrue(any(event["event"] == "decision_protocol_error" for event in events))

    def test_invalid_checkpoint_stops_without_starting_new_session(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                pass

        self_screen = self.screen
        bad_summary = {"id": "summary", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "{}"}]}]}
        responses = [screenshot_call("one"), screenshot_call("two"), bad_summary]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.CHECKPOINT_IMAGE_THRESHOLD", 3, create=True):
            client.return_value.request.side_effect = responses
            status, path = run(Config(), Driver(), "继续", "文档")
            self.assertEqual(status, "failed")
            self.assertEqual(client.return_value.request.call_count, 3)
            self.assertIn("进度摘要", json.loads(path.read_text(encoding="utf-8"))["output"])

    def test_checkpoint_retains_step_retry_count(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                pass

        self_screen = self.screen
        failure = {"id": "failure", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text",
                "text": "LAB_STEP_ID: signin-1\nLAB_RESULT: FAILED：步骤失败"}]}]}
        summary = {"completed_steps": [], "current_step": "signin-1",
                   "current_state": "步骤失败，正在重试", "next_step": "检查错误"}
        checkpoint = {"id": "checkpoint", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(summary, ensure_ascii=False)}]}]}
        passed = {"id": "passed", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：实验完成"}]}]}
        responses = [failure, screenshot_call("one"), screenshot_call("two"),
                     checkpoint, failure, screenshot_call("three"), passed]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.CHECKPOINT_IMAGE_THRESHOLD", 3):
            client.return_value.request.side_effect = responses
            status, _ = run(Config(), Driver(), "继续", "文档")
            self.assertEqual(status, "passed")
            restart = client.return_value.request.call_args_list[4].args[0]
            self.assertNotIn("previous_response_id", restart)
            self.assertIn('"signin-1": 1', restart["input"][0]["content"][0]["text"])
            self.assertIn("LAB_RECOVERY_NOTE", restart["input"][0]["content"][0]["text"])
            retry = client.return_value.request.call_args_list[5].args[0]
            self.assertIn("2/3", retry["input"][0]["content"][0]["text"])

    def test_checkpoint_rejects_unexpected_tool_calls(self):
        class Driver:
            def __init__(self):
                self.actions = []
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                self.actions.append(action)

        self_screen = self.screen
        driver = Driver()
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.CHECKPOINT_IMAGE_THRESHOLD", 2):
            client.return_value.request.side_effect = [screenshot_call("one"), screenshot_call("unexpected")]
            status, path = run(Config(), driver, "继续", "文档")
            self.assertEqual(status, "failed")
            self.assertEqual(len(driver.actions), 1)
            self.assertIn("进度摘要", json.loads(path.read_text(encoding="utf-8"))["output"])

    def test_oversized_call_batch_stops_before_executing_actions(self):
        class Driver:
            def __init__(self):
                self.actions = []
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                self.actions.append(action)

        self_screen = self.screen
        driver = Driver()
        response = {"id": "batch", "status": "in_progress", "output": [
            {"type": "computer_call", "call_id": f"call-{i}", "actions": [{"type": "wait"}]}
            for i in range(50)]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.return_value = response
            status, path = run(Config(), driver, "继续", "文档")
            self.assertEqual(status, "failed")
            self.assertEqual(driver.actions, [])
            self.assertIn("图片上限", json.loads(path.read_text(encoding="utf-8"))["output"])

    def test_explicit_blocked_result_stops_experiment(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen

        self_screen = self.screen
        response = {"id": "response", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: BLOCKED：实验页面无法连接"}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = [
                response, screenshot_call("screenshot-1"), response, screenshot_call("screenshot-2"),
                response, screenshot_call("screenshot-3"), response,
            ]
            status, _ = run(Config(), Driver(), "继续", "实验文档")
            self.assertEqual(status, "blocked")
            self.assertEqual(client.return_value.request.call_count, 7)

    def test_blocked_decision_preserves_final_recovery_note(self):
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen)
        response = {"id": "blocked", "output_text":
                    'LAB_DECISION: {"state":"blocked","step_id":"login","evidence":"input unavailable"}\n'
                    'LAB_RECOVERY_NOTE: checked visible controls\nLAB_RESULT: BLOCKED'}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.return_value = response
            status, path = run(Config(), driver, "task", "document",
                               limits=RunLimits(max_step_retries=0))
            self.assertEqual(status, "blocked")
            notes = [event for event in json.loads(path.read_text(encoding="utf-8"))["steps"]
                     if event.get("event") == "recovery_note"]
            self.assertEqual([note["note"] for note in notes], ["checked visible controls"])

    def test_generic_recovery_keeps_findings_and_continues_document_steps(self):
        for category, expected, observed, correction in (
            ("stale_instruction", "open documented file", "renamed file visible", "update file reference"),
            ("stale_instruction", "select documented menu", "new menu location visible", "update navigation"),
            ("missing_step", "start application", "setup prerequisite missing", "add setup step"),
        ):
            with self.subTest(category=category, observed=observed):
                actions = []
                driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                         capture=lambda window: self.screen,
                                         action=lambda window, action, screen: actions.append(action))
                mismatch = {"id": "mismatch", "output_text": "LAB_DECISION: " + json.dumps({
                    "state": "document_mismatch", "step_id": "audit-step", "evidence": observed,
                    "document_issue": {"category": category, "expected": expected, "observed": observed,
                                       "suggested_correction": correction}})}
                blocked = {"id": "blocked", "output_text":
                           'LAB_DECISION: {"state":"blocked","step_id":"audit-step","evidence":"original action unavailable"}\n'
                           'LAB_RESULT: BLOCKED'}
                recovery = {"id": "recovery", "output": [
                    {"type": "message", "content": [{"type": "output_text", "text":
                        'LAB_DECISION: {"state":"recovering","step_id":"audit-step","evidence":"alternative verified"}\n'
                        'LAB_RECOVERY_NOTE: ' + correction}]},
                    {"type": "computer_call", "call_id": "repair", "actions": [
                        {"type": "click", "x": 2, "y": 2}]}]}
                verified = {"id": "verified", "output": [
                    {"type": "message", "content": [{"type": "output_text", "text":
                        'LAB_DECISION: {"state":"step_passed","step_id":"audit-step","evidence":"repair result visible"}'}]},
                    {"type": "computer_call", "call_id": "next", "actions": [
                        {"type": "click", "x": 1, "y": 1}]}]}
                passed = {"id": "done", "output_text":
                          'LAB_DECISION: {"state":"completed","step_id":"next-step","evidence":"next result verified"}\n'
                          'LAB_RESULT: PASSED'}
                with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
                     patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
                    client.return_value.request.side_effect = [
                        mismatch, blocked, screenshot_call("refresh"), recovery, verified, passed]
                    status, path = run(Config(), driver, "audit", expected)
                    self.assertEqual(status, "passed")
                    self.assertEqual([(a["x"], a["y"]) for a in actions], [(2, 2), (1, 1)])
                    data = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(data["document_audit"]["status"], "issues_found")
                    self.assertEqual(data["document_audit"]["findings"][0]["observed"], observed)
                    self.assertEqual(data["document_audit"]["findings"][0]["suggested_correction"], correction)
                    self.assertEqual(len([e for e in data["steps"] if e.get("event") == "retry"]), 1)
                    self.assertTrue(any(e.get("event") == "recovery_note" and e["note"] == correction
                                        for e in data["steps"]))

    def test_structured_blocked_recovery_stops_at_step_limit(self):
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen)
        blocked = {"id": "blocked", "output_text":
                   'LAB_DECISION: {"state":"blocked","step_id":"step-1","evidence":"prerequisite missing"}'}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = [blocked, screenshot_call("refresh"), blocked]
            status, path = run(Config(), driver, "audit", "document",
                               limits=RunLimits(max_step_retries=1))
            self.assertEqual(status, "blocked")
            self.assertEqual(client.return_value.request.call_count, 3)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["stop_reason"], "budget_exhausted")

    def test_read_only_blocked_decision_does_not_request_file_repair(self):
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen)
        blocked = {"id": "blocked", "output_text":
                   'LAB_DECISION: {"state":"blocked","step_id":"audit-step","evidence":"prerequisite missing"}'}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.return_value = blocked
            status, path = run(Config(), driver, "audit", "document", read_only=True)
            self.assertEqual(status, "blocked")
            self.assertEqual(client.return_value.request.call_count, 1)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["stop_reason"], "unable_to_continue")

    def test_failed_step_is_retried_three_times_with_current_screenshot(self):
        class Driver:
            def __init__(self):
                self.captures = 0
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                self.captures += 1
                return replace(self_screen, png=f"image-{self.captures}".encode())

        self_screen = self.screen
        driver = Driver()
        response = {"id": "response-1", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text",
                "text": "LAB_STEP_ID: signin-1\nLAB_RESULT: FAILED：密码错误"}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = [
                response, screenshot_call("screenshot-1"), response, screenshot_call("screenshot-2"),
                response, screenshot_call("screenshot-3"), response,
            ]
            status, path = run(Config(), driver, "继续", "实验文档")
            self.assertEqual(status, "failed")
            self.assertEqual(client.return_value.request.call_count, 7)
            self.assertEqual(driver.captures, 4)
            for attempt, call in enumerate(client.return_value.request.call_args_list[1::2], 1):
                content = call.args[0]["input"][0]["content"]
                self.assertIn(f"{attempt}/3", content[0]["text"])
                self.assertEqual([item["type"] for item in content], ["input_text"])
            for attempt, call in enumerate(client.return_value.request.call_args_list[2::2], 1):
                result = call.args[0]["input"][0]
                self.assertEqual(result["call_id"], f"call-screenshot-{attempt}")
                self.assertEqual(result["output"]["type"], "computer_screenshot")
                encoded = base64.b64encode(f"image-{attempt + 1}".encode()).decode()
                self.assertEqual(result["output"]["image_url"], f"data:image/png;base64,{encoded}")
            result = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("3 次", result["output"])
            self.assertIn("可能", result["output"])

    def test_failure_before_marker_retries_and_records_recovery_notes(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                pass

        self_screen = self.screen
        failure = {"id": "failure", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text",
                "text": "LAB_STEP_ID: signin-1\n页面拒绝设备授权，原因尚不确定。\nLAB_RESULT: FAILED"}]}]}
        recovery = {"id": "recovery", "status": "in_progress", "output": [
            {"type": "message", "content": [{"type": "output_text",
                "text": "LAB_RECOVERY_NOTE: 设备授权被拒绝，可能已过期；尝试重新发起登录。"}]},
            {"type": "computer_call", "call_id": "retry-action", "actions": [{"type": "click", "x": 2, "y": 2}]}]}
        passed = {"id": "passed", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text",
                "text": "LAB_RECOVERY_NOTE: 已看到登录成功页面。\nLAB_RESULT: PASSED：实验完成"}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.time.sleep"):
            client.return_value.request.side_effect = [failure, screenshot_call("refresh"), recovery, passed]
            status, path = run(Config(), Driver(), "继续", "实验文档")
            self.assertEqual(status, "passed")
            retry_prompt = client.return_value.request.call_args_list[1].args[0]["input"][0]["content"][0]["text"]
            self.assertIn("1/3", retry_prompt)
            self.assertIn("LAB_RECOVERY_NOTE", retry_prompt)
            events = json.loads(path.read_text(encoding="utf-8"))["steps"]
            notes = [event for event in events if event.get("event") == "recovery_note"]
            self.assertEqual([note["attempt"] for note in notes], [1, 1])
            self.assertTrue(all(note["step_id"] == "signin-1" for note in notes))
            self.assertIn("可能已过期", notes[0]["note"])
            self.assertIn("登录成功", notes[1]["note"])

    def test_recovery_plan_executes_and_is_recorded_while_running(self):
        self_screen = self.screen
        state = {"journal": None, "actions": []}

        def events():
            return [json.loads(line) for line in state["journal"].read_text(encoding="utf-8").splitlines()]

        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                self_test.assertEqual(events()[-1]["event"], "action_started")
                state["actions"].append(action)

        self_test = self
        failure = {"id": "failure", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text",
                "text": "LAB_STEP_ID: signin-1\n授权被拒绝。\nLAB_RESULT: FAILED"}]}]}
        note = {"id": "plan", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text",
                "text": "LAB_RECOVERY_NOTE: 尝试重新发起授权并验证结果。"}]}]}
        action = {"id": "action", "status": "in_progress", "output": [
            {"type": "computer_call", "call_id": "repair", "actions": [
                {"type": "type", "text": "secret-test-only"}]}]}
        passed = {"id": "passed", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：已确认完成"}]}]}

        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.time.sleep"):
            responses = iter([failure, screenshot_call("refresh"), note, action, passed])
            def request(payload, timeout=None):
                if state["journal"] is None:
                    run_dir = next((Path(temp) / "runs").iterdir())
                    state["journal"] = run_dir / "events.jsonl"
                    self.assertTrue(state["journal"].exists())
                    self.assertTrue((run_dir / "screenshots" / "screen-000.png").exists())
                if payload.get("previous_response_id") == "plan":
                    self.assertEqual(events()[-3]["event"], "recovery_note")
                    self.assertIn("执行", payload["input"][0]["content"][0]["text"])
                if payload.get("previous_response_id") == "action":
                    self.assertEqual(events()[-3]["event"], "action_executed")
                    self.assertEqual(events()[-2]["event"], "screenshot_captured")
                    self.assertEqual(events()[-1]["event"], "model_request_started")
                    self.assertTrue((state["journal"].parent / "screenshots" / "screen-002.png").exists())
                return next(responses)
            client.return_value.request.side_effect = request
            status, path = run(Config(), Driver(), "继续", "实验文档", save_screenshots=True)
            self.assertEqual(status, "passed")
            self.assertEqual(len(state["actions"]), 1)
            self.assertEqual(state["journal"].parent, path.parent)
            self.assertNotIn("secret-test-only", state["journal"].read_text(encoding="utf-8"))
            screenshot_names = json.loads(path.read_text(encoding="utf-8"))["screenshots"]
            self.assertEqual(len(screenshot_names), 3)
            self.assertFalse(list(path.parent.glob("*.png")))
            for name in screenshot_names:
                self.assertTrue(name.startswith("screenshots/"))
                self.assertTrue((path.parent / name).is_file())
            action_events = [event for event in events() if event.get("event") == "action_executed"]
            self.assertEqual(action_events[0]["recovery_attempt"], 1)

    def test_recovery_can_start_before_model_declares_failure(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                executed.append(action)

        self_screen = self.screen
        executed = []
        note = {"id": "plan", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text",
                "text": "LAB_RECOVERY_NOTE: 授权被拒绝，尝试重新发起授权。"}]}]}
        action = {"id": "action", "status": "in_progress", "output": [
            {"type": "computer_call", "call_id": "repair", "actions": [{"type": "click", "x": 2, "y": 2}]}]}
        passed = {"id": "passed", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：已确认完成"}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.time.sleep"):
            client.return_value.request.side_effect = [note, action, passed]
            status, path = run(Config(), Driver(), "继续", "实验文档")
            self.assertEqual(status, "passed")
            self.assertEqual(len(executed), 1)
            self.assertIn("文档偏差", client.return_value.request.call_args_list[0].args[0]["instructions"])
            events = json.loads(path.read_text(encoding="utf-8"))["steps"]
            self.assertTrue(any(event.get("event") == "recovery_note" for event in events))

    def test_recovery_note_before_requested_screenshot_can_continue(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                executed.append(action)

        self_screen = self.screen
        executed = []
        failure = {"id": "failure", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "授权失败。\nLAB_RESULT: FAILED"}]}]}
        note = {"id": "plan", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "LAB_RECOVERY_NOTE: 先检查画面。"}]}]}
        action = {"id": "action", "status": "in_progress", "output": [
            {"type": "computer_call", "call_id": "repair", "actions": [{"type": "click", "x": 2, "y": 2}]}]}
        passed = {"id": "passed", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：已确认完成"}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.time.sleep"):
            client.return_value.request.side_effect = [failure, note, screenshot_call("refresh"), action, passed]
            status, _ = run(Config(), Driver(), "继续", "实验文档")
            self.assertEqual(status, "passed")
            self.assertEqual(len(executed), 1)
            prompt = client.return_value.request.call_args_list[2].args[0]
            self.assertEqual(prompt["previous_response_id"], "plan")
            self.assertIn("screenshot", prompt["input"][0]["content"][0]["text"])

    def test_failed_driver_action_leaves_started_but_not_executed_event(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                raise RuntimeError("输入失败")

        self_screen = self.screen
        action = {"id": "action", "status": "in_progress", "output": [
            {"type": "computer_call", "call_id": "repair", "actions": [{"type": "click", "x": 2, "y": 2}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.return_value = action
            status, path = run(Config(), Driver(), "继续", "实验文档")
            self.assertEqual(status, "failed")
            events = [json.loads(line) for line in (path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(event.get("event") == "action_started" for event in events))
            self.assertFalse(any(event.get("event") == "action_executed" for event in events))
            self.assertEqual(events[-1]["status"], "failed")

    def test_interruption_preserves_live_events_and_cancelled_report(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                raise KeyboardInterrupt()

        self_screen = self.screen
        action = {"id": "action", "status": "in_progress", "output": [
            {"type": "computer_call", "call_id": "repair", "actions": [{"type": "click", "x": 2, "y": 2}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.return_value = action
            with self.assertRaises(KeyboardInterrupt):
                run(Config(), Driver(), "继续", "实验文档")
            run_dir = next((Path(temp) / "runs").iterdir())
            events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(event.get("event") == "action_started" for event in events))
            self.assertFalse(any(event.get("event") == "action_executed" for event in events))
            self.assertEqual(events[-1]["status"], "cancelled")
            self.assertEqual(json.loads((run_dir / "report.json").read_text(encoding="utf-8"))["status"], "cancelled")

    def test_repeated_text_only_refresh_stops_with_clear_protocol_error(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen

        self_screen = self.screen
        progress = {"id": "progress", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "正在检查"}]}]}
        responses = [progress, screenshot_call("one"), progress, screenshot_call("two"),
                     progress, screenshot_call("three"), progress]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = responses
            status, path = run(Config(), Driver(), "继续", "实验文档")
            self.assertEqual(status, "blocked")
            self.assertEqual(client.return_value.request.call_count, 7)
            result = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("连续", result["output"])
            self.assertIn("没有可执行动作", result["output"])

    def test_distinct_verified_steps_without_actions_are_progress_after_finding(self):
        for decision in ({"state": "step_passed", "step_id": "step"},
                         {"state": "step_passed", "evidence": "visible"}):
            with self.subTest(decision=decision), self.assertRaises(ValueError):
                parse_decision("LAB_DECISION: " + json.dumps(decision))
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen)
        responses = [{"id": "finding", "output_text": "LAB_DECISION: " + json.dumps({
            "state": "document_mismatch", "step_id": "login-layout", "evidence": "new sign in label",
            "document_issue": {"category": "stale_instruction", "expected": "old label",
                               "observed": "new label", "suggested_correction": "update label"}})}]
        for index in range(4):
            responses.append({"id": f"verified-{index}", "output_text": "LAB_DECISION: " + json.dumps({
                "state": "step_passed", "step_id": f"verify-{index}", "evidence": "result visible"})})
        responses.append({"id": "done", "output_text":
                          'LAB_DECISION: {"state":"completed","step_id":"verify-3","evidence":"all steps verified"}\n'
                          'LAB_RESULT: PASSED'})
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = responses
            status, path = run(Config(), driver, "task", "document")
            self.assertEqual(status, "passed")
            self.assertEqual(client.return_value.request.call_count, 6)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["document_audit"]["status"], "issues_found")
            self.assertEqual(len([e for e in data["steps"] if e.get("event") == "recovery_plan_waiting"]), 1)
            self.assertEqual(data["action_count"], 0)

    def test_repeated_verified_step_does_not_reset_no_progress_limit(self):
        driver = SimpleNamespace(select=lambda title: self.window, focus=lambda window: None,
                                 capture=lambda window: self.screen)
        response = {"id": "same", "output_text":
                    'LAB_DECISION: {"state":"step_passed","step_id":"same-step","evidence":"same result visible"}'}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.return_value = response
            status, path = run(Config(), driver, "task", "document")
            self.assertEqual(status, "blocked")
            self.assertEqual(client.return_value.request.call_count, 5)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len([e for e in data["steps"] if e.get("event") == "step_verified"]), 1)

    def test_executed_action_resets_no_progress_counter(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                pass

        self_screen = self.screen
        progress = {"id": "progress", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "正在检查"}]}]}
        wait = {"id": "wait", "status": "in_progress", "output": [
            {"type": "computer_call", "call_id": "wait-call", "actions": [{"type": "wait", "duration": 15}]}]}
        passed = {"id": "passed", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：实验完成"}]}]}
        responses = [progress, screenshot_call("one"), progress, screenshot_call("two"),
                     progress, screenshot_call("three"), wait, progress, screenshot_call("four"), passed]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = responses
            status, path = run(Config(), Driver(), "继续", "实验文档")
            self.assertEqual(status, "passed")
            events = json.loads(path.read_text(encoding="utf-8"))["steps"]
            self.assertEqual([event["attempt"] for event in events if event.get("event") == "no_action_refresh"],
                             [1, 2, 3, 1])

    def test_retry_budget_is_independent_for_distinct_steps(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen

        self_screen = self.screen
        def result(step_id):
            return {"id": f"response-{step_id}", "status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text",
                    "text": f"LAB_STEP_ID: {step_id}\nLAB_RESULT: FAILED：步骤失败"}]}]}

        passed = {"id": "response-final", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：实验完成"}]}]}
        responses = [result("step-1"), screenshot_call("s1"), result("step-1"), screenshot_call("s2"),
                     result("step-1"), screenshot_call("s3"), result("step-2"), screenshot_call("s4"),
                     result("step-2"), screenshot_call("s5"), passed]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = responses
            status, _ = run(Config(), Driver(), "继续", "实验文档")
            self.assertEqual(status, "passed")
            self.assertEqual(client.return_value.request.call_count, 11)
            second_step = client.return_value.request.call_args_list[7].args[0]["input"][0]["content"][0]["text"]
            self.assertIn("1/3", second_step)

    def test_intermediate_action_does_not_reset_retry_budget(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                pass

        self_screen = self.screen
        failure = {"id": "failure", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text",
                "text": "LAB_STEP_ID: signin-1\nLAB_RESULT: FAILED：密码错误"}]}]}
        action = {"id": "action", "status": "in_progress", "output": [
            {"type": "computer_call", "call_id": "call-1", "actions": [{"type": "wait", "duration": 15}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = [
                failure, screenshot_call("s1"), action, failure, screenshot_call("s2"),
                action, failure, screenshot_call("s3"), action, failure,
            ]
            status, _ = run(Config(), Driver(), "继续", "实验文档")
            self.assertEqual(status, "failed")
            self.assertEqual(client.return_value.request.call_count, 10)

    def test_screenshot_refresh_does_not_execute_unexpected_actions(self):
        class Driver:
            def __init__(self):
                self.actions = []
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen
            def action(self, window, action, screen):
                self.actions.append(action)

        self_screen = self.screen
        driver = Driver()
        responses = [
            {"id": "progress", "status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "正在检查"}]}]},
            {"id": "unexpected", "status": "in_progress", "output": [
                {"type": "computer_call", "call_id": "call-1", "actions": [{"type": "click", "x": 2, "y": 2}]}]},
            {"id": "done", "status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "LAB_RESULT: PASSED：实验完成"}]}]},
        ]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.side_effect = responses
            status, _ = run(Config(), driver, "继续", "实验文档")
            self.assertEqual(status, "passed")
            self.assertEqual(driver.actions, [])
            followup = client.return_value.request.call_args.args[0]["input"]
            self.assertEqual(followup[0]["output"]["type"], "computer_screenshot")
            self.assertIn("未执行", followup[1]["content"][0]["text"])

    def test_screenshot_refresh_requires_a_computer_call(self):
        class Driver:
            def select(self, title):
                return self_screen.window
            def focus(self, window):
                pass
            def capture(self, window):
                return self_screen

        self_screen = self.screen
        response = {"id": "response", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "正在检查"}]}]}
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            client.return_value.request.return_value = response
            status, path = run(Config(), Driver(), "继续", "实验文档")
            self.assertEqual(status, "blocked")
            self.assertEqual(client.return_value.request.call_count, 2)
            self.assertIn("未调用截图工具", json.loads(path.read_text(encoding="utf-8"))["output"])


if __name__ == "__main__":
    unittest.main()
