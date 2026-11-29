"""Learn from completed, Geely-observed charging sessions, not short samples."""
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite

MAX_SESSIONS = 10
MIN_SESSIONS = 3
MIN_GAIN = 10
MIN_MINUTES = 30
MAX_MINUTES = 1440
MAX_SOC = 90
MAX_PAUSE_SECONDS = 120


def effective_fallback_kw(rated_kw: float) -> float:
    if not isfinite(rated_kw) or not 1 <= rated_kw <= 22:
        raise ValueError("Charger power must be between 1 and 22 kW")
    return rated_kw * (6.5 / 7.0)


def valid_soc(soc):
    return isinstance(soc, (int, float)) and not isinstance(soc, bool) and isfinite(soc) and 0 <= soc <= 100


def aware(at):
    return isinstance(at, datetime) and at.tzinfo is not None and at.utcoffset() is not None


@dataclass
class RateLearner:
    """One observation window per controller-owned home charging session.

    Anchor at first confirmed Geely charging activity; end at last actual SOC
    increase at or below 90%, not at the subsequent STOP verification.
    Commit only when the owner reports target reached and charging stopped.
    In-progress sessions are never restored across HA restart.
    """
    samples: list[dict] = field(default_factory=list)
    session_id: str | None = None
    start_soc: float | None = None
    start_at: datetime | None = None
    last_soc: float | None = None
    end_soc: float | None = None
    end_at: datetime | None = None
    pause_at: datetime | None = None
    blocked_id: str | None = None
    last_rejection: str | None = None

    @property
    def active(self):
        return self.session_id is not None

    def cancel(self, reason, session_id=None):
        self.blocked_id = session_id or self.session_id or self.blocked_id
        self.session_id = None
        self.start_soc = self.start_at = self.last_soc = None
        self.end_soc = self.end_at = self.pause_at = None
        self.last_rejection = reason

    def observe(self, *, session_id, soc, charging, at, soc_at=None, eligible=True):
        if not aware(at):
            raise ValueError("Timestamp must be timezone-aware")
        if not eligible or not valid_soc(soc) or charging is None:
            if self.active:
                self.cancel("Ineligible session or unavailable Geely data", session_id)
            return
        if not session_id or session_id == self.blocked_id:
            return
        if self.active and self.session_id != session_id:
            self.cancel("Previous session did not finish")
        if not self.active:
            if not charging:
                return
            self.session_id = session_id
            self.start_soc = self.last_soc = self.end_soc = float(soc)
            self.start_at = self.end_at = at
            self.pause_at = None
            return
        if at < self.start_at or soc < self.last_soc:
            self.cancel("SOC decreased or clock changed")
            return
        if not charging:
            if self.pause_at is None:
                self.pause_at = at
        elif self.pause_at is not None:
            if self.last_soc < MAX_SOC and (at - self.pause_at).total_seconds() >= MAX_PAUSE_SECONDS:
                self.cancel("Charging interrupted before completion")
                return
            self.pause_at = None
        if soc > self.last_soc:
            self.last_soc = float(soc)
            # Only the battery entity's actual change timestamp is useful.
            # Later power events must not extend a constant SOC endpoint.
            if (soc <= MAX_SOC and aware(soc_at)
                    and self.start_at < soc_at <= at and soc_at > self.end_at):
                self.end_soc = float(soc)
                self.end_at = soc_at

    def finish(self, *, session_id, target_reached):
        if self.session_id != session_id or not self.active:
            return False
        gain = self.end_soc - self.start_soc
        minutes = (self.end_at - self.start_at).total_seconds() / 60
        if not target_reached:
            self.cancel("Session ended before target")
            return False
        if gain < MIN_GAIN or not MIN_MINUTES <= minutes <= MAX_MINUTES:
            self.cancel("Insufficient qualifying SOC gain or duration")
            return False
        rate = gain * 60 / minutes
        if not 0 < rate <= 40:
            self.cancel("Implausible session rate")
            return False
        self.samples.append({
            "session_id": session_id, "start_soc": self.start_soc,
            "end_soc": self.end_soc, "minutes": minutes, "gain": gain,
            "rate": rate, "start_at": self.start_at.isoformat(),
            "end_at": self.end_at.isoformat(),
        })
        del self.samples[:-MAX_SESSIONS]
        self.cancel(None)
        return True

    @property
    def learned_rate(self):
        if len(self.samples) < MIN_SESSIONS:
            return None
        return sum(s["gain"] for s in self.samples) * 60 / sum(s["minutes"] for s in self.samples)

    def to_storage(self):
        return {"sessions": list(self.samples)}

    @classmethod
    def from_storage(cls, payload):
        rows = (payload or {}).get("sessions", [])
        clean = []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    start, end, minutes = row["start_soc"], row["end_soc"], row["minutes"]
                    if not (valid_soc(start) and valid_soc(end) and end <= MAX_SOC
                            and isinstance(minutes, (int, float)) and isfinite(minutes)
                            and MIN_MINUTES <= minutes <= MAX_MINUTES
                            and end - start >= MIN_GAIN):
                        continue
                    gain = end - start
                    rate = gain * 60 / minutes
                    if 0 < rate <= 40:
                        clean.append({**row, "gain": gain, "rate": rate})
                except (KeyError, TypeError, ValueError):
                    continue
        return cls(samples=clean[-MAX_SESSIONS:])
