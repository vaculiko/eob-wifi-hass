from __future__ import annotations

from datetime import timedelta

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    API_DEVICES_WITH_FCM,
    API_LOGIN,
    BASE_SERVER_URL,
    DEVICE_TYPES_PT14,
    DOMAIN,
    DEVICE_TYPES_USED_IN_APP,
    LOGGER,
)
from .mqtt_manager import MqttManager, decode_therm_status

PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.NUMBER,
]

SCAN_INTERVAL = timedelta(seconds=60)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})
    mqtt_manager = MqttManager(hass)
    coordinator = EOBWifiCoordinator(hass, entry, mqtt_manager)
    await coordinator.async_config_entry_first_refresh()
    hass.data[DOMAIN][entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator: EOBWifiCoordinator = hass.data[DOMAIN].get(entry.entry_id)
    if coordinator:
        await coordinator.mqtt_manager.shutdown()
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
    return True


class EOBWifiCoordinator(DataUpdateCoordinator):
    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, mqtt_manager: MqttManager
    ) -> None:
        super().__init__(
            hass,
            LOGGER,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self.username = entry.data[CONF_USERNAME]
        self.password = entry.data[CONF_PASSWORD]
        self.session = async_get_clientsession(hass)
        self.auth_token: str | None = None
        self.user_id: int | None = None
        self.devices: list[dict] = []
        self.mqtt_manager = mqtt_manager

    async def _login(self) -> None:
        url = f"{BASE_SERVER_URL}{API_LOGIN}"
        async with self.session.post(
            url, json={"userName": self.username, "password": self.password}
        ) as resp:
            if resp.status != 200:
                raise UpdateFailed("Login failed, check credentials")
            data = await resp.json()
            self.auth_token = data.get("authToken")
            self.user_id = data.get("id")

    async def _fetch_devices(self) -> list[dict]:
        if not self.auth_token:
            await self._login()
        url = f"{BASE_SERVER_URL}{API_DEVICES_WITH_FCM}"
        headers = {"Authorization": f"Bearer {self.auth_token}"}
        params = {"userId": str(self.user_id)}
        async with self.session.get(url, headers=headers, params=params) as resp:
            if resp.status == 401:
                await self._login()
                headers = {"Authorization": f"Bearer {self.auth_token}"}
                async with self.session.get(url, headers=headers, params=params) as r:
                    data = await r.json()
                    return data or []
            elif resp.status != 200:
                raise UpdateFailed(f"Failed to fetch devices: {resp.status}")
            data = await resp.json()
            return data or []

    async def _async_update_data(self) -> dict:
        devices = await self._fetch_devices()
        self.devices = [
            d for d in devices if d.get("deviceType") in DEVICE_TYPES_USED_IN_APP
        ]
        for device in self.devices:
            device_id = device.get("deviceId")
            if self.mqtt_manager.get_client(device_id) is None:
                unique_id = device.get("uniqueIdentifier")
                mqtt_pass = device.get("mqttPass")
                if unique_id and mqtt_pass:
                    client = await self.mqtt_manager.add_device(device)
                    if client is not None and device.get("deviceType") in DEVICE_TYPES_PT14:
                        # initial full read: state, settings, weekly program
                        client.send_read_all()

        await self.mqtt_manager.request_all_states()

        for device in self.devices:
            device_id = device.get("deviceId")
            dtype = device.get("deviceType")
            variant = device.get("deviceVariant")

            self._merge_mqtt_state(device)

            therm_data = device.get("thermData") or {}
            therm_settings = device.get("thermSettings") or {}
            device_data = device.get("deviceData") or {}
            temp = therm_data if isinstance(therm_data, dict) and therm_data else therm_settings
            LOGGER.debug(
                "device %s: type=%s variant=%s isAnalogMode=%s isAuto=%s isSwitchedOn=%s "
                "actualTemp=%s desiredTemp=%s tempSource=%s thermData=%s thermSettings=%s",
                device.get("name"), dtype, variant,
                therm_data.get("isAnalogMode") if isinstance(therm_data, dict) else None,
                therm_settings.get("isAuto") if isinstance(therm_settings, dict) else None,
                device_data.get("isSwitchedOn") if isinstance(device_data, dict) else None,
                temp.get("actualTemp"),
                temp.get("desiredTemp"),
                "thermData" if isinstance(therm_data, dict) and therm_data else "thermSettings",
                dict(therm_data) if isinstance(therm_data, dict) else therm_data,
                dict(therm_settings) if isinstance(therm_settings, dict) else therm_settings,
            )
        return {"devices": self.devices}

    def _merge_mqtt_state(self, device: dict) -> None:
        """Merge MQTT push state into device dict when REST API returns no data."""
        device_id = device.get("deviceId")
        dtype = device.get("deviceType")
        if dtype in DEVICE_TYPES_PT14:
            self._merge_pt14_state(device)
            return
        self._merge_ts11_state(device)

    def _merge_pt14_state(self, device: dict) -> None:
        """Merge decoded PT14 base64-protocol state into the device dict."""
        device_id = device.get("deviceId")
        st = self.mqtt_manager.get_pt14_state(device_id)
        if not st:
            return

        LOGGER.debug(
            "PT14 device %s: actual=%s desired=%s auto=%s off=%s output=%s program=%s",
            device.get("name"), st.get("actualTemp"), st.get("desiredTemp"),
            st.get("isAuto"), st.get("isOffMode"), st.get("isOutputOn"),
            st.get("programName"),
        )

        therm = device.setdefault("thermData", {})
        therm["actualTemp"] = st.get("actualTemp")
        therm["desiredTemp"] = st.get("desiredTemp")

        # The chained read-all carries the weekly program; if it has not been
        # received yet (e.g. the response raced the first refresh), ask again.
        if not st.get("programList"):
            client = self.mqtt_manager.get_client(device_id)
            if client is not None:
                client.send_read_all()

        # Map the PT14 program modes onto the temp values read from the device
        mode_temp = {
            "moon": st.get("moonTemp"),
            "sun": st.get("sunTemp"),
            "party": st.get("partyTemp"),
        }
        program_list = st.get("programList") or []
        for day in program_list:
            for slot in day.get("slots", []):
                slot["temperature"] = mode_temp.get(slot.get("mode"))
        therm["programList"] = program_list
        therm["programName"] = st.get("programName")

        is_on = not st.get("isOffMode", False)
        device.setdefault("thermSettings", {}).update(
            {"isAuto": st.get("isAuto"), "isSwitchedOn": is_on}
        )
        device.setdefault("deviceData", {})["isSwitchedOn"] = is_on

        # full decoded state as attributes for diagnostics
        device["pt14State"] = {
            k: v for k, v in st.items() if k != "programList"
        }

    def _merge_ts11_state(self, device: dict) -> None:
        mqtt_state = self.mqtt_manager.get_state(device_id)
        if not mqtt_state:
            return

        device.setdefault("mqttState", {})
        for k, v in mqtt_state.items():
            device["mqttState"][f"0x{k:04X}"] = v.hex()

        LOGGER.debug("MQTT state for device %s: %s", device.get("name"), device["mqttState"])

        key_01 = (0x30 << 8) | 0x01
        payload = mqtt_state.get(key_01)
        if payload and len(payload) >= 1:
            device.setdefault("deviceData", {})["outputBitfield"] = payload[0]

        key_02 = (0x30 << 8) | 0x02
        payload = mqtt_state.get(key_02)
        if payload and len(payload) >= 1:
            is_on = bool(payload[0])
            device.setdefault("deviceData", {})["isSwitchedOn"] = is_on
            device.setdefault("thermData", {})["isSwitchedOn"] = is_on
            device.setdefault("thermSettings", {})["isAuto"] = payload[0] == 1

        key_0b = (0x30 << 8) | 0x0B
        payload = mqtt_state.get(key_0b)
        therm = decode_therm_status(payload) if payload else {}
        if therm:
            device.setdefault("thermData", {}).update(therm)
            therm_settings = device.setdefault("thermSettings", {})
            therm_data = device.get("thermData", {})
            if "unknown_3" in therm_data:
                therm_settings["attenuationTemperature"] = therm_data["unknown_3"] / 2.0
            if "unknown_4" in therm_data:
                therm_settings["comfortableTemperature"] = therm_data["unknown_4"] / 2.0
            LOGGER.debug(
                "MQTT->thermData for %s: actualTemp=%.1f desiredTemp=%.1f "
                "attenuation=%.1f comfortable=%.1f raw=%s",
                device.get("name"),
                therm.get("actualTemp"), therm.get("desiredTemp"),
                therm_settings.get("attenuationTemperature", 0),
                therm_settings.get("comfortableTemperature", 0),
                payload.hex()
            )

        key_20 = (0x20 << 8) | 0x03
        payload = mqtt_state.get(key_20)
        if payload:
            device.setdefault("thermData", {})["programs"] = payload.hex()
            device["thermData"]["programList"] = self._parse_weekly_programs(payload)

    @staticmethod
    def _parse_weekly_programs(data: bytes) -> list[dict]:
        """Parse weekly program bytes into list of day schedules.
        
        Expected format: 7 days, each day has N time/temp pairs.
        Each pair: 2 bytes (time_minutes_hi, time_minutes_lo, temp_byte)
        """
        programs = []
        if not data or len(data) < 2:
            return programs

        offset = 0
        day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

        for day_idx in range(7):
            if offset >= len(data):
                programs.append({"day": day_names[day_idx], "slots": []})
                continue

            num_slots = data[offset] if offset < len(data) else 0
            offset += 1
            slots = []

            for _ in range(num_slots):
                if offset + 2 > len(data):
                    break
                time_minutes = (data[offset] << 8) | data[offset + 1]
                offset += 2
                temp = data[offset] / 2 if offset < len(data) else 0
                offset += 1
                hours = time_minutes // 60
                minutes = time_minutes % 60
                slots.append({
                    "time": f"{hours:02d}:{minutes:02d}",
                    "time_minutes": time_minutes,
                    "temperature": temp,
                })

            programs.append({"day": day_names[day_idx], "slots": slots})

        return programs


