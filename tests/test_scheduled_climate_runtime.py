"""Exercise real scheduled climate state machine without Home Assistant imports."""
import ast
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import importlib.util
import sys
import types
import unittest
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1] / "custom_components/geely_smart_charge_climate"
pkg = types.ModuleType("climate_runtime_test_package")
pkg.__path__ = [str(ROOT)]
sys.modules[pkg.__name__] = pkg
for name in ("weekly_schedule", "climate_schedule", "charge_climate",
             "comfort", "comfort_display", "climate_windows"):
    spec = importlib.util.spec_from_file_location(
        f"{pkg.__name__}.{name}", ROOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
win = sys.modules[f"{pkg.__name__}.climate_windows"]
slots = sys.modules[f"{pkg.__name__}.climate_schedule"]
linked = sys.modules[f"{pkg.__name__}.charge_climate"]
comfort = sys.modules[f"{pkg.__name__}.comfort"]
comfort_display = sys.modules[f"{pkg.__name__}.comfort_display"]

clock = {"now": datetime(2026, 11, 21, 23, 50,
                         tzinfo=ZoneInfo("Australia/Brisbane"))}
alarm_events = []

def schedule_exact(hass, callback, deadline):
    alarm = {"callback": callback, "at": deadline, "cancelled": False}
    alarm_events.append(alarm)
    def unsubscribe():
        alarm["cancelled"] = True
    return unsubscribe
tree = ast.parse((ROOT / "scheduled_climate.py").read_text())
cls = next(x for x in tree.body if isinstance(x, ast.ClassDef)
           and x.name == "ScheduledClimateController")
env = {"asyncio": asyncio, "datetime": datetime, "timedelta": timedelta,
       "dt_util": SimpleNamespace(now=lambda: clock["now"]),
       "candidate_windows": win.candidate_windows,
       "callback": lambda fn: fn,  # Fake-HA @callback decorator for isolated tests.
       "MANUAL_COMFORT_MAX": timedelta(minutes=30),
       "MANUAL_OFF_RETRY": timedelta(seconds=60),
       "MANUAL_OFF_MAX_ATTEMPTS": 3,
       "SCHEDULED_OFF_VERIFY": timedelta(seconds=90),
       "async_track_point_in_time": schedule_exact}
exec(compile(ast.Module(body=[cls], type_ignores=[]), "scheduled_climate.py", "exec"), env)
Controller = env["ScheduledClimateController"]


class FakeCabin:
    def __init__(self):
        self.entities = {"climate": "climate.car"}
        self.calls = []
        self.succeed = True
        self.manual_off_succeeds = True
        self.stages = []
        self.refreshes = 0

    async def refresh_vehicle(self):
        self.refreshes += 1
        return True

    async def apply(self, action):
        self.calls.append(("manual_" + action, None))
        self.stages.append(action)
        return self.manual_off_succeeds

    async def apply_scheduled(self, settings):
        self.calls.append(("on", dict(settings)))
        return self.succeed

    async def stop_scheduled(self):
        self.calls.append(("off", None))
        return True


class FakePush:
    def __init__(self):
        self.events = []

    def climate_event(self, **details):
        self.events.append(("climate", details))

    def emit(self, key, title, message):
        self.events.append(("push", key, title, message))
        return True


class ScheduledClimateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        clock["now"] = datetime(2026, 11, 21, 23, 50,
                                 tzinfo=ZoneInfo("Australia/Brisbane"))
        alarm_events.clear()
        self.entry = SimpleNamespace(options={"scheduled_climate_enabled": True})
        self.climate = FakeCabin()
        self.push = FakePush()
        self.messages = []
        self.manual = SimpleNamespace(
            entry=self.entry, hass=SimpleNamespace(
                async_create_task=asyncio.create_task
            ),
            climate=self.climate, push=self.push,
            _save_options=lambda **vals: self.entry.options.update(vals),
            _raw=lambda entity: "off",
            public_mode=lambda: False,
            _notify=lambda: self.messages.append("changed"),
        )
        self.controller = Controller(self.manual)

    def configure_independent(self):
        o = slots.update_slot(self.entry.options, 1, "enabled", True)
        o = slots.update_slot(o, 1, "day", "Sunday")
        o = slots.update_slot(o, 1, "ready_time", "00:15")
        o = slots.update_slot(o, 1, "lead_minutes", 30)
        o = slots.update_slot(o, 1, "hold_minutes", 10)
        self.entry.options = o

    async def test_simulation_migration_does_not_activate_climate_without_optin(self):
        self.configure_independent()
        self.entry.options["scheduled_climate_enabled"] = False
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "DISABLED")
        self.assertEqual(self.climate.calls, [])
        self.entry.options["scheduled_climate_enabled"] = True
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on"])

    async def test_disabling_master_while_climate_active_sends_off(self):
        self.configure_independent()
        await self.controller.async_tick()
        self.entry.options["scheduled_climate_enabled"] = False
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on", "off"])
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "DISABLED")

    async def test_scheduled_climate_pushes_start_and_quiet_verified_off(self):
        self.configure_independent()
        await self.controller.async_tick()
        climate_events = [v[1] for v in self.push.events if v[0] == "climate"]
        self.assertEqual(len(climate_events), 1)
        self.assertEqual(climate_events[0]["action"], "on")
        self.assertEqual(climate_events[0]["kind"], "independent")
        self.assertEqual(climate_events[0]["setting"]["temperature"], 22)
        await self.controller.async_tick()
        self.assertEqual(len([
            v for v in self.push.events if v[0] == "climate"
        ]), 1)
        clock["now"] += timedelta(minutes=36)
        await self.controller.async_tick()
        climate_events = [v[1] for v in self.push.events if v[0] == "climate"]
        self.assertEqual([v["action"] for v in climate_events], ["on"])
        self.assertIsNotNone(self.controller._pending_stop_verification)
        await self.controller.async_tick()
        self.assertIsNone(self.controller._pending_stop_verification)

    async def test_off_warning_only_after_delayed_non_off_feedback(self):
        self.configure_independent()
        state = {"value": "heat_cool"}
        self.manual._raw = lambda entity: (
            state["value"] if entity == "climate.car" else "off"
        )
        await self.controller.async_tick()
        clock["now"] += timedelta(minutes=36)
        await self.controller.async_tick()
        self.assertIsNotNone(self.controller._pending_stop_verification)
        clock["now"] += timedelta(seconds=89)
        await self.controller.async_tick()
        self.assertEqual([v[1]["action"] for v in self.push.events
                          if v[0] == "climate"], ["on"])
        clock["now"] += timedelta(seconds=2)
        await self.controller.async_tick()
        self.assertEqual([v[1]["action"] for v in self.push.events
                          if v[0] == "climate"], ["on", "off"])
        self.assertFalse(self.push.events[-1][1]["success"])
        await self.controller.async_tick()
        self.assertEqual(len([v for v in self.push.events
                              if v[0] == "climate" and v[1]["action"] == "off"]), 1)

    async def test_manual_30_minute_auto_off_is_silent_on_success(self):
        await self.controller.async_manual_override("Cool")
        clock["now"] += timedelta(minutes=30)
        await self.controller.async_tick()
        notices = [event for event in self.push.events if event[0] == "push"]
        self.assertEqual(len(notices), 0)
        self.assertIsNotNone(self.controller._pending_stop_verification)
        await self.controller.async_tick()
        self.assertEqual(len([
            event for event in self.push.events if event[0] == "push"
        ]), 0)

    async def test_independent_start_once_and_stop_after_hold(self):
        self.configure_independent()
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "RUNNING")
        self.assertEqual([x[0] for x in self.climate.calls], ["on"])
        self.assertTrue(self.entry.options["scheduled_climate_session"]["active"])
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on"])
        clock["now"] += timedelta(minutes=36)
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on", "off"])
        self.assertIsNone(self.controller.active)
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on", "off"])

    async def test_ha_restart_does_not_duplicate_climate_start(self):
        self.configure_independent()
        await self.controller.async_tick()
        restarted = Controller(self.manual)
        await restarted.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on"])
        self.assertEqual(restarted.status, "RUNNING")
        clock["now"] += timedelta(minutes=36)
        await restarted.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on", "off"])

    def report_vehicle(self, *, engine="Off", climate="off", mileage=100, speed=0, stamp=None):
        self.manual.battery = "sensor.car_battery"
        self.values = {
            "sensor.car_car_reported_at": (stamp or clock["now"]).isoformat(),
            "sensor.car_engine_state": engine,
            "sensor.car_total_mileage": str(mileage),
            "sensor.car_speed": str(speed),
            "climate.car": climate,
        }
        self.manual._raw = lambda entity: self.values.get(entity, "off")

    async def test_manual_handoff_on_drive_cancels_timer_and_retry(self):
        self.report_vehicle()
        await self.controller.async_manual_command("Cool")
        alarm = alarm_events[-1]
        clock["now"] += timedelta(minutes=2)
        self.report_vehicle(engine="Running", climate="off", speed=25, mileage=101)
        await self.controller.async_tick()
        self.assertFalse(self.controller.manual_override)
        self.assertIsNone(self.controller.manual_start_check)
        self.assertTrue(alarm["cancelled"])
        self.assertEqual(self.controller.status, "HANDED_OFF")
        self.assertEqual(self.climate.calls, [("manual_Cool", None)])
        clock["now"] += timedelta(minutes=31)
        self.report_vehicle(engine="Off", mileage=101)
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [("manual_Cool", None)])

    async def test_manual_handoff_detects_missed_drive_by_odometer(self):
        self.report_vehicle()
        await self.controller.async_manual_command("Cool")
        clock["now"] += timedelta(minutes=12)
        self.report_vehicle(engine="Off", mileage=103)
        await self.controller.async_tick()
        self.assertFalse(self.controller.manual_override)
        self.assertEqual(self.climate.calls, [("manual_Cool", None)])

    async def test_manual_start_requires_fresh_car_report_after_optimism(self):
        self.report_vehicle()
        await self.controller.async_manual_command("Cool")
        old = clock["now"]
        clock["now"] += timedelta(seconds=95)
        self.report_vehicle(climate="heat_cool", stamp=old)
        await self.controller.async_tick()
        self.assertIsNotNone(self.controller.manual_start_check)
        self.assertEqual(self.push.events, [])
        self.report_vehicle(climate="heat_cool")
        await self.controller.async_tick()
        self.assertIsNone(self.controller.manual_start_check)
        self.assertEqual(self.climate.stages, ["Cool"])
        self.assertEqual(len(self.push.events), 1)
        self.assertEqual(self.climate.status, "RUNNING")

    async def test_manual_profile_reports_temperature_from_fresh_snapshot_without_extra_writes(self):
        self.report_vehicle()
        self.values["sensor.car_interior_temperature"] = "40"
        await self.controller.async_manual_command("Cool")
        clock["now"] += timedelta(seconds=70)
        self.report_vehicle(climate="heat_cool")
        self.values["sensor.car_interior_temperature"] = "36"
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [("manual_Cool", None)])
        self.assertEqual(self.climate.refreshes, 0)
        self.assertIn("40 → 36°C", self.climate.message)
        self.assertEqual(self.climate.status, "RUNNING")

    async def test_drive_discovered_during_refresh_does_not_send_off(self):
        self.report_vehicle()
        await self.controller.async_manual_command("Cool")
        clock["now"] += timedelta(seconds=70)
        async def discover_drive():
            self.report_vehicle(engine="Running", speed=30, mileage=101)
            return True
        self.climate.refresh_vehicle = discover_drive
        await self.controller.async_tick()
        self.assertFalse(self.controller.manual_override)
        self.assertEqual(self.controller.status, "HANDED_OFF")
        self.assertEqual(self.climate.calls, [("manual_Cool", None)])

    async def test_drive_discovered_during_queued_refresh_cancels_unsent_profile(self):
        self.report_vehicle(engine="Running", stamp=clock["now"] - timedelta(seconds=10))
        await self.controller.async_manual_command("Cool")
        clock["now"] += timedelta(seconds=35)
        async def discover_drive():
            self.report_vehicle(engine="Running", speed=30, mileage=101)
            return True
        self.climate.refresh_vehicle = discover_drive
        await self.controller.async_tick()
        self.assertFalse(self.controller.manual_override)
        self.assertEqual(self.climate.calls, [])

    async def test_manual_refresh_is_bounded_and_not_sent_immediately(self):
        self.report_vehicle()
        await self.controller.async_manual_command("Cool")
        self.assertEqual(self.climate.refreshes, 0)
        clock["now"] += timedelta(seconds=65)
        await self.controller.async_tick()
        self.assertEqual(self.climate.refreshes, 1)
        await self.controller.async_tick()
        self.assertEqual(self.climate.refreshes, 1)
        for _ in range(5):
            clock["now"] += timedelta(seconds=60)
            await self.controller.async_tick()
        self.assertLessEqual(self.climate.refreshes, 3)

    async def test_manual_start_retries_once_on_fresh_parked_off(self):
        self.report_vehicle()
        await self.controller.async_manual_command("Cool")
        clock["now"] += timedelta(seconds=95)
        self.report_vehicle(climate="off")
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [("manual_Cool", None)] * 2)
        clock["now"] += timedelta(seconds=95)
        self.report_vehicle(climate="off")
        await self.controller.async_tick()
        self.assertEqual(len(self.climate.calls), 2)
        clock["now"] += timedelta(minutes=2)
        self.report_vehicle(climate="off")
        await self.controller.async_tick()
        self.assertIsNone(self.controller.manual_start_check)
        self.assertTrue(self.controller.manual_override)
        self.assertEqual(len(self.push.events), 1)

    async def test_press_just_after_lock_waits_for_fresh_park_report(self):
        self.report_vehicle(engine="Running", stamp=clock["now"] - timedelta(seconds=10))
        self.assertTrue(await self.controller.async_manual_command("Cool"))
        self.assertEqual(self.climate.calls, [])
        self.assertTrue(self.controller.manual_override)
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [])
        clock["now"] += timedelta(seconds=30)
        self.report_vehicle(engine="Off")
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [("manual_Cool", None)])
        self.assertEqual(self.controller.manual_start_check["attempts"], 1)

    async def test_restart_cancels_unsent_park_request_without_later_off(self):
        self.report_vehicle(engine="Running", stamp=clock["now"] - timedelta(seconds=10))
        await self.controller.async_manual_command("Cool")
        self.assertTrue(self.entry.options["manual_climate_start_unsent"])
        await self.controller.async_shutdown()
        restarted = Controller(self.manual)
        clock["now"] += timedelta(minutes=31)
        self.report_vehicle(engine="Off", mileage=103)
        await restarted.async_tick()
        self.assertFalse(restarted.manual_override)
        self.assertFalse(self.entry.options["manual_climate_start_unsent"])
        self.assertEqual(self.climate.calls, [])

    async def test_manual_request_cancelled_by_new_driving_report(self):
        self.report_vehicle(engine="Running", stamp=clock["now"] - timedelta(seconds=10))
        await self.controller.async_manual_command("Cool")
        clock["now"] += timedelta(seconds=30)
        self.report_vehicle(engine="Running", speed=30, mileage=101)
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [])
        self.assertFalse(self.controller.manual_override)

    async def test_scheduled_handoff_never_sends_expiry_off(self):
        self.configure_independent()
        self.report_vehicle()
        await self.controller.async_tick()
        self.assertIsNotNone(self.controller.active)
        key = self.controller.active["key"]
        clock["now"] += timedelta(minutes=5)
        self.report_vehicle(engine="Running", speed=30, mileage=102)
        await self.controller.async_tick()
        self.assertIsNone(self.controller.active)
        self.assertIn(key, self.controller.completed)
        self.assertEqual(self.controller.status, "HANDED_OFF")
        clock["now"] += timedelta(minutes=5)
        self.report_vehicle(engine="Off", mileage=103)
        await self.controller.async_tick()
        self.assertEqual([c[0] for c in self.climate.calls], ["on"])

    async def test_manual_priority_suppresses_same_appointment(self):
        self.configure_independent()
        await self.controller.async_tick()
        await self.controller.async_manual_override("Cool")
        self.assertTrue(self.controller.manual_override)
        self.assertEqual([x[0] for x in self.climate.calls], ["on"])
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on"])
        await self.controller.async_manual_override("off")
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on"])
        self.assertFalse(self.controller.manual_override)

    async def test_manual_comfort_auto_off_at_30_minutes_and_unlocks_schedules(self):
        start = clock["now"]
        await self.controller.async_manual_override("Cool")
        self.assertTrue(self.controller.manual_override)
        self.assertEqual(
            self.controller.manual_expires_at, start + timedelta(minutes=30)
        )
        self.assertEqual(
            self.entry.options["manual_climate_expires_at"],
            (start + timedelta(minutes=30)).isoformat()
        )
        self.assertEqual(len(alarm_events), 1)
        self.assertEqual(alarm_events[-1]["at"], start + timedelta(minutes=30))

        clock["now"] = start + timedelta(minutes=29, seconds=59)
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [])
        self.assertTrue(self.controller.manual_override)

        clock["now"] = start + timedelta(minutes=30)
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [("manual_off", None)])
        self.assertFalse(self.controller.manual_override)
        self.assertIsNone(self.controller.manual_expires_at)
        self.assertFalse(self.entry.options["manual_climate_override"])
        self.assertIsNone(self.entry.options["manual_climate_expires_at"])
        self.assertIn("automatically switched OFF", self.controller.message)

        # Without another ON press, no repeated cloud OFF commands.
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [("manual_off", None)])

    async def test_real_deadline_callback_executes_without_waiting_for_periodic_tick(self):
        await self.controller.async_manual_override("Cool")
        alarm = alarm_events[-1]
        clock["now"] = alarm["at"]
        alarm["callback"](clock["now"])
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(self.climate.calls, [("manual_off", None)])
        self.assertFalse(self.controller.manual_override)
        self.assertIsNone(self.controller.manual_expires_at)

    async def test_each_manual_press_resets_the_30_minute_timer(self):
        start = clock["now"]
        await self.controller.async_manual_override("Cool")
        first = alarm_events[-1]
        clock["now"] += timedelta(minutes=20)
        await self.controller.async_manual_override("Warm")
        self.assertTrue(first["cancelled"])
        self.assertEqual(
            self.controller.manual_expires_at, clock["now"] + timedelta(minutes=30)
        )
        clock["now"] = start + timedelta(minutes=30)
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [])
        clock["now"] = start + timedelta(minutes=50)
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [("manual_off", None)])

    async def test_custom_temperature_button_also_expires_after_30_minutes(self):
        start = clock["now"]
        await self.controller.async_manual_override("custom")
        self.assertTrue(self.controller.manual_override)
        self.assertEqual(
            self.controller.manual_expires_at,
            start + timedelta(minutes=30)
        )
        clock["now"] += timedelta(minutes=30)
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [("manual_off", None)])

    async def test_explicit_manual_off_cancels_timer_and_override(self):
        await self.controller.async_manual_override("Warm")
        current_alarm = alarm_events[-1]
        await self.controller.async_manual_override("off")
        self.assertTrue(current_alarm["cancelled"])
        self.assertFalse(self.controller.manual_override)
        self.assertIsNone(self.controller.manual_expires_at)
        clock["now"] += timedelta(minutes=31)
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [])

    async def test_restart_recovers_original_deadline_without_extending_it(self):
        start = clock["now"]
        await self.controller.async_manual_override("Cool")
        old_deadline = self.controller.manual_expires_at
        await self.controller.async_shutdown()
        self.assertTrue(alarm_events[-1]["cancelled"])
        clock["now"] += timedelta(minutes=12)
        restarted = Controller(self.manual)
        await restarted.async_tick()
        self.assertEqual(restarted.status, "MANUAL")
        self.assertEqual(restarted.manual_expires_at, old_deadline)
        clock["now"] = start + timedelta(minutes=30)
        await restarted.async_tick()
        self.assertEqual(self.climate.calls, [("manual_off", None)])
        self.assertFalse(restarted.manual_override)

    async def test_restart_after_expiry_sends_off_immediately(self):
        await self.controller.async_manual_override("Warm")
        clock["now"] += timedelta(minutes=38) # HA was down after expiry.
        recovered = Controller(self.manual)
        await recovered.async_tick()
        self.assertEqual(self.climate.calls, [("manual_off", None)])
        self.assertFalse(recovered.manual_override)

    async def test_legacy_stuck_manual_override_expires_on_upgrade(self):
        self.entry.options["manual_climate_override"] = True
        self.entry.options.pop("manual_climate_expires_at", None)
        restored = Controller(self.manual)
        await restored.async_tick()
        self.assertEqual(self.climate.calls, [("manual_off", None)])
        self.assertFalse(restored.manual_override)

    async def test_failed_off_retries_three_times_then_unblocks_with_error(self):
        self.climate.manual_off_succeeds = False
        await self.controller.async_manual_override("Cool")
        clock["now"] += timedelta(minutes=30)
        await self.controller.async_tick()
        self.assertTrue(self.controller.manual_override)
        self.assertEqual(self.controller.status, "ERROR")
        self.assertEqual(len(self.climate.calls), 1)
        clock["now"] += timedelta(seconds=59)
        await self.controller.async_tick()
        self.assertEqual(len(self.climate.calls), 1)
        clock["now"] += timedelta(seconds=1)
        await self.controller.async_tick()
        self.assertEqual(len(self.climate.calls), 2)
        clock["now"] += timedelta(seconds=60)
        await self.controller.async_tick()
        self.assertEqual(len(self.climate.calls), 3)
        self.assertFalse(self.controller.manual_override)
        self.assertIn("failed three times", self.controller.message)
        self.assertIn("inspect Geely", self.controller.message)
        self.assertFalse(self.entry.options["manual_climate_override"])

    async def test_unconfirmed_manual_on_keeps_auto_off_to_prevent_delayed_cloud_start(self):
        await self.controller.async_manual_override("Cool")
        deadline = self.controller.manual_expires_at
        await self.controller.async_manual_result("Cool", False)
        self.assertTrue(self.controller.manual_override)
        self.assertEqual(self.controller.manual_expires_at, deadline)
        self.assertEqual(self.controller.status, "ERROR")
        self.assertIn("OFF remains armed", self.controller.message)
        # The Geely command may take effect even after its API call errors.
        # An OFF still goes out at the original 30-minute deadline.
        clock["now"] = deadline
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [("manual_off", None)])
        self.assertFalse(self.controller.manual_override)

    async def test_normal_future_schedules_continue_after_manual_expiry(self):
        start = clock["now"]
        await self.controller.async_manual_override("Cool")
        clock["now"] += timedelta(minutes=30)
        await self.controller.async_tick()
        self.assertFalse(self.controller.manual_override)
        # A different, later appointment is allowed to activate.
        options = slots.update_slot(self.entry.options, 2, "enabled", True)
        options = slots.update_slot(options, 2, "day", "Sunday")
        options = slots.update_slot(options, 2, "ready_time", "00:25")
        self.entry.options = options
        await self.controller.async_tick()
        self.assertEqual(
            [x[0] for x in self.climate.calls],
            ["manual_off", "on"]
        )

    async def test_linked_charge_preconditioning_runs_even_when_not_actively_charging(self):
        clock["now"] = datetime(2026, 11, 23, 6, 55,
                                 tzinfo=ZoneInfo("Australia/Brisbane"))
        o = {"scheduled_climate_enabled": False,
             "automatic_charging_enabled": True, "weekly_schedule": {
            "monday": {"enabled": True, "target": 80, "ready_time": "07:00"},
        }}
        self.entry.options = linked.set_value(o, "monday", "enabled", True)
        self.entry.options = linked.set_value(
            self.entry.options, "monday", "profile", "Warm")
        await self.controller.async_tick()
        self.assertEqual(self.controller.active["kind"], "linked")
        self.assertEqual(self.climate.calls[0][1]["temperature"], 24)
        # Changing the profile while active should take effect after cooldown.
        self.entry.options = linked.set_value(
            self.entry.options, "monday", "profile", "Cool")
        clock["now"] += timedelta(seconds=62)
        await self.controller.async_tick()
        self.assertEqual(len(self.climate.calls), 2)
        self.assertEqual(self.climate.calls[1][1]["temperature"], 20)

    async def test_monday_cool_runs_0640_to_0730_without_independent_master(self):
        # User's actual configuration: Monday 07:00 car-ready deadline,
        # linked Cool ON, 20-minute lead, 30-minute hold, independent OFF.
        clock["now"] = datetime(2026, 11, 23, 6, 39,
                                 tzinfo=ZoneInfo("Australia/Brisbane"))
        opts = {
            "scheduled_climate_enabled": False,
            "automatic_charging_enabled": True,
            "weekly_schedule": {"monday": {
                "enabled": True, "target": 100, "ready_time": "07:00"
            }},
        }
        opts = linked.set_value(opts, "monday", "enabled", True)
        opts = linked.set_value(opts, "monday", "profile", "Cool")
        opts = linked.set_timing(opts, "lead_minutes", 20)
        opts = linked.set_timing(opts, "hold_minutes", 30)
        opts = comfort.set_value(opts, "cool", "temperature", 15.5)
        opts = comfort_display.set_seat_mode(opts, "cool", "driver", "Vent High")
        opts = comfort_display.set_seat_mode(opts, "cool", "passenger", "Vent High")
        self.entry.options = opts
        await self.controller.async_tick()
        self.assertEqual(self.climate.calls, [])
        clock["now"] += timedelta(minutes=1)
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "RUNNING")
        self.assertEqual(self.controller.active["kind"], "linked")
        self.assertEqual([x[0] for x in self.climate.calls], ["on"])
        self.assertEqual(self.climate.calls[0][1]["temperature"], 15.5)
        self.assertEqual(self.climate.calls[0][1]["driver_seat"], "Vent High")
        self.assertEqual(self.climate.calls[0][1]["passenger_seat"], "Vent High")
        clock["now"] = datetime(2026, 11, 23, 7, 29,
                                tzinfo=ZoneInfo("Australia/Brisbane"))
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on"])
        clock["now"] += timedelta(minutes=1)
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on", "off"])

    async def test_independent_remains_disabled_while_linked_comfort_works(self):
        clock["now"] = datetime(2026, 11, 23, 6, 55,
                                 tzinfo=ZoneInfo("Australia/Brisbane"))
        opts = {
            "scheduled_climate_enabled": False,
            "automatic_charging_enabled": True,
            "weekly_schedule": {"monday": {
                "enabled": True, "target": 80, "ready_time": "07:00"
            }},
        }
        opts = linked.set_value(opts, "monday", "enabled", True)
        opts = slots.update_slot(opts, 1, "enabled", True)
        opts = slots.update_slot(opts, 1, "day", "Monday")
        opts = slots.update_slot(opts, 1, "ready_time", "07:00")
        self.entry.options = opts
        await self.controller.async_tick()
        self.assertEqual(self.controller.active["kind"], "linked")
        self.assertTrue(self.controller.active["key"].startswith("linked:"))
        self.assertEqual(len(self.climate.calls), 1)

    async def test_linked_comfort_waiting_does_not_claim_disabled(self):
        clock["now"] = datetime(2026, 11, 23, 3, 0,
                                 tzinfo=ZoneInfo("Australia/Brisbane"))
        opts = {
            "scheduled_climate_enabled": False,
            "automatic_charging_enabled": True,
            "weekly_schedule": {"monday": {
                "enabled": True, "target": 100, "ready_time": "07:00"
            }},
        }
        self.entry.options = linked.set_value(opts, "monday", "enabled", True)
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "WAITING")
        self.assertIn("awaiting charging-linked comfort", self.controller.message)
        self.assertEqual(self.climate.calls, [])

    async def test_disabling_active_schedule_stops_cabin(self):
        self.configure_independent()
        await self.controller.async_tick()
        self.entry.options = slots.update_slot(
            self.entry.options, 1, "enabled", False)
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on", "off"])

    async def test_emergency_stops_scheduled_climate_and_prevents_new(self):
        self.configure_independent()
        await self.controller.async_tick()
        self.entry.options["emergency_stop"] = True
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on", "off"])
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "BLOCKED")

    async def test_command_error_does_not_spam_start_requests(self):
        self.configure_independent()
        self.climate.succeed = False
        await self.controller.async_tick()
        self.assertEqual(self.controller.status, "ERROR")
        for _ in range(3):
            await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on"])
        self.assertTrue(self.controller.active["apply_failed"])
        clock["now"] += timedelta(minutes=36)
        await self.controller.async_tick()
        self.assertEqual([x[0] for x in self.climate.calls], ["on", "off"])


if __name__ == "__main__":
    unittest.main()
