"""Single exit gate for WeRead requests: shared pacing plus a persisted risk-control pause."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any

from wechat_mp_fetcher import FetcherError, RateLimiter

FIRST_COOLDOWN_SECONDS = 24 * 3600
REPEAT_COOLDOWN_SECONDS = 72 * 3600
REPEAT_WINDOW_SECONDS = 7 * 24 * 3600
RISK_SETTING = "risk_state"


class RiskPausedError(FetcherError):
    """Raised locally, before any request is sent, while risk control is unresolved."""


@dataclass
class RiskState:
    active: bool = False
    triggered_at: int = 0
    until: int = 0
    level: int = 0

    def cooling(self) -> bool:
        return self.active and time.time() < self.until


class RequestGuard:
    def __init__(self, db: Any, min_interval: float) -> None:
        self.db = db
        self._limiter = RateLimiter(min_interval)
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()

    def state(self) -> RiskState:
        raw = self.db.get_setting(RISK_SETTING)
        return RiskState(**json.loads(raw)) if raw else RiskState()

    def trip(self) -> RiskState:
        """Start a cooldown; a trigger during an ongoing cooldown does not extend it."""
        with self._state_lock:
            state = self.state()
            if state.cooling():
                return state
            now = int(time.time())
            repeated = state.level > 0 and now - state.until < REPEAT_WINDOW_SECONDS
            state = RiskState(
                active=True,
                triggered_at=now,
                until=now + (REPEAT_COOLDOWN_SECONDS if repeated else FIRST_COOLDOWN_SECONDS),
                level=state.level + 1 if repeated else 1,
            )
            self._save(state)
            return state

    def resolve(self) -> None:
        """Lift the pause but keep the history, so a prompt relapse gets the longer cooldown."""
        with self._state_lock:
            state = self.state()
            if state.active and not state.cooling():
                state.active = False
                self._save(state)

    def ensure_allowed(self, *, manual: bool = False) -> None:
        """Manual actions may proceed after the cooldown; everything else waits for a good probe."""
        state = self.state()
        if state.cooling():
            until = time.strftime("%Y-%m-%d %H:%M", time.localtime(state.until))
            raise RiskPausedError(f"平台限制了请求，已暂停访问微信读书；最早 {until} 可手动检查一次")
        if state.active and not manual:
            raise RiskPausedError("风控冷却已结束，请先手动同步一个公众号，确认恢复后再继续")

    def wait(self, *, manual: bool = False) -> None:
        with self._send_lock:
            self.ensure_allowed(manual=manual)
            self._limiter.wait()
            self.ensure_allowed(manual=manual)

    def probe(self) -> "ProbeGate":
        return ProbeGate(self)

    def _save(self, state: RiskState) -> None:
        self.db.set_setting(RISK_SETTING, json.dumps(asdict(state)))


class ProbeGate:
    """Lets exactly one request through after the cooldown."""

    def __init__(self, guard: RequestGuard) -> None:
        self._guard = guard
        self._used = False

    def wait(self) -> None:
        if self._used:
            raise RiskPausedError("试探请求只允许发送一次")
        self._used = True
        self._guard.wait(manual=True)
