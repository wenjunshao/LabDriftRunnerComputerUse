from collections import Counter
from datetime import datetime, timezone
from html import escape


STATUS = {"passed": "通过", "failed": "失败", "blocked": "受阻", "cancelled": "已取消"}
EVENT = {
    "edge_command_diagnostic": "Edge 命令故障诊断",
    "navigation_ack_timeout": "导航回执超时，继续观察页面（未重复导航）",
    "run_started": "开始运行", "run_finished": "运行结束", "startup_observation": "检查启动页面",
    "foundry_request": "Foundry 请求", "foundry_request_retry": "计划重试 Foundry 请求",
    "launch_attempt": "准备启动实验", "launch_clicked": "已点击 Launch", "lab_client_ready": "实验客户端已就绪",
    "launch_tab_foregrounded": "已切换到 Launch 后打开的新标签页",
    "entra_login_clicked": "已点击 Entra 登录", "entra_account_selected": "已选择登录账号",
    "entra_account_denied": "登录账号被拒绝", "entra_picker_waiting_for_account": "等待可选账号",
    "entra_picker_unavailable": "账号选择器不可用", "entra_picker_duplicate_account": "发现重复账号",
    "entra_picker_obstructed": "账号选项被遮挡", "entra_picker_timeout": "等待账号选择超时",
    "action_started": "开始动作", "action_executed": "已执行动作", "action_not_executed": "动作未执行",
    "focus_lost": "浏览器失焦", "lab_window_recovered": "已恢复实验窗口", "retry": "重试",
    "recovery_note": "恢复说明", "session_checkpoint": "保存会话进度", "edge_cleanup_failed": "浏览器清理失败",
    "screenshot_refresh_skipped": "跳过截图刷新", "recovery_screenshot_waiting": "等待恢复截图",
    "recovery_plan_waiting": "等待恢复方案", "no_action_refresh": "未收到动作，刷新画面",
}
PAGE = {
    "microsoft_sign_in": "微软登录页", "skillable_sign_in": "Skillable 登录页", "lab_profile": "实验主页",
    "waiting_for_lab_client": "等待实验客户端", "lab_client": "实验客户端", "other_page": "其他页面",
    "no_page": "未找到页面",
}
ACTION = {
    "click": "点击", "double_click": "双击", "drag": "拖拽", "scroll": "滚动", "move": "移动鼠标",
    "type": "输入文字", "keypress": "按键", "wait": "等待", "screenshot": "截图",
}


def local_time(value):
    if not value:
        return "—"
    try:
        if len(value) == 22 and value.endswith("Z") and "-" not in value:
            instant = datetime.strptime(value, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
        else:
            instant = datetime.fromisoformat(value)
    except ValueError:
        return value
    return instant.astimezone().isoformat(sep=" ", timespec="seconds") if instant.tzinfo else value


def event_name(entry):
    event = entry.get("event")
    return EVENT.get(event, event) or (EVENT["action_not_executed"] if "error" in entry else "")


def action_name(entry):
    action = entry.get("action")
    kind = action.get("type") if isinstance(action, dict) else action
    return ACTION.get(kind, kind) or ""


def event_details(entry):
    detail = []
    if entry.get("event") == "edge_command_diagnostic":
        detail.append(f'{entry["method"]}：{entry["outcome"]}，耗时 {entry["elapsed_seconds"]:g} 秒')
        detail.append(f'收到消息 {entry["messages_received"]}，接收超时 {entry["socket_timeouts"]}，'
                      f'非当前命令回执 {entry["unmatched_replies"]}')
        for tab in entry.get("tabs", []):
            target = "当前连接页" if tab["attached"] else "其他页"
            detail.append(f'{target}：{tab["kind"]}' + (
                f' {tab["host"]}（{tab["route"]}）' if tab["kind"] == "web" else ""))
        if entry.get("tab_probe_error"):
            detail.append(f'标签页列表读取失败：{entry["tab_probe_error"]}')
    if entry.get("event") == "foundry_request":
        phase = entry.get("phase")
        detail.append({"new_session": "新会话", "continuation": "续接", "checkpoint": "进度摘要"}.get(phase, phase))
        usage = entry.get("usage")
        if usage is not None:
            detail.append(f'输入 {usage["input_tokens"]:,} / 输出 {usage["output_tokens"]:,} Token')
        else:
            detail.append("未取得响应" if entry.get("outcome") == "no_response" else "响应未提供用量")
    if entry.get("event") == "focus_lost" and "target_hwnd" in entry:
        foreground = entry.get("foreground_hwnd")
        detail.append(f'目标 HWND {entry["target_hwnd"]} / 前台 HWND {foreground if foreground is not None else "未知"}')
        for label, key in (("目标", "target_window"), ("前台", "foreground_window")):
            window = entry.get(key, {})
            identity = [window.get("process"), *(f"{name} {window[field]}" for name, field in
                        (("PID", "pid"), ("类", "class"), ("所属 HWND", "owner_hwnd")) if window.get(field))]
            if any(identity):
                detail.append(f'{label}窗口 ' + " / ".join(filter(None, identity)))
        if "target_window" in entry:
            detail.append(f'目标 URL（启动时确认）：{entry.get("target_url", "未知")}；前台 URL：未知')
    if entry.get("focus_id") is not None:
        detail.append(f'失焦事件 #{entry["focus_id"]}')
    if entry.get("screenshot_role"):
        label = {"before_focus_loss": "失焦前最后有效截图", "after_focus_recovery": "恢复后首张有效截图"}
        detail.append(f'{label[entry["screenshot_role"]]}：{entry["screenshot"]}（{local_time(entry.get("screenshot_at"))}）')
    if "page_type" in entry:
        page = entry["page_type"]
        detail.append(PAGE.get(page, page))
    if "launch_found" in entry:
        detail.append("发现 Launch" if entry["launch_found"] else "未发现 Launch")
    if entry.get("browser_error_page"):
        detail.append("检测到浏览器错误页")
    if client := entry.get("client"):
        phase = {"no_candidate": "尚未识别到客户端页面", "ambiguous": "发现多个客户端候选页",
                 "unconfirmed": "候选页的实时地址尚未确认", "loading": "客户端页面尚未就绪",
                 "denied": "客户端拒绝访问", "ready": "客户端页面已就绪",
                 "building": "实验正在构建，等待进入客户端", "build_page_missing": "等待构建页或客户端重新出现"}
        detail.append(f'{phase[client["state"]]}（{client["timeout_seconds"]:g} 秒时限）')
        origins = {"source": "原页", "new": "新页", "existing": "已有页"}
        for tab in client["tabs"]:
            path = "匹配客户端路径" if tab["matches_client_path"] else (
                "匹配构建页路径" if tab.get("matches_setup_path") else "非客户端路径")
            detail.append(f'{origins[tab["origin"]]} {tab["host"]}：{path}')
    if entry.get("last_reason"):
        reason = entry["last_reason"]
        detail.append(EVENT.get(reason, reason))
    if entry.get("attempt") is not None:
        detail.append(f'第 {entry["attempt"]} 次')
    if "switched" in entry:
        detail.append("切换窗口" if entry["switched"] else "恢复原窗口")
    return detail


def issue_lines(data):
    for issue in data.get("issues", []):
        kind = issue["kind"]
        label = STATUS.get(kind, EVENT.get(kind, kind))
        step = issue.get("last_step")
        last = f"（最后轮次：{step}）" if step is not None else ""
        yield f'{label}：{issue["count"]} 次{last}'


def summarize_tokens(entries):
    requests = [entry for entry in entries if entry.get("event") == "foundry_request"]
    if not requests:
        return None
    usage = [entry["usage"] for entry in requests if entry.get("usage") is not None]
    counts = {"requests": len(requests), "measured": len(usage),
              "no_response": sum(entry.get("outcome") == "no_response" for entry in requests)}
    if usage:
        for key in ("input_tokens", "output_tokens", "total_tokens", "cached_tokens", "reasoning_tokens"):
            values = [item[key] for item in usage if key in item]
            if values:
                counts[key] = sum(values)
                if key in {"cached_tokens", "reasoning_tokens"}:
                    counts[f"{key}_responses"] = len(values)
        peak = max((entry for entry in requests if entry.get("usage") is not None),
                   key=lambda entry: entry["usage"]["input_tokens"])
        counts["peak_input_tokens"] = peak["usage"]["input_tokens"]
        counts["peak_input_step"] = peak["step"]
    return counts


def token_lines(data):
    usage = data.get("token_usage")
    if usage is None:
        return ["没有请求用量记录（旧报告或未发起 Foundry 请求）。"]
    requests, measured, no_response = (usage[key] for key in ("requests", "measured", "no_response"))
    lines = [f"请求 {requests} 次；有用量 {measured} 次，响应未提供用量 {requests - measured - no_response} 次，"
             f"未取得响应 {no_response} 次。"]
    if not measured:
        return lines + ["没有可统计的 Token 数据。"]
    inputs, outputs, total = (usage[key] for key in ("input_tokens", "output_tokens", "total_tokens"))
    share = f"；输入占 {inputs / total:.1%}" if total else ""
    lines.append(f"已记录合计：输入 {inputs:,}，输出 {outputs:,}，总计 {total:,}{share}。")
    lines.append(f'输入峰值：第 {usage["peak_input_step"]} 轮，{usage["peak_input_tokens"]:,} Token。')
    for key, label in (("cached_tokens", "缓存输入"), ("reasoning_tokens", "推理输出")):
        if key in usage:
            lines.append(f'{label}：{usage[key]:,}（已包含在上方合计；{usage[f"{key}_responses"]} 次响应提供此明细）。')
    return lines


def render_log(data):
    status = data["status"]
    entries = data["steps"]
    counts = Counter(action_name(entry) for entry in entries if entry.get("event") == "action_executed")
    lines = [f'实验：{data["experiment"]}  |  结果：{STATUS.get(status, status)}',
             f'开始时间（本地）：{local_time(data["started"])}']
    finished = next((entry for entry in reversed(entries) if entry.get("event") == "run_finished"), None)
    if finished:
        lines.append(f'结束时间（本地）：{local_time(finished.get("timestamp") or finished.get("at"))}')
    lines.extend(["", "问题汇总", *(f"  {line}" for line in issue_lines(data))])
    if lines[-1] == "问题汇总":
        lines.append("  未记录问题")
    if counts:
        breakdown = "、".join(f"{kind} {count} 次" for kind, count in counts.items())
        lines.append(f"已执行动作：{sum(counts.values())} 次（{breakdown}）")
    lines.extend(["", "Foundry Token 用量", *(f"  {line}" for line in token_lines(data))])
    lines.extend(["", "关键时间线（本地）"])
    for entry in entries:
        if entry.get("event") in {"run_started", "run_finished", "action_started", "action_executed", "foundry_request"}:
            continue
        turn = entry.get("turn", entry.get("step"))
        step = f"轮次 {turn}  |  " if turn is not None else ""
        detail = "；".join(filter(None, [event_name(entry), action_name(entry), *event_details(entry)]))
        lines.append(f'  {local_time(entry.get("timestamp") or entry.get("at"))}  |  {step}{detail or "—"}')
    lines.extend(["", "结果说明及截图：report.html",
                  "完整事件、恢复备注及 UTC 原始时间：report.json、events.jsonl（真实运行时实时记录）", ""])
    return "\n".join(lines)


def render_report(data):
    def text(value):
        return escape(str(value), quote=True)

    def image(filename):
        path = text(filename)
        return f'<a href="{path}"><img src="{path}" loading="lazy" alt="{path}"></a>'

    rows, key_rows = [], []
    for step in data["steps"]:
        name = " / ".join(filter(None, (event_name(step), action_name(step)))) or "—"
        detail = [*event_details(step), *(step[key] for key in ("error", "note", "evidence") if step.get(key))]
        stamp = local_time(step.get("timestamp") or step.get("at"))
        row = (f'<tr><td>{text(stamp)}</td><td>{text(step.get("turn", step.get("step", "—")))}</td>'
               f'<td>{text(name)}</td><td>{text("；".join(detail))}</td>'
               f'<td>{image(step["screenshot"]) if step.get("screenshot") else "—"}</td></tr>')
        rows.append(row)
        if step.get("event") not in {"action_started", "action_executed", "foundry_request"}:
            key_rows.append(row)

    def table(items):
        return ('<table><thead><tr><th>时间</th><th>轮次</th><th>动作 / 事件</th><th>说明</th><th>截图</th></tr></thead>'
                f'<tbody>{"".join(items)}</tbody></table>') if items else '<p>无记录</p>'

    issues = ''.join(f'<li>{text(line)}</li>' for line in issue_lines(data)) or '<li>未记录问题</li>'
    screenshots = data.get("screenshots", [])
    gallery = ''.join(image(path) for path in screenshots) or '<p>此运行未保存截图。下次可传 --save-screenshots。</p>'
    log_link = ' · <a href="run.log">简明日志</a> · <a href="events.jsonl">原始事件</a>' if data.get("log") else ''
    status = data['status']
    return f'''<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>实验报告</title>
<style>
body{{font:16px system-ui;margin:2rem auto;padding:0 1rem;max-width:1150px;color:#182330}}
table{{width:100%;border-collapse:collapse}} th,td{{text-align:left;padding:.55em;border-bottom:1px solid #ddd;vertical-align:top}}
tr:nth-child(even){{background:#f5f7fa}} img{{width:150px;max-width:100%;height:auto;margin:.2em}} pre{{white-space:pre-wrap;overflow-wrap:anywhere}}
</style>
<h1>实验报告 · {text(STATUS.get(status, status))}</h1>
<p>{text(data['experiment'])} · 开始时间（本地）：{text(local_time(data['started']))} · <a href="report.json">JSON 报告</a>{log_link}</p>
<h2>结果</h2><pre>{text(data['output'])}</pre>
<h2>问题汇总</h2><ul>{issues}</ul>
<h2>Foundry Token 用量</h2><ul>{''.join(f'<li>{text(line)}</li>' for line in token_lines(data))}</ul>
<h2>关键时间线（本地）</h2>{table(key_rows)}
<details><summary>完整操作时间线（{len(rows)} 条，本地时间）</summary>{table(rows)}</details>
<details><summary>全部截图（{len(screenshots)}）</summary>{gallery}</details>
</html>'''
