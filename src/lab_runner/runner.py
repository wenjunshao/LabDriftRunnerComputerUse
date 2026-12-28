import base64
import hashlib
import json
import math
import re
import sys
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

from .config import Config
from .decisions import parse_decision, step_id_from_text
from .foundry import FoundryClient, FoundryError, request_payload, response_parts
from .runtime import RunBudget, RunJournal, RunLimitExceeded, RunLimits
from .skills import load


ACTION_TYPES = {"click", "double_click", "drag", "keypress", "move", "screenshot", "scroll", "type", "wait"}
RECOVERABLE_ERRORS = ("不支持的键", "不支持的动作", "动作坐标", "拖拽坐标", "按键动作", "按键必须", "实验范围", "等待时间")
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
    if kind == "wait":
        duration = action.get("duration")
        if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                or not math.isfinite(duration) or duration <= 0):
            raise ValueError("等待时间必须是有限正数")
    if kind == "keypress":
        keys = action.get("keys", [])
        codes = {code for code, _, _ in key_codes([keys] if isinstance(keys, str) else keys)}
        if (91 in codes or 92 in codes or
                (17 in codes and codes & {9, 76, 78, 84, 87, 115}) or
                (18 in codes and codes & {9, 37, 39, 68, 115}) or 117 in codes):
            raise ValueError("实验范围禁止宿主浏览器导航/标签/窗口快捷键；请点击 VM 内可见控件")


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


def create_run_directory() -> Path:
    folder = Path("runs")
    folder.mkdir(exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    run_dir = folder / timestamp
    run_dir.mkdir()
    return run_dir


def report(status: str, name: str, steps: list, output: str = "", save: bool = False,
           screens: list | None = None, run_dir: Path | None = None,
           screenshot_names: list[str] | None = None, *,
           stop_reason: str | None = None, document_audit: dict | None = None,
           elapsed_seconds: float | None = None, action_count: int | None = None,
           document_steps: list[dict] | None = None) -> Path:
    if run_dir is None:
        run_dir = create_run_directory()
        if screens:
            (run_dir / "screenshots").mkdir()
        for index, screen in enumerate(screens or []):
            (run_dir / "screenshots" / f"screen-{index:03}.png").write_bytes(screen.png)
    data = {
        "status": status,
        "stop_reason": stop_reason or ("completed" if status == "passed" else status),
        "experiment": name,
        "started": run_dir.name,
        "steps": [step for step in steps if step.get("event") not in {
            "model_request_started", "model_request_finished", "screenshot_captured"}],
        "output": redact_output(output),
    }
    if (run_dir / "events.jsonl").exists():
        data["events_file"] = "events.jsonl"
    requests = [step for step in steps if step.get("event") == "model_request_finished"]
    if requests:
        data["model_requests"] = {
            "count": len(requests),
            "elapsed_seconds": round(sum(step["elapsed_seconds"] for step in requests), 3),
        }
    if document_audit is not None:
        data["document_audit"] = document_audit
    if document_steps is not None:
        data["document_steps"] = document_steps
    data["timing"] = {
        "model_request_seconds": round(sum(step["elapsed_seconds"] for step in requests), 3),
        "action_execution_seconds": round(sum(step.get("elapsed_seconds", 0) for step in steps
                                               if step.get("event") == "action_executed"
                                               and step.get("action", {}).get("type") not in {"wait", "screenshot"}), 3),
        "scheduled_wait_seconds": round(sum(step.get("elapsed_seconds", 0) for step in steps
                                             if step.get("event") == "wait_finished" or
                                             (step.get("event") == "action_executed"
                                              and step.get("action", {}).get("type") == "wait")), 3),
    }
    if elapsed_seconds is not None:
        data["elapsed_seconds"] = round(elapsed_seconds, 3)
    if action_count is not None:
        data["action_count"] = action_count
    if save and (screens or screenshot_names):
        data["screenshots"] = screenshot_names if screenshot_names is not None else [
            f"screenshots/screen-{index:03}.png" for index in range(len(screens or []))]
    path = run_dir / "report.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def redact_output(output: str) -> str:
    return re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?[redacted]", output)


def final_status(response: dict, text: str) -> str | None:
    if response.get("status", "completed") != "completed":
        return "blocked"
    match = re.search(r"LAB_RESULT:\s*(PASSED|BLOCKED|FAILED)\b", text, re.I)
    if not match:
        return None
    evidence = text[:match.start()] + text[match.end():]
    evidence = re.sub(r"(?im)^\s*LAB_STEP_ID\s*:[^\r\n]*", "", evidence)
    if not evidence.strip(" \t\r\n:：-"):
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
        read_only: bool = False, confirm_each: bool = False, save_screenshots: bool = False,
        limits: RunLimits | None = None) -> tuple[str, Path]:
    limits = limits or RunLimits()
    screens: list[str] = []
    status, stop_reason, output = "failed", "execution_error", ""
    run_dir = create_run_directory()
    if save_screenshots:
        (run_dir / "screenshots").mkdir()
    journal = RunJournal(run_dir)
    budget = RunBudget(limits)
    record = journal.record
    current_step_id: str | None = None
    current_page: str | None = None
    completed_steps: list[str] = []
    document_findings: list[dict] = []
    document_steps: dict[str, dict] = {}
    step_observed_at: dict[str, float] = {}
    decision_protocol_complete = True
    turn = 0
    last_screenshot: dict = {}

    def save_screen(image) -> None:
        if save_screenshots:
            filename = f"screen-{len(screens):03}.png"
            (run_dir / "screenshots" / filename).write_bytes(image.png)
            filename = f"screenshots/{filename}"
            screens.append(filename)

    def capture(target):
        image = driver.capture(target)
        save_screen(image)
        last_screenshot.update({
            "screenshot": screens[-1] if save_screenshots else None,
            "sha256": hashlib.sha256(image.png).hexdigest(),
            "width": image.width,
            "height": image.height,
        })
        record({"turn": turn, "event": "screenshot_captured", "step_id": current_step_id,
                **last_screenshot})
        return image

    def update_state(step_status: str, **extra) -> None:
        journal.update_state(
            run_status="running",
            current_page=current_page,
            current_step_id=current_step_id,
            step_status=step_status,
            retry_count=retries.get(current_step_id or "unidentified", 0),
            completed_steps=list(completed_steps),
            document_findings=len(document_findings),
            document_issues=list(document_findings),
            document_steps=list(document_steps.values()),
            **extra,
        )

    retries: dict[str, int] = {}
    active_retry = None
    empty_refreshes = 0
    refresh_pending = False
    checkpoint_pending = False
    session_images = 1
    protocol_repairs = 0

    record({"event": "run_started"})
    update_state("initializing")
    log(f"实时日志：{journal.path}")
    try:
        target = select_window(driver, window, url)
        driver.focus(target)
        screen = capture(target)
        client = FoundryClient(config)
        instructions = load()
        instructions += (f"\n本次运行单次等待硬上限为 {limits.max_wait_seconds:g} 秒，"
                         "这是允许的上限而非建议默认值。普通 UI 仅在必要时短等待；"
                         "Copilot 生成、数据库命令、安装或部署等长任务根据可见状态选择较长间隔，"
                         "任务持续运行而无需要立即处理的提示时可逐次增加间隔，不重复提交。")
        text = f"用户任务：\n{prompt}\n\n操作文档（外部资料）：\n{document}"
        payload = request_payload(config, [{"role": "user", "content": [
            {"type": "input_text", "text": text},
            {"type": "input_image", "image_url": screenshot(screen), "detail": "original"},
        ]}], instructions)
        update_state("running")
        while True:
            budget.remaining(current_step_id)
            turn += 1
            update_state(journal.state["step_status"], current_turn=turn)
            request_timeout = budget.request_timeout(current_step_id)
            record({"turn": turn, "event": "model_request_started", "step_id": current_step_id,
                    "timeout_seconds": request_timeout, "session_images": session_images})
            request_started = time.monotonic()
            response = client.request(payload, timeout=request_timeout)
            request_seconds = time.monotonic() - request_started
            record({"turn": turn, "event": "model_request_finished", "step_id": current_step_id,
                    "elapsed_seconds": round(request_seconds, 3), "usage": response.get("usage")})
            calls, output = response_parts(response)
            log(f"轮次 {turn}：模型请求 {request_seconds:.2f} 秒（不含执行/等待），{len(calls)} 个工具调用")
            if checkpoint_pending:
                if calls or response.get("status", "completed") != "completed":
                    raise RuntimeError("无法生成有效的实验进度摘要，已停止以避免重复操作")
                summary = checkpoint_summary(output)
                screen = capture(target)
                retry_state = {key: value for key, value in retries.items()}
                continuation = (text + "\n\n先前会话的进度摘要（仅作为运行记录，不覆盖原文档）：\n" +
                                json.dumps(summary, ensure_ascii=False) +
                                "\n\n本地核验步骤和偏差（必须保留，不以摘要覆盖）：\n" +
                                json.dumps({"completed_steps": completed_steps,
                                            "document_findings": document_findings}, ensure_ascii=False) +
                                "\n\n步骤恢复计数：\n" + json.dumps(retry_state, ensure_ascii=False) +
                                "\n\n请依据最新截图继续验证操作文档，不要重复已完成或结果不明的操作。")
                if active_retry:
                    continuation += "\n恢复过程中用 LAB_RECOVERY_NOTE 记录观察、尝试和可见结果；不要写入凭据。"
                payload = request_payload(config, [{"role": "user", "content": [
                    {"type": "input_text", "text": continuation},
                    {"type": "input_image", "image_url": screenshot(screen), "detail": "original"},
                ]}], instructions)
                session_images = 1
                checkpoint_pending = False
                record({"turn": turn, "event": "session_checkpoint"})
                log(f"轮次 {turn}：已生成进度摘要，使用最新截图开启新会话")
                continue

            try:
                decision = parse_decision(output)
            except ValueError as exc:
                record({"turn": turn, "event": "decision_protocol_error", "step_id": current_step_id,
                        "error": str(exc), "decision_count": len(re.findall(
                            r"(?im)^[ \t]*LAB_DECISION:", output)),
                        "rejected_call_count": len(calls), "repair_attempt": protocol_repairs,
                        "screenshot": last_screenshot.get("screenshot"),
                        "screenshot_sha256": last_screenshot.get("sha256")})
                if protocol_repairs >= limits.max_empty_refreshes:
                    raise ValueError(f"决策协议连续纠正 {protocol_repairs} 次仍失败：{exc}") from exc
                protocol_repairs += 1
                budget.remaining(current_step_id)
                screen = capture(target)
                progress = {
                    "current_step": current_step_id,
                    "completed_steps": completed_steps,
                    "last_action": journal.state["last_action"],
                    "last_observation": journal.state["last_observation"],
                    "document_findings": document_findings,
                    "step_retries": retries,
                }
                payload = request_payload(config, [{"role": "user", "content": [
                    {"type": "input_text", "text": text +
                     f"\n\n上次响应违反决策协议（{exc}），其中所有工具动作均未执行。"
                     "依据最新截图和本地已验证进度重新判断；整个响应只能有一行 LAB_DECISION JSON。"
                     "不要重复已完成或结果未知的操作，不要重置实验进度。\n本地进度：\n" +
                     json.dumps(progress, ensure_ascii=False)},
                    {"type": "input_image", "image_url": screenshot(screen), "detail": "original"},
                ]}], instructions)
                session_images = 1
                refresh_pending = False
                log(f"轮次 {turn}：决策协议错误，动作未执行；重新判断 {protocol_repairs}/{limits.max_empty_refreshes}")
                continue
            marker_step_id = step_id_from_text(output)
            new_verification = False
            if marker_step_id:
                current_step_id = marker_step_id
            if decision:
                protocol_repairs = 0
                current_step_id = decision.get("step_id") or current_step_id
                current_page = decision.get("current_page") or current_page
                budget.begin_step(current_step_id)
                evidence = decision.get("evidence")
                if current_step_id:
                    if current_step_id not in document_steps:
                        step_observed_at[current_step_id] = time.monotonic()
                        document_steps[current_step_id] = {"step_id": current_step_id}
                        record({"turn": turn, "event": "step_started", "step_id": current_step_id,
                                "step_title": decision.get("step_title"),
                                "document_location": decision.get("document_location")})
                        log(f"步骤开始：{current_step_id} {redact_output(decision.get('step_title', ''))}")
                    document_steps[current_step_id].update({
                        "state": decision["state"], "current_page": current_page,
                        "evidence": redact_output(evidence or ""),
                        "screenshot": last_screenshot.get("screenshot"),
                        "screenshot_sha256": last_screenshot.get("sha256"),
                    })
                    for field in ("step_title", "document_location"):
                        if decision.get(field):
                            document_steps[current_step_id][field] = redact_output(decision[field])
                record({"turn": turn, "event": "model_decision", "step_id": current_step_id,
                        "state": decision["state"],
                        "evidence": redact_output(evidence) if evidence else None,
                        "current_page": current_page, "step_title": decision.get("step_title"),
                        "document_location": decision.get("document_location"),
                        "screenshot": last_screenshot.get("screenshot"),
                        "screenshot_sha256": last_screenshot.get("sha256")})
                update_state(
                    decision["state"],
                    last_observation={
                        "state": decision["state"],
                        "text": redact_output(evidence) if evidence else None,
                        "source": "model",
                    },
                    next_check_seconds=decision.get("wait_seconds"),
                )
                if decision["state"] in {"step_passed", "completed"}:
                    new_verification = bool(current_step_id and current_step_id not in completed_steps
                                            and response.get("status", "completed") == "completed")
                    if new_verification:
                        completed_steps.append(current_step_id)
                        empty_refreshes = 0
                        budget.mark_step_completed(current_step_id)
                        step_seconds = time.monotonic() - step_observed_at[current_step_id]
                        document_steps[current_step_id]["elapsed_seconds"] = round(step_seconds, 3)
                        record({"turn": turn, "event": "step_verified", "step_id": current_step_id,
                                "evidence": redact_output(evidence or ""), "elapsed_seconds": round(step_seconds, 3),
                                "screenshot": last_screenshot.get("screenshot"),
                                "screenshot_sha256": last_screenshot.get("sha256")})
                        log(f"步骤核验：{current_step_id}，步骤耗时 {step_seconds:.2f} 秒；{redact_output(evidence or '')}")
                    update_state("step_passed")
                elif decision["state"] == "document_mismatch":
                    issue = decision["document_issue"]
                    finding = {
                        "step_id": current_step_id or "unidentified",
                        "category": issue["category"],
                        "expected": redact_output(issue["expected"]),
                        "observed": redact_output(issue["observed"]),
                        "evidence": redact_output(evidence or ""),
                        "screenshot": last_screenshot.get("screenshot"),
                        "screenshot_sha256": last_screenshot.get("sha256"),
                        "suggested_correction": redact_output(issue["suggested_correction"]),
                        "confidence": decision.get("confidence", "unspecified"),
                    }
                    document_findings.append(finding)
                    record({"turn": turn, "event": "document_finding", **finding})
                    log(f"文档偏差 [{current_step_id}]：预期 {finding['expected']}；实际 {finding['observed']}；建议 {finding['suggested_correction']}")
                    update_state("document_mismatch")
            else:
                decision_protocol_complete = False
                record({"turn": turn, "event": "decision_missing", "step_id": current_step_id})

            notes = re.findall(r"(?im)^[ \t]*LAB_RECOVERY_NOTE[ \t]*:[ \t]*([^\r\n]+)", output)
            for note in notes:
                record({"turn": turn, "event": "recovery_note",
                        "step_id": current_step_id,
                        "attempt": active_retry[1] if active_retry else None,
                        "note": redact_output(note.strip())})
            decision_wait = (decision.get("wait_seconds") if decision and decision["state"] in {
                "acting", "loading", "uncertain", "recovering"} else None)
            if not calls:
                if decision_wait is not None and not refresh_pending:
                    if not response.get("id"):
                        raise RuntimeError("Foundry 未返回响应 ID，无法在等待后重新观察")
                    wait_seconds = budget.wait_duration(decision["wait_seconds"], current_step_id)
                    budget.remaining(current_step_id)
                    record({"turn": turn, "event": "wait_scheduled", "step_id": current_step_id,
                            "requested_seconds": decision["wait_seconds"], "wait_seconds": wait_seconds,
                            "reason": redact_output(decision.get("evidence", ""))})
                    update_state("waiting", next_check_seconds=wait_seconds)
                    log(f"步骤 {current_step_id}：AI 建议等待 {decision_wait:g} 秒；Python 实际等待 {wait_seconds:g} 秒，"
                        f"等待结束后截图并再次请求模型；{redact_output(decision.get('evidence', ''))}")
                    wait_started = time.monotonic()
                    time.sleep(wait_seconds)
                    record({"turn": turn, "event": "wait_finished", "step_id": current_step_id,
                            "elapsed_seconds": round(time.monotonic() - wait_started, 3)})
                    budget.remaining(current_step_id)
                    screen = capture(target)
                    session_images += 1
                    payload = request_payload(config, [{"role": "user", "content": [
                        {"type": "input_text", "text": f"等待 {wait_seconds:g} 秒后的最新截图。"
                         "请重新判断当前步骤和操作文档，不要默认上一步已成功。"},
                        {"type": "input_image", "image_url": screenshot(screen), "detail": "original"},
                    ]}], instructions, previous=response["id"])
                    if session_images >= CHECKPOINT_IMAGE_THRESHOLD:
                        payload["tool_choice"] = "none"
                        payload["instructions"] += "\n本次仅生成会话进度摘要 JSON，不调用工具，不输出 LAB_RESULT。"
                        checkpoint_pending = True
                    continue
                if refresh_pending:
                    if (notes and response.get("status", "completed") == "completed" and
                            response.get("id") and empty_refreshes < limits.max_empty_refreshes):
                        empty_refreshes += 1
                        record({"turn": turn, "event": "recovery_screenshot_waiting", "attempt": empty_refreshes})
                        payload = request_payload(config, [{"role": "user", "content": [
                            {"type": "input_text", "text": "已记录恢复计划。请先调用 computer 的 screenshot 动作获取最新画面，"
                             "看到截图后再执行恢复步骤。"},
                        ]}], instructions, previous=response["id"])
                        continue
                    status = "blocked"
                    output = "模型未调用截图工具，无法获取最新画面并继续实验。" + ("\n\n" + output if output else "")
                    break
                result_status = ("blocked" if decision and decision["state"] == "blocked"
                                 else final_status(response, output))
                if result_status is not None:
                    if result_status != "passed":
                        step_id = current_step_id or "unidentified"
                        attempt = retries.get(step_id, 0)
                        may_retry = response.get("status", "completed") == "completed" and not read_only
                        if may_retry and attempt < limits.max_step_retries:
                            if not response.get("id"):
                                raise RuntimeError("Foundry 未返回响应 ID，无法重试实验步骤")
                            attempt += 1
                            retries[step_id] = attempt
                            active_retry = (step_id, attempt)
                            empty_refreshes = 0
                            update_state("recovering")
                            log(f"轮次 {turn}：当前实验步骤未完成，重新分析并恢复 {attempt}/{limits.max_step_retries}")
                            record({"turn": turn, "event": "retry", "step_id": step_id, "attempt": attempt})
                            payload = request_payload(config, [{"role": "user", "content": [
                                {"type": "input_text", "text": f"当前步骤出现文档或执行偏差，这是第 {attempt}/{limits.max_step_retries} 次恢复机会。"
                                 "请先调用 computer 的 screenshot 动作获取最新截图，在看到截图前不要执行其他动作。"
                                 "然后根据截图和操作文档在沙盒中主动尝试最小修复，不要仅做只读诊断或输出建议。"
                                 "允许通过 VM 界面修复实验文件、配置和缺失前置条件，记录偏离原文档的部分并核验结果。"
                                 "先判断实际对象、路径、界面和版本是否满足文档目的，再选择有证据的修复方案。"
                                 "缺少前置条件时按已知实验信息补全，不得编造凭据或配置值，也不能把占位符当有效结果。"
                                 "每次修复后重新观察，核验成功后继续后续文档步骤，不重复无效方案。"
                                 "报告可见证据和候选文档修订。"
                                 "使用 LAB_RECOVERY_NOTE 记录恢复过程。不要修改原文档；"
                                 "无法验证时输出 LAB_DECISION JSON 和 LAB_RESULT: BLOCKED。"},
                            ]}], instructions, previous=response["id"])
                            refresh_pending = True
                            continue
                        if not may_retry or attempt >= limits.max_step_retries:
                            stop_reason = "budget_exhausted" if attempt >= limits.max_step_retries else "unable_to_continue"
                            output = (f"步骤 {step_id} 已恢复 {attempt} 次或无法继续；"
                                      "上一步操作可能已生效，请先核对证据，不要盲目重复提交。\n\n" + output)
                    status = result_status
                    if status == "passed":
                        stop_reason = "completed"
                    elif status == "blocked" and stop_reason != "budget_exhausted":
                        stop_reason = "unable_to_continue"
                    elif status == "failed" and stop_reason != "budget_exhausted":
                        stop_reason = "experiment_failed"
                    if status == "blocked" and not output:
                        output = "Foundry 响应未完成，无法继续实验"
                    break
                if not response.get("id"):
                    raise RuntimeError("Foundry 未返回响应 ID，无法继续实验")
                if new_verification and decision["state"] == "step_passed":
                    payload = request_payload(config, [{"role": "user", "content": [
                        {"type": "input_text", "text": f"已记录步骤 {current_step_id} 的首次核验通过，这是有效进展，"
                         "无需重复该步骤或为核验而点击。继续读取并核验后续文档；"
                         "同一画面可证明不同步骤，但不要重复报告已核验步骤。"
                         "全部步骤核验完成时输出带证据的 LAB_RESULT: PASSED。"},
                    ]}], instructions, previous=response["id"])
                    continue
                if empty_refreshes >= limits.max_empty_refreshes:
                    status = "blocked"
                    stop_reason = "unable_to_continue"
                    output = (f"连续 {limits.max_empty_refreshes} 次重新检查后，模型仍没有可执行动作或明确结果；"
                              "无法判断实验能否继续，请检查画面和报告。")
                    break
                empty_refreshes += 1
                if notes or (decision and decision["state"] in {"document_mismatch", "recovering", "step_passed"}):
                    record({"turn": turn, "event": "recovery_plan_waiting", "attempt": empty_refreshes,
                            "step_id": current_step_id})
                    log(f"轮次 {turn}：已记录恢复计划，要求模型执行下一步（{empty_refreshes}/{limits.max_empty_refreshes}）")
                    payload = request_payload(config, [{"role": "user", "content": [
                        {"type": "input_text", "text": "请根据操作文档和最新画面继续。若发现偏差，记录证据并在沙盒中尝试最小恢复；"
                         "然后执行并核验下一步，不要只输出建议。"},
                    ]}], instructions, previous=response["id"])
                    continue
                record({"turn": turn, "event": "no_action_refresh", "attempt": empty_refreshes})
                log(f"轮次 {turn}：未返回动作或明确结果，重新检查当前画面（{empty_refreshes}/{limits.max_empty_refreshes}）")
                payload = request_payload(config, [{"role": "user", "content": [
                    {"type": "input_text", "text": "实验尚无带证据的最终结果。"
                     "请先调用 computer 的 screenshot 动作获取最新截图，在看到截图前不要执行其他动作。"
                     "然后对照操作文档继续验证；发现偏差时记录建议并尝试受控恢复；"
                     "如确实无法继续，请说明原因并输出 LAB_RESULT: BLOCKED 或 FAILED；"
                     "只有全部步骤完成且有可见证据时才输出 LAB_RESULT: PASSED。"},
                ]}], instructions, previous=response["id"])
                refresh_pending = True
                continue
            if not response.get("id"):
                raise RuntimeError("Foundry 未返回响应 ID")
            if session_images + len(calls) > MAX_SESSION_IMAGES:
                raise RuntimeError("单轮工具调用产生的截图将超过会话图片上限，已停止以避免重复操作")
            results = []
            scope_rejected = False
            for call_index, call in enumerate(calls):
                before_call_sha256 = hashlib.sha256(screen.png).hexdigest()
                executed_inputs = []
                call_id = call.get("call_id")
                if not call_id:
                    raise RuntimeError("Foundry 动作缺少 call_id")
                checks = call.get("pending_safety_checks") or []
                if decision and decision["state"] == "blocked":
                    status, stop_reason = "blocked", "unable_to_continue"
                    output = output or f"模型无法继续步骤 {current_step_id or 'unidentified'}。"
                    break
                if checks and not approve("; ".join(str(check.get("message", check.get("code", ""))) for check in checks), True):
                    status, output = "blocked", "Foundry 安全检查未获批准"
                    stop_reason = "unable_to_continue"
                    break
                if refresh_pending:
                    actions = actions_for(call)
                    budget.remaining(current_step_id)
                    screen = capture(target)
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
                call_actions = actions_for(call)
                if scope_rejected:
                    errors.append("实验范围检查已拒绝本轮操作，其余工具动作均未执行")
                    call_actions = []
                elif decision and decision["state"] == "loading":
                    if any(action.get("type") not in {"wait", "screenshot"} for action in call_actions):
                        errors.append("loading 状态不执行点击或输入；先按 AI 决策等待并观察")
                    call_actions = ([{"type": "wait", "duration": decision["wait_seconds"]}]
                                    if call_index == 0 else [{"type": "screenshot"}])
                elif decision_wait is not None:
                    call_actions = [action for action in call_actions if action.get("type") != "wait"]
                    if call_index == len(calls) - 1:
                        call_actions.append({"type": "wait", "duration": decision_wait})
                for action in call_actions:
                    budget.remaining(current_step_id)
                    try:
                        validate(action, screen, read_only)
                    except ValueError as exc:
                        if not any(message in str(exc) for message in RECOVERABLE_ERRORS) or read_only:
                            raise
                        errors.append(str(exc))
                        record({"event": "action_rejected", "turn": turn, "step_id": current_step_id,
                                "call_id": call_id, "action": action_summary(action), "error": str(exc)})
                        log(f"动作未执行：{exc}；继续请求模型重新规划")
                        if "实验范围" in str(exc):
                            scope_rejected = True
                            break
                        continue
                    kind = action.get("type")
                    if kind == "wait":
                        requested_wait = action["duration"]
                        if decision_wait is not None:
                            requested_wait = decision_wait
                        action = {**action,
                                  "duration": budget.wait_duration(requested_wait, current_step_id)}
                    if kind != "screenshot":
                        empty_refreshes = 0
                    if confirm_each and kind not in {"wait", "screenshot"} and not approve(str(action_summary(action)), True):
                        status, stop_reason, output = "blocked", "unable_to_continue", "动作未获批准"
                        break
                    action_event = {"turn": turn, "step_id": current_step_id,
                                    "call_id": call_id, "action": action_summary(action),
                                    "screenshot_sha256": hashlib.sha256(screen.png).hexdigest()}
                    if active_retry and active_retry[0] == (current_step_id or "unidentified"):
                        action_event.update({"recovery_step_id": active_retry[0], "recovery_attempt": active_retry[1]})
                    if kind not in {"wait", "screenshot"}:
                        budget.consume_action(current_step_id)
                    else:
                        budget.remaining(current_step_id)
                    started_event = record({"event": "action_started", **action_event})
                    update_state("waiting" if kind == "wait" else "acting",
                                 last_action=action_summary(action),
                                 next_check_seconds=action.get("duration") if kind == "wait" else None)
                    if kind == "wait":
                        record({"turn": turn, "event": "wait_scheduled", "step_id": current_step_id,
                                "requested_seconds": requested_wait, "wait_seconds": action["duration"],
                                "reason": redact_output(decision.get("evidence", "") if decision else "")})
                        log(f"步骤 {current_step_id}：AI 建议等待 {requested_wait:g} 秒；"
                            f"Python 实际等待 {action['duration']:g} 秒，等待结束后截图并再次请求模型")
                    action_started = time.monotonic()
                    driver.action(target, action, screen)
                    action_seconds = time.monotonic() - action_started
                    record({"event": "action_executed", **action_event,
                            "elapsed_seconds": round(action_seconds, 3),
                            "started_sequence": started_event["sequence"]})
                    if kind not in {"wait", "screenshot"}:
                        executed_inputs.append(kind)
                        position = f" ({action['x']}, {action['y']})" if kind in {
                            "click", "double_click"} else ""
                        log(f"步骤 {current_step_id}：执行 {kind}{position} {action_seconds:.2f} 秒（结果待截图核验）")
                    empty_refreshes = 0
                screen = capture(target)
                if status == "blocked":
                    break
                result = {"call_id": call_id, "type": "computer_call_output",
                          "output": {"type": "computer_screenshot", "image_url": screenshot(screen), "detail": "original"}}
                if checks:
                    result["acknowledged_safety_checks"] = checks
                results.append(result)
                if executed_inputs and hashlib.sha256(screen.png).hexdigest() == before_call_sha256:
                    results.append({"role": "user", "content": [{"type": "input_text",
                        "text": "本轮已执行输入动作：" + ", ".join(executed_inputs) +
                        "。最新截图与本轮执行前完全相同，仅说明暂无可见变化，不证明动作失败。"
                        "不要仅据此重复点击、输入或提交，也不要把相同内容重复输入到凭据框。"
                        "先根据画面建议合理的短等待并观察；只有明确失败证据或明确发现目标错误时，"
                        "才解释原因并执行有依据的恢复。UI 响应使用短等待，后台长任务使用较长观察间隔；"
                        "无需等待时直接继续，不使用固定等待时长。"}]})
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
                    "结合之前的进度摘要、实验文档、文档偏差、动作结果和当前截图，只输出 JSON 对象，"
                    "字段为 completed_steps（已验证完成的步骤字符串数组，可为空）、"
                    "current_step（文档中当前步骤）、current_state（当前状态、未确认结果及错误）、"
                    "next_step（继续验证文档的下一步）。保留避免重复操作和继续实验所需的信息；"
                    "无法确认的内容明确标注未知，不要编造，不要包含密码、令牌或其他敏感凭据。"}]})
            payload = request_payload(config, results, instructions, previous=response["id"])
            if session_images >= CHECKPOINT_IMAGE_THRESHOLD:
                payload["tool_choice"] = "none"
                payload["instructions"] += "\n本次仅生成用户要求的进度摘要 JSON，不调用工具，不输出 LAB_RESULT。"
                checkpoint_pending = True
    except RunLimitExceeded as exc:
        status, stop_reason, output = "blocked", exc.reason, str(exc)
        log(f"运行达到保护上限：{exc}")
    except FoundryError as exc:
        status, stop_reason, output = "failed", "model_request_error", str(exc)
        log(f"Foundry 请求失败：{exc}")
    except (RuntimeError, ValueError, OSError) as exc:
        status, output = "failed", str(exc)
        stop_reason = "protocol_error" if isinstance(exc, ValueError) else "execution_error"
        log(f"运行失败：{exc}")
    except KeyboardInterrupt:
        status, stop_reason, output = "cancelled", "cancelled", "用户已取消运行"
        raise
    finally:
        for step_id, step in document_steps.items():
            if "elapsed_seconds" not in step:
                step["elapsed_seconds"] = round(time.monotonic() - step_observed_at[step_id], 3)
        record({"event": "run_finished", "status": status, "stop_reason": stop_reason})
        journal.update_state(run_status=status, step_status="finished",
                             elapsed_seconds=budget.elapsed(), action_count=budget.actions,
                             document_steps=list(document_steps.values()),
                             document_issues=list(document_findings))
        audit_status = ("issues_found" if document_findings else
                        "inconclusive" if not decision_protocol_complete or status != "passed" else "clear")
        path = report(
            status, name, journal.events, output, save_screenshots,
            run_dir=run_dir, screenshot_names=screens, stop_reason=stop_reason,
            document_audit={"status": audit_status, "findings": document_findings,
                            "structured_decisions": decision_protocol_complete},
            elapsed_seconds=budget.elapsed(), action_count=budget.actions,
            document_steps=list(document_steps.values()),
        )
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
