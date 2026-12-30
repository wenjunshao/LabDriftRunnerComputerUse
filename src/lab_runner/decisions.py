import json
import math
import re


DECISION_STATES = {
    "acting", "loading", "uncertain", "document_mismatch", "recovering",
    "step_passed", "completed", "blocked",
}


def parse_decision(text: str) -> dict | None:
    matches = re.findall(r"(?im)^[ \t]*LAB_DECISION:[ \t]*([^\r\n]*)\r?$", text)
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("模型必须只输出一个 LAB_DECISION")
    try:
        decision = json.loads(matches[0])
    except json.JSONDecodeError as exc:
        raise ValueError("LAB_DECISION 不是有效 JSON") from exc
    if (not isinstance(decision, dict) or not isinstance(decision.get("state"), str)
            or decision["state"] not in DECISION_STATES):
        raise ValueError("LAB_DECISION 缺少有效的 state")
    for field in ("step_id", "evidence", "current_page", "step_title", "document_location"):
        value = decision.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"LAB_DECISION 的 {field} 必须是非空字符串")
    if decision["state"] == "step_passed" and (
            not decision.get("step_id") or not decision.get("evidence")):
        raise ValueError("step_passed 必须提供步骤 ID 和可见证据")
    if decision.get("state") == "loading" or "wait_seconds" in decision:
        seconds = decision.get("wait_seconds")
        if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds) or seconds <= 0):
            raise ValueError("等待决策必须提供有限正数 wait_seconds")
    issue = decision.get("document_issue")
    if decision.get("state") == "document_mismatch":
        if not isinstance(issue, dict):
            raise ValueError("document_mismatch 必须提供 document_issue 对象")
        for field in ("category", "expected", "observed", "suggested_correction"):
            if not isinstance(issue.get(field), str) or not issue[field].strip():
                raise ValueError(f"document_issue 缺少 {field}")
    return decision


def step_id_from_text(text: str) -> str | None:
    match = re.search(r"(?im)^[ \t]*LAB_STEP_ID[ \t]*:[ \t]*([^\r\n]+)", text)
    return match.group(1).strip().casefold() if match else None
