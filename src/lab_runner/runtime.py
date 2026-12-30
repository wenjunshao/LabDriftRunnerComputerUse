import json
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable


MAX_WAIT_SECONDS = 120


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

    def __post_init__(self):
        for name in ("step_timeout_seconds", "request_timeout_seconds", "max_wait_seconds"):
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
