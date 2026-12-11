"""Exercise actual async live-controller behavior using a fake HA runtime.

This compiles the production class body without importing Home Assistant;
it checks real start, stop, retry/confirmation, and 100%-termination semantics.
"""
import ast
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import importlib.util
from math import isfinite
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1] / "custom_components/geely_smart_charge_climate"

spec = importlib.util.spec_from_file_location("geely_safety_runtime", ROOT / "live_safety.py")
safety = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = safety
spec.loader.exec_module(safety)

activity_spec = importlib.util.spec_from_file_location(
    "geely_vehicle_activity_test", ROOT / "vehicle_activity.py"
)
activity = importlib.util.module_from_spec(activity_spec)
sys.modules[activity_spec.name] = activity
activity_spec.loader.exec_module(activity)

tree = ast.parse((ROOT / "live_control.py").read_text(encoding="utf-8"))
body = next(node for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "LiveChargeController")
class DummyPush:
    def __init__(self, runtime):
        self.events = []

    def observe_charging(self):
        return None

    def emit(self, key, title, message):
        self.events.append((key, title, message))
        return True

    def charging_ended(self, **details):
        self.events.append(("ended", details))

    def check_control_changes(self):
        return None


def fake_fresh_event_id(key):
    return key


class DummyAutomatic:
    def __init__(self, manual):
        self.manual = manual
        self.owned = False
        self.stop_requested_at = None
        self.mode = "Off"
        self.stop_watch_until = None
        self.unexpected_since = None
        self._lock = asyncio.Lock()

    async def async_set_mode(self, mode, deliberate=True):
        self.mode = mode

    async def async_request_resume(self):
        return None

    async def _request_stop(self, message):
        self.stop_requested_at = datetime.now(timezone.utc)
        await self.manual.hass.services.async_call(
            "switch", "turn_off",
            {"entity_id": self.manual.charging_switch}, blocking=True,
        )

    def _update(self, status, message):
        return None

    def _release(self, status, message):
        self.owned = False
        self.stop_requested_at = None

    def _supersede_for_manual(self):
        if self.owned:
            self._release("TRANSFERRED", "Scheduled charge superseded")

    async def async_tick(self):
        return None

    async def async_shutdown(self):
        return None

    async def async_restore(self):
        return None


class DummyScheduledClimate:
    def __init__(self, manual):
        self.manual = manual
        self.status = "IDLE"
        self.message = "No schedule"
        self.active = None
        self.manual_expires_at = None
        self.events = []

    async def async_tick(self):
        return None

    async def async_manual_override(self, action):
        self.events.append(("override", action))

    async def async_manual_result(self, action, success):
        self.events.append(("result", action, success))

    async def async_request_manual(self, action):
        await self.async_manual_override(action)
        success = await self.manual.climate.apply(action)
        await self.async_manual_result(action, success)
        return success

    async def async_shutdown(self):
        return None


class DummyClimate:
    def __init__(self, hass, entry, notify):
        self.status = "IDLE"
        self.message = "No commands sent"
        self.entities = {"climate": "climate.car"}

    async def apply(self, action):
        self.status = action
        return True


env = {
    "AutomaticChargeController": DummyAutomatic,
    "ManualClimateController": DummyClimate,
    "VehiclePushNotifications": DummyPush,
    "fresh_event_id": fake_fresh_event_id,
    "ScheduledClimateController": DummyScheduledClimate,
    "vehicle_activity": activity.vehicle_activity,
    "MANUAL_STOP_SETTLE": timedelta(0),
    "MANUAL_STOP_WATCH": timedelta(minutes=5),
    "datetime": datetime,
    "asyncio": asyncio,
    "isfinite": isfinite,
    "timedelta": timedelta,
    "dt_util": SimpleNamespace(utcnow=lambda: datetime.now(timezone.utc)),
    "callback": lambda fn: fn,
    "CONF_BATTERY_ENTITY": "battery_entity",
    "CONF_CHARGING_SWITCH": "charging_switch",
    "CONF_CHARGING_POWER": "charging_power",
    "discover_plug_entity": lambda hass, sensor: "binary_sensor.plug",
    "discover_charging_power_entity": lambda hass, sensor: None,
    "start_preflight": safety.start_preflight,
    "should_stop_owned_session": safety.should_stop_owned_session,
    "MONITORED_GUARDS": (
        safety.LEGACY_CONTROLLER, safety.LEGACY_ACTIVE,
        safety.OLD_FULL_CHARGE, safety.PUBLIC_MODE, safety.EMERGENCY_STOP,
    ),
    "PUBLIC_MODE": safety.PUBLIC_MODE,
    "EMERGENCY_STOP": safety.EMERGENCY_STOP,
    "_LOGGER": SimpleNamespace(exception=lambda *a: None),
}
exec(compile(ast.Module(body=[body], type_ignores=[]), "live_control.py", "exec"), env)
LiveChargeController = env["LiveChargeController"]


class FakeServices:
    def __init__(self, states):
        self.states = states
        self.calls = []

    async def async_call(self, domain, service, data, blocking):
        self.calls.append((domain, service, data["entity_id"]))
        self.states.data["switch.car"] = SimpleNamespace(
            state="on" if service == "turn_on" else "off"
        )
        self.states.data["sensor.power"] = SimpleNamespace(
            state="6.5" if service == "turn_on" else "0.0"
        )


class FakeStates:
    def __init__(self):
        self.data = {
            "sensor.battery": SimpleNamespace(state="72"),
            "switch.car": SimpleNamespace(state="off"),
            "sensor.power": SimpleNamespace(state="0"),
            "binary_sensor.plug": SimpleNamespace(state="on"),
            **{key: SimpleNamespace(state="off")
               for key in env["MONITORED_GUARDS"]},
        }

    def get(self, entity_id):
        old = self.data.get(entity_id)
        if old is None:
            return None
        return SimpleNamespace(
            state=old.state,
            attributes=getattr(old, "attributes", {}),
            last_reported=getattr(old, "last_reported",
                                  datetime.now(timezone.utc) + timedelta(seconds=1)),
        )


class LiveControllerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        states = FakeStates()
        services = FakeServices(states)
        hass = SimpleNamespace(
            states=states, services=services, async_create_task=asyncio.create_task,
            config_entries=SimpleNamespace(async_update_entry=
                                   lambda entry, options: setattr(entry, "options", options)))
        entry = SimpleNamespace(data={
            "battery_entity": "sensor.battery",
            "charging_switch": "switch.car",
            "charging_power": "sensor.power",
        }, options={})
        self.controller = LiveChargeController(hass, entry)
        self.states = states
        self.services = services

    async def test_all_finished_manual_comfort_buttons_use_real_climate_path(self):
        for action in ("Cool", "Warm", "custom", "off"):
            with self.subTest(action=action):
                await self.controller.async_manual_climate(action)
                self.assertEqual(self.controller.climate.status, action)
                self.assertEqual(
                    self.controller.scheduled_climate.events[-2:],
                    [("override", action), ("result", action, True)],
                )
        # The climate buttons must not send or interfere with charging commands.
        self.assertEqual(self.services.calls, [])

    async def test_no_automatic_commands_when_disarmed(self):
        await self.controller.async_tick()
        self.assertEqual(self.services.calls, [])
        self.assertEqual(self.controller.status, "IDLE")

    async def test_old_controller_blocks_start_even_if_armed(self):
        self.states.data[safety.LEGACY_CONTROLLER].state = "on"
        await self.controller.async_arm(True)
        await self.controller.async_start()
        self.assertEqual(self.controller.status, "BLOCKED")
        self.assertEqual(self.services.calls, [])

    async def test_one_percent_charge_stops_at_target_and_confirms(self):
        await self.controller.async_arm(True)
        await self.controller.async_set_target(73)
        await self.controller.async_start()
        self.assertEqual(self.services.calls[-1][1], "turn_on")
        self.assertEqual(self.controller.status, "RUNNING")

        self.states.data["sensor.battery"].state = "73"
        await self.controller.async_tick()
        self.assertEqual(self.services.calls[-1][1], "turn_off")
        self.assertTrue(self.controller.owned)
        self.assertEqual(self.controller.status, "STOP_REQUESTED")

        await self.controller.async_tick()
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "STOPPED")
        self.assertFalse(self.controller.owned)
        self.assertFalse(self.controller.armed)

    async def test_100_never_auto_stops(self):
        await self.controller.async_arm(True)
        await self.controller.async_set_target(100)
        await self.controller.async_start()
        self.states.data["sensor.battery"].state = "100"
        await self.controller.async_tick()
        self.assertEqual([call[1] for call in self.services.calls], ["turn_on"])
        self.assertTrue(self.controller.owned)

        await self.controller.async_stop()
        self.assertEqual(self.services.calls[-1][1], "turn_off")

    async def test_old_arm_flag_is_not_a_vehicle_stop_control(self):
        # There is no normal arm-test button; changing this legacy in-memory
        # flag must not stop a real vehicle session.
        await self.controller.async_start_manual()
        await self.controller.async_arm(False)
        self.assertEqual([c[1] for c in self.services.calls], ["turn_on"])
        self.assertTrue(self.controller.owned)

    async def test_new_manual_target_is_saved_across_controller_instances(self):
        await self.controller.async_set_target(87)
        self.assertEqual(self.controller.entry.options["manual_charge_target"], 87)
        rebuilt = LiveChargeController(self.controller.hass, self.controller.entry)
        self.assertEqual(rebuilt.target, 87)

    async def test_new_charge_hours_after_startup_not_protected_as_legacy(self):
        await self.controller.async_restore()
        # During startup there was no active vehicle charging.
        self.assertFalse(self.controller.unmanaged_charge)
        # Later plug-in unexpectedly starts vehicle charging.
        self.controller._startup_observation_until = (
            datetime.now(timezone.utc) - timedelta(seconds=1)
        )
        self.states.data["switch.car"].state = "on"
        self.states.data["sensor.power"].state = "6.5"
        self.controller._observe_unmanaged()
        # The active automatic schedule must now decide whether the new
        # charge is authorised, and must NOT inherit old-reload protection.
        self.assertFalse(self.controller.unmanaged_charge)
        self.assertTrue(self.controller._vehicle_indicates_charging())

    async def test_preexisting_charge_is_detected_without_claiming_manual_target(self):
        self.states.data["switch.car"].state = "on"
        self.states.data["sensor.power"].state = "6.5"
        await self.controller.async_restore()
        self.assertTrue(self.controller.unmanaged_charge)
        self.assertFalse(self.controller.owned)
        self.assertEqual(self.controller.status, "EXTERNAL")
        self.assertEqual(self.services.calls, [])
        await self.controller.async_start_manual(80)
        self.assertEqual(self.controller.status, "RUNNING")
        self.assertTrue(self.controller.owned)
        self.assertFalse(self.controller.unmanaged_charge)
        self.assertEqual(self.services.calls, [])

    async def test_active_automatic_charge_during_startup_is_not_external(self):
        # The Geely may begin charging immediately upon plug-in/reload.
        # Within 120 seconds, automatic intent must still be able to stop it.
        self.controller.entry.options["automatic_charging_enabled"] = True
        self.states.data["switch.car"].state = "on"
        self.states.data["sensor.power"].state = "6.5"
        await self.controller.async_restore()
        self.assertFalse(self.controller.unmanaged_charge)
        self.assertFalse(self.controller.owned)
        self.assertEqual(self.controller.auto.mode, "Active")

    async def test_new_charge_in_startup_window_uses_automatic_policy(self):
        self.controller.entry.options["automatic_charging_enabled"] = True
        await self.controller.async_restore()
        self.assertFalse(self.controller.unmanaged_charge)
        # Still inside the startup observation window, but AFTER initial
        # observation (not a genuinely pre-existing charge).
        self.states.data["switch.car"].state = "on"
        self.states.data["sensor.power"].state = "6.5"
        self.controller._observe_unmanaged()
        self.assertFalse(self.controller.unmanaged_charge)
        self.assertEqual(self.controller.auto.mode, "Active")

    async def test_enabling_automatic_clears_previous_external_observation(self):
        self.states.data["switch.car"].state = "on"
        self.states.data["sensor.power"].state = "6.5"
        await self.controller.async_restore()
        self.assertTrue(self.controller.unmanaged_charge)
        await self.controller.async_set_automatic_enabled(True)
        self.assertFalse(self.controller.unmanaged_charge)
        self.assertEqual(self.controller.auto.mode, "Active")

    async def test_public_mode_preserves_charge_on_reload(self):
        self.controller.entry.options["automatic_charging_enabled"] = True
        self.controller.entry.options["public_charging_mode"] = True
        self.states.data["switch.car"].state = "on"
        self.states.data["sensor.power"].state = "6.5"
        await self.controller.async_restore()
        self.assertEqual(self.controller.auto.mode, "Off")
        self.assertEqual(self.services.calls, [])

    async def test_dedicated_charger_requires_opt_in_freshness_and_meaningful_power(self):
        sensor = "sensor.test_charger"
        self.controller.entry.options.update({
            "charger_power_entity": sensor,
            "charger_assist_enabled": True,
            "charger_exclusive_confirmed": True,
        })
        state = SimpleNamespace(state="6900", attributes={"unit_of_measurement": "W"},
                                last_reported=datetime.now(timezone.utc))
        # The default fake state getter fabricates future timestamps and
        # discards attributes. Preserve the real charger fixture here.
        old_get = self.states.get
        self.states.get = lambda entity: state if entity == sensor else old_get(entity)
        self.assertTrue(self.controller.assisted_charging())
        self.assertAlmostEqual(self.controller._wallbox_kw(), 6.9)
        state.state = "160"
        self.assertFalse(self.controller.assisted_charging())
        state.state = "6900"
        state.last_reported -= timedelta(minutes=3)
        self.assertFalse(self.controller.assisted_charging())
        state.last_reported = datetime.now(timezone.utc)
        self.controller.entry.options["charger_exclusive_confirmed"] = False
        self.assertFalse(self.controller.assisted_charging())

    async def test_tesla_idle_power_is_corrected_by_open_contactor(self):
        power = "sensor.tesla_wall_connector_total_power"
        contactor = "binary_sensor.tesla_wall_connector_contactor_closed"
        self.states.data[power] = SimpleNamespace(
            state="0.1198", attributes={"unit_of_measurement": "kW"},
            last_reported=datetime.now(timezone.utc),
        )
        self.states.data[contactor] = SimpleNamespace(
            state="off", last_reported=datetime.now(timezone.utc),
        )
        self.assertAlmostEqual(self.controller._raw_wallbox_kw(), 0.1198)
        self.assertEqual(self.controller.wallbox_reading(), (0.0, "contactor_open"))
        self.controller.entry.options.update({
            "charger_power_entity": power,
            "charger_assist_enabled": True,
            "charger_exclusive_confirmed": True,
        })
        self.assertFalse(self.controller.assisted_charging())
        self.states.data[power].state = "6.9"
        self.assertFalse(self.controller.assisted_charging())
        self.states.data[contactor].state = "on"
        self.assertEqual(self.controller.wallbox_reading(), (6.9, "contactor_closed"))
        self.assertTrue(self.controller.assisted_charging())
        self.states.data[contactor].state = "unavailable"
        self.assertEqual(self.controller.wallbox_reading(),
                         (6.9, "contactor_unconfirmed_raw_fallback"))
        self.assertTrue(self.controller.assisted_charging())
        self.states.data[contactor].state = "off"
        self.states.data[contactor].last_reported -= timedelta(minutes=3)
        self.assertEqual(self.controller.wallbox_reading(),
                         (6.9, "stale_open_contactor_raw_fallback"))
        self.assertTrue(self.controller.assisted_charging())

    async def test_tesla_missing_contactor_and_generic_source_fallback(self):
        raw = "sensor.tesla_wall_connector_total_power"
        self.states.data[raw] = SimpleNamespace(
            state="119.8", attributes={"unit_of_measurement": "W"}
        )
        self.assertAlmostEqual(self.controller._wallbox_kw(), 0.1198)
        self.assertEqual(self.controller.wallbox_reading()[1],
                         "contactor_unconfirmed_raw_fallback")
        self.controller.entry.options["charger_power_entity"] = "sensor.other_charger"
        self.states.data["sensor.other_charger"] = SimpleNamespace(
            state="6900", attributes={"unit_of_measurement": "W"}
        )
        self.states.data["binary_sensor.tesla_wall_connector_contactor_closed"] = SimpleNamespace(
            state="off"
        )
        self.assertIsNone(self.controller.wallbox_contactor)
        self.assertEqual(self.controller.wallbox_reading(), (6.9, "raw_power_no_contactor"))
        self.states.data["sensor.other_charger"].state = "unavailable"
        self.assertIsNone(self.controller._wallbox_kw())

    async def test_wallbox_power_does_not_affect_manual_stop_confirmation(self):
        self.states.data["sensor.tesla_wall_connector_total_power"] = SimpleNamespace(
            state="0"
        )
        await self.controller.async_set_target(80)
        await self.controller.async_start_manual()
        # Geely OFF/0 is authoritative even if charger reports stale power.
        self.states.data["sensor.tesla_wall_connector_total_power"].state = "6.89"
        await self.controller.async_stop()
        await self.controller.async_tick()
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "STOPPED")
        self.states.data["sensor.tesla_wall_connector_total_power"].state = "0.0"
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "STOPPED")

    async def test_manual_stop_explicitly_stops_preexisting_unmanaged_charge(self):
        self.states.data["switch.car"].state = "on"
        self.states.data["sensor.power"].state = "6.5"
        await self.controller.async_restore()
        await self.controller.async_stop()
        self.assertEqual([c[1] for c in self.services.calls], ["turn_off"])
        self.assertEqual(self.controller.status, "STOP_REQUESTED")

    async def test_reload_does_not_interrupt_sub_100_manual_charge(self):
        await self.controller.async_set_target(80)
        await self.controller.async_start_manual()
        self.assertEqual(self.services.calls[-1][1], "turn_on")
        await self.controller.async_shutdown()
        self.assertEqual([c[1] for c in self.services.calls], ["turn_on"])
        self.assertTrue(self.controller.entry.options["manual_session"]["active"])
        recovered = LiveChargeController(self.controller.hass, self.controller.entry)
        await recovered.async_restore()
        self.assertTrue(recovered.owned)
        self.assertEqual(self.services.calls[-1][1], "turn_on")

    async def test_product_manual_start_does_not_require_arm_toggle(self):
        self.assertFalse(self.controller.armed)
        await self.controller.async_set_target(73)
        await self.controller.async_start_manual()
        self.assertTrue(self.controller.owned)
        self.assertEqual(self.services.calls[-1][1], "turn_on")
        self.assertEqual(self.controller.active_target, 73)
        await self.controller.async_stop()
        self.assertEqual(self.services.calls[-1][1], "turn_off")
        await self.controller.async_tick()
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "STOPPED")

    async def test_authorised_manual_start_cancels_old_auto_rebound_watch(self):
        # Recreate a prior automatic STOP followed by a genuine manual START.
        self.controller.auto.stop_watch_until = (
            datetime.now(timezone.utc) + timedelta(minutes=5)
        )
        await self.controller.async_start_manual(80)
        self.assertTrue(self.controller.owned)
        self.assertIsNone(self.controller.auto.stop_watch_until)
        self.assertEqual([call[1] for call in self.services.calls], ["turn_on"])

    async def test_blocked_manual_start_preserves_old_auto_rebound_watch(self):
        # Do not silently disable protection for a manual request that fails
        # preflight (for example, unplugged vehicle).
        watch = datetime.now(timezone.utc) + timedelta(minutes=5)
        self.controller.auto.stop_watch_until = watch
        self.states.data["binary_sensor.plug"].state = "off"
        await self.controller.async_start_manual(80)
        self.assertFalse(self.controller.owned)
        self.assertEqual(self.services.calls, [])
        self.assertEqual(self.controller.auto.stop_watch_until, watch)

    async def test_pending_automatic_stop_keeps_enabled_mode(self):
        self.controller.entry.options["automatic_charging_enabled"] = True
        self.controller.auto.mode = "Active"
        self.controller.auto.stop_requested_at = datetime.now(timezone.utc)
        await self.controller.async_reconcile_automatic()
        self.assertEqual(self.controller.auto.mode, "Active")

    async def test_manual_start_queues_behind_pending_automatic_stop_confirmation(self):
        self.controller.auto.stop_requested_at = datetime.now(timezone.utc)
        await self.controller.async_start_manual(80)
        self.assertFalse(self.controller.owned)
        self.assertEqual(self.services.calls, [])
        self.assertEqual(self.controller.status, "WAITING_FOR_STOP")
        self.assertEqual(self.controller.pending_manual_target, 80)
        self.controller.auto.stop_requested_at = None
        await self.controller.async_tick()
        self.assertTrue(self.controller.owned)
        self.assertEqual(self.controller.active_target, 80)
        self.assertEqual([c[1] for c in self.services.calls], ["turn_on"])

    async def test_manual_adopts_active_automatic_charge_without_duplicate_command(self):
        self.controller.auto.owned = True
        self.controller.auto.mode = "Active"
        self.states.data["switch.car"].state = "on"
        self.states.data["sensor.power"].state = "6.5"
        await self.controller.async_start_manual(100)
        self.assertTrue(self.controller.owned)
        self.assertFalse(self.controller.auto.owned)
        self.assertEqual(self.controller.auto.mode, "Off")
        self.assertEqual(self.controller.active_target, 100)
        self.assertEqual(self.services.calls, [])

    async def test_manual_waits_for_delayed_plug_report(self):
        self.states.data["binary_sensor.plug"].state = "off"
        await self.controller.async_start_manual(80)
        self.assertEqual(self.controller.pending_manual_target, 80)
        self.assertEqual(self.services.calls, [])
        self.states.data["binary_sensor.plug"].state = "on"
        await self.controller.async_tick()
        self.assertTrue(self.controller.owned)
        self.assertEqual([c[1] for c in self.services.calls], ["turn_on"])

    async def test_expired_manual_request_cannot_start_later(self):
        self.controller.auto.stop_requested_at = datetime.now(timezone.utc)
        await self.controller.async_start_manual(80)
        self.controller.pending_manual_until -= timedelta(minutes=11)
        self.controller.auto.stop_requested_at = None
        await self.controller.async_tick()
        self.assertIsNone(self.controller.pending_manual_target)
        self.assertFalse(self.controller.owned)
        self.assertEqual(self.services.calls, [])

    async def test_queued_manual_request_cancelled_by_emergency(self):
        self.controller.auto.stop_requested_at = datetime.now(timezone.utc)
        await self.controller.async_start_manual(80)
        await self.controller.async_emergency_stop()
        self.assertIsNone(self.controller.pending_manual_target)
        self.controller.auto.stop_requested_at = None
        await self.controller.async_tick()
        self.assertFalse(self.controller.owned)
        self.assertNotIn("turn_on", [c[1] for c in self.services.calls])

    async def test_manual_request_cannot_bypass_public_or_emergency(self):
        self.controller.entry.options["public_charging_mode"] = True
        await self.controller.async_start_manual(80)
        self.assertIsNone(self.controller.pending_manual_target)
        self.assertFalse(self.controller.owned)
        self.controller.entry.options["public_charging_mode"] = False
        self.controller.entry.options["emergency_stop"] = True
        await self.controller.async_start_manual(80)
        self.assertIsNone(self.controller.pending_manual_target)
        self.assertEqual(self.services.calls, [])

    async def test_manual_target_can_change_while_charging(self):
        await self.controller.async_start_manual(80)
        await self.controller.async_start_manual(100)
        self.assertTrue(self.controller.owned)
        self.assertEqual(self.controller.active_target, 100)
        self.assertEqual([c[1] for c in self.services.calls], ["turn_on"])

    def manual_test_clock(self):
        old = env["dt_util"].utcnow
        clock = {"now": datetime.now(timezone.utc)}
        env["dt_util"].utcnow = lambda: clock["now"]
        self.addCleanup(setattr, env["dt_util"], "utcnow", old)
        return clock

    def manual_report(self, clock, **states):
        for key, value in states.items():
            entity = {"plug": "binary_sensor.plug", "soc": "sensor.battery",
                      "switch": "switch.car", "power": "sensor.power"}[key]
            self.states.data[entity] = SimpleNamespace(
                state=value, last_reported=clock["now"]
            )

    async def test_manual_waits_for_fresh_battery_after_press(self):
        clock = self.manual_test_clock()
        self.manual_report(clock, plug="on", soc="80", switch="off", power="0")
        self.states.data["sensor.battery"].last_reported -= timedelta(minutes=5)
        await self.controller.async_start_manual(80)
        self.assertEqual(self.controller.pending_manual_target, 80)
        self.assertEqual(self.services.calls, [])
        clock["now"] += timedelta(seconds=30)
        self.manual_report(clock, plug="on", soc="72", switch="off", power="0")
        # Simulate delayed power after ON.
        async def delayed(*args, **kwargs):
            self.services.calls.append(("switch", "turn_on", "switch.car"))
        self.services.async_call = delayed
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "STARTING")
        self.assertEqual(len(self.services.calls), 1)

    async def test_manual_start_waits_beyond_three_minutes_for_power(self):
        clock = self.manual_test_clock()
        self.manual_report(clock, plug="on", soc="72", switch="off", power="0")
        async def optimistic(*args, **kwargs):
            self.services.calls.append(("switch", "turn_on", "switch.car"))
            self.manual_report(clock, switch="on", power="0")
        self.services.async_call = optimistic
        await self.controller.async_start_manual(80)
        self.assertFalse(self.controller.observed_active)
        clock["now"] += timedelta(minutes=4)
        self.manual_report(clock, plug="on", soc="72", switch="on", power="0")
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "STARTING")
        self.assertEqual(len(self.services.calls), 1)
        clock["now"] += timedelta(minutes=1)
        self.manual_report(clock, switch="on", power="6.5")
        await self.controller.async_tick()
        self.assertTrue(self.controller.observed_active)
        self.assertEqual(self.controller.status, "RUNNING")
        self.assertEqual(len(self.services.calls), 1)

    async def test_manual_start_retries_only_fresh_idle_after_command(self):
        clock = self.manual_test_clock()
        self.manual_report(clock, plug="on", soc="72", switch="off", power="0")
        async def ignored(*args, **kwargs):
            self.services.calls.append(("switch", "turn_on", "switch.car"))
        self.services.async_call = ignored
        await self.controller.async_start_manual(80)
        clock["now"] += timedelta(seconds=95)
        await self.controller.async_tick()
        self.assertEqual(len(self.services.calls), 1)  # old OFF report
        self.manual_report(clock, plug="on", soc="72", switch="off", power="0")
        await self.controller.async_tick()
        self.assertEqual(len(self.services.calls), 2)
        await self.controller.async_tick()
        self.assertEqual(len(self.services.calls), 2)  # no rapid retry
        clock["now"] += timedelta(seconds=95)
        self.manual_report(clock, plug="on", soc="73", switch="on", power="6.5")
        await self.controller.async_tick()
        self.assertTrue(self.controller.observed_active)
        self.assertEqual(len(self.services.calls), 2)

    async def test_manual_service_error_recovers_if_vehicle_starts(self):
        clock = self.manual_test_clock()
        self.manual_report(clock, plug="on", soc="72", switch="off", power="0")
        async def uncertain(*args, **kwargs):
            self.services.calls.append(("switch", "turn_on", "switch.car"))
            raise RuntimeError("vehicle request pending")
        self.services.async_call = uncertain
        await self.controller.async_start_manual(80)
        self.assertTrue(self.controller.owned)
        self.assertEqual(self.controller.manual_start_error, "RuntimeError")
        clock["now"] += timedelta(minutes=4)
        self.manual_report(clock, plug="on", soc="72", switch="on", power="6.5")
        await self.controller.async_tick()
        self.assertTrue(self.controller.observed_active)
        self.assertEqual(len(self.services.calls), 1)

    async def test_manual_start_timeout_stops_without_unbounded_retries(self):
        clock = self.manual_test_clock()
        self.manual_report(clock, plug="on", soc="72", switch="off", power="0")
        async def ignored(domain, action, data, blocking):
            self.services.calls.append((domain, action, data["entity_id"]))
        self.services.async_call = ignored
        await self.controller.async_start_manual(80)
        for _ in range(3):
            clock["now"] += timedelta(seconds=95)
            self.manual_report(clock, plug="on", soc="72", switch="off", power="0")
            await self.controller.async_tick()
        self.assertEqual(self.controller.manual_start_attempts, 3)
        clock["now"] += timedelta(minutes=6)
        self.manual_report(clock, plug="on", soc="72", switch="off", power="0")
        await self.controller.async_tick()
        self.assertEqual([c[1] for c in self.services.calls],
                         ["turn_on", "turn_on", "turn_on", "turn_off"])

    async def test_manual_stop_cancels_start_recovery(self):
        clock = self.manual_test_clock()
        self.manual_report(clock, plug="on", soc="72", switch="off", power="0")
        async def ignored(domain, action, data, blocking):
            self.services.calls.append((domain, action, data["entity_id"]))
        self.services.async_call = ignored
        await self.controller.async_start_manual(80)
        await self.controller.async_stop()
        clock["now"] += timedelta(minutes=2)
        self.manual_report(clock, plug="on", soc="72", switch="off", power="0")
        await self.controller.async_tick()
        self.assertEqual([c[1] for c in self.services.calls], ["turn_on", "turn_off"])

    async def test_running_manual_ignores_repeated_cached_off_observations(self):
        clock = self.manual_test_clock()
        self.manual_report(clock, plug="on", soc="72", switch="on", power="6.5")
        await self.controller.async_start_manual(80)  # adopt observed charge
        clock["now"] += timedelta(minutes=2)
        self.manual_report(clock, switch="off", power="0")
        await self.controller.async_tick()
        clock["now"] += timedelta(seconds=65)
        await self.controller.async_tick()
        await self.controller.async_tick()
        self.assertTrue(self.controller.owned)
        self.manual_report(clock, switch="on", power="6.5")
        await self.controller.async_tick()
        self.assertTrue(self.controller.owned)
        self.assertEqual(self.controller.off_observations, 0)

    async def test_manual_start_pauses_auto_until_resume(self):
        self.controller.auto.mode = "Active"
        await self.controller.async_start_manual(80)
        self.assertEqual(self.controller.auto.mode, "Off")
        await self.controller.async_stop()
        await self.controller.async_tick()
        await self.controller.async_tick()
        await self.controller.async_resume_schedule()
        self.assertEqual(self.controller.auto.mode, "Active")

    async def test_product_manual_stop_rejects_early_cloud_confirmation(self):
        real_utc = env["dt_util"].utcnow
        real_settle = env["MANUAL_STOP_SETTLE"]
        clock = {"now": datetime.now(timezone.utc)}
        env["dt_util"].utcnow = lambda: clock["now"]
        env["MANUAL_STOP_SETTLE"] = timedelta(seconds=30)
        self.addCleanup(setattr, env["dt_util"], "utcnow", real_utc)
        self.addCleanup(env.__setitem__, "MANUAL_STOP_SETTLE", real_settle)
        await self.controller.async_start_manual(80)
        await self.controller.async_stop()
        await self.controller.async_tick()
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "STOP_REQUESTED")
        clock["now"] += timedelta(seconds=31)
        await self.controller.async_tick()
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "STOPPED")
        self.assertIsNotNone(self.controller.stop_watch_until)

    async def test_manual_stop_watchdog_catches_delayed_charge(self):
        await self.controller.async_start_manual(80)
        await self.controller.async_stop()
        await self.controller.async_tick()
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "STOPPED")
        self.states.data["switch.car"].state = "on"
        self.states.data["sensor.power"].state = "6.8"
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "STOP_REQUESTED")
        self.assertEqual(
            [c[1] for c in self.services.calls],
            ["turn_on", "turn_off", "turn_off"],
        )

    async def test_native_emergency_stops_charge_and_latches(self):
        await self.controller.async_start_manual(80)
        self.assertTrue(self.controller.owned)
        await self.controller.async_emergency_stop()
        self.assertTrue(self.controller.entry.options["emergency_stop"])
        self.assertEqual([c[1] for c in self.services.calls], ["turn_on", "turn_off"])
        await self.controller.async_release_emergency_stop()
        self.assertFalse(self.controller.entry.options["emergency_stop"])
        self.assertEqual(self.controller.auto.mode, "Off")

    async def test_automatic_preference_persists_across_restart(self):
        await self.controller.async_set_automatic_enabled(True)
        self.assertTrue(self.controller.entry.options["automatic_charging_enabled"])
        self.assertEqual(self.controller.auto.mode, "Active")
        replacement = LiveChargeController(self.controller.hass, self.controller.entry)
        await replacement.async_restore()
        self.assertEqual(replacement.auto.mode, "Active")
        self.assertEqual(self.services.calls, [])

    async def test_manual_stop_restores_previously_enabled_schedule(self):
        await self.controller.async_set_automatic_enabled(True)
        await self.controller.async_start_manual(80)
        self.assertTrue(self.controller.entry.options["automatic_charging_enabled"])
        self.assertEqual(self.controller.auto.mode, "Off")
        await self.controller.async_stop()
        await self.controller.async_tick()
        await self.controller.async_tick()
        await asyncio.sleep(0)
        self.assertEqual(self.controller.status, "STOPPED")
        self.assertEqual(self.controller.auto.mode, "Active")
        self.assertFalse(self.controller.entry.options["manual_session"]["active"])

    async def test_manually_disabled_preference_stays_off_after_manual_stop(self):
        await self.controller.async_set_automatic_enabled(False)
        await self.controller.async_start_manual(80)
        await self.controller.async_stop()
        await self.controller.async_tick()
        await self.controller.async_tick()
        await asyncio.sleep(0)
        self.assertEqual(self.controller.auto.mode, "Off")

    async def test_emergency_release_restores_saved_auto_intent(self):
        await self.controller.async_set_automatic_enabled(True)
        await self.controller.async_emergency_stop()
        self.assertEqual(self.controller.auto.mode, "Off")
        self.assertTrue(self.controller.entry.options["emergency_stop"])
        await self.controller.async_release_emergency_stop()
        # An explicit STOP is still being verified. Releasing the latch
        # preserves the preference but must not authorise a new START yet.
        self.assertEqual(self.controller.auto.mode, "Off")
        self.assertTrue(self.controller.entry.options["automatic_charging_enabled"])
        self.controller.auto.stop_requested_at = None
        await self.controller.async_reconcile_automatic()
        self.assertEqual(self.controller.auto.mode, "Active")

    async def test_restart_adopts_manual_charge_without_duplicate_start(self):
        self.controller.entry.options["manual_session"] = {
            "active": True, "target": 100,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        self.states.data["switch.car"].state = "on"
        self.states.data["sensor.power"].state = "6.5"
        new = LiveChargeController(self.controller.hass, self.controller.entry)
        await new.async_restore()
        self.assertTrue(new.owned)
        self.assertEqual(new.active_target, 100)
        self.assertEqual(self.services.calls, [])
        await new.async_tick()
        self.assertEqual(self.services.calls, [])
        self.assertTrue(new.observed_active)

    async def test_native_public_mode_blocks_manual_start(self):
        self.controller.entry.options["public_charging_mode"] = True
        await self.controller.async_arm(True)
        await self.controller.async_start()
        self.assertEqual(self.services.calls, [])
        self.assertEqual(self.controller.status, "BLOCKED")

    async def test_public_mode_releases_owned_manual_charge_without_stopping(self):
        await self.controller.async_arm(True)
        await self.controller.async_start()
        self.assertEqual(self.services.calls[-1][1], "turn_on")
        self.controller.entry.options["public_charging_mode"] = True
        await self.controller.async_tick()
        self.assertEqual([c[1] for c in self.services.calls], ["turn_on"])
        self.assertFalse(self.controller.owned)

    async def test_public_mode_blocks_start(self):
        self.states.data[safety.PUBLIC_MODE].state = "on"
        await self.controller.async_arm(True)
        await self.controller.async_start()
        self.assertEqual(self.services.calls, [])
        self.assertEqual(self.controller.status, "BLOCKED")


if __name__ == "__main__":
    unittest.main()
