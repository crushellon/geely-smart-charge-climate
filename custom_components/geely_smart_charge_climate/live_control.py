"""Shared Geely-only charge/climate runtime and persistent owner coordination.

Automatic charging uses saved user intent, manual commands temporarily
take priority, and scheduled cabin commands never control Tesla hardware.
"""
import asyncio
from datetime import datetime, timedelta
import logging
from math import isfinite

from homeassistant.core import callback
from homeassistant.helpers.event import (
    async_track_state_change_event, async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .const import CONF_BATTERY_ENTITY, CONF_CHARGING_SWITCH, CONF_CHARGING_POWER
from .discovery import discover_plug_entity, discover_charging_power_entity
from .auto_control import AutomaticChargeController
from .manual_climate import ManualClimateController
from .scheduled_climate import ScheduledClimateController
from .vehicle_activity import vehicle_activity
from .push_notifications import VehiclePushNotifications, fresh_event_id
from .live_safety import (
    EMERGENCY_STOP, LEGACY_ACTIVE, LEGACY_CONTROLLER, OLD_FULL_CHARGE,
    PUBLIC_MODE, start_preflight, should_stop_owned_session,
)

_LOGGER = logging.getLogger(__name__)
MANUAL_STOP_SETTLE = timedelta(seconds=30)
MANUAL_STOP_WATCH = timedelta(minutes=5)
MONITORED_GUARDS = (
    LEGACY_CONTROLLER, LEGACY_ACTIVE, OLD_FULL_CHARGE, PUBLIC_MODE,
    EMERGENCY_STOP,
)


class LiveChargeController:
    """Conservative, ephemeral owner of explicitly started charge sessions."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.battery = entry.data[CONF_BATTERY_ENTITY]
        self.charging_switch = entry.data[CONF_CHARGING_SWITCH]
        self.charging_power = (entry.data.get(CONF_CHARGING_POWER)
                               or discover_charging_power_entity(hass, self.battery))
        self.plug = discover_plug_entity(hass, self.battery)
        # Wallbox settings are read dynamically from config/options. Existing
        # installations remain Geely-only until explicitly opted in.
        # Manual charging is a normal user action, not a staged armed test.
        # 'armed' only remains for compatibility with existing pure policy.
        self.armed = False
        self.owned = False
        saved_target = entry.options.get("manual_charge_target", 80)
        self.target = (int(saved_target)
                       if isinstance(saved_target, (int, float))
                       and not isinstance(saved_target, bool)
                       and 50 <= saved_target <= 100 else 80)
        self.unmanaged_charge = False
        self._unmanaged_stop_observations = 0
        # Cloud states may arrive after integration setup. Do not claim an
        # existing charge is unauthorised before restart telemetry settles.
        self._startup_observation_until = None
        self.active_target = None
        # A one-shot explicit request may wait for fresh plug/STOP feedback.
        # Never restore this transient intent after an HA restart.
        self.pending_manual_target = None
        self.pending_manual_until = None
        self.pending_manual_requested_at = None
        self.pending_manual_seen_plug = False
        # Start acceptance is not physical charging. Keep the explicit
        # owner until fresh feedback verifies it or bounded recovery fails.
        self.manual_start_attempts = 0
        self.manual_start_last_attempt = None
        self.manual_start_until = None
        self.manual_start_error = None
        self.manual_off_since = None
        self.manual_off_report = None
        self.session_start_soc = None
        self.started_at = None
        self._manual_recovery_started = None
        self.observed_active = False
        self.stop_requested_at = None
        self.stop_started_at = None
        self.stop_watch_until = None
        self.stop_attempts = 0
        self.stop_note = ""
        self.off_observations = 0
        self.status = "IDLE"
        self.message = "Manual charging ready"
        self._lock = asyncio.Lock()
        self._callbacks = []
        self._unsubs = []
        self.auto = AutomaticChargeController(self)
        self.climate = ManualClimateController(hass, entry, self._notify)
        self.scheduled_climate = ScheduledClimateController(self)
        self.push = VehiclePushNotifications(self)
        self._manual_recovery_started = None

    def listen(self, callback_fn):
        self._callbacks.append(callback_fn)

        def remove():
            if callback_fn in self._callbacks:
                self._callbacks.remove(callback_fn)
        return remove

    @callback
    def _notify(self):
        # Observe real vehicle feedback; the push dispatcher deduplicates
        # events and never confuses a service request with actual power.
        if hasattr(self, "push"):
            self.push.observe_charging()
        for fn in tuple(self._callbacks):
            fn()

    def _state(self, entity_id):
        return self.hass.states.get(entity_id) if entity_id else None

    def _raw(self, entity_id):
        state = self._state(entity_id)
        return state.state if state else None

    def _guards(self):
        return {key: self._raw(key) for key in MONITORED_GUARDS}

    def _charger_setting(self, key, default=None):
        return self.entry.options.get(key, self.entry.data.get(key, default))

    @property
    def wallbox_power(self):
        # Preserve legacy Tesla display only; never silently opt into control.
        return self._charger_setting("charger_power_entity") or "sensor.tesla_wall_connector_total_power"

    @property
    def wallbox_contactor(self):
        """Match a Tesla raw-power entity to its own contactor, not another charger.

        The known native Tesla naming convention also works for installations
        with multiple connectors named by distinct stems. Generic power
        sources are left unchanged; never infer a contactor for a template.
        """
        power = self.wallbox_power
        if power.startswith("sensor.tesla_wall_connector") and power.endswith("_total_power"):
            stem = power[len("sensor."):-len("_total_power")]
            return f"binary_sensor.{stem}_contactor_closed"
        return None

    def _raw_wallbox_kw(self):
        state = self._state(self.wallbox_power)
        if state is None:
            return None
        try:
            value = float(state.state)
            unit = getattr(state, "attributes", {}).get("unit_of_measurement")
            if unit == "W":
                value /= 1000
            elif unit != "kW":
                return None
            return value if isfinite(value) and value >= 0 else None
        except (ValueError, TypeError):
            return None

    def wallbox_reading(self):
        """Return corrected vehicle-output kW and the validation reason.

        Open contactor means zero delivered vehicle power, not zero mains
        consumption. Missing/unknown feedback falls back to raw power.
        An old open report must not mask a new substantial power reading:
        use raw power conservatively if the signals conflict and the
        contactor report is not fresh enough for charger assistance.
        """
        raw = self._raw_wallbox_kw()
        contactor = self._state(self.wallbox_contactor)
        state = getattr(contactor, "state", None)
        if state == "off":
            stamp = (getattr(contactor, "last_reported", None)
                     or getattr(contactor, "last_updated", None))
            fresh = (isinstance(stamp, datetime) and stamp.tzinfo is not None
                     and 0 <= (dt_util.utcnow() - stamp).total_seconds() <= 120)
            if raw is not None and raw >= 1.0 and not fresh:
                return raw, "stale_open_contactor_raw_fallback"
            return 0.0, "contactor_open"
        if state == "on":
            return raw, "contactor_closed"
        if self.wallbox_contactor:
            return raw, "contactor_unconfirmed_raw_fallback"
        return raw, "raw_power_no_contactor"

    def _wallbox_kw(self):
        return self.wallbox_reading()[0]

    def assisted_charging(self):
        """Fresh dedicated-charger power can trigger ONLY an unexpected STOP."""
        if not (self._charger_setting("charger_assist_enabled", False) is True
                and self._charger_setting("charger_exclusive_confirmed", False) is True
                and self._charger_setting("charger_power_entity")):
            return False
        state = self._state(self.wallbox_power)
        stamp = (getattr(state, "last_reported", None)
                 or getattr(state, "last_updated", None))
        if not isinstance(stamp, datetime) or stamp.tzinfo is None:
            return False
        age = (dt_util.utcnow() - stamp).total_seconds()
        power = self._wallbox_kw()
        return 0 <= age <= 120 and power is not None and power >= 1.0

    def vehicle_activity(self):
        """Vehicle activity based exclusively on Geely reports."""
        return vehicle_activity(
            self._raw(self.charging_switch), self._raw(self.charging_power)
        )

    def _vehicle_indicates_charging(self):
        return self.vehicle_activity()[0] in ("CHARGING", "CHARGING_REPORTED")

    def _observe_unmanaged(self):
        """Protect unknown sessions only while automatic enforcement is disabled.

        Persistent manual/automatic owners are restored separately. When the
        user has enabled automatic charging at home, ANY unowned charge must
        pass through the actual schedule policy, including a charge first
        observed during the 120-second integration-reload grace period.
        Public Mode remains the explicit exemption for away/public charging.
        """
        if self.owned or self.auto.owned or self.public_mode():
            return
        if self.entry.options.get("automatic_charging_enabled", False) is True:
            if self.unmanaged_charge:
                self.unmanaged_charge = False
                self._unmanaged_stop_observations = 0
                if self.status == "EXTERNAL":
                    self.status = "IDLE"
                    self.message = "Unattributed charging handed to automatic policy"
                    self._notify()
            return
        activity, _ = self.vehicle_activity()
        if self.unmanaged_charge:
            if activity == "STOPPED":
                self._unmanaged_stop_observations += 1
                if self._unmanaged_stop_observations >= 2:
                    self.unmanaged_charge = False
                    self._unmanaged_stop_observations = 0
                    if self.status in ("EXTERNAL", "STOP_REQUESTED"):
                        self.status = "IDLE"
                        self.message = "Previous charge has stopped"
                    self._notify()
                    if hasattr(self.hass, "async_create_task"):
                        self.hass.async_create_task(
                            self.async_reconcile_automatic()
                        )
            else:
                self._unmanaged_stop_observations = 0
        elif (self.auto.stop_requested_at is None
              and self.auto.stop_watch_until is None
              and self._startup_observation_until is not None
              and dt_util.utcnow() <= self._startup_observation_until
              and activity in ("CHARGING", "CHARGING_REPORTED")):
            # ONLY a charge already present during integration startup gets
            # the legacy/unknown-owner protection. A new charging event hours
            # later must follow the automatic schedule, including its deadline.
            # Otherwise plug-in charging outside a valid window runs forever.
            self.unmanaged_charge = True
            self.status = "EXTERNAL"
            self.message = (
                "Charging present during Home Assistant startup; "
                "previous session ownership unknown"
            )
            self._notify()


    def public_mode(self):
        """Persistent integration switch or existing legacy helper is ON."""
        return (
            self.entry.options.get("public_charging_mode", False) is True
            or self._raw(PUBLIC_MODE) == "on"
        )

    def preflight(self):
        if self.entry.options.get("emergency_stop", False) is True:
            return "Emergency stop is latched; release it before charging"
        if self.public_mode():
            return "Public charging mode is enabled"
        guards = self._guards()
        # A deliberately missing legacy helper on a new HA installation is
        # harmless. An existing failed/unavailable helper blocks live testing.
        power = self._raw(self.charging_power)
        if self.charging_power:
            try:
                measured_kw = float(power)
                if not isfinite(measured_kw) or measured_kw < 0:
                    return "Charging power reading invalid"
                if measured_kw > 0.25:
                    return "Geely reports charging power already flowing"
            except (ValueError, TypeError):
                return "Charging power unavailable: refresh vehicle data"
        return start_preflight(
            armed=True,
            battery=self._raw(self.battery),
            plugged=self._raw(self.plug),
            charging=self._raw(self.charging_switch),
            target=self.target,
            legacy_states=guards,
        )

    def _save_options(self, **changes):
        """Persist user preference/session snapshots, not transient mode."""
        if hasattr(self.hass, "config_entries"):
            self.hass.config_entries.async_update_entry(
                self.entry, options={**self.entry.options, **changes}
            )

    def _remember_manual_session(self, active):
        self._save_options(manual_session=(
            {"active": True, "target": self.active_target,
             "start_soc": self.session_start_soc,
             "started_at": self.started_at.isoformat() if self.started_at else None}
            if active else {"active": False}
        ))

    async def async_set_automatic_enabled(self, enabled):
        """Automatic charging is persistent user intent, not a test mode."""
        self._save_options(automatic_charging_enabled=bool(enabled))
        await self.async_reconcile_automatic(deliberate=bool(enabled))

    async def async_reconcile_automatic(self, deliberate=False):
        """After manual, emergency, public or restart restore user's intent."""
        # Clearing a legacy EXTERNAL observation before computing "blocked"
        # is essential when Automatic is enabled after observing a charge.
        self._observe_unmanaged()
        wanted = self.entry.options.get("automatic_charging_enabled", False) is True
        if (self.pending_manual_target is not None and not self.public_mode()
                and not self.entry.options.get("emergency_stop", False)
                and all(v in (None, "off") for v in self._guards().values())):
            # Do not disable an existing automatic owner just to reconcile
            # intent while the explicit takeover is awaiting vehicle feedback.
            # auto.async_tick still handles pending STOP and safety checks.
            return
        blocked = (self.owned or self.stop_requested_at is not None
                   # A normal automatic STOP must not switch Active to Off.
                   # But an already disabled controller (e.g. emergency
                   # release) stays Off until its pending STOP is verified.
                   or (self.auto.stop_requested_at is not None
                       and self.auto.mode != "Active")
                   or self.unmanaged_charge
                   or self.public_mode()
                   or self.entry.options.get("emergency_stop", False) is True)
        target_mode = "Active" if wanted and not blocked else "Off"
        if self.auto.mode != target_mode:
            await self.auto.async_set_mode(target_mode, deliberate=deliberate)
        elif target_mode == "Active":
            await self.auto.async_tick()
        self._notify()

    async def async_restore(self):
        """Observe on startup, restore known manual charge and protect unknowns.

        Pre-v0.3.11 did not persist manual-session ownership. Never claim
        that a visible pre-existing charge was started by this integration.
        """
        self._startup_observation_until = (
            dt_util.utcnow() + timedelta(seconds=120)
        )
        saved = self.entry.options.get("manual_session", {})
        if isinstance(saved, dict) and saved.get("active") is True:
            target = saved.get("target")
            if (isinstance(target, (int, float)) and not isinstance(target, bool)
                    and 50 <= target <= 100):
                self.owned = True
                self.active_target = int(target)
                self.session_start_soc = saved.get("start_soc")
                try:
                    self.started_at = datetime.fromisoformat(saved["started_at"])
                except (KeyError, TypeError, ValueError):
                    self.started_at = dt_util.utcnow()
                self.observed_active = False
                self._manual_recovery_started = dt_util.utcnow()
                if saved.get("stop_pending") is True:
                    # An explicit STOP was already requested before reload.
                    # Keep ownership and resume confirmation/retries.
                    self.stop_requested_at = dt_util.utcnow()
                    self.stop_started_at = dt_util.utcnow()
                    self.stop_note = "Restoring previous manual STOP request"
                    self.status = "STOP_REQUESTED"
                    self.message = "Confirming prior manual stop after reload"
                else:
                    self.status = "RECOVERING"
                    self.message = "Recovering manual charge; no duplicate START"
                self._notify()
        await self.auto.async_restore()
        self._observe_unmanaged()
        await self.async_reconcile_automatic()
        await self.scheduled_climate.async_tick()

    async def async_start_listening(self):
        entities = [self.battery, self.charging_switch, *MONITORED_GUARDS]
        if self.charging_power:
            entities.append(self.charging_power)
        if self.plug:
            entities.append(self.plug)
        # Charger events are separate from the Geely event path. A display
        # sensor alone must not trigger any charging or climate decisions.
        selected_charger = self._charger_setting("charger_power_entity")
        @callback
        def changed(_event):
            self._observe_unmanaged()
            self.hass.async_create_task(self.async_tick())
            self.hass.async_create_task(self.auto.async_tick())
            self.hass.async_create_task(self.scheduled_climate.async_tick())

        @callback
        def periodic(_now):
            self._observe_unmanaged()
            self.hass.async_create_task(self.async_tick())
            self.hass.async_create_task(self.auto.async_tick())
            self.hass.async_create_task(self.scheduled_climate.async_tick())

        async def options_changed(_hass, _entry):
            self.push.check_control_changes()
            if self.pending_manual_target is not None and self._manual_request_guard():
                self._clear_manual_request()
                self.status = "BLOCKED"
                self.message = "Pending manual request cancelled by safety interlock"
            await self.async_reconcile_automatic()
            await self.scheduled_climate.async_tick()
            self._notify()

        self._unsubs.append(
            self.entry.add_update_listener(options_changed)
        )
        self._unsubs.append(
            async_track_state_change_event(self.hass, entities, changed)
        )
        self._unsubs.append(
            async_track_time_interval(self.hass, periodic, timedelta(seconds=15))
        )
        if selected_charger:
            @callback
            def charger_changed(_event):
                if (self._charger_setting("charger_assist_enabled", False) is True
                        and self._charger_setting("charger_exclusive_confirmed", False) is True
                        and self._charger_setting("charger_power_entity") == selected_charger):
                    self.hass.async_create_task(self.auto.async_tick())
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, [selected_charger] + (
                        [self.wallbox_contactor] if self.wallbox_contactor else []
                    ), charger_changed
                )
            )

    async def async_arm(self, enabled):
        """Legacy HA helper method; no arming or test entity is exposed."""
        self.armed = bool(enabled)
        self._notify()

    async def async_set_target(self, value):
        if isinstance(value, bool) or int(value) != value or not 50 <= value <= 100:
            raise ValueError("Manual charging target must be 50–100%")
        self.target = int(value)
        self._save_options(manual_charge_target=self.target)
        self._notify()

    async def async_emergency_stop(self):
        """Explicit user STOP, even if no controller owns the session."""
        self._clear_manual_request()
        self.hass.config_entries.async_update_entry(
            self.entry,
            options={**self.entry.options, "emergency_stop": True},
        )
        if self.auto.mode != "Off":
            await self.auto.async_set_mode("Off")
        # Exactly one controller may issue the emergency OFF command.
        # The manual owner retains responsibility for manual stop verification;
        # otherwise the automatic safety controller owns the emergency stop.
        if self.owned and not self.public_mode():
            async with self._lock:
                if self.stop_requested_at is None:
                    await self._stop_locked("Emergency STOP requested")
        else:
            async with self.auto._lock:
                if self.public_mode():
                    self.auto._update(
                        "BLOCKED",
                        "Emergency stop latched, but Public Mode blocks vehicle commands",
                    )
                elif self.auto.stop_requested_at is None:
                    await self.auto._request_stop("Emergency STOP requested")
        self._notify()

    async def async_release_emergency_stop(self):
        """Release the latch and restore the previously enabled schedule."""
        self.hass.config_entries.async_update_entry(
            self.entry,
            options={**self.entry.options, "emergency_stop": False},
        )
        await self.async_reconcile_automatic()
        self._notify()

    def _clear_manual_request(self):
        self.pending_manual_target = None
        self.pending_manual_until = None
        self.pending_manual_requested_at = None
        self.pending_manual_seen_plug = False

    def _manual_request_guard(self):
        if self.entry.options.get("emergency_stop", False) is True:
            return "Emergency stop is latched; release it before charging"
        if self.public_mode():
            return "Public charging mode is enabled"
        for entity, state in self._guards().items():
            if state not in (None, "off"):
                return f"Safety interlock not clear: {entity} ({state})"
        return None

    def _manual_request_failed(self, message):
        self._clear_manual_request()
        self.status = "BLOCKED"
        self.message = message
        self._notify()
        self.push.emit(
            fresh_event_id("manual-start-blocked"),
            "Geely manual charge not started", message,
        )
        if hasattr(self.hass, "async_create_task"):
            self.hass.async_create_task(self.async_reconcile_automatic())

    async def async_start_manual(self, target=None):
        """Explicit manual intent supersedes automatic timing and ownership.

        Never send ON over an outstanding OFF. Queue a bounded one-shot
        request until the normal stop verification and Geely preflight pass.
        Adopt a positively observed existing home charge without another ON.
        """
        chosen = self.target if target is None else target
        if isinstance(chosen, bool) or int(chosen) != chosen or not 50 <= chosen <= 100:
            raise ValueError("Manual charging target must be 50–100%")
        async with self._lock:
            guard = self._manual_request_guard()
            if guard:
                self._manual_request_failed(guard)
                return
            self.pending_manual_target = int(chosen)
            self.pending_manual_requested_at = dt_util.utcnow()
            self.pending_manual_until = self.pending_manual_requested_at + timedelta(minutes=10)
            self.pending_manual_seen_plug = self._raw(self.plug) == "on"
            await self._process_manual_request_locked()

    async def _process_manual_request_locked(self):
        if self.pending_manual_target is None:
            return
        target = self.pending_manual_target
        guard = self._manual_request_guard()
        if guard:
            self._manual_request_failed(guard)
            return
        if dt_util.utcnow() >= self.pending_manual_until:
            self._manual_request_failed("Manual charge request expired waiting for Geely feedback")
            return
        plug = self._raw(self.plug)
        if self.pending_manual_seen_plug and plug == "off":
            self._manual_request_failed("Vehicle unplugged while manual charge was pending")
            return
        if plug == "on":
            self.pending_manual_seen_plug = True

        async with self.auto._lock:
            # Recheck after awaiting the automatic lock. Emergency, public
            # mode or a newer cancellation may have invalidated the request.
            if self.pending_manual_target != target:
                return
            if dt_util.utcnow() >= self.pending_manual_until:
                self._manual_request_failed("Manual charge request expired waiting for Geely feedback")
                return
            if self.pending_manual_seen_plug and self._raw(self.plug) == "off":
                self._manual_request_failed("Vehicle unplugged while manual charge was pending")
                return
            guard = self._manual_request_guard()
            if guard:
                self._manual_request_failed(guard)
                return
            if self.stop_requested_at is not None or self.auto.stop_requested_at is not None:
                self.status = "WAITING_FOR_STOP"
                self.message = f"Manual {target}% queued; waiting for previous STOP to finish"
                self._notify()
                return
            if self._raw(self.plug) != "on":
                self.status = "WAITING_FOR_VEHICLE"
                self.message = f"Manual {target}% queued; waiting for Geely plug confirmation"
                self._notify()
                return
            try:
                soc = float(self._raw(self.battery))
            except (TypeError, ValueError):
                soc = None
            switch = self._raw(self.charging_switch)
            power = None
            if self.charging_power:
                try:
                    power = float(self._raw(self.charging_power))
                    if not isfinite(power) or power < 0:
                        power = None
                except (TypeError, ValueError):
                    pass
            flowing = switch == "on" and (not self.charging_power
                                           or power is not None and power > 0.25)
            stopped = switch == "off" and (not self.charging_power
                                            or power is not None and power <= 0.25)
            # If an exclusive wallbox is reporting positive power while
            # Geely still says OFF, wait; do not blindly issue another ON.
            if stopped and self.assisted_charging():
                stopped = False
            if (soc is None or not isfinite(soc) or not 0 <= soc <= 100
                    or not (flowing or stopped)):
                self.status = "WAITING_FOR_VEHICLE"
                self.message = f"Manual {target}% queued; waiting for consistent Geely charging data"
                self._notify()
                return
            # A cached SOC from before the drive can already equal the
            # requested target. Don't discard a just-pressed manual request
            # on that old reading. Wait for fresh post-press battery data.
            if soc >= target and not flowing:
                if not self._manual_report_fresh(self.battery, since=self.pending_manual_requested_at):
                    self.status = "WAITING_FOR_VEHICLE"
                    self.message = f"Manual {target}% queued; waiting for fresh battery reading"
                    self._notify()
                    return
                self._manual_request_failed("Battery already at or above target")
                return
            if not all(self._manual_report_fresh(entity) for entity in (
                    self.plug, self.battery, self.charging_switch, self.charging_power
            ) if entity):
                self.status = "WAITING_FOR_VEHICLE"
                self.message = f"Manual {target}% queued; waiting for fresh Geely telemetry"
                self._notify()
                return
            # No safety/verification path is bypassed. All locks remain held
            # until ownership and the persistent session record are installed.
            if self.owned:
                if not flowing:
                    self.status = "WAITING_FOR_VEHICLE"
                    self.message = "Waiting for previous manual charging state"
                    self._notify()
                    return
                self.target = self.active_target = target
                self._clear_manual_request()
                self._save_options(manual_charge_target=target)
                self._remember_manual_session(True)
                self.status = "RUNNING"
                self.message = f"Manual charging target changed to {target}%"
                self._notify()
                if target < 100 and soc >= target:
                    await self._stop_locked("Manual target already reached")
                return
            self.auto._supersede_for_manual()
            self.auto.mode = "Off"
            self.auto.stop_watch_until = None
            self.auto.unexpected_since = None
            self.auto._update("OFF", "Automatic charging paused for manual override")
            self.stop_watch_until = None
            self.owned = True
            self.unmanaged_charge = False
            self.target = target
            self._clear_manual_request()
            self._save_options(manual_charge_target=target)
            await self._begin_manual_locked(adopt=flowing)
            if flowing and target < 100 and soc >= target:
                await self._stop_locked("Manual target already reached")

    async def async_manual_climate(self, action):
        if (action != "off" and (
                self.entry.options.get("emergency_stop", False) is True
                or self._raw(EMERGENCY_STOP) == "on")):
            self.climate.status = "BLOCKED"
            self.climate.message = "Release Emergency Stop before activating cabin climate"
            self._notify()
            self.push.emit(
                fresh_event_id("climate-blocked-emergency"),
                "Geely comfort blocked",
                "Comfort activation blocked by Emergency STOP.",
            )
            return
        await self.scheduled_climate.async_manual_override(action)
        # The existing user button is the only ON path. A failed Geely call
        # must not leave the schedule in MANUAL indefinitely.
        success = await self.climate.apply(action)
        await self.scheduled_climate.async_manual_result(action, success)
        climate_entity = self.climate.entities.get("climate")
        reported = self._raw(climate_entity)
        expiry = self.scheduled_climate.manual_expires_at
        duration = (
            f" Auto-OFF by {dt_util.as_local(expiry).strftime('%I:%M %p')}."
            if action != "off" and expiry is not None else ""
        )
        status = (
            "Vehicle reports climate ON" if reported not in (
                None, "off", "unknown", "unavailable"
            ) and action != "off" else
            "Vehicle reports all comfort functions OFF" if action == "off"
            and getattr(self.climate, "off_confirmed", lambda: False)()
            else "Vehicle report pending"
        )
        label = {
            "Cool": "Comfort Cool", "Warm": "Comfort Warm",
            "custom": "Custom cabin temperature", "off": "Climate and seats OFF",
        }.get(action, action)
        options = self.entry.options
        details = ""
        if action in ("Cool", "Warm"):
            profile = options.get(action.lower(), {})
            details = (
                f" Target {profile.get('temperature', 'configured')}°C;"
                f" driver {profile.get('driver', 'configured')};"
                f" passenger {profile.get('passenger', 'configured')};"
                f" steering heat {'ON' if profile.get('steering_heat') else 'OFF'}."
            )
        elif action == "custom":
            details = (
                f" Target {options.get('manual_cabin_temperature', 22)}°C."
            )
        self.push.emit(
            fresh_event_id(f"manual-climate-{action}"),
            f"Geely {label}",
            (f"{label}: {'command accepted' if success else 'command unconfirmed'}."
             f" {status}.{details}{duration}"),
        )

    async def async_resume_schedule(self):
        """Deliberate return from manual charging to automatic scheduling."""
        self._clear_manual_request()
        if self.owned or self.stop_requested_at is not None:
            self.message = "Stop manual charging and wait for verification first"
            self._notify()
            self.push.emit(
                fresh_event_id("resume-blocked-manual"),
                "Geely schedule resume blocked", self.message,
            )
            return
        await self.async_set_automatic_enabled(True)
        if self.auto.mode == "Active":
            await self.auto.async_request_resume()
        self._notify()
        self.push.emit(
            fresh_event_id("resume-schedule"),
            "Geely automatic schedule resumed",
            "Automatic schedule enabled. Charging will begin only when the "
            "vehicle meets the actual scheduled start and safety conditions.",
        )

    async def async_start(self):
        async with self._lock:
            if self.auto.owned or self.auto.stop_requested_at is not None:
                self.status = "BLOCKED"
                self.message = "Automatic controller has an active session or stop request"
                self._notify()
                return
            if self.owned:
                self.message = "Manual charging already active"
                self._notify()
                return
            reason = self.preflight()
            if reason:
                self.status = "BLOCKED"
                self.message = reason
                self._notify()
                return
            # Transfer vehicle authority atomically to the explicit manual
            # charge. Without this, an earlier automatic STOP's five-minute
            # delayed-start watchdog sees the manual START and issues OFF.
            # Do not clear the watchdog if preflight was blocked, and do not
            # take over a still-pending automatic stop verification.
            async with self.auto._lock:
                if self.auto.owned or self.auto.stop_requested_at is not None:
                    self.status = "BLOCKED"
                    self.message = (
                        "Automatic charge stop is still being verified; "
                        "manual start is blocked"
                    )
                    self._notify()
                    return
                self.auto.stop_watch_until = None
                self.auto.unexpected_since = None
                self.owned = True
                self.unmanaged_charge = False
            await self._begin_manual_locked()

    async def _begin_manual_locked(self, adopt=False):
        """Start or adopt an already-authorised manual owner under lock."""
        self.stop_watch_until = None
        self.active_target = self.target
        self.session_start_soc = self._raw(self.battery)
        self.started_at = dt_util.utcnow()
        self._remember_manual_session(True)
        # This authorised manual charge supersedes any stale automatic
        # ownership record left by an interrupted reload.
        self._save_options(automatic_session={"active": False})
        self.observed_active = adopt
        self.stop_requested_at = None
        self.stop_attempts = 0
        self.off_observations = 0
        self.manual_off_since = None
        self.manual_off_report = None
        self.manual_start_attempts = 0
        self.manual_start_last_attempt = None
        self.manual_start_until = None
        self.manual_start_error = None
        if adopt:
            self.status = "RUNNING"
            self.message = f"Existing home charge taken over; manual {self.active_target}% target"
            self._notify()
            return
        self.manual_start_until = self.started_at + timedelta(minutes=10)
        await self._send_manual_start_locked()

    def _manual_report_time(self, entity):
        state = self._state(entity)
        stamp = (getattr(state, "last_reported", None)
                 or getattr(state, "last_updated", None))
        if isinstance(stamp, datetime) and stamp.tzinfo is not None:
            return stamp
        return None

    def _manual_report_fresh(self, entity, since=None):
        stamp = self._manual_report_time(entity)
        if stamp is None:
            return False
        age = (dt_util.utcnow() - stamp).total_seconds()
        return -5 <= age <= 180 and (since is None or stamp > since)

    def _manual_start_confirmed(self):
        """Power, not an optimistic switch ON, confirms a sensor-equipped car."""
        entity = self.charging_power or self.charging_switch
        return (self._manual_report_fresh(entity, since=self.manual_start_last_attempt)
                and (self._power_active() if self.charging_power
                     else self._raw(self.charging_switch) == "on"))

    def _manual_idle_after(self, since=None):
        """Positive, fresh OFF/zero data; never treat unknown as stopped."""
        if (self._raw(self.charging_switch) != "off"
                or not self._manual_report_fresh(self.charging_switch, since=since)):
            return False
        if not self.charging_power:
            return True
        try:
            power = float(self._raw(self.charging_power))
            return (isfinite(power) and 0 <= power <= 0.25
                    and self._manual_report_fresh(self.charging_power, since=since))
        except (ValueError, TypeError):
            return False

    def _confirm_manual_start(self):
        self.observed_active = True
        self.manual_start_until = None
        self.manual_off_since = None
        self.manual_off_report = None
        self.off_observations = 0
        self.status = "RUNNING"
        self.message = (f"Manual charge active, {self.active_target}% target"
                        if self.active_target < 100
                        else "Manual full charge: Geely controls termination")
        self._notify()

    async def _send_manual_start_locked(self):
        """One bounded START attempt; verify afterward even on service error."""
        self.manual_start_attempts += 1
        self.manual_start_last_attempt = dt_util.utcnow()
        self.status = "STARTING"
        self.message = (
            f"Manual {self.active_target}%: START attempt {self.manual_start_attempts}/3; "
            "waiting for Geely charging feedback"
        )
        self._notify()
        try:
            await self.hass.services.async_call(
                "switch", "turn_on",
                {"entity_id": self.charging_switch},
                blocking=True,
            )
            self.manual_start_error = None
        except Exception as exc:
            _LOGGER.exception("Geely manual charge start request failed")
            # A failed response does not prove the vehicle did not receive ON.
            # Retain ownership, observe, then retry only on fresh OFF/zero.
            self.manual_start_error = type(exc).__name__
        if self._manual_start_confirmed():
            self._confirm_manual_start()
        else:
            self.status = "STARTING"
            self.message = (
                f"Manual {self.active_target}%: waiting for charge confirmation "
                f"(attempt {self.manual_start_attempts}/3)"
            )
            self._notify()

    async def _verify_manual_start_locked(self, soc):
        """Called on every source change and 15-second tick during startup."""
        if self._manual_start_confirmed():
            self._confirm_manual_start()
            return
        now = dt_util.utcnow()
        if (self._raw(self.plug) == "off"
                and self._manual_report_fresh(self.plug, since=self.manual_start_last_attempt)):
            await self._stop_locked("Vehicle unplugged during manual charging start")
            return
        if now >= self.manual_start_until:
            await self._stop_locked("Manual charge did not confirm within 10 minutes")
            return
        # Don't race a delayed or accepted ON, or retry against stale OFF.
        # A dedicated charger can veto a duplicate start but never grants it.
        if (self.manual_start_attempts < 3
                and now - self.manual_start_last_attempt >= timedelta(seconds=90)
                and self._raw(self.plug) == "on"
                and self._manual_report_fresh(self.plug)
                and self._manual_report_fresh(self.battery)
                and soc is not None and isfinite(soc) and 0 <= soc < self.active_target
                and self._manual_idle_after(self.manual_start_last_attempt)
                and not self.assisted_charging()
                and not self._manual_request_guard()):
            await self._send_manual_start_locked()
            return
        self.status = "STARTING"
        self.message = (
            f"Manual {self.active_target}%: waiting for charge confirmation "
            f"(attempt {self.manual_start_attempts}/3)"
        )
        self._notify()

    async def _stop_locked(self, reason):
        """Request stop and retain session ownership until confirmed.

        Geely cloud acknowledgements are not proof that charging has stopped.
        """
        if not self.owned:
            self.message = "No integration-owned charge session to stop"
            self._notify()
            return
        if self.public_mode():
            self._finish("BLOCKED", "Public mode enabled; manual stop suppressed")
            return
        if self.stop_requested_at is None:
            self.stop_attempts = 0
            self.stop_started_at = dt_util.utcnow()
            self.stop_note = reason
        self.stop_requested_at = dt_util.utcnow()
        self.stop_attempts += 1
        self._save_options(manual_session={
            "active": True,
            "target": self.active_target,
            "start_soc": self.session_start_soc,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "stop_pending": True,
        })
        self.status = "STOP_REQUESTED"
        self.message = f"{reason}; checking Geely confirmation"
        self._notify()
        try:
            await self.hass.services.async_call(
                "switch", "turn_off",
                {"entity_id": self.charging_switch},
                blocking=True,
            )
        except Exception as exc:
            _LOGGER.exception("Failed to stop integration-owned manual charging")
            self.status = "ERROR"
            self.message = f"Stop service error: {type(exc).__name__}; verify in car"
            self._notify()
            # Do not push intermediate failures; the watchdog retries and
            # sends a single actionable warning if OFF remains unconfirmed.
            return  # Keep ownership and allow another explicit stop.

    def _finish(self, status, message):
        """Finish only after vehicle state indicates charging has stopped."""
        learning = getattr(self, "rate_learning_sensor", None)
        if learning is not None:
            learning.finish_session(self.started_at, self.active_target, status)
        if (self.started_at is not None and status == "STOPPED"
                and not self.observed_active
                and self.stop_note == "Manual charge did not confirm within 10 minutes"):
            self.push.emit(
                f"manual:start-unconfirmed:{self.started_at.isoformat()}",
                "Geely manual charge not started",
                f"{self.active_target}% requested · Charging never confirmed within 10 min; stopped.",
            )
        elif self.started_at is not None and status in ("STOPPED", "COMPLETED", "INTERRUPTED"):
            self.push.charging_ended(
                automatic=False, session_id=self.started_at.isoformat(),
                start_soc=self.session_start_soc, end_soc=self._raw(self.battery),
                target=self.active_target, status=status, reason=message,
            )
        if (status == "STOPPED" and self.stop_started_at is not None
                and self.stop_watch_until is None):
            self.stop_watch_until = dt_util.utcnow() + MANUAL_STOP_WATCH
        self.owned = False
        self.armed = False
        self.active_target = None
        self.session_start_soc = None
        self.started_at = None
        self.observed_active = False
        self.manual_start_until = None
        self.manual_off_since = None
        self.manual_off_report = None
        self.stop_requested_at = None
        self.stop_started_at = None
        self.stop_attempts = 0
        self.off_observations = 0
        self.status = status
        self.message = message
        self._remember_manual_session(False)
        self._notify()
        if hasattr(self.hass, "async_create_task"):
            # A new explicit request queued behind the manual STOP must
            # receive ownership before ordinary schedule reconciliation.
            self.hass.async_create_task(
                self.async_tick() if self.pending_manual_target is not None
                else self.async_reconcile_automatic()
            )

    def _power_active(self):
        if not self.charging_power:
            return False
        try:
            return float(self._raw(self.charging_power)) > 0.25
        except (TypeError, ValueError):
            return False

    def _stopped_state(self):
        """Require fresh post-request Geely switch OFF and no power."""
        if self.stop_started_at is None:
            return False
        for entity in (self.charging_switch, self.charging_power):
            if not entity:
                continue
            state = self._state(entity)
            timestamp = (getattr(state, "last_reported", None)
                         or getattr(state, "last_updated", None))
            if (not isinstance(timestamp, datetime) or timestamp.tzinfo is None
                    or timestamp <= self.stop_started_at):
                return False
        if self._raw(self.charging_switch) != "off":
            return False
        if not self.charging_power:
            return True
        try:
            power = float(self._raw(self.charging_power))
            return isfinite(power) and 0 <= power <= 0.25
        except (TypeError, ValueError):
            return False  # Unknown power is not positive stop confirmation.

    async def async_stop(self):
        """Explicit manual STOP also works for an observed older-version charge.

        The user's request to Stop manual is a real vehicle command, not a
        requirement that the current process previously issued START.
        """
        self._clear_manual_request()
        if self.owned:
            async with self._lock:
                await self._stop_locked("User requested manual stop")
            # The completed-session push is emitted only after OFF is observed.
            if self.public_mode():
                self.push.emit(
                    fresh_event_id("manual-stop-blocked"),
                    "Geely manual STOP blocked",
                    "Public charging mode prevented a vehicle STOP command.",
                )
            return
        if self.public_mode():
            self.status = "BLOCKED"
            self.message = "Public charging mode: use Geely to stop public charging"
            self._notify()
            self.push.emit(
                fresh_event_id("manual-stop-public-block"),
                "Geely manual STOP blocked",
                "Public Charging Mode is ON; stop directly in Geely.",
            )
            return
        if self._vehicle_indicates_charging() or self.unmanaged_charge:
            # Use the automatic safety controller's already hardened STOP
            # verification path, without claiming manual ownership.
            async with self.auto._lock:
                if self.auto.stop_requested_at is None:
                    await self.auto._request_stop(
                        "Explicit Stop manual for observed charging"
                    )
            self.status = "STOP_REQUESTED"
            self.message = "Stopping observed charge; waiting for Geely verification"
            self._notify()
            # The automatic stop path emits the single final stopped push.
            return
        self.status = "IDLE"
        self.message = "No charge detected to stop"
        self._notify()
        self.push.emit(
            fresh_event_id("manual-stop-not-charging"),
            "Geely manual STOP", "No active charging detected; no stop was needed."
        )

    async def async_tick(self):
        """Observe manual ownership and verify stops; never blind-start."""
        self._observe_unmanaged()
        async with self._lock:
            if self.pending_manual_target is not None:
                await self._process_manual_request_locked()
            if self.public_mode():
                self.stop_watch_until = None
            if self.stop_watch_until is not None and not self.owned:
                if self.auto.owned:
                    # A new, authorised automatic charge supersedes the old
                    # manual cancellation watchdog; never stop that session.
                    self.stop_watch_until = None
                elif dt_util.utcnow() >= self.stop_watch_until:
                    self.stop_watch_until = None
                elif (self._raw(self.charging_switch) == "on"
                      or self._power_active()):
                    self.owned = True
                    await self._stop_locked(
                        "Delayed charging after manual stop; enforcing cancellation"
                    )
                    return
            if not self.owned:
                return
            guards = self._guards()
            if self.public_mode():
                # Avoid commanding a public charge if the car was relocated.
                self._finish(
                    "BLOCKED",
                    "Public mode enabled; live test released. Check charge manually",
                )
                return

            if self.stop_requested_at is not None:
                self.off_observations = (
                    self.off_observations + 1 if self._stopped_state() else 0
                )
                if (self.off_observations >= 2 and self.stop_started_at is not None
                        and dt_util.utcnow() - self.stop_started_at >= MANUAL_STOP_SETTLE):
                    self._finish("STOPPED", f"{self.stop_note}; Geely reports stopped")
                    return
                if (
                    dt_util.utcnow() - self.stop_requested_at >= timedelta(seconds=30)
                ):
                    if self._stopped_state():
                        return
                    if self.stop_attempts < 3:
                        await self._stop_locked("Retrying stop confirmation")
                    elif (self.stop_started_at is not None
                          and dt_util.utcnow() - self.stop_started_at >= timedelta(minutes=5)):
                        self.status = "ERROR"
                        self.message = "Stop unconfirmed after 5 minutes: verify in car"
                        self._notify()
                        self.push.emit(
                            f"manual:stop-unconfirmed:{self.started_at}",
                            "Geely charging warning",
                            "Charging may still be active; OFF not reported after 5 minutes. Check vehicle.",
                        )
                    else:
                        self.status = "STOP_REQUESTED"
                        self.message = "STOP sent; waiting for fresh Geely OFF telemetry"
                        self._notify()
                return

            if (self.entry.options.get("emergency_stop", False) is True
                    or any(guards.get(key) not in (None, "off") for key in MONITORED_GUARDS)):
                await self._stop_locked("Safety interlock activated")
                return

            if self._manual_recovery_started is not None:
                if self._raw(self.charging_switch) == "on" or self._power_active():
                    self.observed_active = True
                    self._manual_recovery_started = None
                elif dt_util.utcnow() - self._manual_recovery_started < timedelta(seconds=90):
                    self.status = "RECOVERING"
                    self.message = "Checking prior manual charge; no duplicate START"
                    self._notify()
                    return
                else:
                    raw_soc = self._raw(self.battery)
                    try:
                        restored_soc = float(raw_soc)
                    except (TypeError, ValueError):
                        restored_soc = None
                    if (restored_soc is None
                            or self._raw(self.charging_switch) not in ("on", "off")):
                        self.status = "RECOVERING"
                        self.message = "Cannot classify old charge until Geely refreshes"
                        self._notify()
                        return
                    if restored_soc >= self.active_target or (
                            self.active_target == 100 and restored_soc >= 99):
                        self._finish("COMPLETED", "Previous manual charge finished in vehicle")
                    else:
                        self._finish("INTERRUPTED", "Previous manual charge ended below target")
                    return

            raw = self._raw(self.battery)
            try:
                soc = float(raw)
            except (ValueError, TypeError):
                soc = None
            if should_stop_owned_session(
                target=self.active_target, soc=soc, emergency=False
            ):
                await self._stop_locked(
                    "Target reached or battery telemetry unavailable"
                )
                return

            if self.manual_start_until is not None and not self.observed_active:
                await self._verify_manual_start_locked(soc)
                return

            # Once genuinely running, require distinct fresh OFF/zero
            # reports over at least a minute. Multiple ticks on the same
            # cached state must not end a manual charge prematurely.
            if self._manual_start_confirmed():
                self.observed_active = True
                self.off_observations = 0
                self.manual_off_since = None
                self.manual_off_report = None
            elif self.observed_active and self._manual_idle_after():
                report = self._manual_report_time(self.charging_switch)
                if self.charging_power:
                    report = min(report, self._manual_report_time(self.charging_power))
                if self.manual_off_report is None:
                    self.manual_off_since = dt_util.utcnow()
                    self.off_observations = 1
                elif report > self.manual_off_report:
                    self.off_observations += 1
                if self.manual_off_report is None or report > self.manual_off_report:
                    self.manual_off_report = report
            else:
                self.off_observations = 0
                self.manual_off_since = None
                self.manual_off_report = None

            if (self.observed_active and self.off_observations >= 2
                    and self.manual_off_since is not None
                    and dt_util.utcnow() - self.manual_off_since >= timedelta(seconds=60)):

                if soc is not None and (
                        soc >= self.active_target
                        or (self.active_target == 100 and soc >= 99)):
                    self._finish("COMPLETED", "Geely ended charge at target")
                else:
                    self._finish("INTERRUPTED", "Geely ended manual charge below target")
                return

    async def async_shutdown(self):
        await self.auto.async_shutdown()
        await self.scheduled_climate.async_shutdown()
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        # Reload/restart is NOT a user request to stop a real charging
        # session. Owner and explicit pending-stop markers are persisted.
        # On next setup, recovery will observe Geely before issuing commands.
        self._notify()
