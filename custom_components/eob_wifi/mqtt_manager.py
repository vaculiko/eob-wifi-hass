from __future__ import annotations

import asyncio
import logging
import random
import string
from typing import Any, Callable

import paho.mqtt.client as mqtt

from . import pt14_protocol as pt14
from .const import (
    DEVICE_TYPES_PT14,
    DOMAIN,
    LOGGER,
    MQTT_BROKER_HOST,
    MQTT_BROKER_PORT,
    MQTT_BROKER_WS_PATH,
    MQTT_KEEPALIVE,
    MQTT_CLIENT_ID_PREFIX,
    TOPIC_BASE,
    MSG_TYPE_PROGRAM_READ,
    MSG_TYPE_PROGRAM_WRITE,
)

_CLIENT_ID_CHARS = string.ascii_letters + string.digits


def _generate_client_id() -> str:
    suffix = "".join(random.choice(_CLIENT_ID_CHARS) for _ in range(18))
    return MQTT_CLIENT_ID_PREFIX + suffix


def _get_topic_base(device_type: int) -> str | None:
    return TOPIC_BASE.get(device_type)


def _make_username(device_type: int, unique_id: int) -> str:
    base = _get_topic_base(device_type)
    return f"{base}_{str(unique_id).zfill(6)}"


def _make_sub_topic(device_type: int, unique_id: int) -> str:
    base = _get_topic_base(device_type)
    return f"{base}/O/{str(unique_id).zfill(6)}"


def _make_pub_topic(device_type: int, unique_id: int) -> str:
    base = _get_topic_base(device_type)
    return f"{base}/I/{str(unique_id).zfill(6)}"


MULTI_READ_FIELDS = [0x01, 0x02, 0x03, 0x06, 0x07, 0x05, 0x09, 0x0B, 0x0C]


def decode_therm_status(payload: bytes) -> dict:
    if len(payload) < 4:
        return {}
    result = {
        "desiredTemp": payload[0] / 2,
        "actualTemp": round(float(payload[1]) + (payload[2] / 50.0), 1),
        "unknown_2": payload[2],
        "unknown_3": payload[3],
    }
    if len(payload) >= 5:
        result["unknown_4"] = payload[4]
    return result


def _build_multi_read_payload() -> bytes:
    payload = bytearray()
    for field_id in MULTI_READ_FIELDS:
        payload += bytes([0x20, field_id, 0x00, 0x00])
    return bytes(payload)


def _build_binary_message(
    type_byte1: int, type_byte2: int, payload: bytes, msg_id: int | None = None
) -> bytes:
    if msg_id is None:
        msg_id = random.randint(0, 63999)
    header = bytes([type_byte1, type_byte2])
    header += msg_id.to_bytes(2, "big")
    header += len(payload).to_bytes(2, "big")
    return header + payload


def _build_therm_data_payload(temperature: float, is_analog_mode: bool = False) -> bytes:
    temp_int = max(0, min(78, int(round(temperature * 2))))
    mode_byte = 0
    if is_analog_mode:
        mode_byte |= 0x01
    return bytes([temp_int, mode_byte])


def _build_output_on_payload(turn_on: bool) -> bytes:
    return bytes([1 if turn_on else 0])


def _temp_to_bytes(temperature: float) -> bytes:
    temp_int = max(0, min(78, int(round(temperature * 2))))
    return bytes([temp_int])


def _build_program_payload(program_data: bytes) -> bytes:
    return program_data


def _build_status_payload(
    output_index: int,
    mode: str,
    desired_temp: float | None = None,
    should_ignore_desired: bool = False,
    is_time_managed_by_ntp: bool = False,
    is_keyboard_locked: bool = False,
) -> bytes:
    mode_byte = 0
    if mode == "auto":
        mode_byte |= 0x01
    if should_ignore_desired:
        mode_byte |= 0x04
    if is_time_managed_by_ntp:
        mode_byte |= 0x20
    if is_keyboard_locked:
        mode_byte |= 0x40

    data = bytearray(3)
    data[0] = output_index
    data[1] = mode_byte
    if desired_temp is not None and not should_ignore_desired:
        data[2] = max(0, min(78, int(round(desired_temp * 2))))
    return bytes(data)


class DeviceMqttClient:
    def __init__(self, hass: Any, device: dict) -> None:
        self.hass = hass
        self._device = device
        self._device_id = device.get("deviceId")
        self._device_type = device.get("deviceType")
        self._unique_id = device.get("uniqueIdentifier")
        self._mqtt_pass = device.get("mqttPass")
        self._is_pt14 = self._device_type in DEVICE_TYPES_PT14
        self._pt14_state: dict = {}

        if not self._unique_id or not self._mqtt_pass:
            raise ValueError(f"Device {self._device_id} missing MQTT credentials")

        self._username = _make_username(self._device_type, self._unique_id)
        self._sub_topic = _make_sub_topic(self._device_type, self._unique_id)
        self._pub_topic = _make_pub_topic(self._device_type, self._unique_id)

        self._client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
            client_id=_generate_client_id(),
            transport="websockets",
        )
        self._client.ws_set_options(path=MQTT_BROKER_WS_PATH)
        self._client.username_pw_set(self._username, self._mqtt_pass)
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        self._client.on_disconnect = self._on_disconnect

        self._connected = asyncio.Event()
        self._response_futures: dict[int, asyncio.Future] = {}
        self._msg_id_counter = random.randint(0, 32000)
        self._raw_message_callback: Callable[[bytes], None] | None = None
        self._state: dict[int, bytes] = {}

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set()

    @property
    def device_id(self):
        return self._device_id

    def _next_msg_id(self) -> int:
        self._msg_id_counter = (self._msg_id_counter + 1) % 64000
        return self._msg_id_counter

    def _on_connect(self, client, userdata, flags, rc) -> None:
        if rc == 0:
            client.subscribe(self._sub_topic)
            self.hass.loop.call_soon_threadsafe(self._connected.set)
            LOGGER.info(
                "MQTT connected for device %s (topic: %s)",
                self._device_id, self._sub_topic
            )
        else:
            LOGGER.error(
                "MQTT connection failed for device %s: rc=%d",
                self._device_id, rc
            )

    def _on_disconnect(self, client, userdata, rc) -> None:
        self.hass.loop.call_soon_threadsafe(self._connected.clear)
        LOGGER.debug("MQTT disconnected for device %s", self._device_id)

    def _on_message(self, client, userdata, msg) -> None:
        data = bytes(msg.payload)
        if self._is_pt14:
            # PT14 payloads are base64-encoded ASCII with a different framing
            self.hass.loop.call_soon_threadsafe(self._process_pt14_message, data)
            return
        LOGGER.debug(
            "MQTT message for device %s: type=0x%02X%02X msgId=%d len=%d payload=%s",
            self._device_id, data[0] if len(data) > 0 else 0,
            data[1] if len(data) > 1 else 0,
            (data[2] << 8 | data[3]) if len(data) > 3 else 0,
            len(data),
            data.hex() if len(data) > 0 else ""
        )
        if len(data) < 6:
            return
        msg_id = (data[2] << 8) | data[3]
        self.hass.loop.call_soon_threadsafe(self._process_response, msg_id, data)

    def _process_pt14_message(self, raw: bytes) -> None:
        data = pt14.decode_b64(raw)
        if data is None or len(data) < pt14.HEADER_LEN:
            LOGGER.debug(
                "PT14 message for device %s is not base64/too short: %s",
                self._device_id, raw[:40],
            )
            return
        responses = pt14.parse_message(data)
        LOGGER.debug(
            "PT14 recv for device %s: decoded=%s responses=%s",
            self._device_id, data.hex(), [r.get("type") for r in responses],
        )
        for response in responses:
            if response.get("type", "").startswith("error"):
                LOGGER.warning(
                    "PT14 device %s reported %s (rejected 0x%s)",
                    self._device_id, response["type"],
                    response.get("rejectedRequest", "?"),
                )
            pt14.merge_responses([response], self._pt14_state)
        LOGGER.debug(
            "PT14 state for device %s: %s", self._device_id, self._pt14_state
        )

    def get_pt14_state(self) -> dict:
        return dict(self._pt14_state)

    def _process_response(self, msg_id: int, data: bytes) -> None:
        future = self._response_futures.pop(msg_id, None)
        if future is not None and not future.done():
            future.set_result(data)
        if len(data) >= 6:
            msg_key = (data[0] << 8) | data[1]
            if data[0] == 0x30 and data[1] == 0x0A:
                self._parse_multi_response(data[6:])
            else:
                self._state[msg_key] = data[6:]
        if self._raw_message_callback is not None:
            self._raw_message_callback(data)

    def _parse_multi_response(self, payload: bytes) -> None:
        offset = 0
        while offset + 4 <= len(payload):
            inner_type1 = payload[offset]
            inner_type2 = payload[offset + 1]
            inner_len = (payload[offset + 2] << 8) | payload[offset + 3]
            offset += 4
            if offset + inner_len > len(payload):
                break
            inner_payload = payload[offset:offset + inner_len]
            offset += inner_len
            inner_key = (inner_type1 << 8) | inner_type2
            self._state[inner_key] = inner_payload
            LOGGER.debug(
                "MQTT state[0x%02X%02X] for device %s: %s",
                inner_type1, inner_type2, self._device_id,
                inner_payload.hex()
            )

    def get_state(self) -> dict[int, bytes]:
        return dict(self._state)

    async def connect(self) -> None:
        await self.hass.async_add_executor_job(
            self._client.tls_set
        )
        self._client.connect_async(MQTT_BROKER_HOST, MQTT_BROKER_PORT, MQTT_KEEPALIVE)
        self._client.loop_start()
        self._connected.clear()
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=3.0)
            LOGGER.info("MQTT connected for device %s", self._device_id)
        except asyncio.TimeoutError:
            LOGGER.warning("MQTT connection timeout for device %s", self._device_id)

    async def disconnect(self) -> None:
        self._client.loop_stop()
        self._client.disconnect()
        self._connected.clear()
        LOGGER.info("MQTT client disconnected for device %s", self._device_id)

    async def publish_and_wait(
        self,
        type_byte1: int,
        type_byte2: int,
        payload: bytes,
        timeout: float = 5.0,
    ) -> bytes | None:
        if not self._connected.is_set():
            LOGGER.warning("MQTT not connected for device %s", self._device_id)
            return None

        msg_id = self._next_msg_id()
        full_msg = _build_binary_message(type_byte1, type_byte2, payload, msg_id)

        future: asyncio.Future = asyncio.Future()
        self._response_futures[msg_id] = future

        self._client.publish(self._pub_topic, full_msg)

        try:
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            self._response_futures.pop(msg_id, None)
            LOGGER.debug(
                "MQTT response timeout for device %s msg_id=%d",
                self._device_id,
                msg_id,
            )
            return None

    def publish_fire_and_forget(
        self,
        type_byte1: int,
        type_byte2: int,
        payload: bytes,
    ) -> None:
        if not self._connected.is_set():
            LOGGER.warning("MQTT not connected for device %s", self._device_id)
            return
        msg_id = self._next_msg_id()
        full_msg = _build_binary_message(type_byte1, type_byte2, payload, msg_id)
        self._client.publish(self._pub_topic, full_msg)

    def send_multi_read(self) -> None:
        if self._is_pt14:
            # periodic poll: cheap single state read (0x80,0x02)
            self._publish_pt14(pt14.build_state_read(self._next_msg_id()))
            return
        payload = _build_multi_read_payload()
        self.publish_fire_and_forget(0x10, 0x0A, payload)
        LOGGER.debug("Multi-read sent for device %s", self._device_id)

    def _publish_pt14(self, frame: bytes) -> None:
        if not self._connected.is_set():
            LOGGER.warning("MQTT not connected for device %s", self._device_id)
            return
        wire = pt14.encode_b64(frame)
        LOGGER.debug("PT14 send for device %s: frame=%s b64=%s",
                     self._device_id, frame.hex(), wire)
        self._client.publish(self._pub_topic, wire)

    def send_read_all(self) -> None:
        """Chained read-all (state, settings, weekly program) — PT14 only."""
        if not self._is_pt14:
            return
        self._publish_pt14(pt14.build_read_all(self._next_msg_id()))

    def set_raw_message_callback(self, callback: Callable[[bytes], None]) -> None:
        self._raw_message_callback = callback

    def publish_program_write(self, program_data: bytes) -> None:
        self.publish_fire_and_forget(
            MSG_TYPE_PROGRAM_WRITE[0], MSG_TYPE_PROGRAM_WRITE[1], program_data
        )

    def request_programs(self) -> None:
        self.publish_fire_and_forget(
            MSG_TYPE_PROGRAM_READ[0], MSG_TYPE_PROGRAM_READ[1], b'\x00'
        )


class MqttManager:
    def __init__(self, hass: Any) -> None:
        self.hass = hass
        self._clients: dict[int, DeviceMqttClient] = {}

    async def add_device(self, device: dict) -> DeviceMqttClient | None:
        device_id = device.get("deviceId")
        if device_id in self._clients:
            return self._clients[device_id]
        try:
            client = DeviceMqttClient(self.hass, device)
            await client.connect()
            self._clients[device_id] = client
            return client
        except ValueError as e:
            LOGGER.warning("Skipping MQTT for device %s: %s", device_id, e)
            return None

    def get_client(self, device_id: int) -> DeviceMqttClient | None:
        return self._clients.get(device_id)

    def get_state(self, device_id: int) -> dict[int, bytes] | None:
        client = self._clients.get(device_id)
        return client.get_state() if client else None

    async def remove_device(self, device_id: int) -> None:
        client = self._clients.pop(device_id, None)
        if client is not None:
            await client.disconnect()

    async def shutdown(self) -> None:
        for device_id in list(self._clients):
            await self.remove_device(device_id)

    async def request_state(self, device_id: int) -> bool:
        client = self.get_client(device_id)
        if client is None:
            return False
        client.send_multi_read()
        return True

    async def request_all_states(self) -> None:
        for device_id in self._clients:
            self._clients[device_id].send_multi_read()

    async def set_thermostat_temp(self, device_id: int, temperature: float, is_analog_mode: bool = False) -> bool:
        client = self.get_client(device_id)
        if client is None:
            return False
        if client._is_pt14:
            LOGGER.warning(
                "PT14 %s: temperature write not enabled yet (read-only phase)",
                device_id,
            )
            return False
        payload = _build_therm_data_payload(temperature, is_analog_mode)
        client.publish_fire_and_forget(0x10, 0x0B, payload)
        return True

    async def set_relay_state(self, device_id: int, turn_on: bool) -> bool:
        client = self.get_client(device_id)
        if client is None:
            return False
        if client._is_pt14:
            LOGGER.warning(
                "PT14 %s: relay write not enabled yet (read-only phase)",
                device_id,
            )
            return False
        payload = _build_output_on_payload(turn_on)
        client.publish_fire_and_forget(0x10, 0x02, payload)
        return True

    async def set_device_mode(
        self, device_id: int, mode: str, desired_temp: float | None = None
    ) -> bool:
        client = self.get_client(device_id)
        if client is None:
            return False
        if client._is_pt14:
            LOGGER.warning(
                "PT14 %s: mode write not enabled yet (read-only phase)",
                device_id,
            )
            return False
        should_ignore = mode == "off"
        payload = _build_status_payload(
            output_index=1,
            mode=mode,
            desired_temp=desired_temp if not should_ignore else None,
            should_ignore_desired=should_ignore,
        )
        client.publish_fire_and_forget(0x00, 0x02, payload)
        return True

    async def write_program(self, device_id: int, program_data: bytes) -> bool:
        client = self.get_client(device_id)
        if client is None:
            return False
        if client._is_pt14:
            LOGGER.warning("PT14 %s: program write not enabled yet", device_id)
            return False
        client.publish_program_write(program_data)
        return True

    async def request_programs(self, device_id: int) -> bool:
        client = self.get_client(device_id)
        if client is None:
            return False
        if client._is_pt14:
            # program data arrives via the chained read-all instead
            client.send_read_all()
            return True
        client.request_programs()
        return True

    def get_pt14_state(self, device_id: int) -> dict:
        client = self._clients.get(device_id)
        return client.get_pt14_state() if client else {}
