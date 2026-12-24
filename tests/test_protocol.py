import base64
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
from lab_runner.documents import read
from lab_runner.foundry import FoundryClient, FoundryError, _credential, endpoint_options, request_payload, response_parts
from lab_runner.runner import actions_for, final_status, run, select_window, validate
from lab_runner.skills import load
from lab_runner.windows import Screen, Window, WindowsDriver, png


def screenshot_call(response_id):
    return {"id": response_id, "status": "in_progress", "output": [
        {"type": "computer_call", "call_id": f"call-{response_id}", "actions": [{"type": "screenshot"}]}]}


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.window = Window(1, "Lab Drift Demo", "msedge.exe")
        pixels = bytes(4 * 4 * 3)
        self.screen = Screen(4, 4, pixels, png(4, 4, 12, pixels), self.window)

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
        with self.assertRaises(FoundryError):
            FoundryClient(Config(gateway="https://example.test"))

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

    def test_wait_duration_is_capped_at_twenty_seconds(self):
        driver = WindowsDriver.__new__(WindowsDriver)
        driver.user = SimpleNamespace(GetForegroundWindow=lambda: self.window.hwnd)
        with patch("lab_runner.windows.time.sleep") as sleep:
            for action, expected in (({"type": "wait"}, 1), ({"type": "wait", "duration": 15}, 15),
                                     ({"type": "wait", "duration": 20}, 20), ({"type": "wait", "duration": 30}, 20)):
                with self.subTest(action=action):
                    driver.action(self.window, action, self.screen)
                    sleep.assert_called_with(expected)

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
        self.assertIsNone(final_status({}, "已完成"))
        self.assertIsNone(final_status({}, "LAB_RESULT: PASSED"))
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

    def test_all_six_skills_loaded(self):
        text = load()
        for name in ("lab-doc-reader", "visual-navigator", "vm-operator", "checkpoint-verifier", "safe-execution", "recovery-reporter"):
            self.assertIn(name, text)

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
            self.assertIn("实验没有轮次上限", followup["instructions"])
            self.assertEqual(followup["input"][0]["call_id"], "call-1")
            self.assertEqual(followup["input"][0]["output"]["type"], "computer_screenshot")
            self.assertTrue(path.exists())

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
            self.assertIn("实验没有轮次上限", followup["instructions"])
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

        def request(payload):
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
            {"type": "computer_call", "call_id": "call-1", "actions": [{"type": "wait"}]}]}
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
