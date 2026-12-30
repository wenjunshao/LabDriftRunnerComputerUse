import json
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable


MAX_WAIT_SECONDS = 120
DEFAULT_BUILD_TIMEOUT_SECONDS = 1800


class RunLimitExceeded(RuntimeError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class RunLimits:
    step_timeout_seconds: float = 900
    request_timeout_seconds: float = 120
    max_wait_seconds: float = MAX_WAIT_SECONDS
    max_actions: int = 500
    max_actions_per_step: int = 100
    max_step_retries: int = 3
    max_empty_refreshes: int = 3
    build_timeout_seconds: float = DEFAULT_BUILD_TIMEOUT_SECONDS

    def __post_init__(self):
        for name in ("step_timeout_seconds", "request_timeout_seconds", "max_wait_seconds", "build_timeout_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} 必须是有限正数")
        for name in ("max_actions", "max_actions_per_step"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} 必须是正整数")
        for name in ("max_step_retries", "max_empty_refreshes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} 必须是非负整数")
        if self.max_wait_seconds > MAX_WAIT_SECONDS:
            raise ValueError(f"max_wait_seconds 不能超过 Windows 驱动的 {MAX_WAIT_SECONDS} 秒上限")


class RunBudget:
    def __init__(self, limits: RunLimits, clock: Callable[[], float] = time.monotonic):
        self.limits = limits
        self.clock = clock
        self.started = clock()
        self.step_started: dict[str, float] = {}
        self.step_actions: dict[str, int] = {}
        self.actions = 0
        self.active_step_key: str | None = None
        self.awaiting_next_step = False
        self.completed_step_key: str | None = None
        self.transition_started: float | None = None

    @staticmethod
    def _key(step_id: str | None) -> str:
        return step_id.strip().casefold() if step_id else "unidentified"

    def begin_step(self, step_id: str | None) -> None:
        key = self._key(step_id)
        if self.awaiting_next_step and key != self.completed_step_key:
            self.active_step_key = key
            self.awaiting_next_step = False
        elif self.active_step_key == "unidentified" and key != "unidentified":
            self.active_step_key = key
            self.step_started.setdefault(key, self.step_started["unidentified"])
            self.step_actions[key] = self.step_actions.get(key, 0) + self.step_actions.pop("unidentified", 0)
        self.remaining(step_id)

    def remaining(self, step_id: str | None) -> float:
        now = self.clock()
        if self.awaiting_next_step:
            assert self.transition_started is not None
            remaining = self.limits.step_timeout_seconds - (now - self.transition_started)
            if remaining <= 0:
                raise RunLimitExceeded("step_timeout", "等待下一步骤的时限已耗尽")
            return remaining
        if self.active_step_key is None:
            self.active_step_key = self._key(step_id)
        key = self.active_step_key
        self.step_started.setdefault(key, now)
        step_remaining = self.limits.step_timeout_seconds - (now - self.step_started[key])
        if step_remaining <= 0:
            raise RunLimitExceeded("step_timeout", f"步骤 {key} 的时限已耗尽")
        return step_remaining

    def request_timeout(self, step_id: str | None) -> float:
        return min(self.limits.request_timeout_seconds, self.remaining(step_id))

    def wait_duration(self, requested: object, step_id: str | None) -> float:
        if (isinstance(requested, bool) or not isinstance(requested, (int, float))
                or not math.isfinite(requested) or requested <= 0):
            raise ValueError("AI 等待时间必须是有限正数")
        return min(float(requested), self.limits.max_wait_seconds, self.remaining(step_id))

    def consume_action(self, step_id: str | None) -> None:
        self.remaining(step_id)
        key = self.active_step_key
        if self.actions >= self.limits.max_actions:
            raise RunLimitExceeded("budget_exhausted", "实验动作预算已耗尽")
        if key is not None and self.step_actions.get(key, 0) >= self.limits.max_actions_per_step:
            raise RunLimitExceeded("budget_exhausted", f"步骤 {key} 的动作预算已耗尽")
        self.actions += 1
        if key is not None:
            self.step_actions[key] = self.step_actions.get(key, 0) + 1

    def mark_step_completed(self, step_id: str | None) -> None:
        self.completed_step_key = self._key(step_id)
        self.active_step_key = None
        self.awaiting_next_step = True
        self.transition_started = self.clock()

    def elapsed(self) -> float:
        return max(0.0, self.clock() - self.started)


@dataclass(frozen=True)
class ResumeCheckpoint:
    run_id: str
    profile_id: str | None
    task_digest: str | None
    client_digest: str | None
    progress: dict

    @classmethod
    def load(cls, root: Path, run_id: str) -> "ResumeCheckpoint":
        if not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", run_id):
            raise ValueError("--resume 必须指定有效的运行 ID")
        try:
            state = json.loads((root / run_id / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"无法读取运行 {run_id} 的续跑断点") from exc
        if (not isinstance(state, dict) or state.get("schema_version") not in (1, 2)
                or state.get("run_id") != run_id or state.get("run_status") not in {"failed", "blocked", "cancelled"}):
            raise ValueError("断点格式无效，或来源运行尚未结束或已通过")
        step, completed = state.get("current_step_id"), state.get("completed_steps")
        if (not isinstance(step, str) or not step.strip() or not isinstance(completed, list)
                or not all(isinstance(key, str) and key.strip() for key in completed)):
            raise ValueError("该运行没有可用的步骤断点")

        steps = state.get("document_steps")
        landmarks = {}
        if isinstance(steps, list):
            for item in steps:
                if not isinstance(item, dict) or not isinstance(item.get("step_id"), str):
                    continue
                landmarks[item["step_id"]] = {
                    key: item[key] for key in ("step_title", "document_location")
                    if isinstance(item.get(key), str)
                }
        action = state.get("last_action")
        progress = {
            "current_step": step,
            "current_step_landmark": landmarks.get(step, {}),
            "current_page": state.get("current_page") if isinstance(state.get("current_page"), str) else None,
            "completed_steps": [{"step_id": key, **landmarks.get(key, {})} for key in completed],
            "last_action_type": action.get("type") if isinstance(action, dict) and isinstance(action.get("type"), str) else None,
        }
        identity = None, None, None
        if state["schema_version"] == 2:
            identity = tuple(state.get(key) for key in ("profile_id", "task_digest", "client_digest"))
            if (not isinstance(identity[0], str) or not re.fullmatch(r"[0-9]+", identity[0])
                    or not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                               for value in identity[1:])):
                raise ValueError("该运行没有有效的 LabProfile 续跑身份")
        return cls(run_id, *identity, progress)


class RunJournal:
    def __init__(self, run_dir: Path):
        self.run_dir = run_dir
        self.path = run_dir / "events.jsonl"
        self.state_path = run_dir / "state.json"
        self.events: list[dict] = []
        self.state = {
            "schema_version": 1,
            "run_id": run_dir.name,
            "run_status": "created",
            "current_page": None,
            "current_step_id": None,
            "step_status": "created",
            "last_action": None,
            "last_observation": None,
            "retry_count": 0,
            "next_check_seconds": None,
            "completed_steps": [],
            "document_findings": 0,
            "last_event_sequence": 0,
        }
        self._write_state()

    def record(self, event: dict, *, state_updates: dict | None = None) -> dict:
        entry = {
            "sequence": len(self.events) + 1,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **event,
        }
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.events.append(entry)
        if state_updates:
            self.state.update(state_updates)
        self.state["last_event_sequence"] = entry["sequence"]
        self.state["updated_at"] = entry["timestamp"]
        self._write_state()
        return entry

    def update_state(self, **values) -> None:
        self.state.update(values)
        self.state["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._write_state()

    def _write_state(self) -> None:
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, self.state_path)
