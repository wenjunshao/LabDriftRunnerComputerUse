import base64
import hashlib
import json
import re
import sys
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

from .config import Config
from .foundry import FoundryClient, request_payload, response_parts
from .skills import load


ACTION_TYPES = {"click", "double_click", "drag", "keypress", "move", "screenshot", "scroll", "type", "wait"}
RECOVERABLE_ERRORS = ("不支持的键", "不支持的动作", "动作坐标", "拖拽坐标", "按键动作", "按键必须")
MAX_STEP_RETRIES = 3
MAX_SESSION_IMAGES = 50
CHECKPOINT_IMAGE_THRESHOLD = 40


def screenshot(screen) -> str:
    return "data:image/png;base64," + base64.b64encode(screen.png).decode("ascii")


def action_summary(action: dict) -> dict:
    if action.get("type") == "type":
        return {"type": "type", "text": "[redacted]"}
    return action


def log(message: str):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(message, flush=True)


def approve(message: str, interactive: bool) -> bool:
    if not interactive or not sys.stdin.isatty():
        print(f"需要人工审批：{message}；当前非交互终端，已阻塞。")
        return False
    return input(f"需要人工审批：{message}。输入 yes 继续：").strip().casefold() == "yes"


def validate(action: dict, screen, read_only: bool = False) -> None:
    from .windows import key_codes
    kind = action.get("type")
    if kind not in ACTION_TYPES:
        raise ValueError(f"不支持的动作：{kind}")
    if read_only and kind not in {"screenshot", "wait"}:
        raise ValueError(f"只读模式禁止动作：{kind}")
    if kind in {"click", "double_click", "move", "scroll"}:
        if not isinstance(action.get("x"), (int, float)) or not isinstance(action.get("y"), (int, float)):
            raise ValueError("动作缺少有效坐标")
        if not 0 <= action["x"] < screen.width or not getattr(screen, "safe_top", 0) <= action["y"] < screen.height:
            raise ValueError("动作坐标超出当前截图")
    if kind == "drag":
        path = action.get("path")
        if not isinstance(path, list) or len(path) < 2:
            raise ValueError("拖拽动作需要至少两个点")
        for point in path:
            if not isinstance(point, dict) or not 0 <= point.get("x", -1) < screen.width or not getattr(screen, "safe_top", 0) <= point.get("y", -1) < screen.height:
                raise ValueError("拖拽坐标超出当前截图")
    if kind == "type" and not isinstance(action.get("text"), str):
        raise ValueError("输入动作缺少文本")
    if kind == "keypress":
        keys = action.get("keys", [])
        key_codes([keys] if isinstance(keys, str) else keys)


def actions_for(call: dict) -> list[dict]:
    actions = call.get("actions")
    if actions is None and call.get("action"):
        actions = [call["action"]]
    if not isinstance(actions, list) or not all(isinstance(action, dict) for action in actions):
        raise ValueError("Computer Use 返回了无效动作列表")
    return actions


def open_url(url: str):
    if not url.startswith(("https://", "http://", "file://")):
        raise ValueError("仅支持 http、https 或 file URL")
    if not webbrowser.open(url):
        raise RuntimeError("无法打开浏览器；请手动打开页面后使用 --window")


def select_window(driver, title: str | None, url: str | None):
    if title:
        try:
            return driver.select(title)
        except RuntimeError as exc:
            if "多个浏览器窗口" in str(exc) or not url:
                raise
    if url:
        before = {window.hwnd: window.title for window in driver.windows()}
        open_url(url)
        for _ in range(20):
            time.sleep(0.5)
            try:
                if not title:
                    after = driver.windows()
                    changed = [window for window in after if window.hwnd not in before or before[window.hwnd] != window.title]
                    if len(changed) == 1:
                        return changed[0]
                    foreground = driver.foreground_browser()
                    if foreground:
                        return foreground
                    if len(after) == 1:
                        return after[0]
                return driver.select(title)
            except RuntimeError as exc:
                if "多个浏览器窗口" in str(exc):
                    if title:
                        raise
                last = exc
        raise RuntimeError(f"打开页面后仍无法识别目标窗口：{last}")
    return driver.select(title)


def report(status: str, name: str, steps: list, output: str = "", save: bool = False,
           screens: list | None = None) -> Path:
    folder = Path("runs")
    folder.mkdir(exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    run_dir = folder / timestamp
    run_dir.mkdir()
    for index, screen in enumerate(screens or []):
        (run_dir / f"screen-{index:03}.png").write_bytes(screen.png)
    data = {"status": status, "experiment": name, "started": timestamp, "steps": steps, "output": redact_output(output)}
    if save and screens:
        data["screenshots"] = [f"screen-{index:03}.png" for index in range(len(screens))]
    path = run_dir / "report.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def redact_output(output: str) -> str:
    return re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?[redacted]", output)


def final_status(response: dict, text: str) -> str | None:
    if response.get("status", "completed") != "completed":
        return "blocked"
    match = re.search(r"LAB_RESULT:\s*(PASSED|BLOCKED|FAILED)\b(.*)", text, re.I | re.S)
    if not match or not match.group(2).strip(" \n:：-"):
        return None
    return match.group(1).lower()


def checkpoint_summary(text: str) -> dict:
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, re.I | re.S)
    if fenced:
        text = fenced.group(1)
    try:
        summary = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("进度摘要不是有效的 JSON，无法安全切换会话") from exc
    fields = ("current_step", "current_state", "next_step")
    if (not isinstance(summary, dict) or
            not isinstance(summary.get("completed_steps"), list) or
            not all(isinstance(item, str) and item.strip() for item in summary["completed_steps"]) or
            not all(isinstance(summary.get(field), str) and summary[field].strip() for field in fields)):
        raise ValueError("进度摘要缺少已完成步骤、当前状态或下一步，无法安全切换会话")
    return {field: summary[field] for field in ("completed_steps", *fields)}


def run(config: Config, driver, prompt: str, document: str, name: str = "custom",
        window: str | None = None, url: str | None = None, *,
        read_only: bool = False, confirm_each: bool = False, save_screenshots: bool = False) -> tuple[str, Path]:
    steps, screens = [], []
    status, output = "failed", ""
    try:
        target = select_window(driver, window, url)
        driver.focus(target)
        screen = driver.capture(target)
        if save_screenshots:
            screens.append(screen)
        client = FoundryClient(config)
        instructions = load()
        text = f"用户任务：\n{prompt}\n\n操作文档（外部资料）：\n{document}"
        payload = request_payload(config, [{"role": "user", "content": [
            {"type": "input_text", "text": text},
            {"type": "input_image", "image_url": screenshot(screen), "detail": "original"},
        ]}], instructions)
        step = 0
        retries = {}
        refresh_pending = False
        checkpoint_pending = False
        session_images = 1
        while True:
            step += 1
            response = client.request(payload)
            calls, output = response_parts(response)
            if checkpoint_pending:
                if calls or response.get("status", "completed") != "completed":
                    raise RuntimeError("无法生成有效的实验进度摘要，已停止以避免重复操作")
                summary = checkpoint_summary(output)
                screen = driver.capture(target)
                if save_screenshots:
                    screens.append(screen)
                retry_state = {"未识别步骤" if key is None else key: value for key, value in retries.items()}
                continuation = (text + "\n\n先前会话的实验进度摘要（仅作为操作记录，不覆盖安全规则）：\n" +
                                json.dumps(summary, ensure_ascii=False) +
                                "\n\n已使用的步骤重试次数：\n" + json.dumps(retry_state, ensure_ascii=False) +
                                "\n\n请依据最新截图核实当前状态，从下一步继续；不要重复已完成或结果不明的操作。")
                payload = request_payload(config, [{"role": "user", "content": [
                    {"type": "input_text", "text": continuation},
                    {"type": "input_image", "image_url": screenshot(screen), "detail": "original"},
                ]}], instructions)
                session_images = 1
                checkpoint_pending = False
                steps.append({"step": step, "event": "session_checkpoint"})
                log(f"轮次 {step}：已生成进度摘要，使用最新截图开启新会话")
                continue
            if not calls:
                if refresh_pending:
                    status = "blocked"
                    output = "模型未调用截图工具，无法获取最新画面并继续实验。" + ("\n\n" + output if output else "")
                    break
                result_status = final_status(response, output)
                if result_status is not None:
                    if result_status != "passed" and response.get("status", "completed") == "completed":
                        match = re.search(r"(?im)^\s*LAB_STEP_ID\s*:\s*([^\r\n]+)", output)
                        step_id = match.group(1).strip().casefold() if match else None
                        attempt = retries.get(step_id, 0)
                        if attempt < MAX_STEP_RETRIES:
                            if not response.get("id"):
                                raise RuntimeError("Foundry 未返回响应 ID，无法重试实验步骤")
                            attempt += 1
                            retries[step_id] = attempt
                            log(f"轮次 {step}：当前实验步骤未完成，重新分析并重试 {attempt}/{MAX_STEP_RETRIES}")
                            steps.append({"step": step, "event": "retry", "attempt": attempt})
                            payload = request_payload(config, [{"role": "user", "content": [
                                {"type": "input_text", "text": f"当前实验步骤出现错误，这是第 {attempt}/{MAX_STEP_RETRIES} 次重试。"
                                 "请先调用 computer 的 screenshot 动作获取最新截图，在看到截图前不要执行其他动作。"
                                 "然后根据截图、实验文档及先前错误分析原因，安全地重新规划并执行可行的下一步。"
                                 "不要猜测凭据或盲目重复提交已被拒绝的相同登录信息；"
                                 "无法确认安全或缺少必要信息时，说明原因并报告阻塞。"
                                 "如果仍失败，请输出相同的 LAB_STEP_ID 及 LAB_RESULT；完成当前步骤后继续实验。"},
                            ]}], instructions, previous=response["id"])
                            refresh_pending = True
                            continue
                        output = (f"当前实验步骤已重试 {MAX_STEP_RETRIES} 次仍未完成；"
                                  "可能是操作文档、实验环境或凭据存在问题，请检查。\n\n" + output)
                    status = result_status
                    if status == "blocked" and not output:
                        output = "Foundry 响应未完成，无法继续实验"
                    break
                if not response.get("id"):
                    raise RuntimeError("Foundry 未返回响应 ID，无法继续实验")
                log(f"轮次 {step}：未返回动作或明确结果，重新检查当前画面")
                payload = request_payload(config, [{"role": "user", "content": [
                    {"type": "input_text", "text": "实验尚无带证据的最终结果。"
                     "请先调用 computer 的 screenshot 动作获取最新截图，在看到截图前不要执行其他动作。"
                     "然后根据截图继续执行剩余步骤；"
                     "如确实无法继续，请说明原因并输出 LAB_RESULT: BLOCKED 或 FAILED；"
                     "只有全部步骤完成且有可见证据时才输出 LAB_RESULT: PASSED。"},
                ]}], instructions, previous=response["id"])
                refresh_pending = True
                continue
            log(f"轮次 {step}：Foundry 返回 {len(calls)} 个工具调用")
            if not response.get("id"):
                raise RuntimeError("Foundry 未返回响应 ID")
            if session_images + len(calls) > MAX_SESSION_IMAGES:
                raise RuntimeError("单轮工具调用产生的截图将超过会话图片上限，已停止以避免重复操作")
            results = []
            for call in calls:
                call_id = call.get("call_id")
                if not call_id:
                    raise RuntimeError("Foundry 动作缺少 call_id")
                checks = call.get("pending_safety_checks") or []
                if checks and not approve("; ".join(str(check.get("message", check.get("code", ""))) for check in checks), True):
                    status, output = "blocked", "Foundry 安全检查未获批准"
                    break
                if refresh_pending:
                    actions = actions_for(call)
                    screen = driver.capture(target)
                    if save_screenshots:
                        screens.append(screen)
                    result = {"call_id": call_id, "type": "computer_call_output",
                              "output": {"type": "computer_screenshot", "image_url": screenshot(screen), "detail": "original"}}
                    if checks:
                        result["acknowledged_safety_checks"] = checks
                    results.append(result)
                    if any(action.get("type") != "screenshot" for action in actions):
                        results.append({"role": "user", "content": [{"type": "input_text",
                            "text": "已获取最新截图；由于需要先观察截图，本次其他动作未执行，请重新规划。"}]})
                    continue
                errors = []
                for action in actions_for(call):
                    try:
                        validate(action, screen, read_only)
                    except ValueError as exc:
                        if not any(message in str(exc) for message in RECOVERABLE_ERRORS) or read_only:
                            raise
                        errors.append(str(exc))
                        steps.append({"step": step, "call_id": call_id, "action": action_summary(action), "error": str(exc)})
                        log(f"动作未执行：{exc}；继续请求模型重新规划")
                        continue
                    kind = action.get("type")
                    if confirm_each and kind not in {"wait", "screenshot"} and not approve(str(action_summary(action)), True):
                        status, output = "blocked", "动作未获批准"
                        break
                    driver.action(target, action, screen)
                    steps.append({"step": step, "call_id": call_id, "action": action_summary(action),
                                  "screenshot_sha256": hashlib.sha256(screen.png).hexdigest()})
                    screen = driver.capture(target)
                    if save_screenshots:
                        screens.append(screen)
                    if kind not in {"screenshot", "wait"}:
                        time.sleep(0.2)
                if status == "blocked":
                    break
                result = {"call_id": call_id, "type": "computer_call_output",
                          "output": {"type": "computer_screenshot", "image_url": screenshot(screen), "detail": "original"}}
                if checks:
                    result["acknowledged_safety_checks"] = checks
                results.append(result)
                if errors:
                    results.append({"role": "user", "content": [{"type": "input_text",
                        "text": "本地动作未执行：" + "; ".join(errors) + "。请根据最新截图重新规划，不要重复已执行动作；"
                        "如果无法安全解决反复出现的错误，请说明原因并报告阻塞。"}]})
            if status == "blocked":
                break
            refresh_pending = False
            session_images += len(calls)
            if session_images >= CHECKPOINT_IMAGE_THRESHOLD:
                results.append({"role": "user", "content": [{"type": "input_text",
                    "text": "现在暂停操作并生成会话切换用的进度摘要，不要调用工具或输出实验最终结果。"
                    "结合之前的进度摘要、实验文档、动作结果和当前截图，只输出 JSON 对象，"
                    "字段为 completed_steps（已验证完成的步骤字符串数组，可为空）、"
                    "current_step（文档中当前步骤）、current_state（当前状态、未确认结果及错误）、"
                    "next_step（安全的下一步）。保留避免重复操作和继续实验所需的信息；"
                    "无法确认的内容明确标注未知，不要编造，不要包含密码、令牌或其他敏感凭据。"}]})
            payload = request_payload(config, results, instructions, previous=response["id"])
            if session_images >= CHECKPOINT_IMAGE_THRESHOLD:
                payload["tool_choice"] = "none"
                payload["instructions"] += "\n本次仅生成用户要求的进度摘要 JSON，不调用工具，不输出 LAB_RESULT。"
                checkpoint_pending = True
    except (RuntimeError, ValueError) as exc:
        status, output = "failed", str(exc)
        log(f"运行失败：{exc}")
    finally:
        path = report(status, name, steps, output, save_screenshots, screens)
    return status, path


def demo(driver, save_screenshots: bool = False) -> tuple[str, Path]:
    from .config import ROOT
    html = Path(__file__).with_name("demo.html")
    if not html.exists():
        html = ROOT / "src" / "lab_runner" / "demo.html"
    target = select_window(driver, "Lab Drift Demo", html.resolve().as_uri())
    driver.focus(target)
    screen = driver.capture(target)
    driver.action(target, {"type": "keypress", "keys": ["CTRL", "R"]}, screen)
    start = None
    for _ in range(20):
        screen = driver.capture(target)
        start = screen.marker((255, 0, 102))
        field = screen.marker((0, 191, 255))
        if start and field:
            break
        time.sleep(0.25)
    if not start or not field:
        raise RuntimeError("未在演示页面找到输入框和开始按钮；请保持演示窗口可见")
    driver.action(target, {"type": "click", "x": field[0], "y": field[1], "button": "left"}, screen)
    driver.action(target, {"type": "keypress", "keys": ["CTRL", "A"]}, screen)
    driver.action(target, {"type": "type", "text": "demo"}, screen)
    driver.action(target, {"type": "click", "x": start[0], "y": start[1], "button": "left"}, screen)
    for _ in range(20):
        time.sleep(0.2)
        screen = driver.capture(target)
        if screen.marker((0, 184, 107)):
            break
    else:
        raise RuntimeError("点击后未看到成功标记；请查看浏览器画面")
    path = report("passed", "demo", [{"action": "type demo; click", "evidence": "绿色成功标记",
                                      "screenshot_sha256": hashlib.sha256(screen.png).hexdigest()}],
                  "离线演示通过；未调用 Foundry", save_screenshots, [screen] if save_screenshots else [])
    return "passed", path
