import base64
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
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
        driver.user = SimpleNamespace(GetForegroundWindow=lambda: 99)
        with patch("lab_runner.windows.time.sleep") as sleep:
            for action, expected in (({"type": "wait"}, 1), ({"type": "wait", "duration": 15}, 15),
                                     ({"type": "wait", "duration": 20}, 20), ({"type": "wait", "duration": 30}, 20)):
                with self.subTest(action=action):
                    driver.action(self.window, action, self.screen)
                    sleep.assert_called_with(expected)

    def test_foreign_foreground_blocks_input_and_desktop_capture(self):
        from lab_runner.windows import FocusLost

        driver = WindowsDriver.__new__(WindowsDriver)
        driver.user = SimpleNamespace(GetForegroundWindow=lambda: 99)
        with self.assertRaises(FocusLost) as click:
            driver.action(self.window, {"type": "click", "x": 1, "y": 1}, self.screen)
        self.assertEqual(click.exception.foreground_hwnd, 99)
        with self.assertRaises(FocusLost):
            driver.capture(self.window)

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

    def test_all_six_skills_loaded(self):
        text = load()
        for name in ("lab-doc-reader", "visual-navigator", "vm-operator", "checkpoint-verifier", "safe-execution", "recovery-reporter"):
            self.assertIn(name, text)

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
            def request(payload):
                if state["journal"] is None:
                    run_dir = next((Path(temp) / "runs").iterdir())
                    state["journal"] = run_dir / "events.jsonl"
                    self.assertTrue(state["journal"].exists())
                    self.assertTrue((run_dir / "screen-000.png").exists())
                if payload.get("previous_response_id") == "plan":
                    self.assertEqual(events()[-2]["event"], "recovery_note")
                    self.assertIn("执行", payload["input"][0]["content"][0]["text"])
                if payload.get("previous_response_id") == "action":
                    self.assertEqual(events()[-1]["event"], "action_executed")
                    self.assertTrue((state["journal"].parent / "screen-002.png").exists())
                return next(responses)
            client.return_value.request.side_effect = request
            status, path = run(Config(), Driver(), "继续", "实验文档", save_screenshots=True)
            self.assertEqual(status, "passed")
            self.assertEqual(len(state["actions"]), 1)
            self.assertEqual(state["journal"].parent, path.parent)
            self.assertNotIn("secret-test-only", state["journal"].read_text(encoding="utf-8"))
            self.assertEqual(len(json.loads(path.read_text(encoding="utf-8"))["screenshots"]), 3)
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
            self.assertIn("不要等到宣布失败", client.return_value.request.call_args_list[0].args[0]["instructions"])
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
            {"type": "computer_call", "call_id": "wait-call", "actions": [{"type": "wait"}]}]}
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


    def test_profile_url_launches_and_maximizes_verified_client(self):
        driver = SimpleNamespace(maximize=lambda window: order.append(("max", window)),
                                 focus=lambda window: order.append(("focus", window)),
                                 capture=lambda window: self.screen)
        order = []
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.FoundryClient") as client, \
             patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.edge.EdgeSession") as edge, patch("lab_runner.runner.launch") as launch, \
             patch("lab_runner.runner.client_window", return_value=self.window):
            client.return_value.request.return_value = {"output_text": "LAB_RESULT: PASSED: done"}
            url = "https://labondemand.com/LabProfile/228892"
            status, _ = run(Config(), driver, "继续", "文档", url=url)
            self.assertEqual(status, "passed")
            self.assertEqual(launch.call_args.args[1], url)
            self.assertEqual(order, [("max", self.window), ("focus", self.window)])
            edge.return_value.close.assert_called_once()

    def test_readable_report_keeps_local_times_and_hides_raw_action_details(self):
        from lab_runner.runner import report

        stamp = "2026-12-25T23:59:12.123456+00:00"
        local = datetime.fromisoformat(stamp).astimezone().isoformat(sep=" ", timespec="seconds")
        steps = [{"event": "action_started", "step": 1, "timestamp": stamp,
                  "action": {"type": "type", "text": "private-value"}},
                 *[{"event": "action_executed", "step": 1, "timestamp": stamp,
                    "action": {"type": "wait"}} for _ in range(2)],
                 {"event": "retry", "step": 2, "timestamp": stamp, "attempt": 1},
                 {"event": "recovery_note", "step": 2, "timestamp": stamp, "note": "仍缺少 <目标>"},
                 {"event": "run_finished", "status": "blocked", "timestamp": stamp}]
        with tempfile.TemporaryDirectory() as temp:
            run_dir = Path(temp) / "20261225T235912123456Z"
            run_dir.mkdir()
            journal = run_dir / "events.jsonl"
            journal.write_text("原始事件内容", encoding="utf-8")
            path = report("blocked", "测试实验", steps, run_dir=run_dir)
            log_text = (run_dir / "run.log").read_text(encoding="utf-8")
            html = path.with_suffix(".html").read_text(encoding="utf-8")
            self.assertIn(f"开始时间（本地）：{local}", log_text)
            self.assertIn(f"结束时间（本地）：{local}", log_text)
            self.assertIn("已执行动作：2 次（等待 2 次）", log_text)
            self.assertIn(f"{local}  |  轮次 2  |  重试；第 1 次", log_text)
            self.assertNotIn("已执行动作；等待", log_text)
            self.assertNotIn("private-value", log_text)
            self.assertIn("仍缺少 &lt;目标&gt;", html)
            self.assertNotIn("已执行动作 / 等待", html.split("完整操作时间线")[0])
            self.assertIn("已执行动作 / 等待", html)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["steps"], steps)
            self.assertEqual(journal.read_text(encoding="utf-8"), "原始事件内容")

    def test_foundry_usage_is_recorded_per_request_and_summarized_on_failure(self):
        from lab_runner.foundry import FoundryError

        driver = SimpleNamespace(select=lambda _: self.window, focus=lambda _: None,
                                 capture=lambda _: self.screen, action=lambda *_: None)
        measured = {**screenshot_call("measured"), "usage": {
            "input_tokens": 1600, "output_tokens": 400, "total_tokens": 2000,
            "input_tokens_details": {"cached_tokens": 800, "ignored": "private-value"},
            "output_tokens_details": {"reasoning_tokens": 100}}}
        zero = {**screenshot_call("zero"), "usage": {"input_tokens": 0, "output_tokens": 0}}
        missing = screenshot_call("missing")
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.FoundryClient") as client, patch("lab_runner.runner.log") as live:
            client.return_value.request.side_effect = [zero, measured, missing, FoundryError("连接中断")]
            status, path = run(Config(), driver, "private-request", "实验文档")
            self.assertEqual(status, "failed")
            messages = [call.args[0] for call in live.call_args_list]
            self.assertIn("轮次 1：Foundry 返回 1 个工具调用；Token 输入 0 / 输出 0 / 合计 0（已记录累计 0）", messages)
            self.assertIn("轮次 2：Foundry 返回 1 个工具调用；Token 输入 1,600 / 输出 400 / 合计 2,000（已记录累计 2,000）；缓存输入 800", messages)
            self.assertIn("轮次 3：Foundry 返回 1 个工具调用；Token 用量未知（响应未提供用量）", messages)
            self.assertIn("轮次 4：Foundry 未取得响应；Token 用量未知", messages)
            data = json.loads(path.read_text(encoding="utf-8"))
            log = (path.parent / data["log"]).read_text(encoding="utf-8")
            html = path.with_suffix(".html").read_text(encoding="utf-8")
            journal = (path.parent / "events.jsonl").read_text(encoding="utf-8")
            requests = [json.loads(line) for line in journal.splitlines() if '"event": "foundry_request"' in line]
            self.assertEqual([event["phase"] for event in requests], ["new_session"] + ["continuation"] * 3)
            self.assertEqual([event["outcome"] for event in requests], ["response"] * 3 + ["no_response"])
            self.assertIsNone(requests[2]["usage"])
            self.assertEqual(data["token_usage"], {"requests": 4, "measured": 2, "no_response": 1,
                "input_tokens": 1600, "output_tokens": 400, "total_tokens": 2000,
                "cached_tokens": 800, "cached_tokens_responses": 1,
                "reasoning_tokens": 100, "reasoning_tokens_responses": 1,
                "peak_input_tokens": 1600, "peak_input_step": 2})
            self.assertIn("响应未提供用量 1 次，未取得响应 1 次", log)
            self.assertIn("输入 1,600，输出 400，总计 2,000；输入占 80.0%", html)
            self.assertIn("续接；输入 1,600 / 输出 400 Token", html)
            self.assertNotIn("private-", journal)

    def test_report_uses_real_post_action_screenshot(self):
        driver = SimpleNamespace(select=lambda _: self.window, focus=lambda _: None,
                                 capture=lambda _: next(frames), action=lambda *_: None)
        after = replace(self.screen, png=png(4, 4, 12, bytes([255]) * 48))
        frames = iter([self.screen, after])
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.runner.FoundryClient") as client:
            client.return_value.request.side_effect = [screenshot_call("shot"),
                                                       {"output_text": "LAB_RESULT: PASSED: done"}]
            status, path = run(Config(), driver, "继续", "文档", save_screenshots=True)
            self.assertEqual(status, "passed")
            data = json.loads(path.read_text(encoding="utf-8"))
            executed = next(step for step in data["steps"] if step.get("event") == "action_executed")
            image = executed["screenshot"]
            self.assertEqual((path.parent / image).read_bytes(), after.png)
            html = (path.parent / data["html_report"]).read_text(encoding="utf-8")
            self.assertIn(f'<img src="{image}"', html)

    def test_lab_window_recovery_discards_stale_clicks(self):
        from lab_runner.windows import FocusLost

        replacement = Window(2, "Lab client", "msedge.exe")
        sent = []

        def action(window, value, screen):
            sent.append((window.hwnd, value["x"]))
            if len(sent) == 2:
                raise FocusLost("focus lost", foreground_hwnd=99)

        interrupted = False

        def capture(window):
            nonlocal interrupted
            if len(sent) == 3 and window == replacement and not interrupted:
                interrupted = True
                raise FocusLost("focus lost", foreground_hwnd=98)
            return self.screen

        def describe(hwnd):
            return {"process": "msedge.exe", "pid": 12, "class": "BrowserWindow", "owner_hwnd": 1 if hwnd == 99 else 0}

        driver = SimpleNamespace(maximize=lambda _: None, focus=lambda _: None, capture=capture, action=action,
                                 describe_window=describe)
        calls = [{"type": "computer_call", "call_id": key, "actions": [
            {"type": "click", "x": x, "y": 1} for x in coordinates]}
            for key, coordinates in (("first", (0, 1, 2)), ("second", (3,)))]
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.edge.EdgeSession"), patch("lab_runner.runner.launch", return_value="https://labclient.labondemand.com/LabClient/id"), \
             patch("lab_runner.runner.client_window", return_value=self.window), \
             patch("lab_runner.runner.recover_client_window", return_value=replacement) as recover, \
             patch("lab_runner.runner.FoundryClient") as client, patch("lab_runner.runner.time.sleep"):
            client.return_value.request.side_effect = [
                {"id": "actions", "output": calls},
                {"id": "next-actions", "output": [{**calls[0], "actions": calls[0]["actions"][1:]}, calls[1]]},
                {"output_text": "LAB_RESULT: PASSED: done"}]
            status, path = run(Config(), driver, "继续", "文档", url="https://labondemand.com/LabProfile/228892",
                               save_screenshots=True)
            self.assertEqual(status, "passed")
            self.assertEqual(sent, [(self.window.hwnd, 0), (self.window.hwnd, 1), (replacement.hwnd, 1)])
            self.assertEqual(recover.call_count, 2)
            steps = json.loads(path.read_text(encoding="utf-8"))["steps"]
            lost = [e for e in steps if e["event"] == "focus_lost"]
            restored = [e for e in steps if e["event"] == "lab_window_recovered"]
            self.assertEqual([e["focus_id"] for e in lost], [1, 2])
            self.assertEqual([e["focus_id"] for e in restored], [1, 2])
            self.assertEqual(lost[0]["foreground_window"]["owner_hwnd"], 1)
            self.assertEqual(lost[0]["target_url"], "https://labclient.labondemand.com/LabClient/[redacted]")
            self.assertEqual(lost[0]["screenshot"], "screen-001.png")
            self.assertEqual(restored[0]["screenshot"], "screen-002.png")
            for event in lost + restored:
                self.assertTrue((path.parent / event["screenshot"]).is_file())
            html = path.with_suffix(".html").read_text(encoding="utf-8")
            self.assertIn('href="screen-001.png"', html)
            self.assertIn("前台窗口 msedge.exe / PID 12", html)
            self.assertEqual([(s["target_hwnd"], s["foreground_hwnd"], s["action"])
                              for s in steps if s["event"] == "focus_lost"], [(1, 99, "click"), (2, 98, "screenshot")])
            self.assertEqual([(s["step"], s["action"]["x"]) for s in steps if s["event"] == "action_executed"],
                             [(1, 0), (2, 1)])
            for request in client.return_value.request.call_args_list[1:]:
                followup = request.args[0]["input"]
                self.assertEqual([r["call_id"] for r in followup if r.get("type") == "computer_call_output"],
                                 ["first", "second"])
            self.assertIn("不要重放已执行动作", client.return_value.request.call_args.args[0]["input"][1]["content"][0]["text"])

    def test_focus_recovery_requires_original_tab_and_session_url(self):
        from lab_runner.launch import LaunchBlocked, recover_client_window

        expected = "https://labclient.labondemand.com/LabClient/id?session=original"
        other = expected.replace("original", "other")
        edge = SimpleNamespace(tab_id="original", tabs=lambda: tabs,
                               evaluate=lambda _: {"url": page_url, "ready": True, "title": "", "first": ""})
        for tab_id, tab_url, page_url in (("replacement", expected, expected), ("original", other, other),
                                          ("original", expected, other), ("original", expected, expected)):
            with self.subTest(tab=tab_id, listed=tab_url, live=page_url), patch(
                "lab_runner.launch.client_window", return_value=self.window
            ) as locate:
                tabs = [{"id": tab_id, "url": tab_url}]
                if tab_id == "original" and tab_url == page_url == expected:
                    self.assertEqual(recover_client_window(edge, object(), expected, "original"), self.window)
                else:
                    with self.assertRaises(LaunchBlocked):
                        recover_client_window(edge, object(), expected, "original")
                    locate.assert_not_called()

    def test_invalid_profile_url_still_finalizes_run_report(self):
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name):
            status, path = run(Config(), object(), "继续", "文档", url="https://[invalid")
            self.assertEqual(status, "failed")
            entries = [json.loads(line) for line in (path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([e["event"] for e in entries], ["run_started", "run_finished"])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "failed")

    def test_repeated_focus_loss_stops_at_recovery_limit(self):
        from lab_runner.windows import FocusLost

        def action(*_):
            raise FocusLost("focus lost", foreground_hwnd=99)

        driver = SimpleNamespace(maximize=lambda _: None, focus=lambda _: None, capture=lambda _: self.screen,
                                 action=action, describe_window=lambda _: {"pid": 42})
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.edge.EdgeSession"), patch("lab_runner.runner.launch", return_value="https://labclient.labondemand.com/LabClient/id"), \
             patch("lab_runner.runner.client_window", return_value=self.window), \
             patch("lab_runner.runner.recover_client_window", return_value=self.window) as recover, \
             patch("lab_runner.runner.FoundryClient") as client:
            client.return_value.request.side_effect = [screenshot_call(str(i)) for i in range(4)]
            status, path = run(Config(), driver, "继续", "文档", url="https://labondemand.com/LabProfile/228892")
            self.assertEqual(status, "failed")
            self.assertEqual(recover.call_count, 3)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("已达到自动恢复上限", data["output"])
            last = [e for e in data["steps"] if e["event"] == "focus_lost"][-1]
            self.assertEqual(last["foreground_window"], {"pid": 42})
            self.assertNotIn("screenshot", last)
            self.assertFalse(list(path.parent.glob("*.png")))

    def test_profile_launch_takes_priority_over_open_microsoft_tab(self):
        from lab_runner.launch import launch

        profile = "https://labondemand.com/LabProfile/228892"
        tabs = [{"id": "auth", "url": "https://login.microsoftonline.com/common"},
                {"id": "profile", "url": profile}]
        button = {"label": "Launch", "x": 4, "y": 4}
        edge = SimpleNamespace(tab_id="profile", tabs=lambda: tabs, command=lambda *a, **kw: None,
                               evaluate=lambda _: {"url": profile, "controls": [button], "title": "", "first": ""})
        events = []
        with patch("lab_runner.launch.click") as click, patch("lab_runner.launch.wait_client"):
            launch(edge, profile, lambda _: None, events.append)
        click.assert_called_once_with(edge, button)
        self.assertIn({"step": 0, "event": "startup_observation", "page_type": "lab_profile",
                       "launch_found": True, "hostnames": ["labondemand.com", "login.microsoftonline.com"],
                       "browser_error_page": False}, events)

    def test_startup_timeout_report_records_diagnostics_and_log(self):
        from lab_runner.launch import launch

        url = "https://labondemand.com/LabProfile/228892"
        with tempfile.TemporaryDirectory() as temp, patch("lab_runner.runner.Path", side_effect=lambda name: Path(temp) / name), \
             patch("lab_runner.edge.EdgeSession") as factory, patch("lab_runner.runner.launch", wraps=launch), \
             patch("lab_runner.launch.time") as clock:
            clock.monotonic.side_effect = [0, 0, 100]
            edge = factory.return_value
            edge.tab_id = "profile"
            edge.tabs.return_value = [{"id": "profile", "url": "https://private@example.test/path?token=private"},
                                      {"id": "error", "url": "chrome-error://chromewebdata/"}]
            edge.evaluate.return_value = {"url": url, "controls": [], "title": "", "first": ""}
            status, path = run(Config(), object(), "继续", "文档", url=url)
            self.assertEqual(status, "blocked")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["startup"], {"page_type": "other_page", "launch_found": False,
                                               "hostnames": ["example.test"], "browser_error_page": True})
            log_text = (path.parent / data["log"]).read_text(encoding="utf-8")
            self.assertIn("检查启动页面；其他页面；未发现 Launch；检测到浏览器错误页", log_text)
            self.assertIn("结果：受阻", log_text)
            self.assertEqual(data["issues"], [{"kind": "blocked", "count": 1, "last_step": 0}])
            self.assertNotIn("private", log_text)
            self.assertNotIn("/path", log_text)

    def test_picker_waits_for_same_account_and_uses_latest_hit_coordinates(self):
        from lab_runner.launch import LaunchBlocked, launch

        profile = "https://labondemand.com/LabProfile/228892"
        auth = "https://login.microsoftonline.com/common"
        original = {"account": "first@microsoft.com", "x": 2, "y": 2, "hit": True}
        moved = dict(original, y=8, label="Updated")
        other = {"account": "other@microsoft.com", "x": 3, "y": 3}

        def state(*controls, challenge=False):
            return {"url": auth, "controls": controls, "challenge": challenge}

        for final_challenge in (False, True):
            with self.subTest(final_challenge=final_challenge), patch("lab_runner.launch.click") as click, \
                 patch("lab_runner.launch.time.sleep"):
                states = iter([state(original), state(original, moved), state(original), state(dict(moved, hit=False)),
                               state(other), state(original), None,
                               state(other, original), state(other, moved, challenge=final_challenge),
                               state(challenge=True)])
                edge = SimpleNamespace(tab_id="auth", tabs=lambda: [{"id": "auth", "url": auth}],
                                       command=lambda *a, **kw: None, evaluate=lambda _: next(states))
                events = []
                with self.assertRaisesRegex(LaunchBlocked, "交互验证"):
                    launch(edge, profile, lambda _: None, events.append)
                if final_challenge:
                    click.assert_not_called()
                else:
                    click.assert_called_once_with(edge, moved)
                self.assertTrue({"entra_picker_duplicate_account", "entra_picker_obstructed", "entra_picker_waiting_for_account",
                                 "entra_picker_unavailable"} <= {event["event"] for event in events})
                self.assertNotIn("@microsoft.com", str(events))

    def test_picker_skips_other_domains_and_advances_after_denial(self):
        from lab_runner.launch import launch

        profile = "https://labondemand.com/LabProfile/228892"
        auth = "https://login.microsoftonline.com/common/oauth2/authorize"
        button = {"label": "Launch", "x": 4, "y": 4}
        accounts = [{"account": f"a@{domain}", "x": 1, "y": i, "hit": True} for i, domain in
                    enumerate(("example.com", "microsoft.com", "other.com"))]
        accounts.append({"account": "b@microsoft.com", "x": 1, "y": 4, "hit": True})
        def page(url, controls=(), title=""):
            return {"url": url, "controls": controls, "challenge": False, "title": title, "first": ""}
        picker = page(auth, accounts)
        edge = SimpleNamespace(tab_id="tab", command=lambda *a, **kw: None)
        provider = {"label": "Entra ID", "x": 3, "y": 3}
        signin = page("https://learnondemandsystemsb2c.b2clogin.com/signin", [provider])
        states = iter([signin, picker, page(profile, title="Access Denied"), signin, picker, page(profile, [button])])
        def next_tabs():
            state = next(states)
            edge.evaluate = lambda _: state
            return [{"id": "tab", "url": state["url"]}]
        edge.tabs = next_tabs
        events = []
        with patch("lab_runner.launch.click") as click, patch("lab_runner.launch.wait_client"), \
             patch("lab_runner.launch.time.sleep"):
            launch(edge, profile, lambda _: None, events.append)
        self.assertEqual([c.args[1] for c in click.call_args_list],
                         [provider, accounts[1], provider, accounts[3], button])
        self.assertNotIn("@", str(events))


if __name__ == "__main__":
    unittest.main()
