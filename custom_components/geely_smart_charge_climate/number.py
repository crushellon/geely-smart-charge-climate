"""Dashboard target-percentage controls; never command charging."""
from homeassistant.components.number import NumberEntity, NumberMode

from .schedule_entities import ScheduleEntity
from .comfort import PROFILES, FIELDS, get_value, set_value
from .weekly_schedule import DAY_NAMES
from .climate_schedule import SLOTS
from .climate_schedule_entities import ClimateScheduleSetting
from .charge_climate import get_timing, set_timing


async def async_setup_entry(hass, entry, async_add_entities):
    """Create per-day battery targets."""
    async_add_entities(
        [DayTargetNumber(hass, entry, day, "target") for day in DAY_NAMES]
        + [ComfortPreferenceNumber(hass, entry, profile, field)
           for profile in PROFILES for field in FIELDS]
        + [ClimateSlotNumber(hass, entry, slot, field)
           for slot in SLOTS for field in ('temperature', 'lead_minutes', 'hold_minutes')]
        + [LinkedComfortTimingNumber(hass, entry, field)
           for field in ('lead_minutes', 'hold_minutes')]
        + [ManualChargeTargetNumber(entry), ManualCabinTempNumber(hass, entry)]
    )


class DayTargetNumber(ScheduleEntity, NumberEntity):
    """Set a simulated schedule target."""

    _attr_native_min_value = 50
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "%"
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:battery-charging"

    @property
    def native_value(self):
        return self.current

    async def async_set_native_value(self, value):
        await self.save(int(value))


class ComfortPreferenceNumber(NumberEntity):
    """Edit one local climate/seat preference, never vehicle climate itself."""

    _attr_has_entity_name = True
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:car-seat"

    def __init__(self, hass, entry, profile: str, field: str):
        self.hass = hass
        self.entry = entry
        self.profile = profile
        self.field = field
        self._attr_unique_id = f"{entry.entry_id}_{profile}_{field}"
        self._attr_name = f"{profile.title()} {field.replace('_', ' ')}"
        self._attr_native_min_value = FIELDS[field]["min"]
        self._attr_native_max_value = FIELDS[field]["max"]
        self._attr_native_step = 0.5 if field == "temperature" else 1
        if "unit" in FIELDS[field]:
            self._attr_native_unit_of_measurement = FIELDS[field]["unit"]

    @property
    def native_value(self):
        return get_value(self.entry.options, self.profile, self.field)

    async def async_set_native_value(self, value):
        """Save preference only, without calling any external service."""
        self.hass.config_entries.async_update_entry(
            self.entry,
            options=set_value(self.entry.options, self.profile, self.field, value),
        )
        self.async_write_ha_state()


class ClimateSlotNumber(ClimateScheduleSetting, NumberEntity):
    """One departure temperature or lead/hold duration setting."""

    _attr_mode = NumberMode.SLIDER

    def __init__(self, hass, entry, slot, field):
        super().__init__(hass, entry, slot, field)
        if field == "temperature":
            self._attr_native_min_value = FIELDS['temperature']['min']
            self._attr_native_max_value = 30
            self._attr_native_step = 0.5
            self._attr_native_unit_of_measurement = "°C"
            self._attr_icon = "mdi:thermometer"
        else:
            self._attr_native_min_value = 0
            self._attr_native_max_value = 120
            self._attr_native_step = 1
            self._attr_native_unit_of_measurement = "min"
            self._attr_icon = "mdi:timer"

    @property
    def native_value(self):
        return self.current

    async def async_set_native_value(self, value):
        await self.save(value)


class LinkedComfortTimingNumber(NumberEntity):
    """Edit shared lead/hold timing for charging-linked comfort only."""

    _attr_has_entity_name = True
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 0
    _attr_native_max_value = 120
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "min"
    _attr_icon = "mdi:clock-outline"

    def __init__(self, hass, entry, field):
        self.hass = hass
        self.entry = entry
        self.field = field
        self._attr_unique_id = f"{entry.entry_id}_linked_comfort_{field}"
        self._attr_name = f"Charging linked comfort {field.replace('_', ' ')}"

    @property
    def native_value(self):
        return get_timing(self.entry.options, self.field)

    async def async_set_native_value(self, value):
        self.hass.config_entries.async_update_entry(
            self.entry, options=set_timing(self.entry.options, self.field, value)
        )
        self.async_write_ha_state()


class ManualChargeTargetNumber(NumberEntity):
    """User-chosen manual target, preserving its existing HA unique ID."""

    _attr_has_entity_name = True
    _attr_name = "Manual charging target"
    _attr_icon = "mdi:battery-charging"
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 50
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "%"

    def __init__(self, entry):
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_live_test_target"

    @property
    def native_value(self):
        return self.entry.runtime_data.target

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.entry.runtime_data.listen(self.async_write_ha_state))

    async def async_set_native_value(self, value):
        await self.entry.runtime_data.async_set_target(value)


class ManualCabinTempNumber(NumberEntity):
    """Temperature for the explicit Custom temperature ON button."""

    _attr_has_entity_name = True
    _attr_name = "Custom cabin temperature"
    _attr_icon = "mdi:thermometer"
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = FIELDS['temperature']['min']
    _attr_native_max_value = 30
    _attr_native_step = 0.5
    _attr_native_unit_of_measurement = "°C"

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_manual_cabin_temperature"

    @property
    def native_value(self):
        return self.entry.options.get("manual_cabin_temperature", 22.0)

    async def async_set_native_value(self, value):
        self.hass.config_entries.async_update_entry(
            self.entry,
            options={**self.entry.options, "manual_cabin_temperature": float(value)},
        )
        self.async_write_ha_state()
