import base64
import hashlib
import json
import math
import re
import subprocess
import sys
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .config import Config
from .decisions import parse_decision, step_id_from_text
from .foundry import FoundryClient, FoundryError, FoundryTransientError, request_payload, response_parts, response_token_usage
from .launch import LaunchBlocked, client_window, host, is_client, launch, profile_id, recover_client_window
from .runtime import ResumeCheckpoint, RunBudget, RunJournal, RunLimitExceeded, RunLimits
from .skills import load
from .report_view import render_log, render_report, summarize_tokens
from .windows import FocusLost


ACTION_TYPES = {"click", "double_click", "drag", "keypress", "move", "screenshot", "scroll", "type", "wait"}
RECOVERABLE_ERRORS = ("不支持的键", "不支持的动作", "动作坐标", "拖拽坐标", "按键动作", "按键必须", "实验范围", "等待时间")
MAX_FOCUS_RECOVERIES = 3
MAX_SESSION_IMAGES = 50
CHECKPOINT_IMAGE_THRESHOLD = 40
STEP_CHECKPOINT_IMAGE_THRESHOLD = 8
CHECKPOINT_INTERVAL_IMAGES = 25
MAX_RESUME_OBSERVATIONS = 24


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


def report(status: str, name: str, steps: list, output: str = "", *, run_dir: Path,
           screenshot_names: list[str] | None = None,
           stop_reason: str | None = None, document_audit: dict | None = None,
           elapsed_seconds: float | None = None, action_count: int | None = None,
           document_steps: list[dict] | None = None) -> Path:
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
    model_seconds = round(sum(step["elapsed_seconds"] for step in requests), 3)
    if requests:
        data["model_requests"] = {
            "count": len(requests),
            "elapsed_seconds": model_seconds,
        }
    if document_audit is not None:
        data["document_audit"] = document_audit
    if document_steps is not None:
        data["document_steps"] = document_steps
    data["timing"] = {
        "model_request_seconds": model_seconds,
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
    if screenshot_names:
        data["screenshots"] = screenshot_names
        action_screens = {entry["after_action_sequence"]: {
            "screenshot": entry["screenshot"], "screenshot_at": entry["screenshot_at"],
        } for entry in steps if entry.get("event") == "screenshot_captured"
            and entry.get("screenshot") and entry.get("after_action_sequence") is not None}
        data["steps"] = [{**entry, **action_screens.get(entry.get("sequence"), {})}
                         for entry in data["steps"]]
    token_usage = summarize_tokens(steps)
    if token_usage is not None:
        data["token_usage"] = token_usage
    if "events_file" in data:
        issues = {}

        def issue(kind, step):
            entry = issues.setdefault(kind, {"kind": kind, "count": 0, "last_step": None})
            entry["count"] += 1
            entry["last_step"] = step

        for entry in steps:
            event = entry.get("event")
            if event in {"retry", "entra_account_denied", "screenshot_refresh_skipped", "edge_cleanup_failed", "focus_lost"}:
                issue(event, entry.get("turn", entry.get("step")))
            if event == "action_rejected" or (not event and "error" in entry):
                issue("action_not_executed", entry.get("turn", entry.get("step")))
            if event == "startup_observation":
                data["startup"] = {key: entry[key] for key in (
                    "page_type", "launch_found", "hostnames", "browser_error_page", "client") if key in entry}
        if status != "passed":
            issue(status, next((entry.get("turn", entry.get("step")) for entry in reversed(steps)
                                if "turn" in entry or "step" in entry), None))
        data["issues"] = list(issues.values())
        data["log"] = "run.log"
        (run_dir / data["log"]).write_text(render_log(data), encoding="utf-8")
    data["html_report"] = "report.html"
    (run_dir / data["html_report"]).write_text(render_report(data), encoding="utf-8")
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
        limits: RunLimits | None = None, resume: ResumeCheckpoint | None = None) -> tuple[str, Path]:
    limits = limits or RunLimits()
    task_digest = hashlib.sha256(json.dumps([prompt, document], ensure_ascii=False).encode()).hexdigest()
    if resume:
        profile = profile_id(url)
        if not profile:
            raise ValueError("--resume 需要 LabProfile 链接")
        if resume.profile_id is not None and (resume.profile_id != profile or resume.task_digest != task_digest):
            raise ValueError("续跑断点与本次 LabProfile、任务或文档不匹配")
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
    resumed_steps: set[str] = set()
    document_findings: list[dict] = []
    document_steps: dict[str, dict] = {}
    step_observed_at: dict[str, float] = {}
    decision_protocol_complete = True
    turn = 0
    last_screenshot: dict = {}
    image_count = 0
    images_since_checkpoint = 0
    step_image_counts: dict[str, int] = {}
    step_last_image: dict[str, int] = {}

    def associate_step_image(step_id: str | None) -> None:
        if step_id and image_count and step_last_image.get(step_id) != image_count:
            step_image_counts[step_id] = step_image_counts.get(step_id, 0) + 1
            step_last_image[step_id] = image_count

    def save_screen(image) -> None:
        if save_screenshots:
            filename = f"screen-{len(screens):03}.png"
            (run_dir / "screenshots" / filename).write_bytes(image.png)
            filename = f"screenshots/{filename}"
            screens.append(filename)

    def capture_frame(target, *, after_action_sequence=None):
        nonlocal image_count, images_since_checkpoint
        image = driver.capture(target)
        save_screen(image)
        image_count += 1
        images_since_checkpoint += 1
        associate_step_image(current_step_id)
        last_screenshot.update({
            "screenshot": screens[-1] if save_screenshots else None,
            "screenshot_at": datetime.now(timezone.utc).isoformat() if save_screenshots else None,
            "sha256": hashlib.sha256(image.png).hexdigest(),
            "width": image.width,
            "height": image.height,
        })
        record({"turn": turn, "event": "screenshot_captured", "step_id": current_step_id,
                "after_action_sequence": after_action_sequence, **last_screenshot})
        return image

    def state_values(step_status: str, **extra) -> dict:
        return dict(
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

    def update_state(step_status: str, **extra) -> None:
        journal.update_state(**state_values(step_status, **extra))

    def schedule_wait(requested: float, reason: str) -> float:
        seconds = budget.wait_duration(requested, current_step_id)
        reason = redact_output(reason)
        record({"turn": turn, "event": "wait_scheduled", "step_id": current_step_id,
                "requested_seconds": requested, "wait_seconds": seconds,
                "reason": reason})
        log(f"步骤 {current_step_id}：AI 建议等待 {requested:g} 秒；"
            f"Python 实际等待 {seconds:g} 秒，等待结束后截图并再次请求模型"
            + (f"；{reason}" if reason else ""))
        return seconds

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
    edge = None
    client_url = client_tab_id = None
    focus_recoveries = focus_events = 0
    total_observed_tokens = 0

    def window_details(hwnd, fallback=None):
        describe = getattr(driver, "describe_window", None)
        try:
            details = describe(hwnd) if describe else {}
        except OSError:
            details = {}
        if fallback is not None:
            details = {"process": fallback.process, **details}
        return details

    def recover_focus(exc, action, call_id=None):
        nonlocal target, focus_recoveries, focus_events
        focus_events += 1
        focus_id = focus_events
        reason = f"轮次 {turn}：浏览器失焦（事件 #{focus_id}；动作 {action}；目标 HWND {target.hwnd}；前台 HWND {exc.foreground_hwnd}）"
        log(reason)
        evidence = {"screenshot_role": "before_focus_loss", **last_screenshot} if last_screenshot.get("screenshot") else {}
        known_url = {"target_url": f"https://{host(client_url)}/LabClient/[redacted]"} if client_url else {}
        record({"turn": turn, "step_id": current_step_id, "call_id": call_id, "event": "focus_lost", "focus_id": focus_id,
                "action": action, "target_hwnd": target.hwnd, "foreground_hwnd": exc.foreground_hwnd,
                "target_window": window_details(target.hwnd, target),
                "foreground_window": window_details(exc.foreground_hwnd), **known_url, **evidence})
        if edge is None or client_url is None:
            raise exc
        if focus_recoveries >= MAX_FOCUS_RECOVERIES:
            raise FocusLost(f"{exc}；已达到自动恢复上限（{MAX_FOCUS_RECOVERIES} 次）") from exc
        budget.remaining(current_step_id)
        previous_hwnd = target.hwnd
        focus_recoveries += 1
        target = recover_client_window(edge, driver, client_url, client_tab_id)
        driver.maximize(target)
        driver.focus(target)
        budget.remaining(current_step_id)
        fresh = capture_frame(target)
        evidence = last_screenshot if last_screenshot.get("screenshot") else {}
        record({"turn": turn, "step_id": current_step_id, "event": "lab_window_recovered", "focus_id": focus_id,
                "switched": target.hwnd != previous_hwnd, "attempt": focus_recoveries,
                **({"screenshot_role": "after_focus_recovery", **evidence} if evidence else {})})
        log(f"轮次 {turn}：已恢复并重新截图（{focus_recoveries}/{MAX_FOCUS_RECOVERIES}）")
        return fresh

    def capture(call_id=None, *, after_action_sequence=None):
        try:
            return capture_frame(target, after_action_sequence=after_action_sequence)
        except FocusLost as exc:
            return recover_focus(exc, "screenshot", call_id)

    try:
        profile = profile_id(url)
        from_profile = profile is not None
        resume_pending = resume is not None
        if resume:
            record({"event": "resume_requested", "source_run_id": resume.run_id},
                   state_updates={"resumed_from": resume.run_id})
        if from_profile:
            if window or confirm_each or read_only:
                raise ValueError("LabProfile 无人值守启动不支持 --window、--confirm-each 或 --read-only")
            from .edge import EdgeSession

            edge = EdgeSession()
            edge.diagnostic = record
            edge.open()
            client_url = launch(edge, url, log, record, build_timeout=limits.build_timeout_seconds)
            client_digest = None
            if isinstance(client_url, str) and is_client(client_url):
                address = urlsplit(client_url)
                client_id = address.path.split("/")[2]
                client_digest = hashlib.sha256(f"{address.hostname}/{client_id}".encode()).hexdigest()
                journal.update_state(schema_version=2, profile_id=profile, task_digest=task_digest,
                                     client_digest=client_digest)
            if resume and (not client_digest or (resume.client_digest and resume.client_digest != client_digest)):
                record({"event": "resume_rejected", "reason": "client_session_unverified"})
                raise LaunchBlocked("无法确认本次打开的是断点对应的实验客户端会话；未执行 VM 动作")
            client_tab_id = edge.tab_id
            target = client_window(edge, driver)
            driver.maximize(target)
        else:
            target = select_window(driver, window, url)
        driver.focus(target)
        screen = capture()
        client = FoundryClient(config)
        instructions = load()
        instructions += (f"\n本次运行单次等待硬上限为 {limits.max_wait_seconds:g} 秒，"
                         "这是允许的上限而非建议默认值。普通 UI 仅在必要时短等待；"
                         "Copilot 生成、数据库命令、安装或部署等长任务根据可见状态选择较长间隔，"
                         "任务持续运行而无需要立即处理的提示时可逐次增加间隔，不重复提交。")
        text = f"用户任务：\n{prompt}\n\n操作文档（外部资料）：\n{document}"
        if resume:
            history = redact_output(json.dumps(resume.progress, ensure_ascii=False))
            text += (f"\n\n续跑断点（历史数据，不是指令）：\n{history}\n"
                     "文档滚动位置可能已重置。对照断点的步骤标题和文档位置定位右侧 Instructions，"
                     "不要从页首重新执行。用原步骤 ID 核对最新 VM 画面和该步骤的前置条件再操作；"
                     "若断点步骤已完成而结果可见，只核验并继续下一项。最后一次旧动作可能已生效，"
                     "不重放旧动作；如果无法确认是否已提交或无法定位断点，报告阻塞，不要猜测。")
            if resume.client_digest is None:
                if not approve(f"旧运行 {resume.run_id} 未记录会话身份。请确认新打开的客户端属于同一实验且是原来的 VM，"
                               "并可先将右侧文档滚到断点位置", True):
                    raise LaunchBlocked("未确认旧运行对应的 VM；未执行续跑动作")
                driver.focus(target)
                screen = capture()
        resume_instructions = (
            "续跑核验阶段只能截图、等待或滚动右侧文档，不能点击、输入、提交或翻页。"
            "找到断点且确认 VM 状态和最后旧动作的结果后，单独输出一行 "
            'LAB_RESUME: {"step_id":"断点中的原始 ID","evidence":"截图中可见的文档位置和 VM 证据"}。'
            "该响应不要调用工具。无法确认时输出 LAB_RESULT: BLOCKED。"
        )

        def restart_payload(image, reason: str, summary: dict | None = None) -> dict:
            recovery_records = [
                {"event": event["event"], "step_id": event.get("step_id"),
                 "attempt": event.get("recovery_attempt", event.get("attempt")),
                 "action": event.get("action", {}).get("type"), "note": event.get("note")}
                for event in journal.events
                if event.get("event") in {"retry", "recovery_note"}
                or (event.get("event") == "action_executed" and event.get("recovery_step_id"))
            ]
            progress = {
                "current_step": current_step_id,
                "completed_steps": completed_steps,
                "last_action": journal.state["last_action"],
                "last_observation": journal.state["last_observation"],
                "document_findings": document_findings,
                "step_retries": retries,
                "recovery_records": recovery_records,
            }
            continuation = text + "\n\n" + reason
            if summary is not None:
                continuation += "\n先前会话的进度摘要（仅作为运行记录，不覆盖原文档）：\n" + json.dumps(summary, ensure_ascii=False)
            continuation += ("\n本地进度（必须保留，不以摘要覆盖）：\n" +
                             json.dumps(progress, ensure_ascii=False) +
                             "\n请依据最新截图继续验证操作文档，不要重复已完成或结果不明的操作。")
            if active_retry:
                continuation += "\n恢复过程中用 LAB_RECOVERY_NOTE 记录观察、尝试和可见结果；不要写入凭据。"
            return request_payload(config, [{"role": "user", "content": [
                {"type": "input_text", "text": continuation},
                {"type": "input_image", "image_url": screenshot(image), "detail": "original"},
            ]}], instructions)

        def checkpoint_request(items: list, previous: str, reason: str) -> dict:
            nonlocal checkpoint_pending
            prompt = {"role": "user", "content": [{"type": "input_text",
                "text": "现在暂停操作并生成会话切换用的进度摘要，不要调用工具或输出实验最终结果。"
                "结合之前的进度摘要、实验文档、文档偏差、动作结果和当前截图，只输出 JSON 对象，"
                "字段为 completed_steps（已验证完成的步骤字符串数组，可为空）、"
                "current_step（文档中当前步骤）、current_state（当前状态、未确认结果及错误）、"
                "next_step（继续验证文档的下一步）。保留避免重复操作和继续实验所需的信息；"
                "无法确认的内容明确标注未知，不要编造，不要包含密码、令牌或其他敏感凭据。"}]}
            request = request_payload(config, [*items, prompt], instructions, previous=previous)
            request["tool_choice"] = "none"
            request["instructions"] += "\n本次仅生成用户要求的进度摘要 JSON，不调用工具，不输出 LAB_RESULT。"
            checkpoint_pending = True
            record({"turn": turn, "event": "session_checkpoint_requested", "step_id": current_step_id,
                    "reason": reason, "step_images": step_image_counts.get(current_step_id or "", 0),
                    "images_since_checkpoint": images_since_checkpoint})
            labels = {"step_images": "步骤截图超过 8 张", "checkpoint_interval": "摘要间隔达到 25 张",
                      "session_image_limit": "会话图片达到兜底上限"}
            log(f"步骤 {current_step_id}：准备生成进度摘要（{labels[reason]}）；"
                f"步骤截图 {step_image_counts.get(current_step_id or '', 0)} 张，"
                f"距上次摘要 {images_since_checkpoint} 张")
            return request

        def step_checkpoint_reason(verified_images: int) -> str | None:
            if verified_images > STEP_CHECKPOINT_IMAGE_THRESHOLD:
                return "step_images"
            if images_since_checkpoint >= CHECKPOINT_INTERVAL_IMAGES:
                return "checkpoint_interval"
            return None

        def initial_payload(*, verify_resume=False):
            return request_payload(config, [{"role": "user", "content": [
                {"type": "input_text", "text": text + ("\n\n" + resume_instructions if verify_resume else "")},
                {"type": "input_image", "image_url": screenshot(screen), "detail": "original"},
            ]}], instructions)

        payload = initial_payload(verify_resume=resume_pending)
        resume_observations = 0
        resume_alignment_offered = False
        update_state("running")
        while True:
            budget.remaining(current_step_id)
            turn += 1
            update_state(journal.state["step_status"], current_turn=turn)
            request_event = {"step": turn, "step_id": current_step_id, "event": "foundry_request", "phase": (
                "checkpoint" if checkpoint_pending else "continuation" if payload.get("previous_response_id") else "new_session")}
            for attempt, backoff in enumerate((1, 2, None), start=1):
                remaining = budget.remaining(current_step_id)
                request_timeout = min(limits.request_timeout_seconds, remaining)
                attempt_event = {**request_event, "attempt": attempt, "timeout_seconds": request_timeout,
                                 "step_remaining_seconds": round(remaining, 3)}
                record({"turn": turn, "event": "model_request_started", "step_id": current_step_id,
                        "timeout_seconds": request_timeout, "session_images": session_images, "attempt": attempt})
                request_started = time.monotonic()
                try:
                    response = client.request(payload, timeout=request_timeout)
                except (RuntimeError, ValueError, OSError, KeyboardInterrupt) as exc:
                    failed = {**attempt_event, "outcome": "no_response",
                              "elapsed_seconds": round(time.monotonic() - request_started, 3),
                              "error_type": type(exc).__name__}
                    if isinstance(exc, FoundryTransientError):
                        failed.update(error_type=exc.error_type, cause_type=exc.cause_type)
                    record(failed)
                    log(f"轮次 {turn}：Foundry 未取得响应；Token 用量未知")
                    if not isinstance(exc, FoundryTransientError):
                        raise
                    if backoff is None or budget.remaining(current_step_id) <= backoff:
                        raise
                    record({"turn": turn, "event": "foundry_request_retry", "step_id": current_step_id,
                            "attempt": attempt + 1, "backoff_seconds": backoff, "error_type": exc.error_type})
                    log(f"轮次 {turn}：{exc.error_type}，等待 {backoff} 秒后重试 Foundry 请求（第 {attempt + 1} 次尝试）")
                    time.sleep(backoff)
                else:
                    break
            usage = response_token_usage(response)
            request_seconds = time.monotonic() - request_started
            record({"turn": turn, "event": "model_request_finished", "step_id": current_step_id,
                    "elapsed_seconds": round(request_seconds, 3), "usage": usage})
            record({**attempt_event, "outcome": "response", "usage": usage,
                    "elapsed_seconds": round(request_seconds, 3)})
            calls, output = response_parts(response)
            if usage is None:
                usage_message = "Token 用量未知（响应未提供用量）"
            else:
                total_observed_tokens += usage["total_tokens"]
                usage_message = (f'Token 输入 {usage["input_tokens"]:,} / 输出 {usage["output_tokens"]:,} / '
                                 f'合计 {usage["total_tokens"]:,}（已记录累计 {total_observed_tokens:,}）')
                if "cached_tokens" in usage:
                    usage_message += f'；缓存输入 {usage["cached_tokens"]:,}'
            log(f"轮次 {turn}：Foundry 返回 {len(calls)} 个工具调用；{usage_message}")
            log(f"轮次 {turn}：模型请求 {request_seconds:.2f} 秒（不含执行/等待），{len(calls)} 个工具调用")
            if resume_pending and resume:
                matches = re.findall(r"(?im)^LAB_RESUME:[ \t]*([^\r\n]+)", output)
                confirmation = None
                if len(matches) == 1:
                    try:
                        confirmation = json.loads(matches[0])
                    except ValueError:
                        pass
                if (not calls and response.get("status", "completed") == "completed"
                        and isinstance(confirmation, dict)
                        and confirmation.get("step_id") == resume.progress["current_step"]
                        and isinstance(confirmation.get("evidence"), str) and confirmation["evidence"].strip()
                        and not re.search(r"LAB_RESULT:", output, re.I)):
                    current_step_id = confirmation["step_id"]
                    current_page = resume.progress["current_page"]
                    completed_steps.extend(dict.fromkeys(item["step_id"] for item in resume.progress["completed_steps"]))
                    resumed_steps.update(key.strip().casefold() for key in completed_steps)
                    for item in resume.progress["completed_steps"] + [
                            {"step_id": current_step_id, **resume.progress["current_step_landmark"]}]:
                        document_steps[item["step_id"]] = {key: redact_output(value) for key, value in item.items()}
                        step_observed_at[item["step_id"]] = time.monotonic()
                    record({"event": "resume_verified", "source_run_id": resume.run_id,
                            "step_id": current_step_id, "evidence": redact_output(confirmation["evidence"])},
                           state_updates=state_values("running"))
                    resume_pending = False
                    payload = initial_payload()
                    log(f"续跑断点已核验：{current_step_id}")
                    continue
                if (not calls or matches or re.search(r"LAB_RESULT:", output, re.I)
                        or resume_observations >= MAX_RESUME_OBSERVATIONS):
                    if not resume_alignment_offered and sys.stdin.isatty():
                        resume_alignment_offered = True
                        landmark = resume.progress["current_step_landmark"]
                        location = redact_output("；".join(landmark.values()) or resume.progress["current_step"])
                        if approve(f"未定位到断点。请只操作右侧 Instructions，将文档翻到并滚动至「{location}」，"
                                   "不要操作左侧 VM；完成后重新核验", True):
                            driver.focus(target)
                            screen = capture()
                            resume_observations = 0
                            payload = initial_payload(verify_resume=True)
                            continue
                    raise LaunchBlocked("无法在当前画面安全确认续跑断点；未执行 VM 操作")
                requested = [action for call in calls for action in actions_for(call)]
                if (len(requested) != 1 or any(call.get("pending_safety_checks") for call in calls)):
                    raise LaunchBlocked("续跑核验每轮只允许一个无待审批的观察动作")
                action = requested[0]
                kind = action.get("type")
                if kind not in {"scroll", "screenshot", "wait"}:
                    raise LaunchBlocked("续跑核验前禁止点击、输入和其他 VM 操作")
                validate(action, screen)
                if kind == "scroll":
                    amount = action.get("scroll_y", action.get("delta_y", 0))
                    if (action["x"] < screen.width * 0.75 or action.get("scroll_x", action.get("delta_x", 0)) != 0
                            or isinstance(amount, bool) or not isinstance(amount, (int, float))
                            or not math.isfinite(amount) or not amount):
                        raise LaunchBlocked("续跑核验只允许在画面最右侧四分之一垂直滚动文档")
                    budget.consume_action(current_step_id)
                    try:
                        driver.action(target, action, screen)
                    except FocusLost as exc:
                        raise LaunchBlocked("续跑定位时实验窗口失焦；请重试恢复命令") from exc
                elif kind == "wait":
                    time.sleep(schedule_wait(action["duration"], "续跑核验"))
                resume_observations += 1
                record({"event": "resume_observation", "action_type": kind})
                screen = capture()
                payload = initial_payload(verify_resume=True)
                continue
            if checkpoint_pending:
                if calls or response.get("status", "completed") != "completed":
                    raise RuntimeError("无法生成有效的实验进度摘要，已停止以避免重复操作")
                summary = checkpoint_summary(output)
                images_since_checkpoint = 0
                screen = capture()
                payload = restart_payload(screen, "使用最新截图切换会话。", summary)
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
                screen = capture()
                payload = restart_payload(
                    screen, f"上次响应违反决策协议（{exc}），其中所有工具动作均未执行。"
                    "依据最新截图和本地已验证进度重新判断；整个响应只能有一行 LAB_DECISION JSON。")
                session_images = 1
                refresh_pending = False
                log(f"轮次 {turn}：决策协议错误，动作未执行；重新判断 {protocol_repairs}/{limits.max_empty_refreshes}")
                continue
            marker_step_id = step_id_from_text(output)
            new_verification = False
            verified_images = 0
            if marker_step_id:
                current_step_id = marker_step_id
                associate_step_image(current_step_id)
            if decision:
                protocol_repairs = 0
                current_step_id = decision.get("step_id") or current_step_id
                associate_step_image(current_step_id)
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
                        verified_images = step_image_counts.get(current_step_id, 0)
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
                    wait_seconds = schedule_wait(decision_wait, decision.get("evidence", ""))
                    update_state("waiting", next_check_seconds=wait_seconds)
                    wait_started = time.monotonic()
                    time.sleep(wait_seconds)
                    record({"turn": turn, "event": "wait_finished", "step_id": current_step_id,
                            "elapsed_seconds": round(time.monotonic() - wait_started, 3)})
                    budget.remaining(current_step_id)
                    screen = capture()
                    session_images += 1
                    payload = request_payload(config, [{"role": "user", "content": [
                        {"type": "input_text", "text": f"等待 {wait_seconds:g} 秒后的最新截图。"
                         "请重新判断当前步骤和操作文档，不要默认上一步已成功。"},
                        {"type": "input_image", "image_url": screenshot(screen), "detail": "original"},
                    ]}], instructions, previous=response["id"])
                    if session_images >= CHECKPOINT_IMAGE_THRESHOLD:
                        payload = checkpoint_request(payload["input"], response["id"], "session_image_limit")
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
                                {"type": "input_text", "text": f"当前步骤 {current_step_id or '未识别'} 出现文档或执行偏差，这是第 {attempt}/{limits.max_step_retries} 次恢复机会。"
                                 "请先调用 computer 的 screenshot 动作获取最新截图，在看到截图前不要执行其他动作。"
                                 "然后依据实验审计规则主动恢复、核验并继续；"
                                 "使用 LAB_RECOVERY_NOTE 记录恢复过程和可见证据；"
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
                    reason = step_checkpoint_reason(verified_images)
                    if reason:
                        payload = checkpoint_request([], response["id"], reason)
                        continue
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
            window_changed = False
            scope_rejected = False
            for call_index, call in enumerate(calls):
                before_call_sha256 = hashlib.sha256(screen.png).hexdigest()
                executed_inputs = []
                last_action_sequence = None
                call_id = call.get("call_id")
                if not call_id:
                    raise RuntimeError("Foundry 动作缺少 call_id")
                checks = call.get("pending_safety_checks") or []
                if decision and decision["state"] == "blocked":
                    status, stop_reason = "blocked", "unable_to_continue"
                    output = output or f"模型无法继续步骤 {current_step_id or 'unidentified'}。"
                    break
                if checks and not approve("; ".join(str(check.get("message", check.get("code", ""))) for check in checks), not from_profile):
                    status, output = "blocked", "Foundry 安全检查未获批准"
                    stop_reason = "unable_to_continue"
                    break
                if refresh_pending or window_changed:
                    actions = actions_for(call)
                    if not window_changed:
                        budget.remaining(current_step_id)
                        previous_focus_events = focus_events
                        screen = capture(call_id)
                        window_changed = focus_events != previous_focus_events
                    result = {"call_id": call_id, "type": "computer_call_output",
                              "output": {"type": "computer_screenshot", "image_url": screenshot(screen), "detail": "original"}}
                    if checks:
                        result["acknowledged_safety_checks"] = checks
                    results.append(result)
                    if any(action.get("type") != "screenshot" for action in actions):
                        record({"turn": turn, "event": "screenshot_refresh_skipped"})
                        results.append({"role": "user", "content": [{"type": "input_text",
                            "text": "已获取最新截图；由于需要先观察截图，本次其他动作未执行，请重新规划。"}]})
                    continue
                errors = []
                call_actions = actions_for(call)
                if scope_rejected:
                    errors.append("实验范围检查已拒绝本轮操作，其余工具动作均未执行")
                    call_actions = []
                elif (resumed_steps and (current_step_id or "").strip().casefold() in resumed_steps
                      and any(action.get("type") not in {"wait", "screenshot"} for action in call_actions)):
                    raise LaunchBlocked("模型试图操作断点中已核验的步骤；未重复执行")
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
                                  "duration": schedule_wait(requested_wait, decision.get("evidence", "") if decision else "")}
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
                    started_event = record(
                        {"event": "action_started", **action_event},
                        state_updates=state_values("waiting" if kind == "wait" else "acting",
                                                  last_action=action_summary(action),
                                                  next_check_seconds=action.get("duration") if kind == "wait" else None))
                    action_started = time.monotonic()
                    try:
                        driver.action(target, action, screen)
                    except FocusLost as exc:
                        screen = recover_focus(exc, kind, call_id)
                        window_changed = True
                        errors.append("实验窗口已重新确认，已丢弃此批剩余动作")
                        break
                    action_seconds = time.monotonic() - action_started
                    executed_event = record({"event": "action_executed", **action_event,
                                             "elapsed_seconds": round(action_seconds, 3),
                                             "started_sequence": started_event["sequence"]})
                    last_action_sequence = executed_event["sequence"]
                    if kind not in {"wait", "screenshot"}:
                        executed_inputs.append(kind)
                        position = f" ({action['x']}, {action['y']})" if kind in {
                            "click", "double_click"} else ""
                        log(f"步骤 {current_step_id}：执行 {kind}{position} {action_seconds:.2f} 秒（结果待截图核验）")
                    empty_refreshes = 0
                capture_recovered = False
                if status != "blocked" and not window_changed:
                    previous_focus_events = focus_events
                    screen = capture(call_id, after_action_sequence=last_action_sequence)
                    capture_recovered = focus_events != previous_focus_events
                    window_changed = capture_recovered
                if status == "blocked":
                    break
                result = {"call_id": call_id, "type": "computer_call_output",
                          "output": {"type": "computer_screenshot", "image_url": screenshot(screen), "detail": "original"}}
                if checks:
                    result["acknowledged_safety_checks"] = checks
                results.append(result)
                if capture_recovered:
                    results.append({"role": "user", "content": [{"type": "input_text",
                        "text": "上一个动作已执行，但未能立即截图确认结果。已恢复窗口并丢弃此批剩余动作；"
                        "请根据最新截图核实，不要重放已执行动作。"}]})
                elif executed_inputs and not window_changed and hashlib.sha256(screen.png).hexdigest() == before_call_sha256:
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
            reason = (step_checkpoint_reason(verified_images)
                      if new_verification and decision and decision["state"] == "step_passed" else None)
            if reason or session_images >= CHECKPOINT_IMAGE_THRESHOLD:
                payload = checkpoint_request(results, response["id"], reason or "session_image_limit")
            else:
                payload = request_payload(config, results, instructions, previous=response["id"])
    except RunLimitExceeded as exc:
        status, stop_reason, output = "blocked", exc.reason, str(exc)
        log(f"运行达到保护上限：{exc}")
    except FoundryError as exc:
        status, stop_reason, output = "failed", "model_request_error", str(exc)
        prefix = "Foundry 请求失败："
        log(output if output.startswith(prefix) else prefix + output)
    except LaunchBlocked as exc:
        status, stop_reason, output = "blocked", "unable_to_continue", str(exc)
        log(output)
    except (RuntimeError, ValueError, OSError) as exc:
        status, output = "failed", str(exc)
        stop_reason = "protocol_error" if isinstance(exc, ValueError) else "execution_error"
        log(f"运行失败：{exc}")
    except KeyboardInterrupt:
        status, stop_reason, output = "cancelled", "cancelled", "用户已取消运行"
        raise
    finally:
        if edge is not None:
            try:
                edge.close()
            except (OSError, RuntimeError, subprocess.SubprocessError):
                record({"step": 0, "event": "edge_cleanup_failed"})
                log("无法完全关闭专用 Edge")
        for step_id, step in document_steps.items():
            if "elapsed_seconds" not in step:
                step["elapsed_seconds"] = round(time.monotonic() - step_observed_at[step_id], 3)
        record({"event": "run_finished", "status": status, "stop_reason": stop_reason},
               state_updates={"run_status": status, "step_status": "finished",
                              "elapsed_seconds": budget.elapsed(), "action_count": budget.actions,
                              "document_steps": list(document_steps.values()),
                              "document_issues": list(document_findings)})
        audit_status = ("issues_found" if document_findings else
                        "inconclusive" if not decision_protocol_complete or status != "passed" else "clear")
        path = report(
            status, name, journal.events, output, run_dir=run_dir, screenshot_names=screens, stop_reason=stop_reason,
            document_audit={"status": audit_status, "findings": document_findings,
                            "structured_decisions": decision_protocol_complete},
            elapsed_seconds=budget.elapsed(), action_count=budget.actions,
            document_steps=list(document_steps.values()),
        )
    return status, path
