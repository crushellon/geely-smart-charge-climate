"""Real weekly scheduled Geely climate without charging-switch authority.

Independent slots are allowed regardless of charge cable; charging-linked
comfort follows an enabled vehicle-ready schedule. State is persisted across
HA restart so a previously applied climate session isn't fired repeatedly.
"""
import asyncio
from datetime import datetime, timedelta

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

MANUAL_COMFORT_MAX = timedelta(minutes=30)
MANUAL_OFF_RETRY = timedelta(seconds=60)
MANUAL_OFF_MAX_ATTEMPTS = 3
SCHEDULED_OFF_VERIFY = timedelta(seconds=90)

from .climate_windows import candidate_windows


class ScheduledClimateController:
    def __init__(self, manual):
        self.manual = manual
        self.entry = manual.entry
        self.hass = manual.hass
        self._lock = asyncio.Lock()
        saved = self.entry.options.get("scheduled_climate_session", {})
        self.active = saved if isinstance(saved, dict) and saved.get("active") else None
        self.completed = list(self.entry.options.get("climate_completed_occurrences", []))
        self.manual_override = (
            self.entry.options.get("manual_climate_override", False) is True
        )
        saved_expiry = self.entry.options.get("manual_climate_expires_at")
        try:
            self.manual_expires_at = datetime.fromisoformat(saved_expiry)
            if self.manual_expires_at.tzinfo is None:
                raise ValueError("Timezone missing")
        except (TypeError, ValueError):
            # Previous versions could leave a permanent MANUAL override.
            # Expire such legacy overrides on next startup tick.
            self.manual_expires_at = (
                dt_util.now() if self.manual_override else None
            )
        self._manual_off_retry_at = None
        self._manual_off_attempts = 0
        self._manual_timer_unsub = None
        self.manual_start_check = None
        self._discard_unsent_on_restore = self.entry.options.get("manual_climate_start_unsent") is True
        self.manual_drive_baseline = self.entry.options.get("manual_climate_drive_baseline")
        pending = self.entry.options.get("climate_pending_stop_verification")
        self._pending_stop_verification = (
            pending if isinstance(pending, dict) and pending.get("deadline") else None
        )
        self.suppressed_key = self.entry.options.get("climate_suppressed_occurrence")
        self.status = "RECOVERING" if self.active else "IDLE"
        self.message = (
            "Restored scheduled climate session; no duplicate ON sent"
            if self.active else "Ready for scheduled comfort"
        )

    def _push_climate(self, action, session, success=True):
        notifier = getattr(self.manual, "push", None)
        if notifier is None:
            return
        climate_entity = self.manual.climate.entities.get("climate")
        reading = self.manual._raw(climate_entity)
        notifier.climate_event(
            key=session["key"], action=action, kind=session["kind"],
            setting=session.get("settings"),
            time=session.get("ready_by"),
            vehicle_state=reading, success=success,
        )

    def _arm_manual_expiry(self):
        """Schedule exact cutoff; periodic 15-second tick is fallback.

        An already-expired session is handled on the next normal tick/restore.
        The Home Assistant timer is cancelled and replaced on each press.
        """
        if self._manual_timer_unsub is not None:
            self._manual_timer_unsub()
            self._manual_timer_unsub = None
        if not self.manual_override:
            return
        due = self._manual_off_retry_at or self.manual_expires_at
        if due is None or due <= dt_util.now():
            return

        @callback
        def expire(_now):
            self._manual_timer_unsub = None
            self.hass.async_create_task(self.async_tick())

        self._manual_timer_unsub = async_track_point_in_time(
            self.hass, expire, due
        )

    async def async_shutdown(self):
        """Cancel process timer; persisted deadline survives HA restart."""
        if self._manual_timer_unsub is not None:
            self._manual_timer_unsub()
            self._manual_timer_unsub = None

    async def async_manual_result(self, action, success):
        """Keep auto-OFF even when Geely cloud did not acknowledge manual ON.

        A failed service request can still reach the car asynchronously.
        Immediately clearing the timer on failure could then leave cabin
        climate on indefinitely. The existing 30-minute expiry stays armed.
        """
        if action == "off" or success:
            return
        async with self._lock:
            self.status = "ERROR"
            self.message = (
                "Manual comfort command unconfirmed by Geely; "
                "automatic 30-minute OFF remains armed"
            )
            self.manual._notify()

    def _persist(self, **changes):
        self.manual._save_options(**changes)
        self.manual._notify()

    def _mark_finished(self, key):
        if key and key not in self.completed:
            self.completed.append(key)
            self.completed = self.completed[-35:]
        self._persist(
            scheduled_climate_session={"active": False},
            climate_completed_occurrences=list(self.completed),
        )

    async def async_manual_override(self, action):
        """Manual Cool/Warm/Custom takes priority; Off releases it for later slots."""
        async with self._lock:
            self._manual_override_locked(action)

    def _manual_override_locked(self, action):
        # Do not turn off cabin when a manual command is about to replace
        # scheduled commands. Suppress this occurrence, so an OFF command
        # cannot cause a currently open schedule to immediately restart.
        candidates = candidate_windows(dt_util.now(), self.entry.options)
        key = self.active["key"] if self.active else (
            candidates[0]["key"] if candidates else None
        )
        if key:
            self.suppressed_key = key
        if self.active:
            self._mark_finished(self.active["key"])
            self.active = None
        self.manual_start_check = None
        self._discard_unsent_on_restore = False
        self.manual_drive_baseline = (
            self._parked_mileage(dt_util.now()) if action != "off" else None
        )
        self.manual_override = action != "off"
        self.manual_expires_at = (
            dt_util.now() + MANUAL_COMFORT_MAX
            if self.manual_override else None
        )
        self._manual_off_attempts = 0
        self._manual_off_retry_at = None
        self._arm_manual_expiry()
        self.status = "MANUAL" if self.manual_override else "IDLE"
        self.message = (
            "Manual climate active; automatic OFF in 30 minutes"
            if self.manual_override else
            "Manual climate stopped; future schedules remain enabled"
        )
        self._persist(
            manual_climate_override=self.manual_override,
            manual_climate_drive_baseline=self.manual_drive_baseline,
            manual_climate_start_unsent=False,
            manual_climate_expires_at=(
                self.manual_expires_at.isoformat()
                if self.manual_expires_at is not None else None
            ),
            climate_suppressed_occurrence=self.suppressed_key,
            manual_climate_timeout_error=None,
        )

    def _drive_snapshot(self):
        """Car's own snapshot time, not HA's successful cloud-poll time."""
        battery = getattr(self.manual, "battery", "")
        if not battery.startswith("sensor.") or not battery.endswith("_battery"):
            return None, "", None, None
        stem = battery[:-len("_battery")]
        try:
            reported = datetime.fromisoformat(self.manual._raw(stem + "_car_reported_at"))
            if reported.tzinfo is None:
                reported = None
        except (ValueError, TypeError):
            reported = None
        engine = str(self.manual._raw(stem + "_engine_state")).lower()

        def numeric(suffix):
            try:
                value = float(self.manual._raw(stem + suffix))
                return value if 0 <= value < float("inf") else None
            except (ValueError, TypeError):
                return None

        return reported, engine, numeric("_speed"), numeric("_total_mileage")

    def _parked_mileage(self, now):
        stamp, engine, speed, mileage = self._drive_snapshot()
        if (stamp is not None and timedelta(0) <= now - stamp <= timedelta(minutes=2)
                and engine == "off" and (speed is None or speed == 0)):
            return mileage
        return None

    def _drive_started(self, now, since, baseline=None):
        stamp, engine, speed, mileage = self._drive_snapshot()
        if stamp is None or stamp > now + timedelta(seconds=5):
            return False
        if since is not None and stamp < since:
            return False
        if since is None and now - stamp > timedelta(minutes=2):
            return False
        return (engine == "running" or (speed is not None and speed > 1)
                or (baseline is not None and mileage is not None
                    and mileage > baseline + 0.2))

    def _handoff_to_driver(self, candidates):
        """Release ownership and all delayed writes; do NOT turn cabin OFF."""
        keys = [item["key"] for item in candidates]
        if self.active:
            keys.append(self.active["key"])
        for key in keys:
            if key not in self.completed:
                self.completed.append(key)
        self.completed = self.completed[-35:]
        self.active = None
        self.manual_override = False
        self.manual_expires_at = None
        self.manual_drive_baseline = None
        self.manual_start_check = None
        self._manual_off_attempts = 0
        self._manual_off_retry_at = None
        self._pending_stop_verification = None
        self._arm_manual_expiry()
        self.status = "HANDED_OFF"
        self.message = "Drive detected; preconditioning released without changing driving climate"
        self.manual.climate.status = "HANDED_OFF"
        self.manual.climate.message = self.message
        self._persist(
            scheduled_climate_session={"active": False},
            climate_completed_occurrences=list(self.completed),
            manual_climate_override=False,
            manual_climate_expires_at=None,
            manual_climate_drive_baseline=None,
            manual_climate_start_unsent=False,
            climate_pending_stop_verification=None,
        )

    async def async_manual_command(self, action):
        """Serialize the initial command and verification with climate ownership."""
        async with self._lock:
            now = dt_util.now()
            if action != "off" and (
                    self.entry.options.get("emergency_stop", False)
                    or self.manual._raw("input_boolean.ev_emergency_stop") == "on"):
                self.manual.climate.status = "BLOCKED"
                self.manual.climate.message = "Manual comfort blocked by emergency stop"
                self.manual._notify()
                notifier = getattr(self.manual, "push", None)
                if notifier is not None:
                    notifier.emit(f"manual:climate:blocked:{now.isoformat()}",
                                  "Geely manual comfort blocked", self.manual.climate.message)
                return False
            self._manual_override_locked(action)
            if action != "off" and self._drive_started(now, None):
                # A press immediately after locking can see the last trip's
                # ignition ON. Wait for the next real vehicle report instead
                # of rejecting the request or sending remote climate in-drive.
                self.manual_start_check = {
                    "action": action, "attempts": 0, "last_command": now,
                    "deadline": now + timedelta(minutes=5), "key": now.isoformat(),
                    "refresh_attempts": 0, "last_refresh": None,
                    "accessories_sent": False, "accessories_ok": True,
                }
                self._persist(manual_climate_start_unsent=True)
                self.manual.climate.status = "WAITING_FOR_PARK"
                self.manual.climate.message = "Waiting for Geely to confirm the vehicle has parked"
                self.manual._notify()
                return True
            success = await self.manual.climate.apply(action, cabin_only=action != "off")
            if action != "off":
                finished = dt_util.now()
                self.manual_start_check = {
                    "action": action, "attempts": 1, "last_command": finished,
                    "deadline": min(finished + timedelta(minutes=5), self.manual_expires_at),
                    "key": now.isoformat(),
                    "refresh_attempts": 0, "last_refresh": None,
                    "accessories_sent": False, "accessories_ok": True,
                }
                self.manual.climate.status = "VERIFYING"
                self.manual.climate.message = "Waiting for fresh vehicle preconditioning feedback"
                self.manual._notify()
            return success

    async def _verify_manual_start(self, now, emergency):
        check = self.manual_start_check
        if check is None:
            return
        if emergency:
            if check["attempts"] == 0:
                self._handoff_to_driver([])
            else:
                self.manual_start_check = None
            return
        # Normal parked polling can back off for many minutes. Request a
        # bounded number of explicit read-backs only during a user request.
        # This may wake the car; never poll continuously at idle.
        last_refresh = check["last_refresh"]
        if (check["refresh_attempts"] < 4
                and now < check["deadline"]
                and now - check["last_command"] >= timedelta(seconds=30)
                and (last_refresh is None or now - last_refresh >= timedelta(seconds=60))):
            check["refresh_attempts"] += 1
            check["last_refresh"] = now
            await self.manual.climate.refresh_vehicle()
            now = dt_util.now()
        stamp, engine, speed, _mileage = self._drive_snapshot()
        since = datetime.fromisoformat(check["key"])
        if (check["attempts"] > 0
                and self._drive_started(now, since, self.manual_drive_baseline)):
            self._handoff_to_driver(candidate_windows(now, self.entry.options))
            return
        if (self.entry.options.get("emergency_stop", False)
                or self.manual._raw("input_boolean.ev_emergency_stop") == "on"):
            self.manual_start_check = None
            return
        elapsed = now - check["last_command"]
        fresh = (stamp is not None and timedelta(0) <= now - stamp <= timedelta(minutes=2)
                 and stamp >= check["last_command"] + timedelta(seconds=60))
        reported = self.manual._raw(self.manual.climate.entities.get("climate"))
        notifier = getattr(self.manual, "push", None)
        if check["attempts"] == 0:
            if now >= check["deadline"]:
                # No start was sent, so release the queued request without
                # scheduling any OFF for an unstarted session.
                self._handoff_to_driver([])
                self.manual.climate.status = "ERROR"
                self.manual.climate.message = "Manual comfort not started; parked state not confirmed"
                if notifier is not None:
                    notifier.emit(f"manual:climate:unconfirmed:{check['key']}",
                                  "Geely manual comfort not started",
                                  "No new parked vehicle report within 5 minutes.")
                self.manual._notify()
                return
            if (stamp is not None and check["last_command"] < stamp <= now
                    and now - stamp <= timedelta(minutes=2)
                    and engine == "off" and (speed is None or speed == 0)):
                self.manual_drive_baseline = self._parked_mileage(now)
                self._persist(manual_climate_drive_baseline=self.manual_drive_baseline,
                              manual_climate_start_unsent=False)
                await self.manual.climate.apply(check["action"], cabin_only=True)
                check["attempts"] = 1
                check["last_command"] = dt_util.now()
                check["deadline"] = min(check["last_command"] + timedelta(minutes=5),
                                        self.manual_expires_at)
                self.manual.climate.status = "VERIFYING"
                self.manual.climate.message = "Waiting for fresh vehicle preconditioning feedback"
                self.manual._notify()
            return
        needs_accessories = check["action"] in ("Cool", "Warm") and not check["accessories_sent"]
        parked = engine == "off" and (speed is None or speed == 0)
        if (elapsed >= timedelta(seconds=90) and fresh and reported == "heat_cool"
                and (not needs_accessories or parked) and now < check["deadline"]):
            if needs_accessories:
                # Leave the first cabin command alone until the car reports
                # remote climate active. Never use Rapid Cooling or windows.
                check["accessories_sent"] = True
                check["accessories_ok"] = await self.manual.climate.apply(
                    check["action"], accessories_only=True
                )
                check["last_command"] = dt_util.now()
                check["deadline"] = min(check["last_command"] + timedelta(minutes=3),
                                        self.manual_expires_at)
                self.manual.climate.status = "VERIFYING"
                self.manual.climate.message = "Cabin active; comfort settings sent; rechecking cabin"
                self.manual._notify()
                return
            self.manual_start_check = None
            self.manual.climate.status = "RUNNING" if check["accessories_ok"] else "ERROR"
            self.manual.climate.message = (
                "Geely reports remote preconditioning active"
                if check["accessories_ok"] else
                "Cabin active; some seat or steering commands unconfirmed"
            )
            if notifier is not None:
                notifier.emit(f"manual:climate:started:{check['key']}",
                              "Geely manual comfort started" if check["accessories_ok"]
                              else "Geely manual comfort partly unconfirmed",
                              f"{check['action']} · {self.manual.climate.message}.")
            self.manual._notify()
            return
        if now >= check["deadline"]:
            self.manual_start_check = None
            self.manual.climate.status = "ERROR"
            self.manual.climate.message = (
                "Manual comfort not fully verified; 30-minute safety cutoff remains armed"
            )
            if notifier is not None:
                notifier.emit(f"manual:climate:unconfirmed:{check['key']}",
                              "Geely manual comfort not confirmed",
                              "Manual comfort verification incomplete before deadline. Check vehicle.")
            self.manual._notify()
            return
        # Never retry solely on stale/optimistic feedback, after a drive,
        # or without a fresh parked state. One retry preserves the profile.
        if (elapsed >= timedelta(seconds=90) and fresh and reported == "off"
                and engine == "off" and (speed is None or speed == 0)
                and check["attempts"] < 2
                and now + timedelta(seconds=90) < check["deadline"]):
            check["attempts"] += 1
            await self.manual.climate.apply(check["action"], cabin_only=True)
            check["last_command"] = dt_util.now()
            self.manual.climate.status = "VERIFYING"
            self.manual.climate.message = "Retried manual preconditioning; awaiting fresh vehicle report"
            self.manual._notify()

    def _verify_scheduled_stop(self, now):
        """Silence successful scheduled OFF; alert after delayed cloud feedback.

        Pending verification is persisted to survive an HA integration reload.
        """
        pending = self._pending_stop_verification
        if not pending:
            return
        if self.manual_override or self.active:
            self._pending_stop_verification = None
            self._persist(climate_pending_stop_verification=None)
            return
        climate = self.manual.climate.entities.get("climate")
        observed = self.manual._raw(climate)
        # Check cabin, seat heating/ventilation and steering individually.
        # The fallback supports older isolated controller test adapters.
        check = getattr(self.manual.climate, "off_confirmed", None)
        if (check() if check is not None else observed == "off"):
            self._pending_stop_verification = None
            self._persist(climate_pending_stop_verification=None)
            return
        try:
            deadline = datetime.fromisoformat(pending["deadline"])
        except (ValueError, TypeError, KeyError):
            deadline = now
        if now < deadline:
            return
        self._pending_stop_verification = None
        # Persist before warning to avoid duplicate alerts following restart.
        self._persist(climate_pending_stop_verification=None)
        notifier = getattr(self.manual, "push", None)
        if notifier is not None:
            notifier.climate_event(
                key=pending["key"], action="off", kind=pending["kind"],
                vehicle_state=observed, success=False,
            )
        self.status = "ERROR"
        self.message = "Scheduled comfort OFF unconfirmed after 90 seconds; check cabin, seats and wheel"
        self.manual._notify()

    async def async_tick(self):
        async with self._lock:
            now = dt_util.now()
            emergency = (
                self.entry.options.get("emergency_stop", False) is True
                or self.manual._raw("input_boolean.ev_emergency_stop") == "on"
            )
            # The Climate Scheduler master switch belongs ONLY to the
            # independent appointments on that tab. Charging-linked comfort
            # belongs to its charging day and has its own enabled switch.
            # Previously this master suppressed both types and silently
            # disabled Monday's enabled Cool/Warm departure comfort.
            independent_enabled = (
                self.entry.options.get("scheduled_climate_enabled", False) is True
            )
            candidates = (
                candidate_windows(now, self.entry.options)
                if not emergency else []
            )
            if not independent_enabled:
                candidates = [
                    c for c in candidates if c["kind"] != "independent"
                ]
            if self.manual.public_mode():
                candidates = [
                    c for c in candidates if c["kind"] != "linked"
                ]
            available = {c["key"]: c for c in candidates}
            if self._discard_unsent_on_restore:
                self._discard_unsent_on_restore = False
                self._handoff_to_driver(candidates)
                self.status = "IDLE"
                self.message = "Unsent manual request cancelled after restart"
                self.manual.climate.status = "IDLE"
                self.manual.climate.message = self.message
                self.manual._notify()
                return

            # The EX5 itself ends remote preconditioning at ignition.
            # Detect a drive before retries or expiry OFF can touch cabin
            # controls that the driver has taken back. Also detect a short
            # trip missed between polls using a parked odometer baseline.
            since = None
            baseline = None
            if self.manual_override and self.manual_expires_at:
                since = self.manual_expires_at - MANUAL_COMFORT_MAX
                baseline = self.manual_drive_baseline
            elif self.active:
                try:
                    since = datetime.fromisoformat(
                        self.active.get("session_started_at", self.active.get("last_applied_at"))
                    )
                except (TypeError, ValueError):
                    since = None
                baseline = self.active.get("drive_baseline_mileage")
            waiting_for_park = bool(self.manual_override and self.manual_start_check
                                    and self.manual_start_check["attempts"] == 0)
            if waiting_for_park:
                stamp, _, _, _ = self._drive_snapshot()
                # Only a new drive report after the press cancels this intent.
                # The cached pre-press ignition ON is not a new drive.
                if (stamp is not None and since is not None and stamp > since
                        and self._drive_started(now, since, baseline)):
                    self._handoff_to_driver(candidates)
                    return
                await self._verify_manual_start(now, emergency)
                return
            if (self.manual_override or self.active) and self._drive_started(now, since, baseline):
                self._handoff_to_driver(candidates)
                return
            if self._drive_started(now, None):
                # While ignition is known ON, never start a new appointment
                # or send delayed comfort OFF. Suppress open occurrences.
                if self.manual_override or self.active or candidates or self._pending_stop_verification:
                    self._handoff_to_driver(candidates)
                return
            self._verify_scheduled_stop(now)
            if self.manual_override:
                if self.manual_drive_baseline is None:
                    stamp, _, _, _ = self._drive_snapshot()
                    if stamp is not None and since is not None and stamp >= since:
                        baseline = self._parked_mileage(now)
                        if baseline is not None:
                            self.manual_drive_baseline = baseline
                            self._persist(manual_climate_drive_baseline=baseline)
                if self.manual_expires_at is not None and now < self.manual_expires_at:
                    await self._verify_manual_start(now, emergency)
                else:
                    self.manual_start_check = None

                # Every manual Cool/Warm/Custom starts a fresh absolute
                # 30-minute limit. The clock survives Home Assistant restarts.
                if (self.manual_expires_at is None
                        or now >= self.manual_expires_at):
                    if (self._manual_off_retry_at is not None
                            and now < self._manual_off_retry_at):
                        self._arm_manual_expiry()
                        return
                    self._manual_off_retry_at = None
                    self._manual_off_attempts += 1
                    # Uses the SAME real Climate + seats OFF service path;
                    # never calls any Geely charging switch.
                    off_ok = await self.manual.climate.apply("off")
                    if off_ok:
                        # A routine automatic timeout is quiet. Cloud success
                        # does not prove the car turned OFF; verify telemetry.
                        pending = {
                            "key": f"manual-timeout:{self.manual_expires_at}",
                            "kind": "manual timed-out",
                            "deadline": (
                                dt_util.now() + SCHEDULED_OFF_VERIFY
                            ).isoformat(),
                        }
                        self._pending_stop_verification = pending
                        self._persist(climate_pending_stop_verification=pending)
                        self.manual_override = False
                        self.manual_expires_at = None
                        self._manual_off_attempts = 0
                        self._arm_manual_expiry()
                        self.status = "IDLE"
                        self.message = (
                            "Manual comfort automatically switched OFF after 30 minutes; "
                            "future climate schedules enabled"
                        )
                        self._persist(
                            manual_climate_override=False,
                            manual_climate_expires_at=None,
                        )
                        return
                    if self._manual_off_attempts >= MANUAL_OFF_MAX_ATTEMPTS:
                        if hasattr(self.manual, "push"):
                            self.manual.push.emit(
                                f"manual:climate:timeout-failed:{self.manual_expires_at}",
                                "Geely manual comfort OFF FAILED",
                                "Automatic 30-minute OFF was attempted three "
                                "times without complete service acknowledgement. "
                                "Check vehicle cabin, seats and wheel directly.",
                            )
                        # Do not leave the scheduling controller locked in
                        # MANUAL forever, but preserve a visible failure.
                        self.manual_override = False
                        self.manual_expires_at = None
                        self._arm_manual_expiry()
                        self.status = "ERROR"
                        self.message = (
                            "Manual comfort auto-OFF failed three times; "
                            "inspect Geely vehicle climate directly"
                        )
                        self._persist(
                            manual_climate_override=False,
                            manual_climate_expires_at=None,
                            manual_climate_timeout_error=self.message,
                        )
                        return
                    self._manual_off_retry_at = now + MANUAL_OFF_RETRY
                    self._arm_manual_expiry()
                    self.status = "ERROR"
                    self.message = (
                        f"Manual climate auto-OFF unconfirmed; attempt "
                        f"{self._manual_off_attempts} of {MANUAL_OFF_MAX_ATTEMPTS}, "
                        "retrying in one minute"
                    )
                    self.manual._notify()
                    return

                if self._manual_timer_unsub is None:
                    self._arm_manual_expiry()
                self.status = "MANUAL"
                self.message = (
                    "Manual comfort session reserved until "
                    f"{self.manual_expires_at.astimezone(now.tzinfo).strftime('%H:%M:%S')}"
                )
                self.manual._notify()
                return

            if self.active:
                if self.active.get("drive_baseline_mileage") is None:
                    stamp, _, _, _ = self._drive_snapshot()
                    if stamp is not None and since is not None and stamp >= since:
                        baseline = self._parked_mileage(now)
                        if baseline is not None:
                            self.active = {**self.active, "drive_baseline_mileage": baseline}
                            self._persist(scheduled_climate_session=self.active)
                key = self.active["key"]
                if key in available and self.active.get("applied", False):
                    desired = available[key]
                    # Keep an active occurrence through schedule overlaps.
                    # Live profile edits are reapplied only if materially
                    # different, with a 60-second command cooldown.
                    old = self.active.get("settings")
                    new = {
                        k: desired[k] for k in
                        ("temperature", "driver_seat", "passenger_seat", "steering_heat")
                    }
                    try:
                        last = datetime.fromisoformat(self.active["last_applied_at"])
                    except (KeyError, TypeError, ValueError):
                        last = now
                    if old != new and (now - last) >= timedelta(seconds=60):
                        success = await self.manual.climate.apply_scheduled(new)
                        if success:
                            self.active = {
                                **self.active, "settings": new,
                                "last_applied_at": now.isoformat(), "apply_failed": False,
                            }
                            self._persist(scheduled_climate_session=self.active)
                        else:
                            self.active = {**self.active, "settings": new,
                                           "last_applied_at": now.isoformat(),
                                           "apply_failed": True}
                            self._persist(scheduled_climate_session=self.active)
                            self._push_climate("on", self.active, success=False)
                            self.status = "ERROR"
                            self.message = "Unable to apply updated scheduled comfort"
                            self.manual._notify()
                            return
                    self.status = "ERROR" if self.active.get("apply_failed") else "RUNNING"
                    self.message = (f"Scheduled comfort partially unconfirmed: {key}"
                                    if self.active.get("apply_failed") else
                                    f"Scheduled cabin comfort active: {key}")
                    self.manual._notify()
                    return

                if key in available and not self.active.get("applied", False):
                    # A crash can occur between recording intent and sending
                    # Geely cloud requests. Make one idempotent recovery attempt.
                    desired = available[key]
                    success = await self.manual.climate.apply_scheduled(desired)
                    if success:
                        self.active = {
                            **self.active, "applied": True,
                            "settings": {
                                k: desired[k] for k in
                                ("temperature", "driver_seat",
                                 "passenger_seat", "steering_heat")
                            },
                            "last_applied_at": now.isoformat(),
                        }
                        self._persist(scheduled_climate_session=self.active)
                        self.status = "RUNNING"
                        self._push_climate("on", self.active)
                    else:
                        # Some commands may already have reached the car.
                        # Keep ownership until expiry; do not spam ON retries.
                        self.active = {**self.active, "applied": True,
                                       "apply_failed": True}
                        self._persist(scheduled_climate_session=self.active)
                        self.status = "ERROR"
                        self.message = f"Recovered comfort commands unconfirmed: {key}"
                        self._push_climate("on", self.active, success=False)
                    self.manual._notify()
                    return

                # Existing schedule expired, was disabled, changed time or
                # emergency interlock engaged. Never stop a manual override.
                finished = dict(self.active)
                success = await self.manual.climate.stop_scheduled()
                # Verify actual reported OFF even when an individual cloud
                # acknowledgement failed; a late execution can still succeed.
                pending = {
                    "key": finished["key"], "kind": finished["kind"],
                    "deadline": (dt_util.now() + SCHEDULED_OFF_VERIFY).isoformat(),
                }
                self._pending_stop_verification = pending
                self._persist(climate_pending_stop_verification=pending)
                old_key = self.active["key"]
                self.active = None
                self._mark_finished(old_key)
                self.status = "IDLE" if success else "ERROR"
                self.message = (
                    "Scheduled comfort OFF requested; verifying reported states"
                    if success else "Scheduled comfort OFF partly unconfirmed; verifying reported states"
                )
                self.manual._notify()
                return

            if emergency:
                self.status = "BLOCKED"
                self.message = "Emergency interlock; climate schedules suppressed"
                self.manual._notify()
                return
            if not independent_enabled and not candidates:
                # The independent scheduler is disabled, but do not imply
                # Monday's linked comfort is disabled: it has its own switch.
                linked_settings = self.entry.options.get(
                    "charging_linked_comfort", {}
                )
                charge_days = self.entry.options.get("weekly_schedule", {})
                linked_configured = (
                    self.entry.options.get("automatic_charging_enabled") is True
                    and not self.manual.public_mode()
                    and any(
                        isinstance(config, dict)
                        and config.get("enabled") is True
                        and charge_days.get(day, {}).get("enabled") is True
                        for day, config in linked_settings.items()
                    )
                )
                self.status = "WAITING" if linked_configured else "DISABLED"
                self.message = (
                    "Independent appointments off; awaiting charging-linked comfort"
                    if linked_configured else
                    "Independent climate appointments disabled"
                )
                self.manual._notify()
                return

            choice = next(
                (candidate for candidate in candidates
                 if candidate["key"] != self.suppressed_key
                 and candidate["key"] not in self.completed),
                None,
            )
            if choice is None:
                self.status = "WAITING" if candidates else "IDLE"
                self.message = (
                    "Current occurrence already completed or suppressed"
                    if candidates else "Awaiting next climate appointment"
                )
                self.manual._notify()
                return

            settings = {
                k: choice[k] for k in
                ("temperature", "driver_seat", "passenger_seat", "steering_heat")
            }
            self.active = {
                "active": True, "key": choice["key"],
                "kind": choice["kind"],
                "ready_by": choice["ready_by"].isoformat(),
                "end_at": choice["end_at"].isoformat(),
                "settings": settings, "applied": False,
                "last_applied_at": now.isoformat(),
                "session_started_at": now.isoformat(),
                "drive_baseline_mileage": self._parked_mileage(now),
            }
            # Record ownership BEFORE a potentially long Geely cloud call.
            # After restart this occurrence isn't blindly started twice.
            self._persist(scheduled_climate_session=self.active)
            self.status = "STARTING"
            self.message = f"Starting {choice['kind']} climate {choice['key']}"
            self.manual._notify()
            success = await self.manual.climate.apply_scheduled(settings)
            if not success:
                key = self.active["key"]
                # A partial start is still a live occurrence requiring OFF.
                self.active = {**self.active, "applied": True, "apply_failed": True}
                self._persist(scheduled_climate_session=self.active)
                self.status = "ERROR"
                self.message = f"Geely comfort commands partially unconfirmed for {key}"
                self._push_climate("on", self.active, success=False)
                self.manual._notify()
                return
            self.active = {
                **self.active, "applied": True, "last_applied_at": now.isoformat()
            }
            self._persist(scheduled_climate_session=self.active)
            self.status = "RUNNING"
            self.message = f"{choice['kind']} comfort scheduled until {choice['end_at'].isoformat()}"
            self._push_climate("on", self.active)
            self.manual._notify()
